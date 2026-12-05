"""Synthetic Gmail observation with supervised expiry; no live provider."""

import pytest

from ares_runtime.attention import EventCoverageState
from ares_runtime.attention.event_records import PageRequestV1, StreamScopeV1
from ares_runtime.attention.wake import WakeDisposition
from hermes_state import SessionDB
from plugins.attention_gmail.history import GmailHistoryError
from plugins.attention_gmail.observe import observe_history
from plugins.attention_gmail.pagination import GmailAuthRevoked, GmailCursorExpired


@pytest.fixture
def db(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


def seeded(db):
    scope = StreamScopeV1("gmail", "synthetic-account", "inbox")
    page = PageRequestV1(
        scope=scope,
        page_id="seed",
        expected_cursor_revision=0,
        next_cursor_token="100",
        coverage=EventCoverageState.COMPLETE,
        events=(),
        recorded_at_ms=100,
    )
    result, _ = db.supervise_attention_page(page)
    return scope, result.current_cursor


def test_gmail_poll_time_cannot_stand_in_for_occurrence_time():
    """The same source identity would conflict on a later poll-time replay."""
    from ares_runtime.attention import (
        MatchDisposition,
        ProviderEventV1,
        SourceIdentityV1,
    )
    from ares_runtime.attention.matcher import replay_events

    identity = SourceIdentityV1("gmail", "synthetic-account", "message", "m1", "105")
    first = ProviderEventV1(identity, "message_added", 200, ())
    retried = ProviderEventV1(identity, "message_added", 300, ())
    result = replay_events(
        (first, retried), (), evaluated_at_ms=300, coverage=EventCoverageState.COMPLETE
    )
    assert result.decisions[0].disposition is MatchDisposition.IDENTITY_CONFLICT
    assert result.decisions[0].reason_code == "SAME_IDENTITY_DIFFERENT_PAYLOAD"


def test_success_yields_unadmitted_candidate_and_does_not_advance_cursor(db):
    scope, old = seeded(db)
    calls = []

    def fake(account, anchor, token):
        calls.append((account, anchor, token))
        return {
            "historyId": "110",
            "history": [{"id": "105", "messagesAdded": [{"message": {"id": "m1"}}]}],
        }

    result = observe_history(
        db,
        scope,
        old,
        fake,
        max_pages=3,
        failure_page_id="expiry-1",
        recorded_at_ms=200,
    )
    assert result.status == "requires_event_admission"
    assert result.traversal is not None
    assert result.traversal.candidate_history_id == "110"
    assert calls == [(scope.account_id, "100", None)]
    assert db.read_cursor(scope) == old
    assert db.list_attention_reviews(scope) == ()


def test_expiry_on_second_page_records_gap_and_retains_cursor(db):
    scope, old = seeded(db)

    def fake(_account, _anchor, token):
        if token is None:
            return {"historyId": "105", "nextPageToken": "p2"}
        raise GmailCursorExpired("expired")

    result = observe_history(
        db,
        scope,
        old,
        fake,
        max_pages=3,
        failure_page_id="expiry-2",
        recorded_at_ms=200,
    )
    assert result.status == "cursor_expired"
    assert result.traversal is None
    assert result.reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    assert db.read_cursor(scope).token == "100"
    assert db.read_cursor(scope).coverage is EventCoverageState.CURSOR_EXPIRED


def test_synthetic_tick_commits_typed_gmail_changes_and_review_together(db):
    from ares_runtime.attention import OccurrenceTimeV2, WatchSpecV1, WatchState
    from ares_runtime.attention.records import WatchRecordV1, WorkItemRecordV1
    from plugins.attention_gmail.observe import sync_history_tick

    scope, old = seeded(db)
    db.create_work_item(
        WorkItemRecordV1.create(
            work_item_id="job",
            goal="Review a new message",
            criteria=("new message",),
            now_ms=100,
        )
    )
    db.create_watch(
        WatchRecordV1.create(
            WatchSpecV1(
                "watch",
                "job",
                "gmail",
                scope.account_id,
                "message",
                "message_added",
                (),
                100,
                150,
                WatchState.ACTIVE,
            ),
            now_ms=100,
        ),
        now_ms=100,
    )
    calls = []

    def fake(account, anchor, token):
        calls.append((account, anchor, token))
        if token is None:
            return {
                "historyId": "109",
                "nextPageToken": "p2",
                "history": [
                    {"id": "105", "messagesAdded": [{"message": {"id": "m1"}}]}
                ],
            }
        return {
            "historyId": "110",
            "history": [
                {
                    "id": "105",
                    "labelsAdded": [{"message": {"id": "m1"}, "labelIds": ["INBOX"]}],
                }
            ],
        }

    result = sync_history_tick(
        db,
        scope,
        old,
        fake,
        max_pages=2,
        page_id="tick-1",
        failure_page_id="gap-1",
        recorded_at_ms=200,
    )
    assert result.status == "admitted"
    assert result.admission is not None
    assert db.read_cursor(scope) == result.admission.current_cursor
    assert result.admission.current_cursor.token == "110"
    assert {r.event.event_type for r in result.admission.event_receipts} == {
        "message_added",
        "label_added",
    }
    assert all(
        r.event.occurrence == OccurrenceTimeV2.unknown()
        for r in result.admission.event_receipts
    )
    assert len(result.reviews) == 1
    assert result.reviews[0].reason_code == "EVENT_TIME_UNKNOWN"
    assert result.reviews[0].stale_watch_ids == ("watch",)
    assert db.list_attention_reviews(scope) == result.reviews
    assert calls == [(scope.account_id, "100", None), (scope.account_id, "100", "p2")]


def test_synthetic_tick_mapping_failure_records_gap_without_advancing_mailbox_token(db):
    from plugins.attention_gmail.observe import sync_history_tick

    scope, old = seeded(db)

    def conflicting(_account, _anchor, _token):
        message = {"message": {"id": "m1"}}
        return {
            "historyId": "110",
            "history": [
                {"id": "105", "messagesAdded": [message], "messagesDeleted": [message]}
            ],
        }

    with pytest.raises(GmailHistoryError, match="opposing"):
        sync_history_tick(
            db,
            scope,
            old,
            conflicting,
            max_pages=1,
            page_id="tick-1",
            failure_page_id="gap-1",
            recorded_at_ms=200,
        )
    cursor = db.read_cursor(scope)
    assert cursor is not None and cursor.token == old.token
    assert cursor.coverage is EventCoverageState.UNAVAILABLE
    assert db.read_page_witness(scope, "tick-1") is None
    assert len(db.list_attention_reviews(scope)) == 1


def test_auth_revocation_propagates_and_does_not_assert_complete(db):
    scope, old = seeded(db)

    def fake(_account, _anchor, _token):
        raise GmailAuthRevoked("revoked")

    with pytest.raises(GmailAuthRevoked):
        observe_history(
            db,
            scope,
            old,
            fake,
            max_pages=3,
            failure_page_id="expiry-3",
            recorded_at_ms=200,
        )
    current = db.read_cursor(scope)
    assert current.token == old.token
    assert current.coverage is EventCoverageState.UNAVAILABLE
    reviews = db.list_attention_reviews(scope)
    assert len(reviews) == 1
    assert reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    restarted = SessionDB(db_path=db.db_path)
    try:
        assert restarted.read_cursor(scope) == current
        assert restarted.list_attention_reviews(scope) == reviews
    finally:
        restarted.close()


def test_revocation_after_competing_cursor_advance_does_not_degrade_newer_state(db):
    scope, old = seeded(db)

    def fake(_account, _anchor, _token):
        db.supervise_attention_page(
            PageRequestV1(
                scope=scope,
                page_id="competing-revocation",
                expected_cursor_revision=old.revision,
                next_cursor_token="101",
                coverage=EventCoverageState.COMPLETE,
                events=(),
                recorded_at_ms=150,
            )
        )
        raise GmailAuthRevoked("revoked")

    with pytest.raises(GmailHistoryError, match="stale"):
        observe_history(
            db,
            scope,
            old,
            fake,
            max_pages=3,
            failure_page_id="revocation-race",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope).token == "101"
    assert db.read_cursor(scope).coverage is EventCoverageState.COMPLETE
    assert db.read_page_witness(scope, "revocation-race") is None


def test_one_account_unavailable_does_not_degrade_the_other_account(db):
    account_a, cursor_a = seeded(db)
    account_b = StreamScopeV1("gmail", "synthetic-account-b", "inbox")
    seeded_b, _ = db.supervise_attention_page(
        PageRequestV1(
            scope=account_b,
            page_id="seed",
            expected_cursor_revision=0,
            next_cursor_token="100",
            coverage=EventCoverageState.COMPLETE,
            events=(),
            recorded_at_ms=100,
        )
    )
    cursor_b = seeded_b.current_cursor

    def revoked(_account, _anchor, _token):
        raise GmailAuthRevoked("synthetic revocation")

    with pytest.raises(GmailAuthRevoked):
        observe_history(
            db,
            account_a,
            cursor_a,
            revoked,
            max_pages=2,
            failure_page_id="revoked",
            recorded_at_ms=200,
        )
    assert db.read_cursor(account_a).coverage is EventCoverageState.UNAVAILABLE
    assert db.read_cursor(account_a).token == cursor_a.token
    assert len(db.list_attention_reviews(account_a)) == 1
    assert db.read_cursor(account_b) == cursor_b
    assert db.list_attention_reviews(account_b) == ()
    assert db.read_page_witness(account_b, "revoked") is None


def test_revocation_review_write_failure_does_not_claim_persisted_gap(db, monkeypatch):
    from hermes_state_attention import AttentionStoreError, REVIEW_PREFIX

    scope, old = seeded(db)
    original = db._attention_insert_on_conn

    def fail_review(conn, key, value, ident):
        if key.startswith(REVIEW_PREFIX):
            raise AttentionStoreError("INJECTED_FAILURE")
        return original(conn, key, value, ident)

    def fake(_account, _anchor, _token):
        raise GmailAuthRevoked("revoked")

    monkeypatch.setattr(db, "_attention_insert_on_conn", fail_review)
    with pytest.raises(AttentionStoreError, match="INJECTED_FAILURE"):
        observe_history(
            db,
            scope,
            old,
            fake,
            max_pages=3,
            failure_page_id="revocation-fail",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope) == old
    assert db.read_page_witness(scope, "revocation-fail") is None
    assert db.list_attention_reviews(scope) == ()


@pytest.mark.parametrize(
    "response",
    [
        {"historyId": 123},
        {"historyId": "110", "history": [{"id": "105", "futureChange": []}]},
    ],
)
def test_malformed_source_page_records_gap_and_preserves_error(db, response):
    scope, old = seeded(db)
    with pytest.raises(GmailHistoryError):
        observe_history(
            db,
            scope,
            old,
            lambda *_: response,
            max_pages=2,
            failure_page_id="malformed",
            recorded_at_ms=200,
        )
    cursor = db.read_cursor(scope)
    assert cursor.token == old.token
    assert cursor.coverage is EventCoverageState.UNAVAILABLE
    assert (
        db.list_attention_reviews(scope)[0].disposition
        is WakeDisposition.GAP_RECONCILING
    )


def test_cyclic_page_token_records_gap_not_quiet(db):
    scope, old = seeded(db)
    with pytest.raises(GmailHistoryError, match="repeated page token"):
        observe_history(
            db,
            scope,
            old,
            lambda *_: {"historyId": "110", "nextPageToken": "p"},
            max_pages=3,
            failure_page_id="cyclic",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope).coverage is EventCoverageState.UNAVAILABLE
    assert db.read_cursor(scope).token == old.token


def test_invalid_page_budget_refused_without_source_or_gap(db):
    scope, old = seeded(db)
    calls = []
    with pytest.raises(GmailHistoryError, match="page limit"):
        observe_history(
            db,
            scope,
            old,
            lambda *args: calls.append(args),
            max_pages=0,
            failure_page_id="invalid",
            recorded_at_ms=200,
        )
    assert calls == []
    assert db.read_cursor(scope) == old
    assert db.list_attention_reviews(scope) == ()


def test_partial_history_then_source_failure_never_admits_candidate(db):
    scope, old = seeded(db)
    calls = []

    def fake(account, anchor, token):
        calls.append((account, anchor, token))
        if token is None:
            return {
                "historyId": "105",
                "nextPageToken": "p2",
                "history": [
                    {"id": "105", "messagesAdded": [{"message": {"id": "m1"}}]}
                ],
            }
        raise OSError("synthetic second-page failure")

    with pytest.raises(OSError, match="second-page failure"):
        observe_history(
            db,
            scope,
            old,
            fake,
            max_pages=3,
            failure_page_id="partial-failure",
            recorded_at_ms=200,
        )
    assert calls == [(scope.account_id, "100", None), (scope.account_id, "100", "p2")]
    cursor = db.read_cursor(scope)
    assert cursor.token == old.token
    assert cursor.coverage is EventCoverageState.UNAVAILABLE
    reviews = db.list_attention_reviews(scope)
    assert len(reviews) == 1
    assert reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    assert reviews[0].event_sha256 is None


def test_source_exception_records_generic_gap_and_preserves_exception(db):
    scope, old = seeded(db)

    def broken(_account, _anchor, _token):
        raise OSError("synthetic transport failure")

    with pytest.raises(OSError, match="synthetic transport failure"):
        observe_history(
            db,
            scope,
            old,
            broken,
            max_pages=2,
            failure_page_id="network",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope).coverage is EventCoverageState.UNAVAILABLE
    assert db.read_cursor(scope).token == old.token
    assert (
        db.list_attention_reviews(scope)[0].disposition
        is WakeDisposition.GAP_RECONCILING
    )


def test_retry_from_unavailable_traverses_retained_anchor_and_keeps_gap_review(db):
    from plugins.attention_gmail.observe import sync_history_tick

    scope, old = seeded(db)

    def broken(*_args):
        raise OSError("synthetic transient failure")

    with pytest.raises(OSError, match="synthetic transient failure"):
        observe_history(
            db,
            scope,
            old,
            broken,
            max_pages=2,
            failure_page_id="gap-1",
            recorded_at_ms=200,
        )
    gap = db.read_cursor(scope)
    assert gap is not None and gap.token == "100"
    assert gap.coverage is EventCoverageState.UNAVAILABLE
    gap_reviews = db.list_attention_reviews(scope)
    assert len(gap_reviews) == 1
    assert gap_reviews[0].disposition is WakeDisposition.GAP_RECONCILING

    calls = []

    def restored(account, anchor, token):
        calls.append((account, anchor, token))
        if token is None:
            assert db.read_cursor(scope) == gap
            return {"historyId": "108", "nextPageToken": "next"}
        assert db.read_cursor(scope) == gap
        return {
            "historyId": "110",
            "history": [{"id": "109", "messagesAdded": [{"message": {"id": "m1"}}]}],
        }

    recovered = sync_history_tick(
        db,
        scope,
        gap,
        restored,
        max_pages=2,
        page_id="retry-1",
        failure_page_id="gap-2",
        recorded_at_ms=300,
    )
    assert recovered.admission is not None
    assert len(recovered.admission.event_receipts) == 1
    current = db.read_cursor(scope)
    assert current is not None and current.token == "110"
    assert current.revision == gap.revision + 1
    assert current.coverage is EventCoverageState.COMPLETE
    assert db.list_attention_reviews(scope) == gap_reviews
    assert db.read_page_witness(scope, "gap-2") is None
    assert calls == [(scope.account_id, "100", None), (scope.account_id, "100", "next")]


def test_bound_reader_account_change_mid_traversal_cannot_advance_cursor(db):
    from plugins.attention_gmail.binding import BoundGmailHistoryReader
    from plugins.attention_gmail.observe import sync_history_tick

    scope, old = seeded(db)
    address = "primary@example.test"

    class SwitchedBroker:
        def __init__(self):
            self.profile_reads = 0
            self.history_reads = []

        def get_profile(self, *, user_id):
            assert user_id == "me"
            self.profile_reads += 1
            return {
                "emailAddress": address
                if self.profile_reads == 1
                else "other@example.test"
            }

        def list_history(self, *, user_id, start_history_id, page_token):
            self.history_reads.append((user_id, start_history_id, page_token))
            return {"historyId": "108", "nextPageToken": "next"}

    broker = SwitchedBroker()
    reader = BoundGmailHistoryReader(scope, address, broker)
    with pytest.raises(GmailHistoryError, match="mailbox identity mismatch"):
        sync_history_tick(
            db,
            scope,
            old,
            reader,
            max_pages=2,
            page_id="success",
            failure_page_id="account-gap",
            recorded_at_ms=200,
        )
    assert broker.profile_reads == 2
    assert broker.history_reads == [(address, "100", None)]
    assert db.read_page_witness(scope, "success") is None
    cursor = db.read_cursor(scope)
    assert cursor is not None and cursor.token == old.token
    assert cursor.coverage is EventCoverageState.UNAVAILABLE
    assert (
        db.list_attention_reviews(scope)[0].disposition
        is WakeDisposition.GAP_RECONCILING
    )


def test_expired_anchor_cannot_be_retried_as_partial_sync(db):
    scope, old = seeded(db)

    def expired(*_args):
        raise GmailCursorExpired("expired")

    observe_history(
        db,
        scope,
        old,
        expired,
        max_pages=1,
        failure_page_id="expiry",
        recorded_at_ms=200,
    )
    gap = db.read_cursor(scope)
    assert gap is not None and gap.coverage is EventCoverageState.CURSOR_EXPIRED
    calls = []
    with pytest.raises(GmailHistoryError, match="requires reconciliation"):
        observe_history(
            db,
            scope,
            gap,
            lambda *args: calls.append(args),
            max_pages=1,
            failure_page_id="blocked",
            recorded_at_ms=300,
        )
    assert calls == []
    assert db.read_cursor(scope) == gap
    assert db.read_page_witness(scope, "blocked") is None


def test_invalid_failure_record_arguments_refuse_before_source(db):
    from ares_runtime.attention import AttentionContractError

    scope, old = seeded(db)
    calls = []
    with pytest.raises(AttentionContractError):
        observe_history(
            db,
            scope,
            old,
            lambda *args: calls.append(args),
            max_pages=2,
            failure_page_id="",
            recorded_at_ms=200,
        )
    with pytest.raises(GmailHistoryError, match="time regression"):
        observe_history(
            db,
            scope,
            old,
            lambda *args: calls.append(args),
            max_pages=2,
            failure_page_id="valid",
            recorded_at_ms=99,
        )
    assert calls == []
    assert db.read_cursor(scope) == old
    assert db.list_attention_reviews(scope) == ()


def test_cross_account_mismatch_refuses_before_read(db):
    scope, old = seeded(db)
    calls = []
    other = StreamScopeV1("gmail", "other-account", "inbox")
    with pytest.raises(GmailHistoryError, match="scope"):
        observe_history(
            db,
            other,
            old,
            lambda *args: calls.append(args),
            max_pages=3,
            failure_page_id="expiry-4",
            recorded_at_ms=200,
        )
    assert calls == [] and db.read_cursor(scope) == old


def test_stale_cursor_after_source_read_discards_candidate(db):
    scope, old = seeded(db)

    def fake(_account, _anchor, _token):
        db.supervise_attention_page(
            PageRequestV1(
                scope=scope,
                page_id="competitor",
                expected_cursor_revision=old.revision,
                next_cursor_token="101",
                coverage=EventCoverageState.COMPLETE,
                events=(),
                recorded_at_ms=150,
            )
        )
        return {"historyId": "110"}

    with pytest.raises(GmailHistoryError, match="stale"):
        observe_history(
            db,
            scope,
            old,
            fake,
            max_pages=3,
            failure_page_id="expiry-5",
            recorded_at_ms=200,
        )
    assert db.read_cursor(scope).token == "101"
