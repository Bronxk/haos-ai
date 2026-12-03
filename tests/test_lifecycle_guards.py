"""Removal guards: a removed store never writes, the lock reports releases."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.haos_ai.storage import AdvisorStore, default_data


class SlowStore:
    """Stand-in for Home Assistant's Store that records file operations."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.write_started = asyncio.Event()
        self.release_write = asyncio.Event()

    async def async_save(self, _data: object) -> None:
        self.events.append("save-start")
        self.write_started.set()
        await self.release_write.wait()
        self.events.append("save-end")

    async def async_remove(self) -> None:
        self.events.append("remove")


def _store() -> tuple[AdvisorStore, SlowStore]:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    backend = SlowStore()
    store._store = backend  # type: ignore[assignment]
    return store, backend


def test_removed_store_never_saves_again() -> None:
    async def scenario() -> None:
        store, backend = _store()
        backend.release_write.set()
        await store.async_remove()
        await store.async_save()
        assert store.removed
        assert backend.events == ["remove"]

    asyncio.run(scenario())


def test_removal_waits_for_a_write_already_in_flight() -> None:
    async def scenario() -> None:
        store, backend = _store()
        saving = asyncio.create_task(store.async_save())
        await backend.write_started.wait()
        removing = asyncio.create_task(store.async_remove())
        await asyncio.sleep(0)
        # The flag is set at once, but the file is deleted only after the
        # running write, so it cannot be re-created afterwards.
        assert store.removed
        assert backend.events == ["save-start"]
        backend.release_write.set()
        await asyncio.gather(saving, removing)
        assert backend.events == ["save-start", "save-end", "remove"]

    asyncio.run(scenario())


def test_operation_lock_calls_release_hook() -> None:
    pytest.importorskip("homeassistant")
    from custom_components.haos_ai.runtime import OperationLock

    async def scenario() -> None:
        lock = OperationLock()
        calls: list[bool] = []
        lock.on_release = lambda: calls.append(lock.locked())
        async with lock:
            assert calls == []
        assert calls == [False]

        def broken() -> None:
            raise RuntimeError("hook failed")

        lock.on_release = broken
        async with lock:
            pass
        assert not lock.locked()

    asyncio.run(scenario())
