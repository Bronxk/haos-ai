"""Admin-only WebSocket API for the HAOS AI panel."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import voluptuous as vol
from homeassistant import loader
from homeassistant.components import websocket_api
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .advisor import BudgetExceededError
from .automation_store import async_get_automation, async_save_automation
from .automation_validation import async_validate_automation, export_yaml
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
    DEFAULT_ENDPOINTS,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MODELS,
    DEFAULT_NOTIFY_NEW_SUGGESTIONS,
    DEFAULT_SCHEDULE,
    DEFAULT_SCHEDULE_TIME,
    DEFAULT_SCHEDULE_WEEKDAY,
    DOMAIN,
    GOAL_PRESETS,
    INTEGRATION_VERSION,
    MAX_MONTHLY_TOKEN_BUDGET,
    PROVIDER_LABELS,
    PROVIDERS,
    SCHEDULES,
)
from .context import automations_using_device, device_config_entry_ids
from .models import AppliedChange, RecommendationStatus, utcnow_iso
from .providers import create_provider
from .providers.base import ProviderAuthError, ProviderError, normalize_base_url
from .runtime import HaosAIRuntime
from .storage import (
    content_hash,
    is_assist_thread,
    normalize_preferences,
    suggestion_revision,
)

_LOGGER = logging.getLogger(__name__)


def _runtime(hass: HomeAssistant) -> HaosAIRuntime:
    runtime = hass.data.get(DOMAIN)
    if not isinstance(runtime, HaosAIRuntime) or runtime.closing:
        raise HomeAssistantError("HAOS AI is not loaded")
    return runtime


def _fail(connection: Any, msg_id: int, err: Exception) -> None:
    if isinstance(err, BudgetExceededError):
        connection.send_error(msg_id, "budget_exceeded", str(err))
        return
    if isinstance(err, ProviderError | HomeAssistantError | ValueError):
        code = (
            "provider_error" if isinstance(err, ProviderError) else "operation_failed"
        )
        connection.send_error(msg_id, code, str(err))
        return
    # Unexpected failures keep their detail in the log, not in the browser.
    _LOGGER.exception("Unhandled HAOS AI WebSocket error", exc_info=err)
    connection.send_error(
        msg_id, "unknown_error", "An unexpected error occurred; check the logs"
    )


def _config_hash(config: dict[str, Any]) -> str:
    """Return a stable content hash for one approved automation body."""
    return content_hash(config)


def _validated_options(incoming: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize integration options shared by panel flows."""
    history_days = int(incoming.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))
    weekday = int(
        incoming.get(CONF_SCHEDULE_WEEKDAY, DEFAULT_SCHEDULE_WEEKDAY)
    )
    schedule = str(incoming.get(CONF_SCHEDULE, DEFAULT_SCHEDULE))
    schedule_time = str(
        incoming.get(CONF_SCHEDULE_TIME, DEFAULT_SCHEDULE_TIME)
    )
    if not 1 <= history_days <= 90:
        raise ValueError("History window must be between 1 and 90 days")
    if not 0 <= weekday <= 6:
        raise ValueError("Weekly scan day is invalid")
    if schedule not in SCHEDULES:
        raise ValueError("Scan schedule is invalid")
    try:
        time_parts = [int(part) for part in schedule_time.split(":")]
        if len(time_parts) == 2:
            time_parts.append(0)
        if len(time_parts) != 3:
            raise ValueError
        hour, minute, second = time_parts
    except ValueError as err:
        raise ValueError("Scan time must use HH:MM or HH:MM:SS") from err
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError("Scan time is invalid")
    return {
        CONF_HISTORY_DAYS: history_days,
        CONF_INCLUDE_EXACT_LOCATION: bool(
            incoming.get(CONF_INCLUDE_EXACT_LOCATION, False)
        ),
        CONF_SCHEDULE: schedule,
        CONF_SCHEDULE_TIME: f"{hour:02d}:{minute:02d}:{second:02d}",
        CONF_SCHEDULE_WEEKDAY: weekday,
        CONF_NOTIFY_NEW_SUGGESTIONS: bool(
            incoming.get(
                CONF_NOTIFY_NEW_SUGGESTIONS,
                DEFAULT_NOTIFY_NEW_SUGGESTIONS,
            )
        ),
    }


