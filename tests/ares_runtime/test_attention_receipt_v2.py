"""Offline V2 receipt contracts, not a storage or provider integration."""

import copy

import pytest

from ares_runtime.attention import (
    AttentionContractError,
    EventFactV1,
    OccurrenceTimeV2,
    ProviderEventV1,
    ProviderEventV2,
    SourceIdentityV1,
)
from ares_runtime.attention.event_records import EventReceiptV1


def make_event(occurrence):
    return ProviderEventV2(
        SourceIdentityV1("synthetic", "account-a", "message", "m1", "rev1"),
        "message.added",
        occurrence,
        (EventFactV1("kind", "outreach"),),
    )


@pytest.mark.parametrize(
    "occurrence", [OccurrenceTimeV2.known(123), OccurrenceTimeV2.unknown()]
)
def test_receipt_round_trip_and_observation_time_does_not_change_content(occurrence):
    from ares_runtime.attention.event_records import EventReceiptV2

    first = EventReceiptV2.create(make_event(occurrence), recorded_at_ms=200)
    later = EventReceiptV2.create(make_event(occurrence), recorded_at_ms=300)
    assert EventReceiptV2.parse(first.to_dict()) == first
    assert first.content_sha256 == later.content_sha256
    assert first.identity_sha256 == later.identity_sha256


def test_v1_receipt_and_v2_receipt_reject_each_others_schema():
    from ares_runtime.attention.event_records import EventReceiptV2

    e2 = make_event(OccurrenceTimeV2.known(123))
    e1 = ProviderEventV1(e2.identity, e2.event_type, 123, e2.facts)
    v1 = EventReceiptV1.create(e1, recorded_at_ms=200)
    v2 = EventReceiptV2.create(e2, recorded_at_ms=200)
    assert v1.identity_sha256 == v2.identity_sha256
    assert v1.content_sha256 != v2.content_sha256
    with pytest.raises(AttentionContractError):
        EventReceiptV1.parse(v2.to_dict())
    with pytest.raises(AttentionContractError):
        EventReceiptV2.parse(v1.to_dict())


@pytest.mark.parametrize(
    "bad_occurrence",
    [
        {"kind": "unknown", "timestamp_ms": None},
        {"kind": "unknown", "extra": "x"},
        {"kind": "known", "timestamp_ms": 123, "extra": "x"},
        {"kind": "known", "timestamp_ms": True},
        {"kind": "later"},
    ],
)
def test_rejects_noncanonical_or_invalid_occurrence(bad_occurrence):
    from ares_runtime.attention.event_records import EventReceiptV2

    data = copy.deepcopy(
        EventReceiptV2.create(
            make_event(OccurrenceTimeV2.unknown()), recorded_at_ms=200
        ).to_dict()
    )
    data["event"]["occurrence"] = bad_occurrence
    with pytest.raises(AttentionContractError):
        EventReceiptV2.parse(data)


def test_rejects_reordered_receipt_facts_even_if_digest_matches_normalized_value():
    from ares_runtime.attention.event_records import EventReceiptV2

    event = ProviderEventV2(
        SourceIdentityV1("synthetic", "account-a", "message", "m1", "rev1"),
        "message.added",
        OccurrenceTimeV2.unknown(),
        (EventFactV1("a", "1"), EventFactV1("b", "2")),
    )
    data = EventReceiptV2.create(event, recorded_at_ms=200).to_dict()
    data["event"]["facts"].reverse()
    with pytest.raises(AttentionContractError, match="NON_CANONICAL"):
        EventReceiptV2.parse(data)


def test_v1_page_refuses_v2_without_creating_cursor(tmp_path):
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import PageRequestV1, StreamScopeV1
    from hermes_state import SessionDB

    scope = StreamScopeV1("synthetic", "account-a", "inbox")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        with pytest.raises(AttentionContractError, match="INVALID_EVENT"):
            request = PageRequestV1(
                scope=scope,
                page_id="page1",
                expected_cursor_revision=0,
                next_cursor_token="cursor1",
                coverage=EventCoverageState.COMPLETE,
                events=(make_event(OccurrenceTimeV2.unknown()),),
                recorded_at_ms=200,
            )
            db.supervise_attention_page(request)
        assert db.read_cursor(scope) is None
        assert db.read_page_witness(scope, "page1") is None
        assert db.list_attention_reviews(scope) == ()
    finally:
        db.close()


