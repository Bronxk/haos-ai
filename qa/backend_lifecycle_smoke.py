"""Prove chat deletion and unload respect an in-flight runtime operation."""

from __future__ import annotations

import asyncio
import inspect
import logging
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant import bootstrap, loader
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

sys.path.insert(0, "/workspace")

from custom_components import haos_ai  # noqa: E402
from custom_components.haos_ai.advisor import AdvisorStoppedError  # noqa: E402
from custom_components.haos_ai.const import (  # noqa: E402
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_MODEL,
    CONF_PROVIDER,
    CONF_SCHEDULE,
    CONF_SCHEDULE_TIME,
    DOMAIN,
    PANEL_URL,
    SCHEDULE_DAILY,
    STORAGE_KEY,
)
from custom_components.haos_ai.models import ChatMessage  # noqa: E402
from custom_components.haos_ai.runtime import HaosAIRuntime  # noqa: E402
from custom_components.haos_ai.storage import AdvisorStore, default_data  # noqa: E402
from custom_components.haos_ai.websocket_api import (  # noqa: E402
    ws_chat,
    ws_chat_thread_delete,
)


class Connection:
    """Capture a decorated HA command's eventual result."""

    user = SimpleNamespace(is_admin=True)

    def __init__(self) -> None:
        self.completed = asyncio.Event()
        self.result: Any = None
        self.error: Any = None

    def send_result(self, _identifier: int, result: Any) -> None:
        self.result = result
        self.completed.set()

    def send_error(self, _identifier: int, *error: Any) -> None:
        self.error = error
        self.completed.set()

    def send_event(self, *args: Any) -> None:
        """Accept chat progress events."""


async def invoke(
    handler: Any, hass: HomeAssistant, connection: Connection, message: dict[str, Any]
) -> None:
    result = handler(hass, connection, {"id": 1, **message})
    if inspect.isawaitable(result):
        await result
    await asyncio.wait_for(connection.completed.wait(), 5)


