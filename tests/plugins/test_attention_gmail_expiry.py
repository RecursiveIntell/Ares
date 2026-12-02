"""Synthetic expiry bridge tests against draft #301's real SessionDB."""

from dataclasses import replace

import pytest

from ares_runtime.attention import EventCoverageState
from ares_runtime.attention.event_records import PageRequestV1, StreamScopeV1
from ares_runtime.attention.wake import WakeDisposition
from hermes_state import SessionDB
from hermes_state_attention import AttentionStoreError
from plugins.attention_gmail.expiry import record_expired_cursor
from plugins.attention_gmail.history import GmailHistoryError


@pytest.fixture
def db(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


def seed(db, scope):
    result, _ = db.supervise_attention_page(
        PageRequestV1(
            scope=scope,
            page_id="seed",
            expected_cursor_revision=0,
            next_cursor_token="100",
            coverage=EventCoverageState.COMPLETE,
            events=(),
            recorded_at_ms=100,
        )
    )
    return result.current_cursor


def test_expiry_and_review_are_durable_and_replayable(db):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    expected = seed(db, scope)
    first, reviews = record_expired_cursor(
        db, expected, page_id="expired-1", recorded_at_ms=200
    )
    assert first.current_cursor.token == "100"
    assert first.current_cursor.coverage is EventCoverageState.CURSOR_EXPIRED
    assert first.current_cursor.revision == expected.revision + 1
    assert (
        len(reviews) == 1 and reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    )
    second, second_reviews = record_expired_cursor(
        db, expected, page_id="expired-1", recorded_at_ms=200
    )
    assert second.replayed and second_reviews == reviews
    other = SessionDB(db_path=db.db_path)
    try:
        assert other.read_cursor(scope) == first.current_cursor
        assert other.list_attention_reviews(scope) == reviews
    finally:
        other.close()


def test_old_expiry_cannot_degrade_new_cursor(db):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    old = seed(db, scope)
    newer, _ = db.supervise_attention_page(
        PageRequestV1(
            scope=scope,
            page_id="next",
            expected_cursor_revision=old.revision,
            next_cursor_token="101",
            coverage=EventCoverageState.COMPLETE,
            events=(),
            recorded_at_ms=150,
        )
    )
    with pytest.raises(GmailHistoryError, match="stale"):
        record_expired_cursor(db, old, page_id="stale", recorded_at_ms=200)
    assert db.read_cursor(scope) == newer.current_cursor
    assert db.read_page_witness(scope, "stale") is None


def test_wrong_cursor_token_and_provider_are_refused(db):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    current = seed(db, scope)
    with pytest.raises(GmailHistoryError, match="stale"):
        record_expired_cursor(
            db, replace(current, token="999"), page_id="wrong", recorded_at_ms=200
        )
    with pytest.raises(GmailHistoryError, match="scope"):
        record_expired_cursor(
            db,
            replace(
                current, scope=StreamScopeV1("github", "synthetic-account", "inbox")
            ),
            page_id="wrong-provider",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope) == current


def test_replay_refuses_different_prior_token_and_never_rewinds(db):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    old = seed(db, scope)
    first, reviews = record_expired_cursor(
        db, old, page_id="expired-old", recorded_at_ms=200
    )
    with pytest.raises(GmailHistoryError, match="conflicting"):
        record_expired_cursor(
            db, replace(old, token="999"), page_id="expired-old", recorded_at_ms=200
        )
    reconciled, _ = db.supervise_attention_page(
        PageRequestV1(
            scope=scope,
            page_id="reconciled",
            expected_cursor_revision=first.current_cursor.revision,
            next_cursor_token="101",
            coverage=EventCoverageState.COMPLETE,
            events=(),
            recorded_at_ms=300,
        )
    )
    replay, replay_reviews = record_expired_cursor(
        db, old, page_id="expired-old", recorded_at_ms=200
    )
    assert replay.replayed and replay_reviews == reviews
    assert replay.current_cursor == reconciled.current_cursor == db.read_cursor(scope)


def test_review_insertion_failure_rolls_back_expiry(db, monkeypatch):
    from hermes_state_attention import REVIEW_PREFIX

    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    old = seed(db, scope)
    insert = db._attention_insert_on_conn

    def fail_review(conn, key, value, ident):
        if key.startswith(REVIEW_PREFIX):
            raise AttentionStoreError("INJECTED_FAILURE")
        return insert(conn, key, value, ident)

    monkeypatch.setattr(db, "_attention_insert_on_conn", fail_review)
    with pytest.raises(AttentionStoreError, match="INJECTED_FAILURE"):
        record_expired_cursor(db, old, page_id="expiry-failed", recorded_at_ms=200)
    assert db.read_cursor(scope) == old
    assert db.read_page_witness(scope, "expiry-failed") is None
    assert db.list_attention_reviews(scope) == ()


def test_concurrent_advance_wins_over_expiry_observation(db, monkeypatch):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    current = seed(db, scope)
    read = db.read_cursor

    def read_then_advance(requested_scope):
        observed = read(requested_scope)
        db.supervise_attention_page(
            PageRequestV1(
                scope=scope,
                page_id="race-new",
                expected_cursor_revision=current.revision,
                next_cursor_token="101",
                coverage=EventCoverageState.COMPLETE,
                events=(),
                recorded_at_ms=150,
            )
        )
        return observed

    monkeypatch.setattr(db, "read_cursor", read_then_advance)
    with pytest.raises(AttentionStoreError, match="STALE_REVISION"):
        record_expired_cursor(db, current, page_id="race-old", recorded_at_ms=200)
    assert read(scope).token == "101"
    assert db.read_page_witness(scope, "race-old") is None
