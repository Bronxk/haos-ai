"""Local advisor storage behavior tests."""

import pytest

from custom_components.haos_ai.models import (
    ChatMessage,
    Evidence,
    Recommendation,
    RecommendationKind,
)
from custom_components.haos_ai.storage import (
    AdvisorStore,
    default_data,
    normalize_preferences,
)


def _recommendation(title: str, *, kind: RecommendationKind) -> Recommendation:
    return Recommendation(
        title=title,
        summary="Summary",
        rationale="Rationale",
        kind=kind,
        evidence=[Evidence("entity", "sensor.example", "Observed")],
        confidence=0.8,
        impact="medium",
    )


def test_add_suggestions_deduplicates_kind_and_normalized_title() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation(
        "Turn on the hall light", kind=RecommendationKind.AUTOMATION
    )
    repeated = _recommendation(
        "  turn ON  the hall LIGHT ", kind=RecommendationKind.AUTOMATION
    )
    different_kind = _recommendation(
        "Turn on the hall light", kind=RecommendationKind.HYGIENE
    )

    assert store.add_suggestions([first]) == [first]
    assert store.add_suggestions([repeated, different_kind]) == [different_kind]
    assert len(store.data["suggestions"]) == 2
    refreshed = store.get_suggestion(first.id)
    assert refreshed is not None
    assert refreshed["occurrences"] == 2
    assert refreshed["summary"] == repeated.summary


def test_add_suggestions_also_rejects_reused_ids() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("First", kind=RecommendationKind.HYGIENE)
    reused = _recommendation("Second", kind=RecommendationKind.HYGIENE)
    reused.id = first.id

    store.add_suggestions([first])

    assert store.add_suggestions([reused]) == []


def test_dismissal_feedback_is_bounded_and_structured() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    item = _recommendation("Skip this", kind=RecommendationKind.HYGIENE)
    store.add_suggestions([item])

    for index in range(35):
        store.record_dismissal_feedback(
            store.get_suggestion(item.id),  # type: ignore[arg-type]
            f"Not relevant {index}",
        )

    feedback = store.data["preferences"]["dismissal_feedback"]
    assert len(feedback) == 30
    assert feedback[0]["reason"] == "Not relevant 5"
    assert feedback[-1]["title"] == "Skip this"


def test_chat_threads_can_be_listed_renamed_and_deleted() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    store.add_message("thread-a", ChatMessage(role="user", content="Hall lights?"))
    store.add_message("thread-a", ChatMessage(role="assistant", content="I can help."))

    assert store.list_threads()[0]["title"] == "Hall lights?"
    assert store.list_threads()[0]["message_count"] == 2
    assert store.rename_thread("thread-a", "Entry routine")
    assert store.list_threads()[0]["title"] == "Entry routine"
    assert store.delete_thread("thread-a")
    assert store.list_threads() == []


def test_recurring_suggestions_resurface_by_last_seen_time() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    recurring = _recommendation("Recurring", kind=RecommendationKind.HYGIENE)
    newer = _recommendation("Newer", kind=RecommendationKind.HYGIENE)
    recurring.created_at = "2026-01-01T00:00:00+00:00"
    recurring.last_seen_at = recurring.created_at
    newer.created_at = "2026-02-01T00:00:00+00:00"
    newer.last_seen_at = newer.created_at
    store.add_suggestions([recurring, newer])

    repeated = _recommendation("Recurring", kind=RecommendationKind.HYGIENE)
    repeated.created_at = "2026-03-01T00:00:00+00:00"
    store.add_suggestions([repeated])

    assert store.list_suggestions()[0]["id"] == recurring.id


def test_preferences_are_bounded_and_preserve_pasted_entity_ids() -> None:
    preferences = normalize_preferences(
        {
            "goals": ["automation_cleanup"],
            "ignored_entities": [
                "sensor.available",
                "binary_sensor.temporarily_missing",
                "sensor.available",
            ],
            "advisor_mode": "unexpected",
            "scan_depth": "thorough",
            "automation_complexity": "advanced",
            "quiet_hours": {"start": "22:00", "end": "07:00"},
        }
    )

    assert preferences["ignored_entities"] == [
        "sensor.available",
        "binary_sensor.temporarily_missing",
    ]
    assert preferences["advisor_mode"] == "balanced"
    assert preferences["scan_depth"] == "thorough"
    assert preferences["automation_complexity"] == "advanced"
    assert preferences["quiet_hours"] == {"start": "22:00", "end": "07:00"}


