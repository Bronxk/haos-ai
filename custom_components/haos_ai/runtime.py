"""Runtime container for HAOS AI."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry

from .advisor import Advisor
from .storage import AdvisorStore

_LOGGER = logging.getLogger(__name__)


class OperationLock(asyncio.Lock):
    """The advisor operation lock, with a hook that runs after every release.

    Operations take this lock in several modules; the hook lets the runtime
    react when one ends (for example, apply settings saved meanwhile) without
    every caller having to remember it.
    """

    def __init__(self) -> None:
        super().__init__()
        self.on_release: Callable[[], None] | None = None

    def release(self) -> None:
        super().release()
        if (hook := self.on_release) is None:
            return
        try:
            hook()
        except Exception:
            # A failing hook must never turn a finished operation into an
            # error or leave the lock in a half-released state.
            _LOGGER.exception("HAOS AI operation release hook failed")


@dataclass(slots=True)
class HaosAIRuntime:
    """Objects owned by the single HAOS AI config entry."""

    entry: ConfigEntry
    advisor: Advisor
    store: AdvisorStore
    unsubscribe_schedule: Callable[[], None] | None = None
    closing: bool = False
    # Set for good once the config entry is removed; never reset.
    removed: bool = False
    # Settings were saved while an operation held the lock; reload when it ends.
    reload_pending: bool = False
    operation_lock: OperationLock = field(default_factory=OperationLock)
