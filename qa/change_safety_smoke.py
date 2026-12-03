"""Prove registry changes remain admin-only, explicit, and fail closed."""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from types import SimpleNamespace
from typing import Any

from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

sys.path.insert(0, "/workspace")

from custom_components.haos_ai.const import DOMAIN  # noqa: E402
from custom_components.haos_ai.runtime import HaosAIRuntime  # noqa: E402
from custom_components.haos_ai.storage import suggestion_revision  # noqa: E402
from custom_components.haos_ai.websocket_api import ws_change_apply  # noqa: E402


class FakeStore:
    """Hold one synthetic operation and record persistence calls."""

    def __init__(self, entity_id: str, identity: dict[str, Any]) -> None:
        self.data = {
            "preferences": {
                "change_permissions": {
                    "create_automations": False,
                    "update_automations": False,
                    "remove_entities": False,
                    "remove_devices": False,
                }
            }
        }
        self.suggestion = {
            "id": "synthetic-removal",
            "status": "new",
            "operation": {
                "type": "remove_entity",
                "target_id": entity_id,
                "label": "Synthetic orphan",
                **identity,
            },
        }
        self.save_count = 0

    def get_suggestion(self, suggestion_id: str) -> dict[str, Any] | None:
        """Return the operation only for its exact identifier."""
        return self.suggestion if suggestion_id == self.suggestion["id"] else None

    def update_suggestion(
        self, suggestion_id: str, status: str
    ) -> dict[str, Any] | None:
        """Update the synthetic suggestion status."""
        item = self.get_suggestion(suggestion_id)
        if item is not None:
            item["status"] = status
        return item

    async def async_save(self) -> None:
        """Record that the successful operation was persisted."""
        self.save_count += 1

    def record_applied_change(self, change: Any) -> dict[str, Any]:
        """Record one approved change for the outcome ledger."""
        serialized = change.to_dict()
        self.data.setdefault("applied_changes", []).append(serialized)
        return serialized


class FakeConnection:
    """Capture one decorated WebSocket command result."""

    def __init__(self, *, admin: bool) -> None:
        self.user = SimpleNamespace(is_admin=admin)
        self.result: tuple[int, Any] | None = None
        self.error: tuple[int, str, str] | None = None
        self.completed = asyncio.Event()

    def reset(self, *, admin: bool | None = None) -> None:
        """Prepare the connection for another command."""
        if admin is not None:
            self.user.is_admin = admin
        self.result = None
        self.error = None
        self.completed.clear()

    def send_result(self, msg_id: int, result: Any) -> None:
        """Capture a successful result."""
        self.result = (msg_id, result)
        self.completed.set()

    def send_error(self, msg_id: int, code: str, message: str) -> None:
        """Capture a rejected command."""
        self.error = (msg_id, code, message)
        self.completed.set()


async def invoke(
    hass: HomeAssistant,
    connection: FakeConnection,
    *,
    confirm: bool,
) -> None:
    """Invoke the fully decorated handler and await its response."""
    result = ws_change_apply(
        hass,
        connection,
        {
            "id": 1,
            "type": "haos_ai/change/apply",
            "suggestion_id": "synthetic-removal",
            "confirm": confirm,
            "expected_revision": suggestion_revision(
                hass.data[DOMAIN].store.suggestion
            ),
        },
    )
    if inspect.isawaitable(result):
        await result
    await asyncio.wait_for(connection.completed.wait(), timeout=2)


def identity_of(entry: er.RegistryEntry) -> dict[str, Any]:
    """Return the registry identity a scan records for remove_entity."""
    return {
        "unique_id": entry.unique_id,
        "platform": entry.platform,
        "entity_config_entry_id": entry.config_entry_id,
    }


