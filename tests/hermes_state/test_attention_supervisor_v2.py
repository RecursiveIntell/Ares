"""Unknown-time review and cursor advancement share a real transaction."""

import pytest

from ares_runtime.attention import OccurrenceTimeV2, ProviderEventV2, WatchState
from ares_runtime.attention.event_records import PageRequestV2
from ares_runtime.attention.records import WorkItemState
from ares_runtime.attention.wake import WakeDisposition
from hermes_state import SessionDB
from hermes_state_attention import REVIEW_PREFIX, AttentionStoreError

from test_attention_supervisor import SCOPE, add_watch, event, page


def request_v2(time=None, *, recorded_at=6000):
    p = page()
    e = event()
    occurrence = (
        OccurrenceTimeV2.unknown() if time is None else OccurrenceTimeV2.known(time)
    )
    return PageRequestV2(
        p.scope,
        p.page_id,
        p.expected_cursor_revision,
        p.next_cursor_token,
        p.coverage,
        (ProviderEventV2(e.identity, e.event_type, occurrence, e.facts),),
        recorded_at,
    )


@pytest.mark.parametrize("state", ["expired", "paused", "cancelled-parent"])
def test_unknown_time_keeps_retained_watch_visible_as_stale(tmp_path, state):
    path = tmp_path / "state.db"
    db = SessionDB(db_path=path)
    try:
        add_watch(db)
        now = 6000 if state == "expired" else 2000
        if state == "paused":
            db.transition_watch(
                "watch-1", WatchState.PAUSED, expected_revision=1, now_ms=1500
            )
        elif state == "cancelled-parent":
            db.transition_work_item(
                "goal-1", WorkItemState.CANCELLED, expected_revision=1, now_ms=1500
            )
        p = request_v2(recorded_at=now)
        result, reviews = db.supervise_attention_page_v2(p)
        assert result.current_cursor.revision == 1
        assert len(reviews) == 1
        assert reviews[0].disposition is WakeDisposition.NEEDS_OPERATOR
        assert reviews[0].reason_code == "EVENT_TIME_UNKNOWN"
        assert reviews[0].watch_ids == ()
        assert reviews[0].stale_watch_ids == ("watch-1",)
    finally:
        db.close()
    db = SessionDB(db_path=path)
    try:
        replay, again = db.supervise_attention_page_v2(p)
        assert replay.replayed and again == reviews
        assert replay.current_cursor == result.current_cursor
    finally:
        db.close()


def test_known_time_does_not_use_expired_watch_as_candidate(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        add_watch(db)
        _, reviews = db.supervise_attention_page_v2(request_v2(1000))
        assert reviews == ()
    finally:
        db.close()


def test_v2_review_failure_rolls_back_receipt_witness_and_cursor(tmp_path, monkeypatch):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        add_watch(db)
        insert = db._attention_insert_on_conn

        def refuse_review(conn, key, text, ident):
            if key.startswith(REVIEW_PREFIX):
                raise AttentionStoreError("INJECTED_TEST_FAILURE")
            return insert(conn, key, text, ident)

        p = request_v2()
        monkeypatch.setattr(db, "_attention_insert_on_conn", refuse_review)
        with pytest.raises(AttentionStoreError, match="INJECTED_TEST_FAILURE"):
            db.supervise_attention_page_v2(p)
        assert db.read_cursor(SCOPE) is None
        assert db.read_page_witness(SCOPE, p.page_id) is None
        assert db.list_attention_reviews(SCOPE) == ()
        with pytest.raises(AttentionStoreError, match="EVENT_NOT_FOUND"):
            db.read_event(p.events[0].identity)
    finally:
        db.close()
