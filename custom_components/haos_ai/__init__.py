"""HAOS AI setup."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import time
from functools import partial
from pathlib import Path
from typing import Any

from homeassistant.components import panel_custom, persistent_notification
from homeassistant.components.frontend import DATA_PANELS, async_remove_panel
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_change

from .advisor import Advisor, AdvisorStoppedError
from .const import (
    CONF_BASE_URL,
    CONF_HISTORY_DAYS,
    CONF_INCLUDE_EXACT_LOCATION,
    CONF_MODEL,
    CONF_NOTIFY_NEW_SUGGESTIONS,
    CONF_PROVIDER,
    CONF_SCAN_API_KEY,
    CONF_SCAN_BASE_URL,
    CONF_SCAN_MODEL,
    CONF_SCAN_PROFILE_ENABLED,
    CONF_SCAN_PROVIDER,
    CONF_SCHEDULE,
    CONF_SCHEDULE_TIME,
    CONF_SCHEDULE_WEEKDAY,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_NOTIFY_NEW_SUGGESTIONS,
    DEFAULT_SCHEDULE,
    DEFAULT_SCHEDULE_TIME,
    DEFAULT_SCHEDULE_WEEKDAY,
    DOMAIN,
    PANEL_ASSET_URL,
    PANEL_COMPONENT,
    PANEL_MODULE_URL,
    PANEL_URL,
    SCHEDULE_DAILY,
    SCHEDULE_WEEKLY,
)
from .context import ContextEngine
from .providers import create_provider
from .runtime import HaosAIRuntime
from .storage import AdvisorStore
from .websocket_api import async_register as async_register_websocket

_LOGGER = logging.getLogger(__name__)

# Longest unload waits for a running advisor operation before giving up.
UNLOAD_WAIT_SECONDS = 30
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (Platform.CONVERSATION,)


async def _async_register_panel(hass: HomeAssistant) -> None:
    """Register the sidebar panel unless it is already registered.

    Removing the config entry removes the panel; adding HAOS AI again without
    a restart does not run ``async_setup`` again, so entry setup calls this too.
    """
    if PANEL_URL in hass.data.get(DATA_PANELS, {}):
        return
    # Registering through panel_custom keeps the panel config in step with the
    # frontend: it writes the `trust_external` key the frontend actually reads,
    # instead of a hand-built dict that can drift. `handle_safe_area` is left at
    # its default because Home Assistant 2026.7 does not accept it yet.
    # The helper is a coroutine, so await it when the running version returns an
    # awaitable.
    registered = panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name=PANEL_COMPONENT,
        sidebar_title="HAOS AI",
        sidebar_icon="mdi:creation-outline",
        module_url=PANEL_MODULE_URL,
        embed_iframe=False,
        trust_external=False,
        require_admin=True,
    )
    if inspect.isawaitable(registered):
        await registered


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register integration-wide UI and APIs."""
    frontend_dir = Path(__file__).parent / "frontend"
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                PANEL_ASSET_URL, str(frontend_dir / "haos-ai-panel.js"), False
            )
        ]
    )
    await _async_register_panel(hass)
    async_register_websocket(hass)

    async def handle_scan(call: ServiceCall) -> None:
        """Run one scan for an administrator or for an internal automation.

        A call that carries a user context must come from an administrator. A
        call without one is only reachable from inside Home Assistant itself —
        an automation or a script — which is the documented way to trigger a
        scan, so it is accepted deliberately and logged rather than treated as
        a trusted administrator by accident.
        """
        runtime: HaosAIRuntime | None = hass.data.get(DOMAIN)
        if runtime is None:
            _LOGGER.warning("HAOS AI scan requested but the integration is not loaded")
            raise HomeAssistantError("HAOS AI is not loaded")
        if runtime.closing or runtime.operation_lock.locked():
            _LOGGER.warning("HAOS AI scan requested while another operation is running")
            raise HomeAssistantError("A scan is already running")
        user_id = call.context.user_id
        if user_id:
            user = await hass.auth.async_get_user(user_id)
            if user is None or not user.is_admin:
                _LOGGER.warning("Rejected HAOS AI scan requested by a non-admin")
                raise Unauthorized(context=call.context)
        else:
            _LOGGER.debug(
                "Accepted an unattributed HAOS AI scan from an automation or script"
            )

        async def progress(event: dict[str, Any]) -> None:
            hass.bus.async_fire(f"{DOMAIN}_progress", event)

        async with runtime.operation_lock:
            if runtime.closing or hass.data.get(DOMAIN) is not runtime:
                raise HomeAssistantError("HAOS AI is unloading")
            await runtime.advisor.async_scan(progress, confirm_context=True)

    hass.services.async_register(DOMAIN, "scan", handle_scan)
    return True


