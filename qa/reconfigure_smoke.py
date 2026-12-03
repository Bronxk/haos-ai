"""Exercise the reconfigure flow handler without network access."""

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

sys.path.insert(0, "/workspace")

from custom_components.haos_ai import config_flow  # noqa: E402
from custom_components.haos_ai.const import (  # noqa: E402
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_MODEL,
    CONF_PROVIDER,
    CONF_SCAN_API_KEY,
    CONF_SCAN_BASE_URL,
    CONF_SCAN_MODEL,
    CONF_SCAN_PROFILE_ENABLED,
    CONF_SCAN_PROVIDER,
    DEFAULT_ENDPOINTS,
    DEFAULT_MODELS,
    DOMAIN,
    PROVIDER_OPENAI_COMPATIBLE,
    PROVIDERS,
)

MAIN = PROVIDERS[0]
OTHER = PROVIDERS[1]
SCAN = {
    CONF_SCAN_PROFILE_ENABLED: True,
    CONF_SCAN_PROVIDER: OTHER,
    CONF_SCAN_MODEL: "scan-model",
    CONF_SCAN_BASE_URL: "https://scan.example.test/v1",
    CONF_SCAN_API_KEY: "scan-secret",
}


def make_flow(entry_data: dict[str, Any]):
    """Build a flow handler bound to a fake entry; capture the update."""
    entry = SimpleNamespace(data=dict(entry_data))
    flow = config_flow.ConfigFlow()
    flow.hass = SimpleNamespace(data={})
    flow.handler = DOMAIN
    flow.flow_id = "reconfigure-smoke"
    flow.context = {"source": "reconfigure"}
    flow._get_reconfigure_entry = lambda: entry  # type: ignore[method-assign]
    captured: dict[str, Any] = {}

    def fake_update(_entry: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"type": "abort", "reason": "reconfigure_successful"}

    flow.async_update_and_abort = fake_update  # type: ignore[method-assign]
    return flow, captured


def stored() -> dict[str, Any]:
    return {
        CONF_PROVIDER: MAIN,
        CONF_API_KEY: "main-secret",
        CONF_MODEL: "old-model",
        CONF_BASE_URL: "https://main.example.test/v1",
        **SCAN,
    }