def test_change_permissions_are_off_by_default_and_bounded() -> None:
    defaults = normalize_preferences({})
    enabled = normalize_preferences(
        {
            "advisor_mode": "automation_hell",
            "change_permissions": {
                "create_automations": True,
                "remove_devices": True,
                "unknown_future_permission": True,
            },
        }
    )

    assert not any(defaults["change_permissions"].values())
    assert enabled["advisor_mode"] == "automation_hell"
    assert enabled["change_permissions"] == {
        "create_automations": True,
        "update_automations": False,
        "remove_entities": False,
        "remove_devices": True,
    }


def test_change_permissions_need_a_real_boolean() -> None:
    truthy_strings = normalize_preferences(
        {
            "change_permissions": {
                "create_automations": "true",
                "update_automations": 1,
                "remove_entities": "false",
                "remove_devices": "false",
            }
        }
    )

    assert not any(truthy_strings["change_permissions"].values())


def test_clear_suggestions_can_target_one_view() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("New", kind=RecommendationKind.HYGIENE)
    saved = _recommendation("Saved", kind=RecommendationKind.HYGIENE)
    saved.status = "saved"  # type: ignore[assignment]
    store.add_suggestions([first, saved])

    assert store.clear_suggestions("new") == 1
    assert [item["title"] for item in store.data["suggestions"]] == ["Saved"]


def test_migrate_applied_markers_backfills_legacy_suggestions() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    store.data["suggestions"] = [
        {"id": "ledger", "status": "saved"},
        {"id": "bookmark", "status": "saved"},
        {"id": "fresh", "status": "new"},
        {
            "id": "marked",
            "status": "saved",
            "applied_at": "T",
            "applied_change_id": "c",
        },
    ]
    store.data["applied_changes"] = [
        {
            "id": "chg-1",
            "suggestion_id": "ledger",
            "applied_at": "2026-01-01T00:00:00+00:00",
        }
    ]
    store._migrate_applied_markers()
    store._migrate_applied_markers()  # idempotent
    by_id = {item["id"]: item for item in store.data["suggestions"]}
    assert by_id["ledger"]["applied_change_id"] == "chg-1"
    assert by_id["ledger"]["applied_at"] == "2026-01-01T00:00:00+00:00"
    assert by_id["bookmark"]["applied_change_id"] == "legacy-unknown"
    assert not by_id["bookmark"].get("applied_at")
    assert not by_id["fresh"].get("applied_change_id")
    assert by_id["marked"]["applied_at"] == "T"
    assert by_id["marked"]["applied_change_id"] == "c"


def test_recurrence_never_retargets_automation_or_removal() -> None:
    """Same explanation for two targets must remain two approval identities."""
    from custom_components.haos_ai.models import AutomationProposal, ProposedOperation

    for kind in (RecommendationKind.AUTOMATION, RecommendationKind.HYGIENE):
        store = AdvisorStore.__new__(AdvisorStore)
        store.data = default_data()
        first = _recommendation("Fix this", kind=kind)
        second = _recommendation("Fix this", kind=kind)
        if kind == RecommendationKind.AUTOMATION:
            first.automation = AutomationProposal(config={}, target_id="A")
            second.automation = AutomationProposal(config={}, target_id="B")
        else:
            first.operation = ProposedOperation("remove_entity", "sensor.a", "A")
            second.operation = ProposedOperation("remove_entity", "sensor.b", "B")
        assert store.add_suggestions([first, second]) == [first, second]
        assert len(store.list_suggestions()) == 2
        assert store.get_suggestion(first.id) == first.to_dict()