def _parse_time(value: str) -> time:
    """Parse a stored scan time, tolerating a missing seconds field."""
    try:
        parts = [int(part) for part in str(value).split(":")]
        if len(parts) == 2:
            parts.append(0)
        hour, minute, second = parts
        return time(hour=hour, minute=minute, second=second)
    except (TypeError, ValueError):
        _LOGGER.warning("Invalid scan time %r, falling back to 03:00", value)
        return time(hour=3)


def _entry_gone(hass: HomeAssistant, runtime: HaosAIRuntime) -> bool:
    """Return whether the runtime's config entry was removed."""
    return (
        runtime.removed
        or hass.config_entries.async_get_entry(runtime.entry.entry_id) is None
    )


def _configure_schedule(hass: HomeAssistant, runtime: HaosAIRuntime) -> None:
    if runtime.unsubscribe_schedule:
        runtime.unsubscribe_schedule()
        runtime.unsubscribe_schedule = None
    schedule = runtime.entry.options.get(CONF_SCHEDULE, DEFAULT_SCHEDULE)
    if schedule not in (SCHEDULE_DAILY, SCHEDULE_WEEKLY):
        return
    scan_time = _parse_time(
        str(runtime.entry.options.get(CONF_SCHEDULE_TIME, DEFAULT_SCHEDULE_TIME))
    )

    async def scheduled_scan(now: Any) -> None:
        if schedule == SCHEDULE_WEEKLY and now.weekday() != int(
            runtime.entry.options.get(
                CONF_SCHEDULE_WEEKDAY, DEFAULT_SCHEDULE_WEEKDAY
            )
        ):
            return
        if _entry_gone(hass, runtime):
            _LOGGER.info("Scheduled HAOS AI scan skipped: the integration was removed")
            return
        if runtime.closing or runtime.operation_lock.locked():
            _LOGGER.warning("Scheduled scan skipped: another operation is running")
            return

        async def progress(event: dict[str, Any]) -> None:
            hass.bus.async_fire(f"{DOMAIN}_progress", event)

        try:
            async with runtime.operation_lock:
                if (
                    runtime.closing
                    or hass.data.get(DOMAIN) is not runtime
                    or _entry_gone(hass, runtime)
                ):
                    _LOGGER.debug("Scheduled HAOS AI scan skipped: unloading")
                    return
                result = await runtime.advisor.async_scan(
                    progress, confirm_context=True
                )
            if (
                result["recommendations"]
                and runtime.entry.options.get(
                    CONF_NOTIFY_NEW_SUGGESTIONS,
                    DEFAULT_NOTIFY_NEW_SUGGESTIONS,
                )
            ):
                count = len(result["recommendations"])
                persistent_notification.async_create(
                    hass,
                    (
                        f"HAOS AI found {count} new "
                        f"suggestion{'s' if count != 1 else ''}. "
                        "[Open the suggestion inbox](/haos-ai)."
                    ),
                    title="HAOS AI scan complete",
                    notification_id=f"{DOMAIN}_new_suggestions",
                )
        except AdvisorStoppedError:
            _LOGGER.info("Scheduled HAOS AI scan stopped: the integration was removed")
        except Exception:
            _LOGGER.exception("Scheduled HAOS AI scan failed")

    runtime.unsubscribe_schedule = async_track_time_change(
        hass,
        scheduled_scan,
        hour=scan_time.hour,
        minute=scan_time.minute,
        second=scan_time.second,
    )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the configured provider."""
    store = AdvisorStore(hass)
    await store.async_load()
    options = entry.options
    context = ContextEngine(
        hass,
        history_days=int(options.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)),
        include_exact_location=bool(options.get(CONF_INCLUDE_EXACT_LOCATION, False)),
    )
    session = async_get_clientsession(hass)
    provider = create_provider(
        str(entry.data[CONF_PROVIDER]),
        session,
        str(entry.data["api_key"]),
        str(entry.data[CONF_BASE_URL]),
        str(entry.data[CONF_MODEL]),
    )
    scan_provider = None
    scan_provider_name = None
    if entry.data.get(CONF_SCAN_PROFILE_ENABLED):
        try:
            scan_provider_name = str(entry.data[CONF_SCAN_PROVIDER])
            scan_provider = create_provider(
                scan_provider_name,
                session,
                str(entry.data[CONF_SCAN_API_KEY]),
                str(entry.data[CONF_SCAN_BASE_URL]),
                str(entry.data[CONF_SCAN_MODEL]),
            )
        except (KeyError, ValueError):
            # A broken scan profile must not take the whole integration down;
            # scans fall back to the primary profile.
            _LOGGER.warning(
                "Ignoring an invalid HAOS AI scan profile; using the main provider"
            )
            scan_provider = None
            scan_provider_name = None
    advisor = Advisor(
        hass,
        provider,
        store,
        context,
        str(entry.data[CONF_PROVIDER]),
        scan_provider=scan_provider,
        scan_provider_name=scan_provider_name,
    )
    runtime = HaosAIRuntime(
        entry=entry,
        advisor=advisor,
        store=store,
    )
    runtime.operation_lock.on_release = partial(
        _async_operation_released, hass, runtime
    )
    hass.data[DOMAIN] = runtime
    # Removing the entry removes the panel; re-adding it needs it back.
    await _async_register_panel(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _configure_schedule(hass, runtime)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply saved settings by reloading, or once the running operation ends.

    Reloading while an operation holds the lock would make the unload wait and
    then fail, leaving the entry in a failed-unload state with the old
    settings. Instead the reload is deferred to the release of the lock.
    """
    runtime = hass.data.get(DOMAIN)
    if not isinstance(runtime, HaosAIRuntime) or runtime.entry.entry_id != (
        entry.entry_id
    ):
        await hass.config_entries.async_reload(entry.entry_id)
        return
    if runtime.removed:
        return
    # No new operation may start between this check and the unload.
    runtime.closing = True
    if runtime.operation_lock.locked():
        runtime.reload_pending = True
        _LOGGER.info(
            "HAOS AI settings were saved while an operation is running; "
            "they apply as soon as it ends"
        )
        return
    try:
        await hass.config_entries.async_reload(entry.entry_id)
    finally:
        if hass.data.get(DOMAIN) is runtime and not runtime.reload_pending:
            runtime.closing = runtime.removed


