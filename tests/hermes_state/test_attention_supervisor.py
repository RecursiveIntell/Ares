"""Verification of cursor/review atomicity, on an actual local SessionDB."""

from dataclasses import replace

import pytest

from ares_runtime.attention import (
    EventCoverageState,
    EventFactV1,
    WatchSpecV1,
    WatchState,
)
from ares_runtime.attention.event_records import PageRequestV1, StreamScopeV1
from ares_runtime.attention.records import (
    WatchRecordV1,
    WorkItemRecordV1,
    WorkItemState,
)
from ares_runtime.attention.wake import WakeDisposition
from hermes_state import SessionDB
from hermes_state_attention import AttentionStoreError, REVIEW_PREFIX

from test_attention_events import event

SCOPE = StreamScopeV1("synthetic", "acct-a", "inbox")


def add_watch(db, suffix="1"):
    item_id = f"goal-{suffix}"
    db.create_work_item(
        WorkItemRecordV1.create(
            work_item_id=item_id,
            goal="Review one result",
            criteria=("label is alpha",),
            now_ms=100,
        )
    )
    db.create_watch(
        WatchRecordV1.create(
            WatchSpecV1(
                watch_id=f"watch-{suffix}",
                expectation_id=item_id,
                provider_id="synthetic",
                account_id="acct-a",
                object_type="message",
                event_type="arrived",
                required_facts=(EventFactV1("label", "alpha"),),
                not_before_ms=100,
                expires_at_ms=5000,
                state=WatchState.ACTIVE,
            ),
            now_ms=100,
        ),
        now_ms=100,
    )


def page(rev=0, events=None, coverage=EventCoverageState.COMPLETE):
    return PageRequestV1(
        scope=SCOPE,
        page_id=f"page-{rev}",
        expected_cursor_revision=rev,
        coverage=coverage,
        events=(event(),) if events is None else tuple(events),
        next_cursor_token=f"cursor-{rev}"
        if coverage is EventCoverageState.COMPLETE
        else None,
        recorded_at_ms=2000 + rev,
    )


@pytest.fixture
def db(tmp_path):
    value = SessionDB(db_path=tmp_path / "state.db")
    try:
        add_watch(value)
        yield value
    finally:
        value.close()


def test_match_commit_reopen_and_duplicate_delivery(tmp_path):
    path = tmp_path / "state.db"
    db = SessionDB(db_path=path)
    add_watch(db)
    first, reviews = db.supervise_attention_page(page())
    assert first.current_cursor.token == "cursor-0"
    assert not first.replayed
    assert len(reviews) == 1
    assert reviews[0].disposition is WakeDisposition.MATCHED
    assert reviews[0].watch_ids == ("watch-1",)
    db.close()
    db = SessionDB(db_path=path)
    try:
        assert db.list_attention_reviews(SCOPE) == reviews
        assert db.list_attention_reviews(SCOPE, after=reviews[0].review_id) == ()
        assert db.list_attention_reviews(replace(SCOPE, stream_id="other")) == ()
        second, duplicates = db.supervise_attention_page(page(1))
        assert second.current_cursor.token == "cursor-1"
        assert duplicates == reviews
        assert db.list_attention_reviews(SCOPE) == reviews
        db.transition_work_item(
            "goal-1", WorkItemState.PAUSED, expected_revision=1, now_ms=3000
        )
        replay, again = db.supervise_attention_page(page())
        assert replay.replayed and again == reviews
        assert replay.current_cursor.token == "cursor-1"
    finally:
        db.close()


def test_quiet_and_gap_never_silently_advances_token(db):
    quiet = page(events=(event(value="beta"),))
    first, reviews = db.supervise_attention_page(quiet)
    assert reviews == db.list_attention_reviews(SCOPE) == ()
    assert db.supervise_attention_page(quiet)[1] == ()
    gap = page(1, events=(), coverage=EventCoverageState.GAP)
    current, reviews = db.supervise_attention_page(gap)
    assert len(reviews) == 1
    assert reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    assert reviews[0].event_sha256 is None
    assert current.current_cursor.token == first.current_cursor.token
    assert db.supervise_attention_page(gap)[1] == reviews
    assert db.list_attention_reviews(SCOPE) == reviews


