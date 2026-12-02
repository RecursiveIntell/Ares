"""Offline durable event/page/cursor contracts against real SessionDB."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import hermes_state_attention
from ares_runtime.attention import (
    AttentionContractError,
    EventCoverageState,
    EventFactV1,
    ProviderEventV1,
    SourceIdentityV1,
)
from ares_runtime.attention.event_records import (
    EventReceiptV1,
    PageRequestV1,
    PageWitnessV1,
    StreamScopeV1,
    attention_event_identity_digest,
    opaque_cursor_token_digest,
)
from hermes_state import SessionDB
from hermes_state_attention import (
    AttentionStoreError,
    attention_cursor_key,
    attention_event_key,
    attention_page_key,
)

T0 = 1_000
T1 = 2_000


def scope(provider="synthetic", account="acct-a", stream="inbox"):
    return StreamScopeV1(provider_id=provider, account_id=account, stream_id=stream)


def event(
    *,
    provider="synthetic",
    account="acct-a",
    remote_id="msg-1",
    revision="r1",
    event_type="arrived",
    value="alpha",
    occurred_at_ms=T0,
):
    return ProviderEventV1(
        identity=SourceIdentityV1(
            provider_id=provider,
            account_id=account,
            object_type="message",
            remote_id=remote_id,
            revision=revision,
        ),
        event_type=event_type,
        occurred_at_ms=occurred_at_ms,
        facts=(EventFactV1("label", value),),
    )


def page(
    *,
    scope_value=None,
    page_id="page-1",
    expected_cursor_revision=0,
    next_cursor_token: str | None = "cursor-1",
    coverage=EventCoverageState.COMPLETE,
    events=None,
    recorded_at_ms=T0,
):
    return PageRequestV1(
        scope=scope_value or scope(),
        page_id=page_id,
        expected_cursor_revision=expected_cursor_revision,
        next_cursor_token=next_cursor_token,
        coverage=coverage,
        events=tuple(events if events is not None else (event(),)),
        recorded_at_ms=recorded_at_ms,
    )


@pytest.fixture
def db(tmp_path):
    value = SessionDB(db_path=tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def store_error_code(call):
    with pytest.raises(AttentionStoreError) as caught:
        call()
    return caught.value.code


def test_event_receipt_has_strict_canonical_round_trip_and_digest():
    source = event()
    receipt = EventReceiptV1.create(source, recorded_at_ms=T0)

    assert EventReceiptV1.parse(receipt.to_dict()) == receipt
    assert receipt.event == source
    assert len(receipt.content_sha256) == 64
    assert receipt.identity_sha256 == attention_event_identity_digest(source.identity)

    tampered = receipt.to_dict()
    tampered["content_sha256"] = "0" * 64
    with pytest.raises(AttentionContractError, match="DIGEST_MISMATCH"):
        EventReceiptV1.parse(tampered)


def test_page_request_rejects_scope_mismatch_and_cursor_advance_on_incomplete_coverage():
    with pytest.raises(AttentionContractError, match="EVENT_SCOPE_MISMATCH"):
        page(scope_value=scope(account="acct-b"), events=(event(),))

    with pytest.raises(
        AttentionContractError, match="INCOMPLETE_COVERAGE_CURSOR_ADVANCE"
    ):
        page(coverage=EventCoverageState.GAP, next_cursor_token="must-not-advance")


def test_page_ingest_persists_receipt_witness_and_cursor_atomically(db):
    request = page()

    result = db.ingest_event_page(request)

    assert result.replayed is False
    assert result.current_cursor.revision == 1
    assert result.current_cursor.scope == request.scope
    assert result.current_cursor.token == "cursor-1"
    assert result.current_cursor.coverage is EventCoverageState.COMPLETE
    assert result.page_witness.expected_cursor_revision == 0
    assert result.page_witness.resulting_cursor_revision == 1
    assert result.page_witness.coverage is EventCoverageState.COMPLETE
    assert result.page_witness.resulting_cursor_token_sha256
    assert len(result.event_receipts) == 1
    assert db.read_event(request.events[0].identity) == result.event_receipts[0]
    assert db.read_cursor(request.scope) == result.current_cursor
    assert db.read_page_witness(request.scope, request.page_id) == result.page_witness


def test_identical_page_replay_is_idempotent_and_returns_current_cursor(db):
    request = page()
    first = db.ingest_event_page(request)
    second = db.ingest_event_page(request)

    assert second.replayed is True
    assert second.page_witness == first.page_witness
    assert second.event_receipts == first.event_receipts
    assert second.current_cursor == db.read_cursor(request.scope)
    assert second.current_cursor.revision == 1


def test_replayed_old_page_reports_later_current_cursor_without_rewinding(db):
    first_request = page()
    first = db.ingest_event_page(first_request)
    second_request = page(
        page_id="page-2",
        expected_cursor_revision=1,
        next_cursor_token="cursor-2",
        events=(event(remote_id="msg-2"),),
        recorded_at_ms=T1,
    )
    second = db.ingest_event_page(second_request)

    replay = db.ingest_event_page(first_request)

    assert replay.replayed is True
    assert replay.page_witness == first.page_witness
    assert replay.current_cursor == second.current_cursor
    assert replay.current_cursor.revision == 2
    assert replay.current_cursor.token == "cursor-2"


def test_same_page_id_with_changed_payload_is_a_typed_conflict_without_mutation(db):
    original = page()
    db.ingest_event_page(original)
    changed = page(events=(event(value="changed"),))

    assert (
        store_error_code(lambda: db.ingest_event_page(changed))
        == "PAGE_IDENTITY_CONFLICT"
    )
    assert db.read_cursor(original.scope).revision == 1
    assert db.read_event(original.events[0].identity).event.facts[0].value == "alpha"


def test_duplicate_identical_events_in_one_page_create_one_receipt(db):
    repeated = event()
    result = db.ingest_event_page(page(events=(repeated, repeated)))

    assert len(result.event_receipts) == 1
    assert len(result.page_witness.event_references) == 1
    assert db.read_event(repeated.identity) == result.event_receipts[0]


def test_same_event_identity_with_changed_content_refuses_page_without_cursor_advance(
    db,
):
    first = page()
    db.ingest_event_page(first)
    conflicting = page(
        page_id="page-2",
        expected_cursor_revision=1,
        next_cursor_token="cursor-2",
        events=(event(value="different"),),
        recorded_at_ms=T1,
    )

    assert (
        store_error_code(lambda: db.ingest_event_page(conflicting))
        == "EVENT_IDENTITY_CONFLICT"
    )
    assert db.read_cursor(first.scope).revision == 1
    assert db.read_page_witness(first.scope, "page-2") is None
    assert db.read_event(first.events[0].identity).event.facts[0].value == "alpha"


def test_changed_source_revision_is_a_distinct_immutable_receipt(db):
    first_event = event(revision="r1")
    second_event = event(revision="r2")
    first = db.ingest_event_page(page(events=(first_event,)))
    second = db.ingest_event_page(
        page(
            page_id="page-2",
            expected_cursor_revision=1,
            next_cursor_token="cursor-2",
            events=(second_event,),
            recorded_at_ms=T1,
        )
    )

    assert (
        first.event_receipts[0].identity_sha256
        != second.event_receipts[0].identity_sha256
    )
    assert db.read_event(first_event.identity).event.identity.revision == "r1"
    assert db.read_event(second_event.identity).event.identity.revision == "r2"


def test_stale_cursor_writer_rolls_back_new_receipt_and_page_witness(db):
    first = db.ingest_event_page(page())
    stale_event = event(remote_id="stale-event")
    stale = page(
        page_id="stale-page",
        expected_cursor_revision=0,
        next_cursor_token="stale-cursor",
        events=(stale_event,),
        recorded_at_ms=T1,
    )

    assert first.current_cursor.revision == 1
    assert store_error_code(lambda: db.ingest_event_page(stale)) == "STALE_REVISION"
    assert db.read_cursor(stale.scope) == first.current_cursor
    assert db.read_page_witness(stale.scope, "stale-page") is None
    assert (
        store_error_code(lambda: db.read_event(stale_event.identity))
        == "EVENT_NOT_FOUND"
    )


@pytest.mark.parametrize(
    "coverage",
    [
        EventCoverageState.GAP,
        EventCoverageState.CURSOR_EXPIRED,
        EventCoverageState.UNAVAILABLE,
    ],
)
def test_incomplete_coverage_is_recorded_without_advancing_opaque_token(db, coverage):
    first = db.ingest_event_page(page(next_cursor_token="opaque-token"))
    incomplete = db.ingest_event_page(
        page(
            page_id=f"page-{coverage.value}",
            expected_cursor_revision=1,
            next_cursor_token=None,
            coverage=coverage,
            events=(event(remote_id=f"{coverage.value}-event"),),
            recorded_at_ms=T1,
        )
    )

    assert first.current_cursor.token == "opaque-token"
    assert incomplete.current_cursor.token == "opaque-token"
    assert incomplete.current_cursor.revision == 2
    assert incomplete.current_cursor.coverage is coverage
    assert incomplete.page_witness.coverage is coverage
    assert incomplete.page_witness.prior_cursor_token_sha256 == (
        incomplete.page_witness.resulting_cursor_token_sha256
    )


def test_account_and_stream_scope_have_separate_cursor_keys_and_state(db):
    a = page()
    a_result = db.ingest_event_page(a)
    b_scope = scope(account="acct-b")
    b_event = event(account="acct-b")
    b_result = db.ingest_event_page(
        page(scope_value=b_scope, page_id="page-1", events=(b_event,))
    )
    other_stream_scope = scope(account="acct-a", stream="sent")

    assert attention_cursor_key(a.scope) != attention_cursor_key(b_scope)
    assert attention_cursor_key(a.scope) != attention_cursor_key(other_stream_scope)
    assert a_result.current_cursor.scope == a.scope
    assert b_result.current_cursor.scope == b_scope
    assert db.read_cursor(other_stream_scope) is None
    assert db.read_event(a.events[0].identity) != db.read_event(b_event.identity)


def test_missing_cursor_is_distinct_from_corrupt_cursor(db):
    target = scope()
    assert db.read_cursor(target) is None
    db.set_meta(attention_cursor_key(target), "{not-json")
    assert store_error_code(lambda: db.read_cursor(target)) == "RECORD_INVALID"


def test_corrupt_event_receipt_and_page_witness_are_not_treated_as_absent(db):
    request = page()
    db.ingest_event_page(request)
    event_key = attention_event_key(request.events[0].identity)
    page_key = attention_page_key(request.scope, request.page_id)
    db.set_meta(event_key, "not-json")
    assert (
        store_error_code(lambda: db.read_event(request.events[0].identity))
        == "RECORD_INVALID"
    )
    db.set_meta(page_key, "not-json")
    assert (
        store_error_code(lambda: db.read_page_witness(request.scope, request.page_id))
        == "RECORD_INVALID"
    )


def test_failure_in_cursor_insert_rolls_back_receipts_and_page_witness(db, monkeypatch):
    request = page()
    original_insert = db._attention_insert_on_conn

    def fail_on_cursor(conn, key, text, ident):
        if key.startswith("attention:cursor:"):
            raise AttentionStoreError("INJECTED_FAILURE", "cursor insert")
        original_insert(conn, key, text, ident)

    monkeypatch.setattr(db, "_attention_insert_on_conn", fail_on_cursor)

    assert store_error_code(lambda: db.ingest_event_page(request)) == "INJECTED_FAILURE"
    assert db.read_cursor(request.scope) is None
    assert db.read_page_witness(request.scope, request.page_id) is None
    assert (
        store_error_code(lambda: db.read_event(request.events[0].identity))
        == "EVENT_NOT_FOUND"
    )


def test_failure_during_cursor_cas_rolls_back_new_receipts_and_page(db, monkeypatch):
    first = db.ingest_event_page(page())
    new_event = event(remote_id="rollback-event")
    request = page(
        page_id="page-2",
        expected_cursor_revision=1,
        next_cursor_token="cursor-2",
        events=(new_event,),
        recorded_at_ms=T1,
    )
    original_cas = db._attention_cas_on_conn

    def fail_on_cursor(conn, key, previous, updated):
        if key.startswith("attention:cursor:"):
            raise AttentionStoreError("INJECTED_FAILURE", "cursor CAS")
        original_cas(conn, key, previous, updated)

    monkeypatch.setattr(db, "_attention_cas_on_conn", fail_on_cursor)

    assert store_error_code(lambda: db.ingest_event_page(request)) == "INJECTED_FAILURE"
    assert db.read_cursor(request.scope) == first.current_cursor
    assert db.read_page_witness(request.scope, request.page_id) is None
    assert (
        store_error_code(lambda: db.read_event(new_event.identity)) == "EVENT_NOT_FOUND"
    )


def test_event_receipt_limit_refuses_whole_page_without_cursor_advance(db, monkeypatch):
    monkeypatch.setattr(hermes_state_attention, "MAX_EVENT_RECEIPTS", 1)
    first = db.ingest_event_page(page())
    extra = event(remote_id="over-cap")
    second = page(
        page_id="page-2",
        expected_cursor_revision=1,
        next_cursor_token="cursor-2",
        events=(extra,),
        recorded_at_ms=T1,
    )

    assert store_error_code(lambda: db.ingest_event_page(second)) == "LIMIT_EXCEEDED"
    assert db.read_cursor(first.current_cursor.scope) == first.current_cursor
    assert db.read_page_witness(second.scope, second.page_id) is None
    assert store_error_code(lambda: db.read_event(extra.identity)) == "EVENT_NOT_FOUND"


def test_cursor_limit_refuses_page_without_any_mutation(db, monkeypatch):
    monkeypatch.setattr(hermes_state_attention, "MAX_CURSORS", 0)
    request = page()

    assert store_error_code(lambda: db.ingest_event_page(request)) == "LIMIT_EXCEEDED"
    assert db.read_cursor(request.scope) is None
    assert db.read_page_witness(request.scope, request.page_id) is None
    assert (
        store_error_code(lambda: db.read_event(request.events[0].identity))
        == "EVENT_NOT_FOUND"
    )


def test_page_witness_limit_refuses_page_without_advancing_cursor(db, monkeypatch):
    monkeypatch.setattr(hermes_state_attention, "MAX_PAGE_WITNESSES", 1)
    first = db.ingest_event_page(page())
    next_event = event(remote_id="over-page-cap")
    second = page(
        page_id="page-2",
        expected_cursor_revision=1,
        next_cursor_token="cursor-2",
        events=(next_event,),
        recorded_at_ms=T1,
    )

    assert store_error_code(lambda: db.ingest_event_page(second)) == "LIMIT_EXCEEDED"
    assert db.read_cursor(first.current_cursor.scope) == first.current_cursor
    assert db.read_page_witness(second.scope, second.page_id) is None
    assert (
        store_error_code(lambda: db.read_event(next_event.identity))
        == "EVENT_NOT_FOUND"
    )


def test_two_connections_racing_same_cursor_have_one_winner_in_25_trials(tmp_path):
    trials = 25
    observed_winners = 0
    observed_stale_losers = 0

    for trial in range(trials):
        path = tmp_path / f"race-{trial}.db"
        initializer = SessionDB(db_path=path)
        initializer.close()
        barrier = threading.Barrier(2)

        def worker(suffix):
            connection = SessionDB(db_path=path)
            request = page(
                page_id=f"race-{suffix}",
                expected_cursor_revision=0,
                next_cursor_token=f"cursor-{suffix}",
                events=(event(remote_id=f"race-event-{suffix}"),),
            )
            try:
                barrier.wait(timeout=5)
                return ("ok", connection.ingest_event_page(request))
            except AttentionStoreError as exc:
                return ("error", exc.code)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, ("a", "b")))

        winners = sum(kind == "ok" for kind, _ in results)
        stale_losers = sum(
            kind == "error" and value == "STALE_REVISION" for kind, value in results
        )
        assert (winners, stale_losers) == (1, 1), f"trial {trial}: {results!r}"
        observed_winners += winners
        observed_stale_losers += stale_losers

        verifier = SessionDB(db_path=path)
        try:
            cursor = verifier.read_cursor(scope())
            assert cursor is not None
            assert cursor.revision == 1
            persisted_pages = [
                verifier.read_page_witness(scope(), "race-a"),
                verifier.read_page_witness(scope(), "race-b"),
            ]
            assert sum(witness is not None for witness in persisted_pages) == 1
        finally:
            verifier.close()

    assert (observed_winners, observed_stale_losers) == (trials, trials)


def test_replayed_incomplete_page_exposes_current_cursor_not_page_result(db):
    initial = db.ingest_event_page(page(next_cursor_token="cursor-initial"))
    incomplete_request = page(
        page_id="incomplete-page",
        expected_cursor_revision=1,
        next_cursor_token=None,
        coverage=EventCoverageState.GAP,
        events=(event(remote_id="gap-event"),),
        recorded_at_ms=T1,
    )
    incomplete_result = db.ingest_event_page(incomplete_request)
    later_complete = db.ingest_event_page(
        page(
            page_id="later-complete-page",
            expected_cursor_revision=2,
            next_cursor_token="cursor-later",
            events=(event(remote_id="later-event"),),
            recorded_at_ms=T1,
        )
    )

    replay = db.ingest_event_page(incomplete_request)

    assert initial.current_cursor.revision == 1
    assert incomplete_result.page_witness.resulting_cursor_revision == 2
    assert replay.replayed is True
    assert replay.page_witness == incomplete_result.page_witness
    assert replay.page_witness.coverage is EventCoverageState.GAP
    assert replay.current_cursor.coverage is EventCoverageState.COMPLETE
    assert replay.current_cursor == later_complete.current_cursor
    assert replay.current_cursor.token == "cursor-later"
    assert replay.current_cursor.revision == 3
    assert (
        replay.current_cursor.revision > replay.page_witness.resulting_cursor_revision
    )
    assert replay.page_witness.resulting_cursor_token_sha256 != (
        opaque_cursor_token_digest(replay.current_cursor.token)
    )


def test_page_recorded_at_is_observation_time_not_page_identity(db):
    original = page()
    first = db.ingest_event_page(original)
    replay_with_new_observation_time = db.ingest_event_page(page(recorded_at_ms=T1))

    assert replay_with_new_observation_time.replayed is True
    assert replay_with_new_observation_time.page_witness == first.page_witness
    assert replay_with_new_observation_time.page_witness.recorded_at_ms == T0
    assert replay_with_new_observation_time.current_cursor == first.current_cursor


@pytest.mark.parametrize(
    "token",
    ["", "opaque-🛰️-token", "before\x00after", "終\x00🛰️"],
)
def test_opaque_cursor_token_round_trips_exactly(db, token):
    request = page(next_cursor_token=token)

    result = db.ingest_event_page(request)

    assert result.current_cursor.token == token
    round_tripped_cursor = db.read_cursor(request.scope)
    assert round_tripped_cursor is not None
    round_tripped_token = round_tripped_cursor.token
    assert round_tripped_token == token
    assert round_tripped_token.encode("utf-8") == token.encode("utf-8")
    assert result.page_witness.resulting_cursor_token_sha256


def test_page_witness_rejects_prior_cursor_digest_tampering(db):
    result = db.ingest_event_page(page())
    tampered = result.page_witness.to_dict()
    tampered["prior_cursor_token_sha256"] = "0" * 64

    with pytest.raises(AttentionContractError, match="DIGEST_MISMATCH"):
        PageWitnessV1.parse(tampered)