@websocket_api.websocket_command({vol.Required("type"): "haos_ai/overview"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_overview(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return panel bootstrap state without secrets."""
    runtime = _runtime(hass)
    entry = runtime.entry
    suggestions = [
        {**item, "approval_revision": suggestion_revision(item)}
        for item in runtime.store.list_suggestions()
    ]
    connection.send_result(
        msg["id"],
        {
            "version": INTEGRATION_VERSION,
            "provider": entry.data.get("provider"),
            "model": entry.data.get("model"),
            "base_url": entry.data.get("base_url"),
            "scan_profile": {
                "enabled": bool(entry.data.get(CONF_SCAN_PROFILE_ENABLED)),
                "provider": entry.data.get(CONF_SCAN_PROVIDER),
                "model": entry.data.get(CONF_SCAN_MODEL),
                "base_url": entry.data.get(CONF_SCAN_BASE_URL),
                "active": runtime.advisor.uses_scan_profile,
            },
            "budget": runtime.advisor.budget_status(),
            "applied_changes": runtime.store.list_applied_changes()[:50],
            "provider_options": [
                {
                    "id": provider,
                    "label": PROVIDER_LABELS[provider],
                    "default_model": DEFAULT_MODELS[provider],
                    "default_base_url": DEFAULT_ENDPOINTS.get(provider, ""),
                }
                for provider in PROVIDERS
            ],
            "goal_presets": [
                {"id": goal_id, "label": label}
                for goal_id, label in GOAL_PRESETS.items()
            ],
            "options": dict(entry.options),
            "suggestions": suggestions,
            "preferences": runtime.store.data["preferences"],
            "scan_runs": list(reversed(runtime.store.data["scan_runs"][-20:])),
            "threads": runtime.store.list_threads(),
            "counts": {
                "new": sum(item.get("status") == "new" for item in suggestions),
                "saved": sum(item.get("status") == "saved" for item in suggestions),
                "dismissed": sum(
                    item.get("status") == "dismissed" for item in suggestions
                ),
            },
        },
    )


@websocket_api.websocket_command({vol.Required("type"): "haos_ai/context_preview"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_context_preview(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Build a privacy preflight preview."""
    try:
        connection.send_result(
            msg["id"], await _runtime(hass).advisor.async_context_preview()
        )
    except Exception as err:
        _fail(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/scan",
        vol.Required("confirm_context"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_scan(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Run one scan; only one may execute at a time."""
    runtime = _runtime(hass)
    if runtime.operation_lock.locked():
        connection.send_error(
            msg["id"], "scan_in_progress", "A scan is already running"
        )
        return

    async def progress(event: dict[str, Any]) -> None:
        hass.bus.async_fire(f"{DOMAIN}_progress", event)

    try:
        async with runtime.operation_lock:
            if _runtime(hass) is not runtime:
                raise HomeAssistantError("HAOS AI runtime changed")
            result = await runtime.advisor.async_scan(
                progress, confirm_context=msg["confirm_context"]
            )
        connection.send_result(msg["id"], result)
    except Exception as err:
        _fail(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/suggestion/update",
        vol.Required("suggestion_id"): str,
        vol.Required("status"): vol.In(
            [status.value for status in RecommendationStatus]
        ),
        vol.Optional("reason"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_suggestion_update(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Save, dismiss, or restore a suggestion."""
    runtime = _runtime(hass)
    item = runtime.store.update_suggestion(
        msg["suggestion_id"], msg["status"], msg.get("reason")
    )
    if item is None:
        connection.send_error(msg["id"], "not_found", "Suggestion not found")
        return
    if msg["status"] == "dismissed" and msg.get("reason"):
        runtime.store.record_dismissal_feedback(item, msg["reason"])
    await runtime.store.async_save()
    connection.send_result(msg["id"], item)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/suggestions/clear",
        vol.Optional("status"): vol.In(
            [status.value for status in RecommendationStatus]
        ),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_suggestions_clear(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Clear one suggestion view, or the entire local inbox."""
    runtime = _runtime(hass)
    removed = runtime.store.clear_suggestions(msg.get("status"))
    await runtime.store.async_save()
    connection.send_result(msg["id"], {"removed": removed})


PERMISSION_KEYS = {
    "create_automation": "create_automations",
    "update_automation": "update_automations",
    "remove_entity": "remove_entities",
    "remove_device": "remove_devices",
}


async def _async_apply_automation(
    hass: HomeAssistant,
    runtime: HaosAIRuntime,
    suggestion: dict[str, Any],
    operation_type: str,
    config: dict[str, Any],
    expected_config_hash: str | None = None,
) -> dict[str, Any]:
    """Re-validate and write one approved automation on the server.

    The browser's permission check is a convenience only; this is the gate
    that actually decides whether a change reaches Home Assistant.
    """
    automation = suggestion.get("automation")
    if not isinstance(automation, dict):
        raise HomeAssistantError("This suggestion has no automation draft")

    validation = await async_validate_automation(hass, config)
    if not validation.valid:
        raise HomeAssistantError(
            "The automation no longer validates: "
            + "; ".join(f"{key}: {value}" for key, value in validation.errors.items())
        )

    if operation_type == "update_automation":
        target_id = str(automation.get("target_id") or "")
        if not target_id:
            raise HomeAssistantError("This draft does not target an automation")
        # Live stale-target check: the automation must still exist at the
        # moment of approval, not merely at the moment of the scan.
        if await async_get_automation(hass, target_id) is None:
            raise HomeAssistantError(
                "The target automation no longer exists; run a new scan"
            )
        automation_id = target_id
    else:
        if automation.get("target_id"):
            raise HomeAssistantError(
                "This draft replaces an existing automation; approve it as an update"
            )
        automation_id = uuid.uuid4().hex

    replaced, reload_failed = await async_save_automation(
        hass,
        automation_id,
        config,
        expected_config_hash=expected_config_hash,
        require_existing=operation_type == "update_automation",
    )
    applied = runtime.store.record_applied_change(
        AppliedChange(
            kind=operation_type,
            target_id=automation_id,
            label=str(config.get("alias") or suggestion.get("title", ""))[:160],
            suggestion_id=str(suggestion.get("id", "")),
            suggestion_title=str(suggestion.get("title", ""))[:120],
            config_hash=_config_hash(config),
        )
    )
    result: dict[str, Any] = {
        "applied": True,
        "operation": operation_type,
        "automation_id": automation_id,
        "replaced": replaced,
        "applied_change": applied,
    }
    if reload_failed:
        # The file is written; only the live reload failed (see the log).
        result["reload_failed"] = True
    return result


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/change/apply",
        vol.Required("suggestion_id"): str,
        vol.Required("confirm"): bool,
        vol.Required("expected_revision"): str,
        vol.Optional("expected_config_hash"): str,
        vol.Optional("operation"): vol.In(sorted(PERMISSION_KEYS)),
        vol.Optional("config"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_change_apply(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Revalidate and apply one explicitly approved change."""
    runtime = _runtime(hass)
    if msg["confirm"] is not True:
        connection.send_error(
            msg["id"], "approval_required", "Explicit approval is required"
        )
        return
    async with runtime.operation_lock:
        if runtime.closing or hass.data.get(DOMAIN) is not runtime:
            connection.send_error(msg["id"], "advisor_busy", "HAOS AI runtime changed")
            return
        suggestion = runtime.store.get_suggestion(msg["suggestion_id"])
        if suggestion is None:
            connection.send_error(msg["id"], "not_found", "Suggestion not found")
            return
        if _is_already_applied(runtime, suggestion):
            connection.send_error(
                msg["id"], "already_applied", "This suggestion was already applied"
            )
            return
        # Status is not part of the revision (saving must not invalidate a
        # review), so a dismissal from another tab is checked explicitly.
        if suggestion.get("status") == "dismissed":
            connection.send_error(
                msg["id"],
                "stale_suggestion",
                "This suggestion was dismissed; restore it before approving",
            )
            return
        if not msg.get("expected_revision") or msg[
            "expected_revision"
        ] != suggestion_revision(suggestion):
            connection.send_error(
                msg["id"],
                "stale_suggestion",
                "This suggestion changed; review it again",
            )
            return
        operation = suggestion.get("operation")
        requested = str(msg.get("operation", ""))

        if isinstance(operation, dict):
            operation_type = str(operation.get("type", ""))
            target_id = str(operation.get("target_id", ""))
        elif isinstance(suggestion.get("automation"), dict):
            # An automation draft carries no operation of its own, and whether it
            # replaces an existing automation follows from its stored target. The
            # caller may confirm that, but cannot choose it.
            operation_type = (
                "update_automation"
                if str(suggestion["automation"].get("target_id") or "")
                else "create_automation"
            )
            target_id = ""
        else:
            connection.send_error(
                msg["id"], "not_found", "Approved operation not found"
            )
            return

        if requested and requested != operation_type:
            connection.send_error(
                msg["id"],
                "operation_mismatch",
                "The approved operation does not match this suggestion",
            )
            return
        permission_key = PERMISSION_KEYS.get(operation_type)
        permissions = runtime.store.data["preferences"].get("change_permissions", {})
        if not permission_key or not permissions.get(permission_key, False):
            connection.send_error(
                msg["id"], "permission_disabled", "This approval capability is disabled"
            )
            return

        await _async_apply_change(
            hass, connection, msg, runtime, suggestion, operation_type, target_id
        )


def _is_already_applied(
    runtime: HaosAIRuntime, suggestion: dict[str, Any]
) -> bool:
    """Return whether an approval for this suggestion was already written."""
    if suggestion.get("applied_at") or suggestion.get("applied_change_id"):
        return True
    suggestion_id = str(suggestion.get("id", ""))
    return any(
        str(item.get("suggestion_id") or "") == suggestion_id
        for item in runtime.store.data.get("applied_changes", [])
    )


def _mark_applied(
    runtime: HaosAIRuntime,
    suggestion_id: str,
    suggestion: dict[str, Any],
    applied: dict[str, Any],
) -> None:
    """Bookmark the suggestion and persist that it was applied."""
    runtime.store.update_suggestion(suggestion_id, "saved")
    suggestion["applied_at"] = str(applied.get("applied_at") or utcnow_iso())
    suggestion["applied_change_id"] = applied.get("id")


async def _async_apply_change(
    hass: HomeAssistant,
    connection: Any,
    msg: dict[str, Any],
    runtime: HaosAIRuntime,
    suggestion: dict[str, Any],
    operation_type: str,
    target_id: str,
) -> None:
    """Revalidate and write one approved change while the operation lock is held."""
    automation_operations = {"create_automation", "update_automation"}
    operation = suggestion.get("operation")
    try:
        if operation_type in automation_operations:
            config = msg.get("config")
            if not isinstance(config, dict) or not config:
                raise HomeAssistantError("The approved automation config is missing")
            # The body is revalidated here and its hash is recorded in the
            # ledger, so the audit trail shows exactly what was written. A hash
            # supplied by the browser is not trusted as proof of what a reviewer
            # saw: the client is not an authority on its own display.
            result = await _async_apply_automation(
                hass,
                runtime,
                suggestion,
                operation_type,
                config,
                msg.get("expected_config_hash"),
            )
            _mark_applied(
                runtime, msg["suggestion_id"], suggestion, result["applied_change"]
            )
            await runtime.store.async_save()
            connection.send_result(msg["id"], result)
            return
        if operation_type == "remove_entity":
            if not _has_entity_identity(operation):
                # Reviewed before the identity was recorded: the entity_id
                # alone cannot prove it is still the same registry entry.
                connection.send_error(msg["id"], "stale_suggestion", _ENTITY_CHANGED)
                return
            if hass.states.get(target_id):
                raise HomeAssistantError(
                    "Entity is active again; run a new scan before removing it"
                )
            registry = er.async_get(hass)
            if (entity_entry := registry.async_get(target_id)) is None:
                raise HomeAssistantError("Entity registry entry no longer exists")
            if not _entity_identity_matches(operation, entity_entry):
                # The reviewed entry is gone and another integration registered
                # the same entity_id; deleting it would remove a foreign entry.
                connection.send_error(msg["id"], "stale_suggestion", _ENTITY_CHANGED)
                return
            if entity_entry.disabled_by:
                raise HomeAssistantError(
                    "Entity is disabled, not orphaned; run a new scan"
                )
            registry.async_remove(target_id)
        else:
            device_registry = dr.async_get(hass)
            if (device := device_registry.async_get(target_id)) is None:
                raise HomeAssistantError("Device registry entry no longer exists")
            entity_registry = er.async_get(hass)
            device_entities = er.async_entries_for_device(
                entity_registry, target_id
            )
            if any(item.disabled_by for item in device_entities):
                raise HomeAssistantError(
                    "Device has disabled entities; run a new scan"
                )
            if any(hass.states.get(item.entity_id) for item in device_entities):
                raise HomeAssistantError(
                    "Device has active entities again; run a new scan before "
                    "removing it"
                )
            config_entry_id = str(operation.get("config_entry_id", ""))
            config_entry = hass.config_entries.async_get_entry(config_entry_id)
            if config_entry is None or not config_entry.supports_remove_device:
                raise HomeAssistantError(
                    "The owning integration no longer supports device removal"
                )
            config_entry_ids = set(device_config_entry_ids(device))
            if config_entry_id not in config_entry_ids:
                raise HomeAssistantError("Device ownership changed; run a new scan")
            if users := automations_using_device(hass, target_id):
                # Device triggers, conditions and actions bind to the device
                # id, so removing it would break them permanently.
                raise HomeAssistantError(
                    f"{len(users)} automation(s) still use this device; "
                    "remove or edit them first"
                )
            integration = await loader.async_get_integration(
                hass, config_entry.domain
            )
            component = await integration.async_get_component()
            if not await component.async_remove_config_entry_device(
                hass, config_entry, device
            ):
                raise HomeAssistantError("The integration rejected device removal")
            if device_registry.async_get(target_id):
                if hasattr(device, "config_entry_id"):
                    # Home Assistant 2026.8 links a device to exactly one
                    # config entry, so detaching the approved owner is the same
                    # as removing the device. remove_config_entry_id is the
                    # deprecated equivalent and goes away in 2027.8.
                    device_registry.async_remove_device(target_id)
                else:
                    device_registry.async_update_device(
                        target_id, remove_config_entry_id=config_entry_id
                    )
    except Exception as err:
        _fail(connection, msg["id"], err)
        return
    # The registry change has happened and cannot be undone from here, so
    # nothing below may report the approval as failed.
    result: dict[str, Any] = {"applied": True, "operation": operation_type}
    applied: dict[str, Any] = {}
    try:
        applied = runtime.store.record_applied_change(
            AppliedChange(
                kind=operation_type,
                target_id=target_id,
                label=str(operation.get("label") or target_id)[:160],
                suggestion_id=str(suggestion.get("id", "")),
                suggestion_title=str(suggestion.get("title", ""))[:120],
            )
        )
    except Exception as err:
        _LOGGER.exception(
            "Removed %s but could not add it to the applied-change ledger",
            target_id,
        )
        result["warning"] = _record_warning(err)
    try:
        # Marks the stored suggestion in memory first, so a second approval is
        # refused as already applied even if the save below fails.
        _mark_applied(runtime, msg["suggestion_id"], suggestion, applied)
    except Exception as err:
        _LOGGER.exception("Removed %s but could not mark it applied", target_id)
        suggestion["applied_at"] = utcnow_iso()
        result.setdefault("warning", _record_warning(err))
    try:
        await runtime.store.async_save()
    except Exception as err:
        _LOGGER.exception(
            "Removed %s but could not save the HAOS AI history", target_id
        )
        result.setdefault("warning", _record_warning(err))
    result["applied_change"] = applied
    connection.send_result(msg["id"], result)


_ENTITY_CHANGED = "This entity changed since it was reviewed; run a new scan"


def _has_entity_identity(operation: dict[str, Any]) -> bool:
    """Return whether a remove_entity operation recorded its registry entry."""
    return bool(operation.get("unique_id")) and bool(operation.get("platform"))


def _entity_identity_matches(operation: dict[str, Any], entry: Any) -> bool:
    """Return whether the live registry entry is the one that was reviewed."""
    return (
        str(operation.get("unique_id")) == str(entry.unique_id)
        and str(operation.get("platform")) == str(entry.platform)
        and (operation.get("entity_config_entry_id") or None)
        == (entry.config_entry_id or None)
    )


def _record_warning(err: Exception) -> str:
    """Describe a failed history write after the registry change succeeded."""
    detail = str(err).strip()[:120]
    reason = f"{type(err).__name__}: {detail}" if detail else type(err).__name__
    return f"Removed, but HAOS AI could not record it in its history: {reason}"


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/chat",
        vol.Required("thread_id"): vol.All(str, vol.Length(min=1, max=80)),
        vol.Required("text"): vol.All(str, vol.Length(min=1, max=12000)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_chat(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Send one setup-aware chat turn."""

    async def progress(event: dict[str, Any]) -> None:
        hass.bus.async_fire(f"{DOMAIN}_progress", event)

    if is_assist_thread(msg["thread_id"]):
        connection.send_error(msg["id"], "not_found", "Chat thread not found")
        return
    runtime = _runtime(hass)
    if runtime.operation_lock.locked():
        connection.send_error(
            msg["id"],
            "advisor_busy",
            "Another advisor request is already running",
        )
        return
    try:
        async with runtime.operation_lock:
            if _runtime(hass) is not runtime:
                raise HomeAssistantError("HAOS AI runtime changed")
            result = await runtime.advisor.async_chat(
                msg["thread_id"], msg["text"], progress
            )
        connection.send_result(msg["id"], result)
    except Exception as err:
        _fail(connection, msg["id"], err)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/chat/thread",
        vol.Required("thread_id"): vol.All(str, vol.Length(min=1, max=80)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_chat_thread(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return one local chat thread."""
    if is_assist_thread(msg["thread_id"]):
        connection.send_error(msg["id"], "not_found", "Chat thread not found")
        return
    connection.send_result(
        msg["id"], _runtime(hass).store.get_thread(msg["thread_id"])
    )


@websocket_api.websocket_command({vol.Required("type"): "haos_ai/chat/threads"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_chat_threads(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return local chat thread summaries."""
    connection.send_result(msg["id"], _runtime(hass).store.list_threads())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/chat/thread/delete",
        vol.Required("thread_id"): vol.All(str, vol.Length(min=1, max=80)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_chat_thread_delete(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Delete one local chat thread."""
    if is_assist_thread(msg["thread_id"]):
        connection.send_error(msg["id"], "not_found", "Chat thread not found")
        return
    runtime = _runtime(hass)
    async with runtime.operation_lock:
        if runtime.closing or hass.data.get(DOMAIN) is not runtime:
            connection.send_error(msg["id"], "advisor_busy", "HAOS AI runtime changed")
            return
        deleted = runtime.store.delete_thread(msg["thread_id"])
        if deleted:
            await runtime.store.async_save()
    connection.send_result(msg["id"], {"deleted": deleted})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/chat/thread/rename",
        vol.Required("thread_id"): vol.All(str, vol.Length(min=1, max=80)),
        vol.Required("title"): vol.All(str, vol.Length(min=1, max=60)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_chat_thread_rename(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Rename one local chat thread."""
    if is_assist_thread(msg["thread_id"]):
        connection.send_error(msg["id"], "not_found", "Chat thread not found")
        return
    runtime = _runtime(hass)
    renamed = runtime.store.rename_thread(msg["thread_id"], msg["title"])
    if not renamed:
        connection.send_error(msg["id"], "not_found", "Chat thread not found")
        return
    await runtime.store.async_save()
    connection.send_result(msg["id"], {"renamed": True})


@websocket_api.websocket_command({vol.Required("type"): "haos_ai/activity"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_activity(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return scan history, privacy receipts, usage, and applied outcomes."""
    runtime = _runtime(hass)
    if runtime.advisor.refresh_applied_outcomes():
        await runtime.store.async_save()
    connection.send_result(
        msg["id"],
        {
            "scan_runs": list(reversed(runtime.store.data["scan_runs"][-50:])),
            "receipts": runtime.store.list_receipt_summaries()[:100],
            "budget": runtime.advisor.budget_status(),
            "applied_changes": runtime.store.list_applied_changes()[:100],
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/privacy_receipt",
        vol.Required("receipt_id"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_privacy_receipt(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return one stored outbound-context receipt."""
    receipt = _runtime(hass).store.get_receipt(msg["receipt_id"])
    if receipt is None:
        connection.send_error(msg["id"], "not_found", "Privacy receipt not found")
        return
    connection.send_result(msg["id"], receipt)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/automation/validate",
        vol.Required("config"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_automation_validate(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Validate an edited automation without saving it."""
    result = await async_validate_automation(hass, msg["config"])
    connection.send_result(
        msg["id"],
        {
            "validation": result.to_dict()
            if hasattr(result, "to_dict")
            else {
                "valid": result.valid,
                "errors": result.errors,
            },
            "yaml": export_yaml(msg["config"]),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/automation/current",
        vol.Required("automation_id"): vol.All(str, vol.Length(min=1, max=120)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_automation_current(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Return the stored config for one automation so a draft can be diffed."""
    try:
        config = await async_get_automation(hass, msg["automation_id"])
    except Exception as err:
        _fail(connection, msg["id"], err)
        return
    if config is None:
        connection.send_result(
            msg["id"], {"found": False, "config": None, "yaml": "", "config_hash": ""}
        )
        return
    connection.send_result(
        msg["id"],
        {
            "found": True,
            "config": config,
            "yaml": export_yaml(config),
            "config_hash": content_hash(config),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/preferences/update",
        vol.Required("preferences"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_preferences_update(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Update bounded local advisor preferences."""
    runtime = _runtime(hass)
    incoming = msg["preferences"]
    if "monthly_token_budget" in incoming:
        raw_budget = incoming["monthly_token_budget"]
        if (
            isinstance(raw_budget, bool)
            or not isinstance(raw_budget, int)
            or raw_budget < 0
            or raw_budget > MAX_MONTHLY_TOKEN_BUDGET
        ):
            connection.send_error(
                msg["id"],
                "invalid_budget",
                "Enter a whole number of tokens between 0 and "
                "100,000,000 (0 = no cap).",
            )
            return
    preferences = normalize_preferences(
        incoming,
        dismissal_feedback=runtime.store.data["preferences"].get(
            "dismissal_feedback", []
        ),
    )
    runtime.store.data["preferences"] = preferences
    await runtime.store.async_save()
    connection.send_result(msg["id"], preferences)


async def _async_validated_profile(
    hass: HomeAssistant,
    incoming: dict[str, Any],
    stored_key: str,
    stored_provider: str | None,
    stored_base_url: str | None = None,
) -> tuple[str, str, str, str]:
    """Validate one provider profile and return its normalized fields.

    An empty API key keeps the stored one, but only when the provider is
    and the normalized base URL are unchanged; a new provider or endpoint
    always needs its own credential so a stored key is never sent to a new host.
    """
    provider = str(incoming.get(CONF_PROVIDER, ""))
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider")
    api_key = str(incoming.get(CONF_API_KEY, "")).strip()
    model = str(incoming.get(CONF_MODEL, "")).strip()
    base_url = normalize_base_url(str(incoming.get(CONF_BASE_URL, "")))
    if not api_key:
        try:
            same_url = bool(stored_base_url) and (
                normalize_base_url(str(stored_base_url)) == base_url
            )
        except ValueError:
            same_url = False
        if provider != stored_provider or not same_url or not stored_key:
            raise ProviderAuthError(
                "Enter an API key when changing the provider or endpoint"
            )
        api_key = stored_key
    if not model:
        raise ValueError("Enter a model")
    client = create_provider(
        provider, async_get_clientsession(hass), api_key, base_url, model
    )
    await client.validate()
    return provider, api_key, model, base_url


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/config/update",
        vol.Required("connection"): dict,
        vol.Required("options"): dict,
        vol.Optional("scan_profile"): vol.Any(dict, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_config_update(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Validate and update connection plus scan options without exposing secrets."""
    runtime = _runtime(hass)
    if runtime.operation_lock.locked():
        connection.send_error(
            msg["id"],
            "advisor_busy",
            "Another advisor request is already running",
        )
        return
    entry = runtime.entry
    scan_profile = msg.get("scan_profile")
    try:
        provider, api_key, model, base_url = await _async_validated_profile(
            hass,
            msg["connection"],
            str(entry.data.get(CONF_API_KEY, "")),
            entry.data.get(CONF_PROVIDER),
            entry.data.get(CONF_BASE_URL),
        )
    except ProviderAuthError as err:
        connection.send_error(msg["id"], "invalid_auth", str(err))
        return
    except (ProviderError, ValueError) as err:
        connection.send_error(msg["id"], "cannot_connect", str(err))
        return

    data = {
        CONF_PROVIDER: provider,
        CONF_API_KEY: api_key,
        CONF_MODEL: model,
        CONF_BASE_URL: base_url,
    }

    if isinstance(scan_profile, dict) and scan_profile.get("enabled"):
        try:
            (
                scan_provider,
                scan_key,
                scan_model,
                scan_base_url,
            ) = await _async_validated_profile(
                hass,
                scan_profile,
                str(entry.data.get(CONF_SCAN_API_KEY, "")),
                entry.data.get(CONF_SCAN_PROVIDER),
                entry.data.get(CONF_SCAN_BASE_URL),
            )
        except ProviderAuthError as err:
            connection.send_error(msg["id"], "scan_invalid_auth", str(err))
            return
        except (ProviderError, ValueError) as err:
            connection.send_error(msg["id"], "scan_cannot_connect", str(err))
            return
        data.update(
            {
                CONF_SCAN_PROFILE_ENABLED: True,
                CONF_SCAN_PROVIDER: scan_provider,
                CONF_SCAN_API_KEY: scan_key,
                CONF_SCAN_MODEL: scan_model,
                CONF_SCAN_BASE_URL: scan_base_url,
            }
        )

    try:
        options = _validated_options(msg["options"])
    except (TypeError, ValueError) as err:
        connection.send_error(msg["id"], "invalid_options", str(err))
        return

    # Validation awaited the network; an operation may have started since.
    if runtime.operation_lock.locked():
        connection.send_error(
            msg["id"],
            "advisor_busy",
            "Another advisor request is already running",
        )
        return
    connection.send_result(
        msg["id"],
        {
            "provider": provider,
            "model": model,
            "base_url": base_url,
            "scan_profile": {
                "enabled": bool(data.get(CONF_SCAN_PROFILE_ENABLED)),
                "provider": data.get(CONF_SCAN_PROVIDER),
                "model": data.get(CONF_SCAN_MODEL),
                "base_url": data.get(CONF_SCAN_BASE_URL),
            },
            "options": options,
            "reloading": True,
        },
    )
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        options=options,
        title=f"HAOS AI · {PROVIDER_LABELS[provider]}",
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "haos_ai/options/update",
        vol.Required("options"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_options_update(
    hass: HomeAssistant, connection: Any, msg: dict[str, Any]
) -> None:
    """Update privacy and schedule options without contacting the provider."""
    runtime = _runtime(hass)
    if runtime.operation_lock.locked():
        connection.send_error(
            msg["id"],
            "advisor_busy",
            "Another advisor request is already running",
        )
        return
    try:
        options = _validated_options(msg["options"])
    except (TypeError, ValueError) as err:
        connection.send_error(msg["id"], "invalid_options", str(err))
        return
    connection.send_result(msg["id"], {"options": options, "reloading": True})
    hass.config_entries.async_update_entry(runtime.entry, options=options)


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register all HAOS AI WebSocket commands."""
    for command in (
        ws_overview,
        ws_context_preview,
        ws_scan,
        ws_suggestion_update,
        ws_suggestions_clear,
        ws_change_apply,
        ws_chat,
        ws_chat_thread,
        ws_chat_threads,
        ws_chat_thread_delete,
        ws_chat_thread_rename,
        ws_activity,
        ws_privacy_receipt,
        ws_automation_validate,
        ws_automation_current,
        ws_preferences_update,
        ws_config_update,
        ws_options_update,
    ):
        websocket_api.async_register_command(hass, command)