def test_v2_page_contract_roundtrip_and_stable_replay_identity():
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import PageRequestV2, StreamScopeV1

    request = PageRequestV2(
        scope=StreamScopeV1("synthetic", "account-a", "inbox"),
        page_id="page1",
        expected_cursor_revision=0,
        next_cursor_token="cursor1",
        coverage=EventCoverageState.COMPLETE,
        events=(make_event(OccurrenceTimeV2.unknown()),),
        recorded_at_ms=200,
    )
    assert PageRequestV2.parse(request.to_dict()) == request
    later = request.to_dict()
    later["recorded_at_ms"] = 300
    assert PageRequestV2.parse(later).request_sha256 == request.request_sha256


def test_v2_page_refuses_duplicate_identity_with_different_content():
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import PageRequestV2, StreamScopeV1

    with pytest.raises(AttentionContractError, match="EVENT_IDENTITY_CONFLICT"):
        PageRequestV2(
            StreamScopeV1("synthetic", "account-a", "inbox"),
            "page1",
            0,
            "cursor1",
            EventCoverageState.COMPLETE,
            (
                make_event(OccurrenceTimeV2.unknown()),
                make_event(OccurrenceTimeV2.known(123)),
            ),
            200,
        )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            {"coverage": "gap", "next_cursor_token": "cursor1"},
            "INCOMPLETE_COVERAGE_CURSOR_ADVANCE",
        ),
        (
            {"coverage": "complete", "next_cursor_token": None},
            "COMPLETE_PAGE_REQUIRES_CURSOR_TOKEN",
        ),
        ({"schema": "ares.attention.page_request.v1"}, "UNKNOWN_SCHEMA"),
        ({"extra": 1}, "INVALID_RECORD_FIELDS"),
    ],
)
def test_v2_page_rejects_invalid_coverage_and_schema(change, expected):
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import PageRequestV2, StreamScopeV1

    raw = PageRequestV2(
        StreamScopeV1("synthetic", "account-a", "inbox"),
        "page1",
        0,
        "cursor1",
        EventCoverageState.COMPLETE,
        (),
        200,
    ).to_dict()
    raw.update(change)
    with pytest.raises(AttentionContractError, match=expected):
        PageRequestV2.parse(raw)


def test_v2_page_parser_rejects_oversized_input_before_parsing_events(monkeypatch):
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention import event_records
    from ares_runtime.attention.event_records import PageRequestV2, StreamScopeV1

    raw = PageRequestV2(
        StreamScopeV1("synthetic", "account-a", "inbox"),
        "page1",
        0,
        "cursor1",
        EventCoverageState.COMPLETE,
        (),
        200,
    ).to_dict()
    raw["events"] = [{}] * (event_records.MAX_PAGE_EVENTS + 1)

    def unexpected_parse(_event):
        pytest.fail("oversized input must be refused before parsing events")

    monkeypatch.setattr(event_records, "_event_parse_v2", unexpected_parse)
    with pytest.raises(AttentionContractError, match="INVALID_EVENT_PAGE_SIZE"):
        PageRequestV2.parse(raw)


def test_v2_page_is_refused_by_v1_supervisor_without_writes(tmp_path):
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import PageRequestV2, StreamScopeV1
    from hermes_state import SessionDB
    from hermes_state_attention import AttentionStoreError

    scope = StreamScopeV1("synthetic", "account-a", "inbox")
    request = PageRequestV2(
        scope,
        "page1",
        0,
        "cursor1",
        EventCoverageState.COMPLETE,
        (make_event(OccurrenceTimeV2.unknown()),),
        200,
    )
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        with pytest.raises(AttentionStoreError, match="INVALID_PAGE_REQUEST"):
            db.supervise_attention_page(request)
        assert db.read_cursor(scope) is None
        assert db.read_page_witness(scope, "page1") is None
        assert db.list_attention_reviews(scope) == ()
    finally:
        db.close()