def test_recurrence_refreshes_action_and_invalidates_reviewed_revision() -> None:
    from custom_components.haos_ai.models import ProposedOperation
    from custom_components.haos_ai.storage import suggestion_revision

    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("Fix this", kind=RecommendationKind.HYGIENE)
    first.operation = ProposedOperation(
        "remove_device", "device-a", "Old label", "entry"
    )
    store.add_suggestions([first])
    before = suggestion_revision(store.get_suggestion(first.id))
    repeated = _recommendation("Fix this", kind=RecommendationKind.HYGIENE)
    repeated.operation = ProposedOperation(
        "remove_device", "device-a", "New label", "entry"
    )
    repeated.evidence = [Evidence("device", "device-a", "New evidence")]
    assert store.add_suggestions([repeated]) == []
    refreshed = store.get_suggestion(first.id)
    assert refreshed["operation"]["label"] == "New label"
    assert refreshed["evidence"][0]["observation"] == "New evidence"
    assert suggestion_revision(refreshed) != before
    # Moving a device to another integration changes removal semantics.
    moved = _recommendation("Fix this", kind=RecommendationKind.HYGIENE)
    moved.operation = ProposedOperation("remove_device", "device-a", "Moved", "entry-2")
    assert store.add_suggestions([moved]) == [moved]


class _MemoryStore:
    """Persist through a JSON round trip, like Home Assistant's Store."""

    def __init__(self, data: dict | None) -> None:
        import json

        self._json = json
        self.raw = None if data is None else json.dumps(data)
        self.saves = 0

    async def async_load(self) -> dict | None:
        return None if self.raw is None else self._json.loads(self.raw)

    async def async_save(self, data: dict) -> None:
        self.saves += 1
        self.raw = self._json.dumps(data)


def _loaded_store(inner: _MemoryStore) -> AdvisorStore:
    import asyncio

    store = AdvisorStore.__new__(AdvisorStore)
    store._store = inner  # type: ignore[assignment]
    store.data = default_data()
    asyncio.run(store.async_load())
    return store


def _legacy_data() -> dict:
    """Persisted data from a version before applied markers existed."""
    data = default_data()
    data["suggestions"] = [
        {"id": "legacy-saved", "status": "saved", "title": "Old"},
        {"id": "fresh", "status": "new", "title": "New one"},
    ]
    return data


def test_applied_marker_backfill_runs_once_and_spares_later_bookmarks() -> None:
    import asyncio

    assert "applied_markers_backfilled" not in default_data()
    inner = _MemoryStore(_legacy_data())
    store = _loaded_store(inner)
    assert store.get_suggestion("legacy-saved")["applied_change_id"] == "legacy-unknown"
    assert store.data["applied_markers_backfilled"] is True

    # The user bookmarks a fresh suggestion; the bookmark path saves the store.
    store.update_suggestion("fresh", "saved")
    asyncio.run(store.async_save())

    # Reload (options change / restart) from the persisted JSON.
    reloaded = _loaded_store(inner)
    fresh = reloaded.get_suggestion("fresh")
    assert fresh["status"] == "saved"
    assert not fresh.get("applied_change_id")
    assert not fresh.get("applied_at")
    # A suggestion already locked as legacy-unknown stays locked.
    assert (
        reloaded.get_suggestion("legacy-saved")["applied_change_id"] == "legacy-unknown"
    )
    assert reloaded.data["applied_markers_backfilled"] is True


def test_fresh_store_never_backfills_its_own_bookmarks() -> None:
    import asyncio

    inner = _MemoryStore(None)
    store = _loaded_store(inner)
    first = _recommendation("Bookmark me", kind=RecommendationKind.AUTOMATION)
    store.add_suggestions([first])
    store.update_suggestion(first.id, "saved")
    asyncio.run(store.async_save())

    reloaded = _loaded_store(inner)
    assert reloaded.get_suggestion(first.id)["status"] == "saved"
    assert not reloaded.get_suggestion(first.id).get("applied_change_id")


def test_backfill_flag_survives_prune_and_save() -> None:
    import asyncio

    inner = _MemoryStore(_legacy_data())
    store = _loaded_store(inner)
    store._prune()
    asyncio.run(store.async_save())
    assert '"applied_markers_backfilled": true' in inner.raw


def test_ledger_markers_still_backfill_after_the_one_time_guess() -> None:
    """A ledger entry is a fact, not a guess: it keeps marking its suggestion."""
    data = default_data()
    data["applied_markers_backfilled"] = True
    data["suggestions"] = [{"id": "s1", "status": "saved", "title": "Applied"}]
    data["applied_changes"] = [
        {
            "id": "chg-9",
            "suggestion_id": "s1",
            "applied_at": "2026-12-01T00:00:00+00:00",
        }
    ]
    store = _loaded_store(_MemoryStore(data))
    assert store.get_suggestion("s1")["applied_change_id"] == "chg-9"
    assert store.get_suggestion("s1")["applied_at"] == "2026-12-01T00:00:00+00:00"