def test_incomplete_receipt_can_match_on_complete_replay_as_new_page(db):
    _, gap = db.supervise_attention_page(page(coverage=EventCoverageState.UNAVAILABLE))
    _, match = db.supervise_attention_page(page(1))
    assert {r.review_id for r in db.list_attention_reviews(SCOPE)} == {
        gap[0].review_id,
        match[0].review_id,
    }
    assert match[0].watch_ids == ("watch-1",)


def test_ambiguous_match_is_one_mandatory_review(db):
    add_watch(db, "2")
    _, reviews = db.supervise_attention_page(page())
    assert len(reviews) == 1 and reviews[0].disposition is WakeDisposition.AMBIGUOUS
    assert reviews[0].watch_ids == ("watch-1", "watch-2")


def test_write_failure_rolls_back_event_page_and_cursor(db, monkeypatch):
    insert = db._attention_insert_on_conn

    def fail_review(conn, key, text, ident):
        if key.startswith(REVIEW_PREFIX):
            raise AttentionStoreError("INJECTED_TEST_FAILURE")
        return insert(conn, key, text, ident)

    with monkeypatch.context() as patch:
        patch.setattr(db, "_attention_insert_on_conn", fail_review)
        with pytest.raises(AttentionStoreError, match="INJECTED_TEST_FAILURE"):
            db.supervise_attention_page(page())
    assert db.read_cursor(SCOPE) is None
    assert db.read_page_witness(SCOPE, "page-0") is None
    with pytest.raises(AttentionStoreError, match="EVENT_NOT_FOUND"):
        db.read_event(event().identity)
    assert db.list_attention_reviews(SCOPE) == ()
    assert len(db.supervise_attention_page(page())[1]) == 1


def test_legacy_page_and_competing_revision_fail_closed(db):
    db.ingest_event_page(page())
    with pytest.raises(AttentionStoreError, match="PAGE_NOT_SUPERVISED"):
        db.supervise_attention_page(page())
    with pytest.raises(AttentionStoreError, match="STALE_REVISION"):
        db.supervise_attention_page(replace(page(), page_id="other"))
    assert db.list_attention_reviews(SCOPE) == ()


def test_corrupt_review_refuses_replay_and_read(db):
    _, reviews = db.supervise_attention_page(page())
    key = f"{REVIEW_PREFIX}{reviews[0].scope_sha256}:{reviews[0].review_id}"
    db.set_meta(key, "{}")
    with pytest.raises(AttentionStoreError, match="RECORD_INVALID"):
        db.list_attention_reviews(SCOPE)
    with pytest.raises(AttentionStoreError, match="RECORD_INVALID"):
        db.supervise_attention_page(page())


def test_module_tick_and_inbox_across_processes(tmp_path):
    import json
    import subprocess
    import sys

    path = tmp_path / "cli.db"
    owner = SessionDB(db_path=path)
    add_watch(owner)
    owner.close()

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "ares_runtime.attention", "--db", str(path), *args],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )

    req = tmp_path / "page.json"
    req.write_text(json.dumps(page().to_dict()), encoding="utf-8")
    first = cli("tick", "--page", str(req))
    assert first.returncode == 0, first.stderr
    tick = json.loads(first.stdout)
    assert tick["coverage"] == "complete"
    assert tick["current_cursor_revision"] == 1
    assert len(tick["reviews"]) == 1
    assert "cursor-0" not in first.stdout
    result = cli(
        "inbox", "--provider", "synthetic", "--account", "acct-a", "--stream", "inbox"
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["reviews"] == tick["reviews"]
    replayed = cli("tick", "--page", str(req))
    assert replayed.returncode == 0, replayed.stderr
    assert json.loads(replayed.stdout)["replayed"] is True
    req.write_text("[", encoding="utf-8")
    refused = cli("tick", "--page", str(req))
    assert refused.returncode == 2
    assert "INVALID_PAGE_JSON" in refused.stderr


def test_concurrent_same_page_is_cold_replay_not_second_review(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / "race.db"
    owner = SessionDB(db_path=path)
    add_watch(owner)
    other = SessionDB(db_path=path)
    barrier = Barrier(2)

    def apply(db):
        barrier.wait(timeout=10)
        return db.supervise_attention_page(page())

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(apply, owner)
            right = pool.submit(apply, other)
            first, second = left.result(timeout=15), right.result(timeout=15)
        assert sorted([first[0].replayed, second[0].replayed]) == [False, True]
        assert first[1] == second[1] == owner.list_attention_reviews(SCOPE)
        assert owner.read_cursor(SCOPE).revision == 1
    finally:
        other.close()
        owner.close()