@pytest.mark.parametrize("corrupt", [False, True])
def test_v1_ingest_conflicts_with_existing_v2_identity_without_cursor_change(
    tmp_path, corrupt
):
    from ares_runtime.attention import EventCoverageState
    from ares_runtime.attention.event_records import (
        EventReceiptV2,
        PageRequestV1,
        StreamScopeV1,
    )
    from ares_runtime.attention.records import canonical_json
    from hermes_state import SessionDB
    from hermes_state_attention import AttentionStoreError, attention_event_key

    event_v2 = make_event(OccurrenceTimeV2.known(123))
    event_v1 = ProviderEventV1(
        event_v2.identity, event_v2.event_type, 123, event_v2.facts
    )
    receipt = EventReceiptV2.create(event_v2, recorded_at_ms=200)
    stored = receipt.to_dict()
    if corrupt:
        stored["content_sha256"] = "0" * 64
    scope = StreamScopeV1("synthetic", "account-a", "inbox")
    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        db._execute_write(
            lambda conn: conn.execute(
                "INSERT INTO state_meta(key, value) VALUES (?, ?)",
                (
                    attention_event_key(event_v2.identity),
                    canonical_json(stored),
                ),
            )
        )
        request = PageRequestV1(
            scope, "page1", 0, "cursor1", EventCoverageState.COMPLETE, (event_v1,), 200
        )
        expected_error = "RECORD_INVALID" if corrupt else "EVENT_IDENTITY_CONFLICT"
        with pytest.raises(AttentionStoreError, match=expected_error):
            db.ingest_event_page(request)
        assert db.read_cursor(scope) is None
        assert db.read_page_witness(scope, "page1") is None
        with db._read_ctx() as conn:
            row = conn.execute(
                "SELECT value FROM state_meta WHERE key = ?",
                (attention_event_key(event_v2.identity),),
            ).fetchone()
        assert row[0] == canonical_json(stored)
    finally:
        db.close()


def test_versioned_receipt_decoder_accepts_v1_and_v2_and_rejects_unknown():
    from ares_runtime.attention.event_records import EventReceiptV2, parse_event_receipt

    event_v2 = make_event(OccurrenceTimeV2.known(123))
    event_v1 = ProviderEventV1(
        event_v2.identity, event_v2.event_type, 123, event_v2.facts
    )
    v1 = EventReceiptV1.create(event_v1, recorded_at_ms=200)
    v2 = EventReceiptV2.create(event_v2, recorded_at_ms=200)
    assert parse_event_receipt(v1.to_dict()) == v1
    assert parse_event_receipt(v2.to_dict()) == v2
    invalid = v2.to_dict()
    invalid["schema"] = "ares.attention.event_receipt.v99"
    with pytest.raises(AttentionContractError, match="UNKNOWN_SCHEMA"):
        parse_event_receipt(invalid)


def test_versioned_receipt_decoder_does_not_fall_back_to_other_schema():
    from ares_runtime.attention.event_records import EventReceiptV2, parse_event_receipt

    invalid = EventReceiptV2.create(
        make_event(OccurrenceTimeV2.unknown()), recorded_at_ms=200
    ).to_dict()
    invalid["schema"] = "ares.attention.event_receipt.v1"
    with pytest.raises(AttentionContractError):
        parse_event_receipt(invalid)


def test_refuses_tampered_digest_and_payload():
    from ares_runtime.attention.event_records import EventReceiptV2

    data = EventReceiptV2.create(
        make_event(OccurrenceTimeV2.unknown()), recorded_at_ms=200
    ).to_dict()
    data["event"]["event_type"] = "message.removed"
    with pytest.raises(AttentionContractError, match="DIGEST_MISMATCH"):
        EventReceiptV2.parse(data)