def test_bookkeeping_keeps_the_reviewed_revision() -> None:
    from custom_components.haos_ai.storage import suggestion_revision

    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("Review me", kind=RecommendationKind.AUTOMATION)
    store.add_suggestions([first])
    item = store.get_suggestion(first.id)
    reviewed = suggestion_revision(item)

    store.update_suggestion(first.id, "saved")
    assert suggestion_revision(item) == reviewed
    store.update_suggestion(first.id, "dismissed", "Not now")
    assert suggestion_revision(item) == reviewed
    store.update_suggestion(first.id, "new")
    assert suggestion_revision(item) == reviewed
    item["last_seen_at"] = "2026-12-03T00:00:00+00:00"
    item["occurrences"] = 7
    assert suggestion_revision(item) == reviewed
    assert suggestion_revision({**item, "approval_revision": "x"}) == reviewed


def test_content_changes_still_change_the_revision() -> None:
    from custom_components.haos_ai.storage import suggestion_revision

    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("Review me", kind=RecommendationKind.AUTOMATION)
    store.add_suggestions([first])
    item = store.get_suggestion(first.id)
    reviewed = suggestion_revision(item)
    for key, value in (
        ("summary", "Other"),
        ("rationale", "Other"),
        ("evidence", []),
        ("automation", {"config": {"alias": "x"}}),
        ("operation", {"type": "remove_entity", "target_id": "sensor.x"}),
        ("scan_id", "scan-2"),
        ("confidence", 0.1),
        ("brand_new_field", True),
    ):
        assert suggestion_revision({**item, key: value}) != reviewed, key


def test_recurrence_does_not_merge_into_an_applied_suggestion() -> None:
    from custom_components.haos_ai.models import AutomationProposal

    for marker in (
        {"applied_at": "2026-12-01T00:00:00+00:00", "applied_change_id": "chg-1"},
        {"applied_change_id": "legacy-unknown"},
    ):
        store = AdvisorStore.__new__(AdvisorStore)
        store.data = default_data()
        first = _recommendation("Hall light", kind=RecommendationKind.AUTOMATION)
        first.automation = AutomationProposal(config={"alias": "v1"})
        store.add_suggestions([first])
        applied = store.get_suggestion(first.id)
        applied.update(status="saved", **marker)
        snapshot = dict(applied)

        # Neither refreshed (unapprovable draft) nor re-added (a second
        # approval would create a duplicate automation): dropped.
        recurring = _recommendation("Hall light", kind=RecommendationKind.AUTOMATION)
        recurring.automation = AutomationProposal(config={"alias": "v2"})
        assert store.add_suggestions([recurring]) == []
        assert store.get_suggestion(first.id) == snapshot
        assert store.get_suggestion(recurring.id) is None
        assert len(store.data["suggestions"]) == 1


def test_recurrence_still_refreshes_an_open_twin_of_an_applied_suggestion() -> None:
    from custom_components.haos_ai.models import AutomationProposal

    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    open_one = _recommendation("Hall light", kind=RecommendationKind.AUTOMATION)
    open_one.automation = AutomationProposal(config={"alias": "open"})
    applied_one = _recommendation("Hall light", kind=RecommendationKind.AUTOMATION)
    applied_one.automation = AutomationProposal(config={"alias": "applied"})
    store.data["suggestions"] = [applied_one.to_dict(), open_one.to_dict()]
    store.get_suggestion(applied_one.id).update(applied_change_id="chg-1")
    snapshot = dict(store.get_suggestion(applied_one.id))

    again = _recommendation("Hall light", kind=RecommendationKind.AUTOMATION)
    again.automation = AutomationProposal(config={"alias": "v3"})
    assert store.add_suggestions([again]) == []
    assert store.get_suggestion(applied_one.id) == snapshot
    refreshed = store.get_suggestion(open_one.id)
    assert refreshed["automation"]["config"] == {"alias": "v3"}
    assert refreshed["occurrences"] == 2