async def main() -> None:
    """Drive async_step_reconfigure directly (no flow manager)."""
    validated: list[dict[str, Any]] = []

    async def fake_validate(_hass: Any, data: dict[str, Any]) -> None:
        validated.append(dict(data))

    with patch.object(config_flow, "_async_validate", fake_validate):
        # Same provider, empty key: stored key and scan profile survive.
        flow, captured = make_flow(stored())
        result = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: MAIN,
                CONF_API_KEY: "",
                CONF_MODEL: " new-model ",
                CONF_BASE_URL: "https://main.example.test/v1",
            }
        )
        assert result["type"] == "abort", result
        data = captured["data"]
        assert data[CONF_API_KEY] == "main-secret", data
        assert data[CONF_MODEL] == "new-model", data
        for key, value in SCAN.items():
            assert data.get(key) == value, (key, data)
        assert validated[-1][CONF_API_KEY] == "main-secret"

        # Same provider, new key: replaced, scan profile still untouched.
        flow, captured = make_flow(stored())
        await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: MAIN,
                CONF_API_KEY: " fresh-key ",
                CONF_MODEL: "m",
                CONF_BASE_URL: "https://main.example.test/v1",
            }
        )
        data = captured["data"]
        assert data[CONF_API_KEY] == "fresh-key", data
        assert data[CONF_SCAN_API_KEY] == "scan-secret", data

        # Provider switch with an empty key: rejected, nothing written.
        count = len(validated)
        flow, captured = make_flow(stored())
        result = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "",
                CONF_MODEL: "m",
                CONF_BASE_URL: "https://other.example.test/v1",
            }
        )
        assert result["type"] == "form", result
        assert result["errors"] == {"base": "invalid_auth"}, result
        assert not captured and len(validated) == count

        # Provider switch with unchanged base_url or model: must NOT validate or
        # send the new key to the old provider's host; resets defaults without
        # echoing the key, and the second submit validates against the new host.
        def schema_defaults(form_result: dict[str, Any]) -> dict[str, Any]:
            defaults: dict[str, Any] = {}
            for marker in form_result["data_schema"].schema:
                defaults[marker.schema] = marker.default()
            return defaults

        for stale_payload in (
            # Both base_url and model unchanged
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "new-anthropic-secret",
                CONF_MODEL: "old-model",
                CONF_BASE_URL: "https://main.example.test/v1",
            },
            # Only base_url unchanged (with cosmetic trailing slash)
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "new-anthropic-secret",
                CONF_MODEL: DEFAULT_MODELS[OTHER],
                CONF_BASE_URL: "https://main.example.test/v1/",
            },
            # Only model unchanged
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "new-anthropic-secret",
                CONF_MODEL: "old-model",
                CONF_BASE_URL: DEFAULT_ENDPOINTS[OTHER],
            },
        ):
            count = len(validated)
            flow, captured = make_flow(stored())
            result = await flow.async_step_reconfigure(stale_payload)
            assert result["type"] == "form", result
            assert result["errors"] == {"base": "provider_changed"}, result
            assert not captured and len(validated) == count
            defaults = schema_defaults(result)
            assert defaults[CONF_PROVIDER] == OTHER, defaults
            assert defaults[CONF_BASE_URL] == DEFAULT_ENDPOINTS[OTHER], defaults
            assert defaults[CONF_MODEL] == DEFAULT_MODELS[OTHER], defaults
            assert defaults[CONF_API_KEY] == "", defaults

        # Second submit after reset validates against the new provider endpoint.
        count = len(validated)
        flow, captured = make_flow(stored())
        first = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "new-anthropic-secret",
                CONF_MODEL: "old-model",
                CONF_BASE_URL: "https://main.example.test/v1",
            }
        )
        assert first["errors"] == {"base": "provider_changed"}, first
        assert len(validated) == count
        next_defaults = schema_defaults(first)
        second = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: next_defaults[CONF_PROVIDER],
                CONF_API_KEY: "new-anthropic-secret",
                CONF_MODEL: next_defaults[CONF_MODEL],
                CONF_BASE_URL: next_defaults[CONF_BASE_URL],
            }
        )
        assert second["type"] == "abort", second
        assert len(validated) == count + 1
        assert validated[-1][CONF_BASE_URL] == DEFAULT_ENDPOINTS[OTHER], validated[-1]
        assert validated[-1][CONF_API_KEY] == "new-anthropic-secret", validated[-1]
        assert captured["data"][CONF_PROVIDER] == OTHER, captured
        assert captured["data"][CONF_BASE_URL] == DEFAULT_ENDPOINTS[OTHER], captured

        # A proxy user who deliberately puts the old URL and model back after
        # the reset is not reset again (no endless provider_changed loop).
        count = len(validated)
        flow, captured = make_flow(stored())
        proxy = {
            CONF_PROVIDER: OTHER,
            CONF_API_KEY: "proxy-secret",
            CONF_MODEL: "old-model",
            CONF_BASE_URL: "https://main.example.test/v1",
        }
        first = await flow.async_step_reconfigure(dict(proxy))
        assert first["errors"] == {"base": "provider_changed"}, first
        assert len(validated) == count
        again = await flow.async_step_reconfigure(dict(proxy))
        assert again["type"] == "abort", again
        assert len(validated) == count + 1
        assert validated[-1][CONF_BASE_URL] == "https://main.example.test/v1"
        assert captured["data"][CONF_MODEL] == "old-model", captured

        # Switching to a provider without a default endpoint clears base_url.
        count = len(validated)
        flow, captured = make_flow(stored())
        compat = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: PROVIDER_OPENAI_COMPATIBLE,
                CONF_API_KEY: "compat-secret",
                CONF_MODEL: "old-model",
                CONF_BASE_URL: "https://main.example.test/v1",
            }
        )
        assert compat["errors"] == {"base": "provider_changed"}, compat
        assert len(validated) == count
        compat_defaults = schema_defaults(compat)
        assert compat_defaults[CONF_BASE_URL] == "", compat_defaults
        assert compat_defaults[CONF_MODEL] == "", compat_defaults
        assert compat_defaults[CONF_API_KEY] == "", compat_defaults

        # Provider switch with a new key: accepted, scan profile kept.
        flow, captured = make_flow(stored())
        await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: OTHER,
                CONF_API_KEY: "other-key",
                CONF_MODEL: "m",
                CONF_BASE_URL: "https://other.example.test/v1",
            }
        )
        data = captured["data"]
        assert data[CONF_PROVIDER] == OTHER, data
        assert data[CONF_API_KEY] == "other-key", data
        assert data[CONF_SCAN_MODEL] == "scan-model", data

    # Same provider, empty key, CHANGED base_url: stored key must not be reused.
    with patch.object(config_flow, "_async_validate", fake_validate):
        count = len(validated)
        flow, captured = make_flow(stored())
        result = await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: MAIN,
                CONF_API_KEY: "",
                CONF_MODEL: "m",
                CONF_BASE_URL: "https://evil.example.test/v1",
            }
        )
        assert result["type"] == "form", result
        assert result["errors"] == {"base": "invalid_auth"}, result
        assert not captured and len(validated) == count

        # Cosmetic URL difference (trailing slash) still counts as unchanged.
        flow, captured = make_flow(stored())
        await flow.async_step_reconfigure(
            {
                CONF_PROVIDER: MAIN,
                CONF_API_KEY: "",
                CONF_MODEL: "m",
                CONF_BASE_URL: "https://main.example.test/v1/",
            }
        )
        assert captured["data"][CONF_API_KEY] == "main-secret", captured

    # A running advisor operation blocks reconfigure and the options flow:
    # saving reloads the entry and would orphan the operation.
    lock = asyncio.Lock()
    await lock.acquire()
    flow, captured = make_flow(stored())
    flow.hass = SimpleNamespace(data={DOMAIN: SimpleNamespace(operation_lock=lock)})
    result = await flow.async_step_reconfigure({CONF_PROVIDER: MAIN})
    assert result["type"] == "abort" and result["reason"] == "advisor_busy", result
    assert not captured, captured
    options = config_flow.HaosAIOptionsFlow(SimpleNamespace(options={}))
    options.hass = flow.hass
    result = await options.async_step_init({"scan_depth": "standard"})
    assert result["type"] == "abort" and result["reason"] == "advisor_busy", result

    # Validation awaits; a new operation starting in that gap must prevent reload.
    flow, captured = make_flow(stored())
    lock = asyncio.Lock()
    flow.hass.data[DOMAIN] = SimpleNamespace(operation_lock=lock)

    async def become_busy(_hass: Any, _data: Any) -> None:
        await lock.acquire()

    with patch.object(config_flow, "_async_validate", become_busy):
        result = await flow.async_step_reconfigure(stored())
    assert result["reason"] == "advisor_busy", result
    assert not captured
    lock.release()
    print("Reconfigure smoke test OK")


asyncio.run(main())