@callback
def _async_operation_released(hass: HomeAssistant, runtime: HaosAIRuntime) -> None:
    """Reload once after an operation ends if settings were saved meanwhile."""
    if not runtime.reload_pending:
        return
    runtime.reload_pending = False
    entry_id = runtime.entry.entry_id
    entry = hass.config_entries.async_get_entry(entry_id)
    if runtime.removed or hass.data.get(DOMAIN) is not runtime or entry is None:
        return
    if entry.state is ConfigEntryState.FAILED_UNLOAD:
        # A manual reload timed out meanwhile; Home Assistant allows no
        # further reload. The runtime stays closed instead of running on with
        # the replaced settings.
        _LOGGER.warning(
            "HAOS AI settings saved during the finished operation apply after "
            "a Home Assistant restart"
        )
        return
    if entry.state is not ConfigEntryState.LOADED:
        # An unload or reload is already under way and applies the settings.
        return
    _LOGGER.info("Applying HAOS AI settings saved during the finished operation")
    hass.config_entries.async_schedule_reload(entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete HAOS AI's data and leave no live runtime behind.

    Home Assistant deletes the entry even when the unload was refused because
    an operation outlived ``UNLOAD_WAIT_SECONDS``. The runtime is then still
    loaded, so it is shut down here for good: the schedule stops, the running
    scan or chat is cancelled and the stored data cannot be written again.
    """
    runtime = hass.data.get(DOMAIN)
    if isinstance(runtime, HaosAIRuntime) and runtime.entry.entry_id == (
        entry.entry_id
    ):
        _LOGGER.warning(
            "HAOS AI was removed while still loaded; stopping its running operation"
        )
        runtime.removed = True
        runtime.closing = True
        runtime.reload_pending = False
        runtime.operation_lock.on_release = None
        if runtime.unsubscribe_schedule:
            runtime.unsubscribe_schedule()
            runtime.unsubscribe_schedule = None
        hass.data.pop(DOMAIN, None)
        if runtime.advisor.stop():
            _LOGGER.info("Cancelled the running HAOS AI operation")
        # Delete the data before anything else awaits, so the cancelled
        # operation's cleanup cannot write it again in between.
        await runtime.store.async_remove()
        try:
            if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
                _LOGGER.warning("Could not unload the removed HAOS AI Assist agent")
        except Exception:
            _LOGGER.exception("Could not unload the removed HAOS AI Assist agent")
    else:
        await AdvisorStore(hass).async_remove()
    async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload provider runtime."""
    runtime: HaosAIRuntime | None = hass.data.get(DOMAIN)
    if runtime is None:
        return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    runtime.closing = True
    acquired = False
    try:
        try:
            async with asyncio.timeout(UNLOAD_WAIT_SECONDS):
                await runtime.operation_lock.acquire()
                acquired = True
        except TimeoutError:
            _LOGGER.warning(
                "HAOS AI unload refused while an advisor operation is running"
            )
            return False
        if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
            return False
        hass.data.pop(DOMAIN, None)
        if runtime.unsubscribe_schedule:
            runtime.unsubscribe_schedule()
        return True
    finally:
        if acquired:
            runtime.operation_lock.release()
        if hass.data.get(DOMAIN) is runtime:
            # A deferred settings reload keeps the runtime closed until it
            # runs, so no new operation can slip in and make it fail too.
            runtime.closing = runtime.removed or runtime.reload_pending