def test_recurrence_does_not_merge_into_a_ledger_applied_suggestion() -> None:
    store = AdvisorStore.__new__(AdvisorStore)
    store.data = default_data()
    first = _recommendation("Clean up", kind=RecommendationKind.HYGIENE)
    store.add_suggestions([first])
    store.data["applied_changes"] = [{"id": "chg-1", "suggestion_id": first.id}]
    recurring = _recommendation("Clean up", kind=RecommendationKind.HYGIENE)
    assert store.add_suggestions([recurring]) == []
    assert store.get_suggestion(first.id)["occurrences"] == 1
    assert store.get_suggestion(recurring.id) is None


def test_first_load_persists_the_backfill_flag_immediately() -> None:
    inner = _MemoryStore(_legacy_data())
    _loaded_store(inner)
    assert inner.saves == 1
    assert '"applied_markers_backfilled": true' in inner.raw
    _loaded_store(inner)
    assert inner.saves == 1  # later loads do not rewrite the store
    empty = _MemoryStore(None)
    _loaded_store(empty)
    assert empty.saves == 0  # a fresh install has nothing to persist yet


def test_ws_preferences_update_validates_monthly_token_budget() -> None:
    # websocket_api.py imports Home Assistant, which CI's unit job lacks.
    pytest.importorskip("homeassistant")
    import asyncio
    from types import SimpleNamespace

    from custom_components.haos_ai.const import DOMAIN, MAX_MONTHLY_TOKEN_BUDGET
    from custom_components.haos_ai.runtime import HaosAIRuntime
    from custom_components.haos_ai.websocket_api import ws_preferences_update

    expected_error = (
        "Enter a whole number of tokens between 0 and 100,000,000 (0 = no cap)."
    )

    class FakeConnection:
        def __init__(self) -> None:
            self.user = SimpleNamespace(is_admin=True)
            self.result: tuple[int, dict] | None = None
            self.error: tuple[int, str, str] | None = None
            self.completed = asyncio.Event()

        def send_result(self, msg_id: int, result: dict) -> None:
            self.result = (msg_id, result)
            self.completed.set()

        def send_error(self, msg_id: int, code: str, message: str) -> None:
            self.error = (msg_id, code, message)
            self.completed.set()

    async def exercise() -> None:
        inner = _MemoryStore(None)
        store = AdvisorStore.__new__(AdvisorStore)
        store._store = inner  # type: ignore[assignment]
        store.data = default_data()
        store.data["preferences"]["monthly_token_budget"] = 12345
        runtime = HaosAIRuntime(
            entry=SimpleNamespace(data={}, options={}),
            advisor=SimpleNamespace(),
            store=store,
        )
        hass = SimpleNamespace(
            data={DOMAIN: runtime},
            async_create_background_task=lambda coro, *_a, **_kw: asyncio.create_task(
                coro
            ),
        )

        async def send(msg_id: int, budget: object) -> FakeConnection:
            conn = FakeConnection()
            ws_preferences_update(
                hass,
                conn,
                {
                    "id": msg_id,
                    "type": "haos_ai/preferences/update",
                    "preferences": {"monthly_token_budget": budget},
                },
            )
            await asyncio.wait_for(conn.completed.wait(), timeout=2)
            return conn

        for idx, invalid in enumerate(
            (
                None,
                "",
                "5000",
                True,
                False,
                -1,
                -5,
                1.5,
                float("inf"),
                float("nan"),
                MAX_MONTHLY_TOKEN_BUDGET + 1,
            ),
            start=1,
        ):
            conn = await send(idx, invalid)
            assert conn.result is None, (invalid, conn.result)
            assert conn.error == (idx, "invalid_budget", expected_error), (
                invalid,
                conn.error,
            )
            assert inner.saves == 0
            assert store.data["preferences"]["monthly_token_budget"] == 12345

        for idx, valid in enumerate((0, 5000, MAX_MONTHLY_TOKEN_BUDGET), start=100):
            conn = await send(idx, valid)
            assert conn.error is None, (valid, conn.error)
            assert conn.result is not None
            assert conn.result[1]["monthly_token_budget"] == valid
            assert store.data["preferences"]["monthly_token_budget"] == valid
        assert inner.saves == 3

    asyncio.run(exercise())
