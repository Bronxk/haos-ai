"""automations.yaml shape handling: never rewrite a file into a new shape."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

# CI's unit job runs without Home Assistant; qa/automation_apply_smoke.py
# covers the same contract against a real Home Assistant there.
pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components.haos_ai import automation_store  # noqa: E402

SHAPE_ERROR = (
    "automations.yaml is not a list of automations; HAOS AI will not rewrite it. "
    "Convert it to a list first."
)

VALID = {
    "alias": "New",
    "triggers": [{"trigger": "state", "entity_id": "binary_sensor.d", "to": "on"}],
    "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.h"}}],
}

UNSUPPORTED = {
    "single_mapping": (
        "id: user-orig\nalias: User original\ntriggers:\n- trigger: state\n"
        "  entity_id: binary_sensor.x\n  to: 'on'\nactions:\n"
        "- action: light.turn_off\n"
    ),
    "list_with_scalar": "- id: a\n  alias: A\n- just a string\n",
    "scalar": "not a list\n",
    "empty_mapping": "{}\n",
}


class FakeHass:
    """Run executor jobs inline and record reloads."""

    def __init__(self, config_dir: Path) -> None:
        self.config = SimpleNamespace(path=lambda name: str(config_dir / name))
        self.reloads = 0

        async def async_call(*_args: Any, **_kwargs: Any) -> None:
            self.reloads += 1

        self.services = SimpleNamespace(async_call=async_call)

    async def async_add_executor_job(self, target: Any, *args: Any) -> Any:
        return target(*args)


async def _editor(_hass: Any) -> Any:
    return SimpleNamespace(mutation_lock=asyncio.Lock())


def _save(hass: FakeHass, automation_id: str = "new-id") -> tuple[bool, bool]:
    with patch.object(automation_store, "_async_native_editor", _editor):
        return asyncio.run(
            automation_store.async_save_automation(hass, automation_id, VALID)
        )


@pytest.mark.parametrize("name", sorted(UNSUPPORTED))
def test_unsupported_shape_raises_and_leaves_file_untouched(
    tmp_path: Path, name: str
) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text(UNSUPPORTED[name], encoding="utf-8")
    original = path.read_bytes()
    hass = FakeHass(tmp_path)

    with pytest.raises(HomeAssistantError) as read_error:
        automation_store._read(str(path))
    assert str(read_error.value) == SHAPE_ERROR

    with pytest.raises(HomeAssistantError) as save_error:
        _save(hass)
    assert str(save_error.value) == SHAPE_ERROR
    assert path.read_bytes() == original
    assert hass.reloads == 0

    with pytest.raises(HomeAssistantError, match="not a list of automations"):
        asyncio.run(automation_store.async_read_automations(hass))
    with pytest.raises(HomeAssistantError, match="not a list of automations"):
        asyncio.run(automation_store.async_get_automation(hass, "user-orig"))
    assert path.read_bytes() == original


@pytest.mark.parametrize("contents", [None, "", "# only a comment\n", "[]\n"])
def test_missing_or_empty_file_reads_empty_and_create_works(
    tmp_path: Path, contents: str | None
) -> None:
    path = tmp_path / "automations.yaml"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    assert automation_store._read(str(path)) == []

    hass = FakeHass(tmp_path)
    assert _save(hass) == (False, False)
    stored = automation_store._read(str(path))
    assert [item["id"] for item in stored] == ["new-id"]
    assert stored[0]["alias"] == "New"
    assert hass.reloads == 1


def test_list_of_automations_is_kept_and_appended(tmp_path: Path) -> None:
    path = tmp_path / "automations.yaml"
    path.write_text("- id: a\n  alias: A\n- id: b\n  alias: B\n", encoding="utf-8")
    assert [item["id"] for item in automation_store._read(str(path))] == ["a", "b"]

    _save(FakeHass(tmp_path))
    assert [item["id"] for item in automation_store._read(str(path))] == [
        "a",
        "b",
        "new-id",
    ]
