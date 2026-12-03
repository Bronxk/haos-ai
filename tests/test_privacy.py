"""Privacy boundary tests."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.haos_ai.privacy import (
    exclude_ignored_entities,
    redact_text,
    sanitize,
)


def test_sanitize_redacts_nested_secrets_and_location() -> None:
    payload = {
        "entity": {
            "api_key": "secret",
            "latitude": 51.0,
            "attributes": {"friendly_name": "Phone"},
        },
        "url": "https://alice:password@example.test/path",
        "authorization": "Bearer abc",
    }

    cleaned, paths = sanitize(payload)

    assert cleaned["entity"]["api_key"] == "[REDACTED]"
    assert cleaned["entity"]["latitude"] == "[REDACTED]"
    assert cleaned["url"] == "https://[REDACTED]@example.test/path"
    assert cleaned["authorization"] == "[REDACTED]"
    assert "entity.api_key" in paths
    assert "entity.latitude" in paths


def test_exact_location_can_be_explicitly_allowed() -> None:
    cleaned, paths = sanitize(
        {"latitude": 51.1, "longitude": 7.2, "gps_accuracy": 12},
        include_exact_location=True,
    )

    assert cleaned == {"latitude": 51.1, "longitude": 7.2, "gps_accuracy": 12}
    assert paths == []


def test_free_text_bearer_tokens_are_removed() -> None:
    cleaned, changed = redact_text("Authorization: Bearer abc.DEF-123")
    assert cleaned == "Authorization: Bearer [REDACTED]"
    assert changed is True


def test_webhook_and_sensitive_query_values_are_removed() -> None:
    value = "Call https://ha.example/api/webhook/very-secret?token=abc&view=compact"
    cleaned, changed = redact_text(value)
    assert changed is True
    assert "very-secret" not in cleaned
    assert "token=%5BREDACTED%5D" in cleaned
    assert "view=compact" in cleaned


def test_secret_assignments_and_url_fragments_are_removed() -> None:
    value = (
        "api_key=sk-test-canary password:correct-horse "
        "https://ha.example/API/WEBHOOK/path-canary#token=fragment-canary"
    )

    cleaned, changed = redact_text(value)

    assert changed is True
    assert "sk-test-canary" not in cleaned
    assert "correct-horse" not in cleaned
    assert "path-canary" not in cleaned
    assert "fragment-canary" not in cleaned
    assert cleaned.count("[REDACTED]") == 3
    assert "token=%5BREDACTED%5D" in cleaned


def test_canaries_are_removed_from_nested_free_text() -> None:
    payload = {
        "friendly_name": "Authorization: Bearer bearer-canary",
        "notes": [
            "secret=plain-canary",
            "https://user:url-canary@example.test/path",
        ],
    }

    cleaned, paths = sanitize(payload)
    serialized = str(cleaned)

    for canary in ("bearer-canary", "plain-canary", "url-canary"):
        assert canary not in serialized
    assert paths == ["friendly_name", "notes[0]", "notes[1]"]


def test_location_metadata_is_redacted_by_default() -> None:
    cleaned, paths = sanitize({"gps_accuracy": 8, "location": "51.0,7.0"})
    assert cleaned == {
        "gps_accuracy": "[REDACTED]",
        "location": "[REDACTED]",
    }
    assert paths == ["gps_accuracy", "location"]


def test_payload_is_bounded() -> None:
    cleaned, paths = sanitize({"items": list(range(210))}, max_items=10)
    assert len(cleaned["items"]) == 10
    assert "items[truncated]" in paths


def test_ignored_entities_are_removed_from_nested_context() -> None:
    cleaned = exclude_ignored_entities(
        {
            "results": [
                {"entity_id": "light.keep", "state": "on"},
                {"entity_id": "light.ignore", "state": "off"},
            ],
            "candidate_ids": ["light.keep", "light.ignore"],
        },
        {"light.ignore"},
    )

    assert cleaned == {
        "results": [{"entity_id": "light.keep", "state": "on"}],
        "candidate_ids": ["light.keep"],
    }


def test_address_and_gps_attributes_follow_exact_location_setting() -> None:
    payload = {
        "thoroughfare": "Example Street",
        "postal_code": "10115",
        "locality": "Berlin",
        "sub_locality": "Mitte",
        "street": "Example Street 12",
        "administrative_area": "Berlin",
        "country": "Germany",
        "iso_country_code": "DE",
        "gps_position": [52.5, 13.4],
        "friendly_name": "Phone geocoded location",
        "source_type": "gps",
        "unit_of_measurement": "C",
    }
    cleaned, paths = sanitize(payload)
    for key in payload:
        if key in {"friendly_name", "source_type", "unit_of_measurement"}:
            assert cleaned[key] == payload[key], key
        else:
            assert cleaned[key] == "[REDACTED]", key
            assert key in paths
    kept, kept_paths = sanitize(payload, include_exact_location=True)
    assert kept == payload
    assert kept_paths == []


def test_title_case_and_extra_address_keys_are_redacted() -> None:
    payload = {
        "Sub Thoroughfare": "12",
        "Postal Code": "10115",
        "ISO Country Code": "DE",
        "Areas Of Interest": ["Cafe"],
        "Name": "Example Street 12",
        "feature_name": "12",
        "premises": "Block A",
        "origin": "52.5,13.4",
        "destination": "Example Street 12, Berlin",
        "unit_of_measurement": "C",
    }
    cleaned, _ = sanitize(payload)
    for key in payload:
        if key in {"Name", "unit_of_measurement"}:
            # Plain "name" is never redacted by the generic key filter.
            assert cleaned[key] == payload[key], key
        else:
            assert cleaned[key] == "[REDACTED]", key
    kept, _ = sanitize(payload, include_exact_location=True)
    assert kept == payload


def test_embedded_ignored_ids_keep_public_prefixes() -> None:
    payload = {
        "template": "{{ is_state('light.private', 'on') }}",
        "attribute_template": "{{ states.light.private.state }}",
        "targets": "light.private, light.public",
        "description": "Use area private-area and label private-label.",
        "public_template": "{{ is_state('light.private_extra', 'on') }}",
        "public_id": "light.private_extra",
        "public_description": "private-area_extra private-label_extra",
        "key containing light.private": "hidden field",
        "rows": [{"entity_id": "light.private", "state": "on"}],
    }
    cleaned = exclude_ignored_entities(
        payload, {"light.private", "private-area", "private-label"}
    )
    assert cleaned["template"] == "{{ is_state('[IGNORED]', 'on') }}"
    assert cleaned["attribute_template"] == "{{ states.[IGNORED].state }}"
    assert cleaned["targets"] == "[IGNORED], light.public"
    assert cleaned["description"] == "Use area [IGNORED] and label [IGNORED]."
    assert cleaned["public_template"] == payload["public_template"]
    assert cleaned["public_id"] == "light.private_extra"
    assert cleaned["public_description"] == payload["public_description"]
    assert "key containing light.private" not in cleaned
    assert cleaned["rows"] == []


def test_tracker_address_and_coordinates_follow_exact_location() -> None:
    payload = {
        "address": "Hauptstr. 5, 10115 Berlin",
        "lat": 52.52,
        "lon": 13.4,
        "lng": 13.4,
        "coordinates": [52.5, 13.4],
        "country_code": "DE",
        "source_type": "gps",
    }
    cleaned, paths = sanitize(payload, include_exact_location=False)
    for key in ("address", "lat", "lon", "lng", "coordinates", "country_code"):
        assert cleaned[key] == "[REDACTED]", key
        assert key in paths
    assert cleaned["source_type"] == "gps"
    assert "source_type" not in paths

    kept, kept_paths = sanitize(payload, include_exact_location=True)
    assert kept == payload
    assert kept_paths == []


def test_relative_proxy_urls_redact_sensitive_query_params() -> None:
    media_url = "/api/media_player_proxy/media_player.living?token=deadbeef&cache=1"
    cleaned_media, changed_media = redact_text(media_url)
    assert changed_media is True
    assert cleaned_media == (
        "/api/media_player_proxy/media_player.living?token=[REDACTED]&cache=1"
    )
    assert "deadbeef" not in cleaned_media

    image_url = "/api/image_proxy/image.doorbell?token=s3cr3t"
    cleaned_image, changed_image = redact_text(image_url)
    assert changed_image is True
    assert cleaned_image == "/api/image_proxy/image.doorbell?token=[REDACTED]"
    assert "s3cr3t" not in cleaned_image

    absolute_url = "https://ha.example/api/webhook/very-secret?token=abc&view=compact"
    cleaned_abs, changed_abs = redact_text(absolute_url)
    assert changed_abs is True
    assert "very-secret" not in cleaned_abs
    assert "abc" not in cleaned_abs
    assert "token=%5BREDACTED%5D" in cleaned_abs
    assert "view=compact" in cleaned_abs


def test_scan_baseline_withholds_ignored_ids_from_preferences() -> None:
    # advisor.py imports Home Assistant; CI's unit job has none, and
    # qa/context_smoke.py runs this contract against real HA there.
    pytest.importorskip("homeassistant")
    from custom_components.haos_ai.advisor import Advisor

    prefs = {
        "ignored_entities": ["person.anna"],
        "ignored_areas": ["schlafzimmer_anna"],
        "ignored_labels": ["private_label"],
        "ignored_categories": ["hygiene"],
        "goals": ["energy"],
        "dismissal_feedback": [
            "Ignore person.anna in schlafzimmer_anna (private_label)"
        ],
    }

    class FakeContext:
        include_exact_location = False

        def set_exclusions(self, preferences: dict[str, Any]) -> set[str]:
            return (
                set(preferences.get("ignored_entities", []))
                | set(preferences.get("ignored_areas", []))
                | set(preferences.get("ignored_labels", []))
            )

        async def async_baseline_preview(self) -> dict[str, Any]:
            return {"payload": {"home_summary": {}}, "redactions": []}

    store = SimpleNamespace(
        data={"preferences": prefs},
        list_applied_changes=lambda: [],
    )
    advisor = Advisor(
        None,  # type: ignore[arg-type]
        SimpleNamespace(model="m"),  # type: ignore[arg-type]
        store,  # type: ignore[arg-type]
        FakeContext(),  # type: ignore[arg-type]
        "openai",
    )

    baseline = asyncio.run(advisor._async_scan_baseline())
    serialized = json.dumps(baseline["payload"])
    for leaked in ("person.anna", "schlafzimmer_anna", "private_label"):
        assert leaked not in serialized, leaked
    assert baseline["payload"]["preferences"]["ignored_categories"] == ["hygiene"]
    assert baseline["payload"]["preferences"]["goals"]


def test_secret_assignments_are_withheld_whole_including_ampersands() -> None:
    for text, secret in (
        ("password: p&ssw0rd!", "ssw0rd"),
        ("pin=12&34", "34"),
        ("api_key=abc&def", "def"),
    ):
        cleaned, changed = redact_text(text)
        assert changed is True
        assert secret not in cleaned, cleaned


def test_fragment_and_matrix_params_are_redacted() -> None:
    cleaned, changed = redact_text("/auth/callback#code=abc123&state=public")
    assert changed is True
    assert "abc123" not in cleaned
    assert "state=public" in cleaned
    cleaned, changed = redact_text("/x;token=s3cr3t")
    assert changed is True
    assert "s3cr3t" not in cleaned


def test_drafts_with_privacy_placeholders_never_validate() -> None:
    from custom_components.haos_ai.automation_validation import (
        PLACEHOLDER_ERROR,
        async_validate_automation,
    )

    for marker in ("[REDACTED]", "[IGNORED]", "%5BREDACTED%5D"):
        result = asyncio.run(
            async_validate_automation(
                None,
                {
                    "alias": "Echo",
                    "triggers": [{"trigger": "state", "entity_id": marker}],
                    "actions": [],
                },
            )
        )
        assert result.valid is False
        assert result.errors == {"privacy_placeholder": PLACEHOLDER_ERROR}
    blueprint = asyncio.run(
        async_validate_automation(
            None,
            {"use_blueprint": {"path": "x.yaml", "input": {"url": "?k=[REDACTED]"}}},
        )
    )
    assert blueprint.errors == {"privacy_placeholder": PLACEHOLDER_ERROR}