async def main() -> None:
    with TemporaryDirectory() as config_dir:
        hass = HomeAssistant(config_dir)
        store = AdvisorStore.__new__(AdvisorStore)
        store.data = default_data()
        store.async_save = AsyncMock()
        started = asyncio.Event()
        finish = asyncio.Event()

        class Advisor:
            async def async_chat(self, thread_id: str, text: str, progress: Any) -> Any:
                store.add_message(thread_id, ChatMessage(role="user", content=text))
                started.set()
                await finish.wait()
                store.add_message(
                    thread_id, ChatMessage(role="assistant", content="reply")
                )
                return {"message": {"content": "reply"}}

        runtime = HaosAIRuntime(entry=SimpleNamespace(), advisor=Advisor(), store=store)
        hass.data[DOMAIN] = runtime
        chat = Connection()
        pending = asyncio.create_task(
            invoke(
                ws_chat,
                hass,
                chat,
                {
                    "type": "haos_ai/chat",
                    "thread_id": "delete-me",
                    "text": "hello",
                    "confirm_context": True,
                },
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        deletion = Connection()
        deleting = asyncio.create_task(
            invoke(
                ws_chat_thread_delete,
                hass,
                deletion,
                {
                    "type": "haos_ai/chat/thread/delete",
                    "thread_id": "delete-me",
                },
            )
        )
        await asyncio.sleep(0)
        assert not deletion.completed.is_set(), "Delete returned before pending reply"
        finish.set()
        await asyncio.gather(pending, deleting)
        assert deletion.result == {"deleted": True}, deletion.error
        assert store.get_thread("delete-me") == []
        assert "delete-me" not in store.data["chat_threads"]

        # Timeout must leave runtime, scheduling and conversation platform intact.
        unload = AsyncMock(return_value=True)
        hass.config_entries = SimpleNamespace(async_unload_platforms=unload)
        runtime.unsubscribe_schedule = AsyncMock()
        await runtime.operation_lock.acquire()
        with patch.object(haos_ai, "UNLOAD_WAIT_SECONDS", 0.01):
            assert await haos_ai.async_unload_entry(hass, runtime.entry) is False
        assert hass.data[DOMAIN] is runtime
        assert runtime.closing is False
        unload.assert_not_awaited()
        runtime.unsubscribe_schedule.assert_not_called()
        runtime.operation_lock.release()

        # After completion, platforms unload under the runtime lock.
        async def safe_unload(*args: Any) -> bool:
            assert runtime.closing and runtime.operation_lock.locked()
            return True

        runtime.unsubscribe_schedule = lambda: None
        unload.side_effect = safe_unload
        assert await haos_ai.async_unload_entry(hass, runtime.entry) is True
        assert DOMAIN not in hass.data
        await hass.async_stop(force=True)
    await config_entry_lifecycle()
    print("Backend lifecycle smoke test OK")


ENTRY_DATA = {
    CONF_PROVIDER: "openai",
    CONF_API_KEY: "old-key",
    CONF_BASE_URL: "https://provider.invalid/v1",
    CONF_MODEL: "smoke-model",
}
ENTRY_OPTIONS = {CONF_SCHEDULE: SCHEDULE_DAILY, CONF_SCHEDULE_TIME: "03:00:00"}


class ScheduleSpy:
    """Record every scan schedule and whether it was unsubscribed."""

    def __init__(self) -> None:
        self.actions: list[Any] = []
        self.unsubscribed: list[bool] = []

    def __call__(self, hass: HomeAssistant, action: Any, **kwargs: Any) -> Any:
        unsubscribe = async_track_time_change(hass, action, **kwargs)
        index = len(self.actions)
        self.actions.append(action)
        self.unsubscribed.append(False)

        def wrapped() -> None:
            self.unsubscribed[index] = True
            unsubscribe()

        return wrapped


async def add_entry(hass: HomeAssistant) -> ConfigEntry:
    entry = ConfigEntry(
        data=dict(ENTRY_DATA),
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options=dict(ENTRY_OPTIONS),
        source="user",
        subentries_data=None,
        title="HAOS AI smoke",
        unique_id=None,
        version=1,
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED, entry.state
    return entry


def entry_entities(hass: HomeAssistant, entry: ConfigEntry) -> list[str]:
    """Return the live entities of the entry's platforms (the Assist agent)."""
    return [
        entity_id
        for platform in async_get_platforms(hass, DOMAIN)
        if platform.config_entry is not None
        and platform.config_entry.entry_id == entry.entry_id
        for entity_id in platform.entities
    ]


def panel_registered(hass: HomeAssistant) -> bool:
    return PANEL_URL in hass.data.get(DATA_PANELS, {})


class HeldOperation:
    """A fake advisor operation that holds the lock until released."""

    def __init__(self, runtime: HaosAIRuntime, *, save_after: bool) -> None:
        self.runtime = runtime
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.task = asyncio.create_task(self._run(save_after))

    async def _run(self, save_after: bool) -> None:
        async with self.runtime.operation_lock:
            self.started.set()
            await self.finish.wait()
            if save_after:
                # Ignores the removal on purpose: a late save must not
                # re-create the deleted file.
                self.runtime.store.data["scan_runs"].append({"id": "late"})
                await self.runtime.store.async_save()

    async def end(self) -> None:
        self.finish.set()
        await asyncio.wait_for(self.task, 5)


async def remove_during_operation(
    hass: HomeAssistant, storage: Path, schedule: ScheduleSpy
) -> None:
    """C16: removing while an operation outlives the unload wait."""
    entry = await add_entry(hass)
    runtime: HaosAIRuntime = hass.data[DOMAIN]
    await runtime.store.async_save()
    assert storage.exists()
    assert panel_registered(hass)
    schedule_index = len(schedule.actions) - 1
    assert not schedule.unsubscribed[schedule_index]
    assert entry_entities(hass, entry)
    held = HeldOperation(runtime, save_after=True)
    await asyncio.wait_for(held.started.wait(), 5)

    with patch.object(haos_ai, "UNLOAD_WAIT_SECONDS", 0.05):
        result = await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert result == {"require_restart": True}, result
    assert DOMAIN not in hass.data
    assert runtime.removed and runtime.closing
    assert runtime.unsubscribe_schedule is None
    assert schedule.unsubscribed[schedule_index]
    assert not panel_registered(hass)
    assert not storage.exists()
    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert not er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    # The Assist platform of the still-loaded entry was unloaded as well.
    assert not entry_entities(hass, entry)

    await held.end()
    await hass.async_block_till_done()
    assert not storage.exists(), "A finished operation re-created removed data"

    # A scheduled scan that fires after removal does nothing.
    runtime.advisor.async_scan = AsyncMock()
    await schedule.actions[schedule_index](dt_util.now())
    runtime.advisor.async_scan.assert_not_awaited()


async def remove_cancels_running_chat(hass: HomeAssistant, storage: Path) -> None:
    """C16: removal cancels the real advisor's in-flight provider call."""
    entry = await add_entry(hass)
    runtime: HaosAIRuntime = hass.data[DOMAIN]
    provider_started = asyncio.Event()
    provider_cancelled = asyncio.Event()

    async def hanging_tool_loop(*args: Any, **kwargs: Any) -> Any:
        provider_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            provider_cancelled.set()
            raise

    runtime.advisor.provider.run_tool_loop = hanging_tool_loop  # type: ignore[method-assign]

    async def progress(_event: dict[str, Any]) -> None:
        """Ignore progress."""

    async def chat() -> Any:
        async with runtime.operation_lock:
            return await runtime.advisor.async_chat("smoke", "hello", progress)

    chat_task = asyncio.create_task(chat())
    await asyncio.wait_for(provider_started.wait(), 5)
    assert storage.exists()  # the user message was saved before the call

    with patch.object(haos_ai, "UNLOAD_WAIT_SECONDS", 0.05):
        result = await hass.config_entries.async_remove(entry.entry_id)
    assert result == {"require_restart": True}, result
    try:
        await asyncio.wait_for(chat_task, 5)
    except AdvisorStoppedError:
        pass
    else:
        raise AssertionError("A chat outlived the removal of HAOS AI")
    assert provider_cancelled.is_set()
    assert not runtime.operation_lock.locked()
    await hass.async_block_till_done()
    assert not storage.exists()
    assert DOMAIN not in hass.data
    # A removed advisor never starts another provider call.
    try:
        await runtime.advisor.async_chat("smoke", "again", progress)
    except AdvisorStoppedError:
        pass
    else:
        raise AssertionError("A removed advisor accepted a new chat")


async def remove_and_add_again(hass: HomeAssistant, storage: Path) -> None:
    """A normal removal deletes the data; adding HAOS AI again works."""
    entry = await add_entry(hass)
    runtime: HaosAIRuntime = hass.data[DOMAIN]
    runtime.store.data["scan_runs"].append({"id": "kept-until-removal"})
    await runtime.store.async_save()
    assert storage.exists()
    result = await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert result == {"require_restart": False}, result
    assert not storage.exists()
    assert not panel_registered(hass)
    assert DOMAIN not in hass.data

    entry = await add_entry(hass)
    assert panel_registered(hass), "Re-adding HAOS AI lost its panel"
    assert hass.data[DOMAIN].store.data["scan_runs"] == []
    assert (await hass.config_entries.async_remove(entry.entry_id)) == {
        "require_restart": False
    }
    assert not panel_registered(hass)


async def settings_saved_during_operation(hass: HomeAssistant) -> None:
    """C17: a settings save during a long operation applies when it ends."""
    entry = await add_entry(hass)
    runtime: HaosAIRuntime = hass.data[DOMAIN]
    setups: list[str] = []
    real_setup = haos_ai.async_setup_entry

    async def counting_setup(hass: HomeAssistant, entry: ConfigEntry) -> bool:
        setups.append(str(entry.data[CONF_API_KEY]))
        return await real_setup(hass, entry)

    held = HeldOperation(runtime, save_after=False)
    await asyncio.wait_for(held.started.wait(), 5)
    with (
        patch.object(haos_ai, "UNLOAD_WAIT_SECONDS", 0.05),
        patch.object(haos_ai, "async_setup_entry", counting_setup),
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_API_KEY: "new-key"}
        )
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_SCHEDULE_TIME: "04:00:00"}
        )
        await asyncio.sleep(0.2)  # well past UNLOAD_WAIT_SECONDS
        assert entry.state is ConfigEntryState.LOADED, entry.state
        assert hass.data[DOMAIN] is runtime
        assert runtime.reload_pending and runtime.closing
        assert setups == []

        await held.end()
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED, entry.state
        assert setups == ["new-key"], setups
        reloaded: HaosAIRuntime = hass.data[DOMAIN]
        assert reloaded is not runtime
        assert not reloaded.closing and not reloaded.reload_pending
        assert reloaded.entry.data[CONF_API_KEY] == "new-key"
        assert reloaded.entry.options[CONF_SCHEDULE_TIME] == "04:00:00"

        # A plain settings save without an operation reloads right away.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_API_KEY: "third-key"}
        )
        await hass.async_block_till_done()
        assert setups == ["new-key", "third-key"], setups
        assert entry.state is ConfigEntryState.LOADED, entry.state
        assert hass.data[DOMAIN] is not reloaded
        assert not hass.data[DOMAIN].closing

        # A direct reload still works.
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert setups == ["new-key", "third-key", "third-key"], setups
        assert entry.state is ConfigEntryState.LOADED, entry.state
    await hass.config_entries.async_remove(entry.entry_id)


