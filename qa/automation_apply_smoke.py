"""Exercise the approved-change apply path end to end against a live runtime.

Covers the guarantees the review board asked for: the server assigns the
automation id, a body cannot retarget it, an update needs a live target, an
invalid body is refused, and one approval cannot be replayed.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import dump as yaml_dump

sys.path.insert(0, "/workspace")

from custom_components.haos_ai.automation_store import (  # noqa: E402
    UNSUPPORTED_SHAPE_ERROR,
    async_get_automation,
    async_read_automations,
)
from custom_components.haos_ai.const import (  # noqa: E402
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from custom_components.haos_ai.runtime import HaosAIRuntime  # noqa: E402
from custom_components.haos_ai.storage import (  # noqa: E402
    AdvisorStore,
    content_hash,
    default_data,
    suggestion_revision,
)
from custom_components.haos_ai.websocket_api import (  # noqa: E402
    ws_automation_current,
    ws_change_apply,
    ws_suggestion_update,
)

VALID = {
    "alias": "Hall light",
    "triggers": [
        {"trigger": "state", "entity_id": "binary_sensor.front_door", "to": "on"}
    ],
    "conditions": [],
    "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.hall"}}],
    "mode": "single",
}


class FakeStore:
    """Hold one suggestion and record the ledger, as the real store does."""

    def __init__(self, suggestion: dict[str, Any]) -> None:
        self.data = {
            "preferences": {
                "change_permissions": {
                    "create_automations": True,
                    "update_automations": True,
                    "remove_entities": True,
                    "remove_devices": True,
                }
            },
            "applied_changes": [],
        }
        self.suggestion = suggestion
        self.save_count = 0

    def get_suggestion(self, suggestion_id: str) -> dict[str, Any] | None:
        return self.suggestion if suggestion_id == self.suggestion["id"] else None

    def update_suggestion(
        self, suggestion_id: str, status: str
    ) -> dict[str, Any] | None:
        item = self.get_suggestion(suggestion_id)
        if item is not None:
            item["status"] = status
        return item

    def record_applied_change(self, change: Any) -> dict[str, Any]:
        serialized = change.to_dict()
        self.data["applied_changes"].append(serialized)
        return serialized

    async def async_save(self) -> None:
        self.save_count += 1


class FakeConnection:
    """Capture one decorated WebSocket command result."""

    def __init__(self) -> None:
        self.user = SimpleNamespace(is_admin=True)
        self.result: tuple[int, Any] | None = None
        self.error: tuple[int, str, str] | None = None
        self.completed = asyncio.Event()

    def reset(self) -> None:
        self.result = None
        self.error = None
        self.completed.clear()

    def send_result(self, msg_id: int, result: Any) -> None:
        self.result = (msg_id, result)
        self.completed.set()

    def send_error(self, msg_id: int, code: str, message: str) -> None:
        self.error = (msg_id, code, message)
        self.completed.set()


def suggestion(identifier: str, *, target_id: str | None = None) -> dict[str, Any]:
    return {
        "id": identifier,
        "status": "new",
        "title": "Hall light when the door opens",
        "kind": "automation",
        "operation": None,
        "automation": {
            "config": dict(VALID),
            "yaml": "",
            "validation": {"valid": True, "errors": {}},
            "explanation": "",
            "target_id": target_id,
        },
    }


async def invoke(
    hass: HomeAssistant,
    connection: FakeConnection,
    suggestion_id: str,
    *,
    operation: str | None = None,
    config: dict[str, Any] | None = None,
    expected_revision: str | None = None,
    expected_config_hash: str | None = None,
) -> None:
    connection.reset()
    msg: dict[str, Any] = {
        "id": 1,
        "type": "haos_ai/change/apply",
        "suggestion_id": suggestion_id,
        "confirm": True,
    }
    item = hass.data[DOMAIN].store.get_suggestion(suggestion_id)
    msg["expected_revision"] = (
        suggestion_revision(item) if expected_revision is None else expected_revision
    )
    if item.get("automation", {}).get("target_id"):
        if expected_config_hash is None:
            current = await async_get_automation(
                hass, item["automation"]["target_id"]
            )
            expected_config_hash = content_hash(current)
        msg["expected_config_hash"] = expected_config_hash
    if operation is not None:
        msg["operation"] = operation
    if config is not None:
        msg["config"] = config
    result = ws_change_apply(hass, connection, msg)
    if inspect.isawaitable(result):
        await result
    await asyncio.wait_for(connection.completed.wait(), timeout=5)


def install(hass: HomeAssistant, item: dict[str, Any]) -> FakeStore:
    store = FakeStore(item)
    hass.data[DOMAIN] = HaosAIRuntime(
        entry=SimpleNamespace(data={}, options={}), advisor=None, store=store
    )
    return store


async def call(
    hass: HomeAssistant, connection: FakeConnection, handler: Any, msg: dict[str, Any]
) -> None:
    """Run one real decorated WebSocket command and wait for its reply."""
    connection.reset()
    result = handler(hass, connection, {"id": 1, **msg})
    if inspect.isawaitable(result):
        await result
    await asyncio.wait_for(connection.completed.wait(), timeout=5)


async def install_real_store(hass: HomeAssistant) -> AdvisorStore:
    """Load the real AdvisorStore from disk, as an entry (re)load does."""
    store = AdvisorStore(hass)
    await store.async_load()
    hass.data[DOMAIN] = HaosAIRuntime(
        entry=SimpleNamespace(data={}, options={}), advisor=None, store=store
    )
    return store


async def bookmark_survives_reload(hass: HomeAssistant) -> None:
    """A bookmark plus a reload must not lock or invalidate an approval."""
    from homeassistant.helpers.storage import Store

    # Data written by a version before applied markers existed: one "saved"
    # suggestion with no ledger entry (ambiguous) and one fresh draft.
    legacy = default_data()
    legacy["preferences"]["change_permissions"]["create_automations"] = True
    legacy_item = suggestion("legacy-saved")
    legacy_item["status"] = "saved"
    legacy["suggestions"] = [legacy_item, suggestion("bookmark-e2e")]
    await Store(hass, STORAGE_VERSION, STORAGE_KEY).async_save(legacy)

    connection = FakeConnection()
    store = await install_real_store(hass)
    assert (
        store.get_suggestion("legacy-saved")["applied_change_id"] == "legacy-unknown"
    )
    # The revision the panel received with the overview, before any bookmark.
    reviewed = suggestion_revision(store.get_suggestion("bookmark-e2e"))
    await call(
        hass,
        connection,
        ws_suggestion_update,
        {
            "type": "haos_ai/suggestion/update",
            "suggestion_id": "bookmark-e2e",
            "status": "saved",
        },
    )
    assert connection.error is None, connection.error

    # Entry reload / restart: a new store reads the persisted file.
    store = await install_real_store(hass)
    bookmarked = store.get_suggestion("bookmark-e2e")
    assert bookmarked["status"] == "saved"
    assert not bookmarked.get("applied_change_id"), bookmarked
    before = len(await async_read_automations(hass))
    await invoke(
        hass,
        connection,
        "bookmark-e2e",
        operation="create_automation",
        config=VALID,
        expected_revision=reviewed,
    )
    assert connection.error is None, connection.error
    assert connection.result[1]["applied"] is True
    assert len(await async_read_automations(hass)) == before + 1
    assert bookmarked["applied_change_id"] == store.data["applied_changes"][-1]["id"]

    # The one-time legacy guess is not undone: that suggestion stays locked.
    store = await install_real_store(hass)
    await invoke(
        hass, connection, "legacy-saved", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert len(await async_read_automations(hass)) == before + 1


async def unsupported_file_fails_closed(
    hass: HomeAssistant, config_dir: str
) -> None:
    """A file HA accepts but HAOS AI cannot rewrite must stay byte-identical."""
    from custom_components.haos_ai.context import ContextEngine

    path = os.path.join(config_dir, "automations.yaml")
    with open(path, "rb") as handle:
        original_file = handle.read()
    connection = FakeConnection()
    shapes = {
        "single mapping": (
            "id: user-orig\nalias: User original\ntriggers:\n- trigger: state\n"
            "  entity_id: binary_sensor.x\n  to: 'on'\nactions:\n"
            "- action: light.turn_off\n  target:\n    entity_id: light.y\n"
        ),
        "list with a scalar": "- id: user-orig\n  alias: A\n- stray text\n",
        "scalar": "stray text\n",
    }
    for label, text in shapes.items():
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        for identifier, target in (
            ("shape-create", None),
            ("shape-update", "user-orig"),
        ):
            item = suggestion(identifier, target_id=target)
            shape_store = install(hass, item)
            await invoke(
                hass,
                connection,
                identifier,
                config=VALID,
                expected_config_hash="unused" if target else None,
            )
            assert connection.error is not None, (label, connection.result)
            assert connection.error[1:] == (
                "operation_failed",
                UNSUPPORTED_SHAPE_ERROR,
            ), (label, connection.error)
            with open(path, encoding="utf-8") as handle:
                assert handle.read() == text, label
            assert shape_store.data["applied_changes"] == [], label
            assert not item.get("applied_at") and not item.get("applied_change_id")
            assert item["status"] == "new", label
        # The diff preview gets a readable error, not a traceback.
        await call(
            hass,
            connection,
            ws_automation_current,
            {"type": "haos_ai/automation/current", "automation_id": "user-orig"},
        )
        assert connection.error[1:] == (
            "operation_failed",
            UNSUPPORTED_SHAPE_ERROR,
        ), (label, connection.error)
        # A scan degrades to "no update targets" and logs a warning.
        assert await ContextEngine(hass).async_editable_automation_ids() == set()
    with open(path, "wb") as handle:
        handle.write(original_file)


OWNER_DOMAIN = "haos_ai_fake_owner"


def removal(identifier: str, operation: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": identifier,
        "status": "new",
        "title": "Remove a stale registry entry",
        "kind": "hygiene",
        "operation": operation,
    }


async def device_removal_respects_automations(
    hass: HomeAssistant, config_dir: str
) -> None:
    """A device used by an automation is neither proposed nor removed.

    The registries and the automation component are real. Only the owning
    integration is stubbed: a config entry that supports device removal and
    its ``async_remove_config_entry_device`` hook.
    """
    from homeassistant.components.automation import automations_with_device
    from homeassistant.components.script import scripts_with_device
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.setup import async_setup_component

    from custom_components.haos_ai.advisor import Advisor
    from custom_components.haos_ai.context import (
        ContextEngine,
        device_references,
    )

    entry = ConfigEntry(
        data={},
        discovery_keys=MappingProxyType({}),
        domain=OWNER_DOMAIN,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="Fake owner",
        unique_id=None,
        version=1,
    )
    object.__setattr__(entry, "supports_remove_device", True)
    hass.config_entries._entries[entry.entry_id] = entry
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    def stale_device(name: str) -> str:
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(OWNER_DOMAIN, name)},
            name=name,
        )
        # An entity without state: the device looks stale to a scan.
        entities.async_get_or_create(
            "sensor",
            OWNER_DOMAIN,
            f"{name}-sensor",
            config_entry=entry,
            device_id=device.id,
        )
        return device.id

    loaded_id = stale_device("loaded-user")
    broken_id = stale_device("broken-user")
    script_id = stale_device("script-user")
    broken_script_id = stale_device("broken-script-user")
    free_id = stale_device("free")

    # Scripts bind to device ids the same way; the device action fails
    # validation (its integration is not loaded), so that script is
    # unavailable and reports no referenced devices.
    scripts_path = os.path.join(config_dir, "scripts.yaml")
    with open(scripts_path, "w", encoding="utf-8") as handle:
        handle.write(
            yaml_dump(
                {
                    "uses_device_target": {
                        "sequence": [
                            {
                                "action": "light.turn_on",
                                "target": {"device_id": script_id},
                            }
                        ]
                    },
                    "uses_device_action": {
                        "sequence": [
                            {
                                "device_id": broken_script_id,
                                "domain": OWNER_DOMAIN,
                                "type": "turn_on",
                            }
                        ]
                    },
                }
            )
        )
    if "script" not in hass.config.components:
        assert await async_setup_component(hass, "script", {})
    await hass.services.async_call("script", "reload", blocking=True)
    await hass.async_block_till_done()

    path = os.path.join(config_dir, "automations.yaml")
    with open(path, "rb") as handle:
        original_file = handle.read()
    rows = await async_read_automations(hass)
    rows.append(
        {
            "id": "uses-device-target",
            "alias": "Uses a device as action target",
            "triggers": [{"trigger": "time", "at": "06:00:00"}],
            "actions": [
                {"action": "light.turn_on", "target": {"device_id": loaded_id}}
            ],
        }
    )
    # The device trigger fails validation (its integration is not loaded),
    # so the automation is unavailable and reports no referenced devices.
    rows.append(
        {
            "id": "uses-device-trigger",
            "alias": "Uses a device trigger",
            "triggers": [
                {
                    "trigger": "device",
                    "device_id": broken_id,
                    "domain": OWNER_DOMAIN,
                    "type": "pressed",
                }
            ],
            "actions": [{"action": "light.turn_on"}],
        }
    )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(yaml_dump(rows))
    await hass.services.async_call("automation", "reload", blocking=True)
    await hass.async_block_till_done()
    try:
        assert automations_with_device(hass, loaded_id), "fixture not loaded"
        assert automations_with_device(hass, broken_id) == []
        assert device_references(hass, loaded_id) == [
            "automation.uses_a_device_as_action_target"
        ]
        assert device_references(hass, broken_id) == [
            "automation.uses_a_device_trigger"
        ]
        assert scripts_with_device(hass, script_id), "script fixture not loaded"
        assert scripts_with_device(hass, broken_script_id) == []
        assert device_references(hass, script_id) == ["script.uses_device_target"]
        assert device_references(hass, broken_script_id) == [
            "script.uses_device_action"
        ]
        assert device_references(hass, free_id) == []

        # The scan only offers the unreferenced device.
        engine = ContextEngine(hass)
        stale = engine.hygiene_candidates()["stale_devices"]
        assert [row["device_id"] for row in stale] == [free_id], stale

        # A model proposal for a referenced device is dropped; a remove_entity
        # proposal is bound to the live registry entry's identity, which never
        # reaches the provider-facing candidates.
        orphan = entities.async_get_or_create(
            "sensor",
            OWNER_DOMAIN,
            "orphan-identity",
            config_entry=entry,
            suggested_object_id="haos_ai_identity_orphan",
        )
        candidates = engine.hygiene_candidates()
        assert "orphan-identity" not in str(candidates), candidates
        advisor = Advisor.__new__(Advisor)
        advisor.hass = hass
        advisor.context = engine

        def proposal(source_type: str, target: str, **extra: Any) -> dict:
            return {
                "kind": "hygiene",
                "title": f"Remove {target}",
                "summary": "s",
                "rationale": "r",
                "evidence": [
                    {
                        "source_type": source_type,
                        "source_id": target,
                        "observation": "stale",
                    }
                ],
                "operation": {"target_id": target, "label": target, **extra},
            }

        parsed = await advisor._async_parse_recommendations(
            {
                "recommendations": [
                    proposal(
                        "entity",
                        orphan.entity_id,
                        type="remove_entity",
                        unique_id="model-supplied",
                        config_entry_id="model-entry",
                    ),
                    proposal(
                        "device",
                        loaded_id,
                        type="remove_device",
                        config_entry_id=entry.entry_id,
                    ),
                    proposal(
                        "device",
                        free_id,
                        type="remove_device",
                        config_entry_id=entry.entry_id,
                    ),
                ]
            },
            "scan",
            "receipt",
            max_hygiene=8,
        )
        operations = {item.title: item.operation for item in parsed}
        entity_operation = operations[f"Remove {orphan.entity_id}"]
        assert entity_operation is not None
        assert entity_operation.unique_id == "orphan-identity"
        assert entity_operation.platform == OWNER_DOMAIN
        assert entity_operation.entity_config_entry_id == entry.entry_id
        assert operations[f"Remove {loaded_id}"] is None, operations
        assert operations[f"Remove {free_id}"] is not None, operations
        entities.async_remove(orphan.entity_id)

        connection = FakeConnection()
        for device_id in (loaded_id, broken_id, script_id, broken_script_id):
            install(
                hass,
                removal(
                    f"remove-{device_id}",
                    {
                        "type": "remove_device",
                        "target_id": device_id,
                        "label": "Stale device",
                        "config_entry_id": entry.entry_id,
                    },
                ),
            )
            await invoke(
                hass, connection, f"remove-{device_id}", operation="remove_device"
            )
            assert connection.error is not None, connection.result
            assert connection.error[1:] == (
                "operation_failed",
                "1 automation(s) or script(s) still use this device; "
                "remove or edit them first",
            ), connection.error
            assert devices.async_get(device_id) is not None

        removed: list[str] = []

        async def remove_hook(hass: HomeAssistant, config_entry: Any, device: Any):
            removed.append(device.id)
            return True

        integration = SimpleNamespace(
            async_get_component=AsyncMock(
                return_value=SimpleNamespace(
                    async_remove_config_entry_device=remove_hook
                )
            )
        )
        store = install(
            hass,
            removal(
                "remove-free",
                {
                    "type": "remove_device",
                    "target_id": free_id,
                    "label": "Stale device",
                    "config_entry_id": entry.entry_id,
                },
            ),
        )
        with patch(
            "custom_components.haos_ai.websocket_api.loader.async_get_integration",
            AsyncMock(return_value=integration),
        ):
            await invoke(hass, connection, "remove-free", operation="remove_device")
        assert connection.error is None, connection.error
        assert connection.result[1]["applied"] is True
        assert "warning" not in connection.result[1]
        assert removed == [free_id]
        assert devices.async_get(free_id) is None
        assert store.data["applied_changes"][0]["target_id"] == free_id
    finally:
        with open(scripts_path, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        await hass.services.async_call("script", "reload", blocking=True)
        with open(path, "wb") as handle:
            handle.write(original_file)
        await hass.services.async_call("automation", "reload", blocking=True)
        await hass.async_block_till_done()


async def run(config_dir: str) -> None:
    os.makedirs(config_dir, exist_ok=True)
    # The apply path reloads the automation platform, which re-reads the real
    # configuration, so the harness needs the same file layout Home Assistant
    # expects: an included automations file that starts empty.
    with open(
        os.path.join(config_dir, "configuration.yaml"), "w", encoding="utf-8"
    ) as handle:
        handle.write(
            "automation: !include automations.yaml\nscript: !include scripts.yaml\n"
        )
    with open(
        os.path.join(config_dir, "automations.yaml"), "w", encoding="utf-8"
    ) as handle:
        handle.write("[]\n")
    with open(
        os.path.join(config_dir, "scripts.yaml"), "w", encoding="utf-8"
    ) as handle:
        handle.write("{}\n")

    hass = HomeAssistant(config_dir)
    loader.async_setup(hass)
    assert (
        await bootstrap.async_from_config_dict({"automation": [], "config": {}}, hass)
        is hass
    )

    # 1. A create is written under a server-assigned id, and a model-supplied
    #    id in the body cannot retarget it.
    item = suggestion("create-1")
    store = install(hass, item)
    connection = FakeConnection()
    body = {**VALID, "id": "model-supplied-id"}
    await invoke(
        hass, connection, "create-1", operation="create_automation", config=body
    )
    assert connection.error is None, connection.error
    assert connection.result is not None
    payload = connection.result[1]
    assert payload["applied"] is True
    assert payload["operation"] == "create_automation"
    automation_id = payload["automation_id"]
    assert automation_id and automation_id != "model-supplied-id"
    stored = await async_read_automations(hass)
    assert len(stored) == 1, stored
    assert stored[0]["id"] == automation_id
    assert item["status"] == "saved"
    ledger = store.data["applied_changes"]
    assert ledger and ledger[0]["config_hash"], ledger

    # 2. Replaying the same approval must not create a second automation.
    await invoke(
        hass, connection, "create-1", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert len(await async_read_automations(hass)) == 1

    # 2b. The applied marker is persisted on the suggestion and links the ledger.
    assert item["applied_at"], item
    assert item["applied_change_id"] == ledger[0]["id"], item
    assert payload["applied_change"]["id"] == item["applied_change_id"]

    # 2c. Dismiss -> restore must not make an applied suggestion approvable.
    store.update_suggestion("create-1", "dismissed")
    store.update_suggestion("create-1", "new")
    ledger_len = len(store.data["applied_changes"])
    await invoke(
        hass, connection, "create-1", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert len(await async_read_automations(hass)) == 1
    assert len(store.data["applied_changes"]) == ledger_len
    assert item["applied_at"] and item["applied_change_id"]

    # 3. An update needs a target that still exists.
    missing = suggestion("update-missing", target_id="does-not-exist")
    install(hass, missing)
    await invoke(
        hass, connection, "update-missing", operation="update_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "operation_failed", connection.error

    # 4. A body that does not validate is refused.
    broken = suggestion("create-broken")
    install(hass, broken)
    await invoke(
        hass,
        connection,
        "create-broken",
        operation="create_automation",
        config={"alias": "Broken", "triggers": [], "actions": "not-a-list"},
    )
    assert connection.error is not None
    assert "validate" in connection.error[2].lower(), connection.error
    assert len(await async_read_automations(hass)) == 1

    # 5. The operation is derived from the suggestion, not chosen by the caller.
    mismatch = suggestion("update-1", target_id=automation_id)
    install(hass, mismatch)
    await invoke(
        hass, connection, "update-1", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "operation_mismatch", connection.error

    # 6. The matching operation succeeds and replaces the stored automation.
    updated = {**VALID, "alias": "Hall light v2"}
    await invoke(
        hass, connection, "update-1", operation="update_automation", config=updated
    )
    assert connection.error is None, connection.error
    assert connection.result is not None
    assert connection.result[1]["replaced"] is True
    stored = await async_read_automations(hass)
    assert len(stored) == 1, stored
    assert stored[0]["alias"] == "Hall light v2"

    # 8. A merely bookmarked ("saved") suggestion can still be approved.
    before = len(await async_read_automations(hass))
    marked = suggestion("bookmarked-1")
    marked["status"] = "saved"
    mark_store = install(hass, marked)
    await invoke(
        hass, connection, "bookmarked-1", operation="create_automation", config=VALID
    )
    assert connection.error is None, connection.error
    assert connection.result is not None
    assert len(await async_read_automations(hass)) == before + 1
    assert marked["applied_at"], marked
    assert marked["applied_change_id"] == mark_store.data["applied_changes"][0]["id"]

    # 9. Legacy data: a suggestion without markers but with a ledger entry is
    # refused (ledger fallback in the apply path).
    before = len(await async_read_automations(hass))
    legacy = suggestion("legacy-1")
    legacy_store = install(hass, legacy)
    legacy_store.data["applied_changes"] = [
        {
            "id": "old-change",
            "suggestion_id": "legacy-1",
            "applied_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    await invoke(
        hass, connection, "legacy-1", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert len(await async_read_automations(hass)) == before
    assert len(legacy_store.data["applied_changes"]) == 1

    # 10. A reload failure after the file write still records ledger + marker,
    # so a retry cannot create a second automation.
    before = len(await async_read_automations(hass))
    flaky = suggestion("reload-fail-1")
    flaky_store = install(hass, flaky)
    with patch.object(
        type(hass.services), "async_call", side_effect=RuntimeError("reload boom")
    ):
        await invoke(
            hass,
            connection,
            "reload-fail-1",
            operation="create_automation",
            config=VALID,
        )
    assert connection.error is None, connection.error
    assert connection.result is not None
    assert connection.result[1]["reload_failed"] is True, connection.result
    assert len(await async_read_automations(hass)) == before + 1
    assert flaky["applied_at"] and flaky["applied_change_id"], flaky
    assert len(flaky_store.data["applied_changes"]) == 1
    await invoke(
        hass, connection, "reload-fail-1", operation="create_automation", config=VALID
    )
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert len(await async_read_automations(hass)) == before + 1

    # A reviewed suggestion cannot be approved after recurrence changes its body.
    changed = suggestion("stale", target_id=automation_id)
    install(hass, changed)
    reviewed = suggestion_revision(changed)
    changed["automation"]["target_id"] = "other-target"
    await invoke(hass, connection, "stale", config=VALID, expected_revision=reviewed)
    assert connection.error[1] == "stale_suggestion", connection.error
    await invoke(hass, connection, "stale", config=VALID, expected_revision="")
    assert connection.error[1] == "stale_suggestion", connection.error

    # Status is outside the revision, so a dismissal from another tab is
    # refused explicitly, even with the otherwise current revision.
    dismissed = suggestion("dismissed-elsewhere", target_id=automation_id)
    install(hass, dismissed)
    reviewed = suggestion_revision(dismissed)
    dismissed["status"] = "dismissed"
    assert suggestion_revision(dismissed) == reviewed
    await invoke(
        hass,
        connection,
        "dismissed-elsewhere",
        config=VALID,
        expected_revision=reviewed,
    )
    assert connection.error[1] == "stale_suggestion", connection.error
    assert "dismissed" in connection.error[2], connection.error

    # A model-echoed privacy placeholder must never be written back.
    placeholder = suggestion("placeholder", target_id=automation_id)
    install(hass, placeholder)
    echoed = {
        **VALID,
        "actions": [
            {
                "action": "rest_command.notify",
                "data": {"url": "/api/webhook/x?token=[REDACTED]"},
            }
        ],
    }
    automations_before = await async_read_automations(hass)
    await invoke(hass, connection, "placeholder", config=echoed)
    assert connection.error[1] == "operation_failed", connection.error
    assert "privacy placeholder" in connection.error[2], connection.error
    assert await async_read_automations(hass) == automations_before

    # Recurrence while waiting for a scan's lock invalidates the queued approval.
    changed = suggestion("queued-stale", target_id=automation_id)
    install(hass, changed)
    runtime = hass.data[DOMAIN]
    await runtime.operation_lock.acquire()
    queued = asyncio.create_task(invoke(hass, connection, "queued-stale", config=VALID))
    await asyncio.sleep(0)
    changed["rationale"] = "New scan evidence arrived"
    runtime.operation_lock.release()
    await queued
    assert connection.error[1] == "stale_suggestion", connection.error

    # Exercise HA's actual native POST with its actual registered view lock.
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.components.http import KEY_HASS

    from custom_components.haos_ai import automation_store

    editor = await automation_store._async_native_editor(hass)

    async def native_save(identifier: str, alias: str) -> None:
        request = make_mocked_request(
            "POST", "/api/config/automation/config/" + identifier, app={KEY_HASS: hass}
        )

        async def body() -> dict[str, Any]:
            return {**VALID, "alias": alias}

        request.json = body
        response = await editor.post.__wrapped__(editor, request, identifier)
        assert response.status == 200, response.text

    ai_read = asyncio.Event()
    release_ai = asyncio.Event()
    original_executor = hass.async_add_executor_job

    async def gated_executor(self: Any, target: Any, *args: Any) -> Any:
        value = await original_executor(target, *args)
        if target is automation_store._read:
            ai_read.set()
            await release_ai.wait()
        return value

    with patch.object(type(hass), "async_add_executor_job", gated_executor):
        ai = asyncio.create_task(
            automation_store.async_save_automation(hass, "ai-concurrent", VALID)
        )
        await asyncio.wait_for(ai_read.wait(), 5)
        native = asyncio.create_task(native_save("native-concurrent", "Native editor"))
        await asyncio.sleep(0)
        assert not native.done(), "Native POST ignored the shared mutation lock"
        release_ai.set()
        await asyncio.gather(ai, native)
    rows = await async_read_automations(hass)
    assert {"ai-concurrent", "native-concurrent"} <= {row["id"] for row in rows}

    # Native edits made after the reviewed diff must block an AI update.
    reviewed_config = await async_get_automation(hass, automation_id)
    stale_hash = content_hash(reviewed_config)
    await native_save(automation_id, "Native changed after review")
    item = suggestion("native-stale", target_id=automation_id)
    install(hass, item)
    await invoke(
        hass, connection, "native-stale", config=VALID, expected_config_hash=stale_hash
    )
    assert connection.error[1] == "operation_failed", connection.error
    assert "changed" in connection.error[2], connection.error
    assert (await async_get_automation(hass, automation_id))[
        "alias"
    ] == "Native changed after review"
    await invoke(
        hass, connection, "native-stale", config=VALID, expected_config_hash=""
    )
    assert connection.error[1] == "operation_failed", connection.error

    # 7. Update targets are limited to what automations.yaml can rewrite: an
    #    automation loaded from a package or other file is not a valid target.
    from custom_components.haos_ai.context import ContextEngine

    file_ids = {str(row["id"]) for row in await async_read_automations(hass)}
    assert file_ids
    engine = ContextEngine(hass)
    with patch.object(
        ContextEngine,
        "automation_ids",
        return_value=file_ids | {"package_only_automation"},
    ):
        editable = await engine.async_editable_automation_ids()
    assert editable == file_ids, editable
    assert "package_only_automation" not in editable

    # 11. Bookmark -> reload -> approve with the revision the panel reviewed.
    await bookmark_survives_reload(hass)

    # 11b. A device referenced by an automation is not proposed or removed.
    await device_removal_respects_automations(hass, config_dir)

    # 12. An automations.yaml in a shape HAOS AI cannot rewrite fails closed.
    await unsupported_file_fails_closed(hass, config_dir)
    assert len(await async_read_automations(hass)) == len(file_ids) + 1

    await hass.async_stop(force=True)
    print("Automation apply smoke test OK")


async def main() -> None:
    with TemporaryDirectory(prefix="haos-ai-apply-") as config_dir:
        await run(config_dir)


asyncio.run(main())