class CaptureLog(logging.Handler):
    """Collect records logged by the WebSocket module."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        """Store one record."""
        self.records.append(record)


async def save_failure_still_reports_success(
    hass: HomeAssistant, registry: er.EntityRegistry
) -> None:
    """A history save failing after the removal must not report an error."""
    entry = registry.async_get_or_create(
        "sensor",
        "haos_ai_test",
        "save-failure-orphan",
        suggested_object_id="haos_ai_save_failure_orphan",
    )
    store = FakeStore(entry.entity_id, identity_of(entry))
    store.data["preferences"]["change_permissions"]["remove_entities"] = True

    async def failing_save() -> None:
        store.save_count += 1
        raise OSError("disk full")

    store.async_save = failing_save  # type: ignore[method-assign]
    hass.data[DOMAIN] = HaosAIRuntime(
        entry=SimpleNamespace(data={}, options={}),
        advisor=None,
        store=store,
    )
    capture = CaptureLog()
    logger = logging.getLogger("custom_components.haos_ai.websocket_api")
    logger.addHandler(capture)
    try:
        connection = FakeConnection(admin=True)
        await invoke(hass, connection, confirm=True)
    finally:
        logger.removeHandler(capture)
    assert connection.error is None, connection.error
    assert connection.result is not None
    payload = connection.result[1]
    assert payload["applied"] is True
    assert payload["operation"] == "remove_entity"
    assert payload["applied_change"]["target_id"] == entry.entity_id
    assert payload["warning"] == (
        "Removed, but HAOS AI could not record it in its history: "
        "OSError: disk full"
    ), payload
    assert registry.async_get(entry.entity_id) is None
    assert store.save_count == 1
    errors = [
        record
        for record in capture.records
        if record.levelno >= logging.ERROR and record.exc_info
    ]
    assert errors, "the failed history save was not logged"
    assert isinstance(errors[0].exc_info[1], OSError)

    # The in-memory applied marker blocks a second approval.
    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert connection.error[1] == "already_applied", connection.error
    assert store.save_count == 1


async def main() -> None:
    """Exercise every fail-closed gate before one synthetic removal."""
    hass = HomeAssistant("/tmp/haos-ai-change-safety")
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    dr.async_setup(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "sensor",
        "haos_ai_test",
        "synthetic-orphan",
        suggested_object_id="haos_ai_synthetic_orphan",
    )
    entity_id = entry.entity_id
    store = FakeStore(entity_id, identity_of(entry))
    hass.data[DOMAIN] = HaosAIRuntime(
        entry=SimpleNamespace(data={}, options={}),
        advisor=None,
        store=store,
    )
    connection = FakeConnection(admin=False)

    try:
        await invoke(hass, connection, confirm=True)
    except Unauthorized:
        pass
    else:
        raise AssertionError("Non-admin change command was not rejected")
    assert registry.async_get(entity_id) is not None

    connection.reset(admin=True)
    await invoke(hass, connection, confirm=False)
    assert connection.error is not None
    assert connection.error[1] == "approval_required"
    assert registry.async_get(entity_id) is not None

    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert connection.error[1] == "permission_disabled"
    assert registry.async_get(entity_id) is not None

    store.data["preferences"]["change_permissions"]["remove_entities"] = True
    hass.states.async_set(entity_id, "unavailable")
    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert registry.async_get(entity_id) is not None

    # A capability revoked while approval waits for another operation stays revoked.
    runtime = hass.data[DOMAIN]
    await runtime.operation_lock.acquire()
    connection.reset()
    queued = asyncio.create_task(invoke(hass, connection, confirm=True))
    await asyncio.sleep(0)
    store.data["preferences"]["change_permissions"]["remove_entities"] = False
    runtime.operation_lock.release()
    await queued
    assert connection.error[1] == "permission_disabled", connection.error
    assert registry.async_get(entity_id) is not None
    store.data["preferences"]["change_permissions"]["remove_entities"] = True

    hass.states.async_remove(entity_id)

    # A suggestion stored before the registry identity was recorded cannot
    # prove it still targets the reviewed entry, so it is refused.
    reviewed = dict(store.suggestion["operation"])
    store.suggestion["operation"] = {
        key: value
        for key, value in reviewed.items()
        if key not in {"unique_id", "platform", "entity_config_entry_id"}
    }
    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert connection.error[1] == "stale_suggestion", connection.error
    assert "changed since it was reviewed" in connection.error[2]
    assert registry.async_get(entity_id) is not None
    store.suggestion["operation"] = reviewed

    # The reviewed entry is gone and another integration registered the same
    # entity_id (no state yet): approval must not delete the foreign entry.
    registry.async_remove(entity_id)
    foreign = registry.async_get_or_create(
        "sensor",
        "other_integration",
        "foreign-unique-id",
        suggested_object_id="haos_ai_synthetic_orphan",
    )
    assert foreign.entity_id == entity_id
    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert connection.error[1] == "stale_suggestion", connection.error
    still = registry.async_get(entity_id)
    assert still is not None and still.unique_id == "foreign-unique-id"
    assert store.save_count == 0
    assert not store.data.get("applied_changes")

    # The same platform with a different unique_id is just as foreign.
    registry.async_remove(entity_id)
    sibling = registry.async_get_or_create(
        "sensor",
        "haos_ai_test",
        "another-unique-id",
        suggested_object_id="haos_ai_synthetic_orphan",
    )
    assert sibling.entity_id == entity_id
    connection.reset()
    await invoke(hass, connection, confirm=True)
    assert connection.error is not None
    assert connection.error[1] == "stale_suggestion", connection.error
    assert registry.async_get(entity_id).unique_id == "another-unique-id"

    # The reviewed entry itself (same identity) is still removable.
    registry.async_remove(entity_id)
    restored = registry.async_get_or_create(
        "sensor",
        "haos_ai_test",
        "synthetic-orphan",
        suggested_object_id="haos_ai_synthetic_orphan",
    )
    assert restored.entity_id == entity_id
    connection.reset()
    await invoke(hass, connection, confirm=True)
    # The response also carries the ledger entry recorded for this approval.
    # Its id and timestamp are generated, so assert the stable fields.
    assert connection.result is not None
    result_id, payload = connection.result
    assert result_id == 1
    assert payload["applied"] is True
    assert payload["operation"] == "remove_entity"
    assert payload["applied_change"]["kind"] == "remove_entity"
    assert payload["applied_change"]["target_id"] == entity_id
    assert registry.async_get(entity_id) is None
    assert store.suggestion["status"] == "saved"
    assert store.save_count == 1
    assert "warning" not in payload

    await save_failure_still_reports_success(hass, registry)

    await hass.async_stop(force=True)
    print("Change safety smoke test OK")


asyncio.run(main())