async def manual_reload_fails_with_pending_settings(hass: HomeAssistant) -> None:
    """A manual reload that times out keeps replaced settings from running on.

    Home Assistant allows no reload after FAILED_UNLOAD, so the runtime must
    stay closed (not serve with the old key) and must not schedule a reload.
    """
    entry = await add_entry(hass)
    runtime: HaosAIRuntime = hass.data[DOMAIN]
    held = HeldOperation(runtime, save_after=False)
    await asyncio.wait_for(held.started.wait(), 5)
    with patch.object(haos_ai, "UNLOAD_WAIT_SECONDS", 0.05):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_API_KEY: "rotated-key"}
        )
        await hass.async_block_till_done()
        assert runtime.reload_pending and runtime.closing
        assert await hass.config_entries.async_reload(entry.entry_id) is False
    assert entry.state is ConfigEntryState.FAILED_UNLOAD, entry.state
    assert runtime.closing and runtime.reload_pending
    await held.end()
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.FAILED_UNLOAD, entry.state
    assert hass.data[DOMAIN] is runtime
    assert runtime.closing and not runtime.reload_pending
    assert (await hass.config_entries.async_remove(entry.entry_id)) == {
        "require_restart": True
    }


class RecordWarnings(logging.Handler):
    """Collect warnings and errors so hidden failures fail the smoke."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def config_entry_lifecycle() -> None:
    """Drive real config entries through removal and reload."""
    recorder = RecordWarnings()
    logging.getLogger().addHandler(recorder)
    try:
        await _config_entry_lifecycle()
    finally:
        logging.getLogger().removeHandler(recorder)
    errors = [
        record.getMessage()
        for record in recorder.records
        if record.levelno >= logging.ERROR
    ]
    # Home Assistant 2026.12+ logs a refused unload as an error (older versions
    # only set FAILED_UNLOAD). The two removals and the manual reload during an
    # operation refuse it on purpose; any other error fails the smoke.
    refused = "Error unloading entry HAOS AI smoke for haos_ai"
    assert errors.count(refused) in (0, 3), errors
    unexpected = [message for message in errors if message != refused]
    assert not unexpected, unexpected
    messages = [record.getMessage() for record in recorder.records]
    assert (
        messages.count(
            "HAOS AI was removed while still loaded; stopping its running operation"
        )
        == 3
    ), messages
    assert (
        messages.count(
            "HAOS AI settings saved during the finished operation apply after "
            "a Home Assistant restart"
        )
        == 1
    ), messages
    assert not any("Assist agent" in message for message in messages), messages


async def _config_entry_lifecycle() -> None:
    with TemporaryDirectory() as config_dir:
        hass = HomeAssistant(config_dir)
        loader.async_setup(hass)
        await bootstrap.async_from_config_dict({"http": {}}, hass)
        storage = Path(config_dir, ".storage", STORAGE_KEY)
        schedule = ScheduleSpy()
        with patch.object(haos_ai, "async_track_time_change", schedule):
            await remove_during_operation(hass, storage, schedule)
            await remove_cancels_running_chat(hass, storage)
            await remove_and_add_again(hass, storage)
            await settings_saved_during_operation(hass)
            await manual_reload_fails_with_pending_settings(hass)
        await hass.async_stop(force=True)


asyncio.run(main())
