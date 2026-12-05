"""Offline V2 page admission against real temporary SessionDB files."""

from __future__ import annotations

import pytest

from ares_runtime.attention import (
    EventCoverageState,
    EventFactV1,
    OccurrenceTimeV2,
    ProviderEventV1,
    ProviderEventV2,
    SourceIdentityV1,
)
from ares_runtime.attention.event_records import (
    PageRequestV1,
    PageRequestV2,
    StreamScopeV1,
)
from hermes_state import SessionDB
from hermes_state_attention import AttentionStoreError, attention_event_key

T0 = 1_000
T1 = 2_000


def scope():
    return StreamScopeV1("synthetic", "acct-a", "inbox")


def identity(remote_id="msg-1", revision="r1"):
    return SourceIdentityV1("synthetic", "acct-a", "message", remote_id, revision)


def event_v2(*, remote_id="msg-1", value="alpha"):
    return (
        ProviderEventV2(
            identity(),
            "arrived",
            OccurrenceTimeV2.unknown(),
            (EventFactV1("label", value),),
        )
        if remote_id == "msg-1"
        else ProviderEventV2(
            identity(remote_id),
            "arrived",
            OccurrenceTimeV2.known(T0),
            (EventFactV1("label", value),),
        )
    )


def request_v2(
    *, page_id="page-1", revision=0, token="cursor-1", events=None, recorded=T0
):
    return PageRequestV2(
        scope(),
        page_id,
        revision,
        token,
        EventCoverageState.COMPLETE,
        tuple(events if events is not None else (event_v2(),)),
        recorded,
    )


def request_v1(
    *, page_id="page-1", revision=0, token="cursor-1", event=None, recorded=T0
):
    legacy = event or ProviderEventV1(
        identity(), "arrived", T0, (EventFactV1("label", "alpha"),)
    )
    return PageRequestV1(
        scope(),
        page_id,
        revision,
        token,
        EventCoverageState.COMPLETE,
        (legacy,),
        recorded,
    )


@pytest.fixture
def db(tmp_path):
    value = SessionDB(db_path=tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def error_code(call):
    with pytest.raises(AttentionStoreError) as caught:
        call()
    return caught.value.code


def test_v2_initial_ingest_reopen_and_replay_without_cursor_rewind(tmp_path):
    path = tmp_path / "state.db"
    first_request = request_v2()
    db = SessionDB(db_path=path)
    first = db.ingest_event_page(first_request)
    assert first.current_cursor.revision == 1
    assert first.page_witness.to_dict()["schema"] == "ares.attention.page_witness.v2"
    db.close()

    reopened = SessionDB(db_path=path)
    try:
        replay = reopened.ingest_event_page(first_request)
        assert replay.replayed is True
        assert replay.page_witness == first.page_witness
        assert replay.event_receipts == first.event_receipts
        second = reopened.ingest_event_page(
            request_v2(
                page_id="page-2",
                revision=1,
                token="cursor-2",
                events=(event_v2(remote_id="msg-2"),),
                recorded=T1,
            )
        )
        old_replay = reopened.ingest_event_page(first_request)
        assert old_replay.current_cursor == second.current_cursor
        assert old_replay.current_cursor.revision == 2
        assert old_replay.current_cursor.token == "cursor-2"
    finally:
        reopened.close()


def test_v2_same_page_changed_content_conflicts_without_mutation(db):
    original = request_v2()
    db.ingest_event_page(original)
    assert (
        error_code(
            lambda: db.ingest_event_page(
                request_v2(events=(event_v2(value="changed"),))
            )
        )
        == "PAGE_IDENTITY_CONFLICT"
    )
    assert db.read_cursor(scope()).revision == 1


@pytest.mark.parametrize("first_version", [1, 2])
def test_v1_v2_same_identity_content_conflict_in_both_directions(db, first_version):
    one = request_v1(page_id="page-1")
    two_page_one = request_v2(events=(event_v2(value="different"),))
    two_page_two = request_v2(
        page_id="page-2",
        revision=1,
        token="cursor-2",
        events=(event_v2(value="different"),),
        recorded=T1,
    )
    first, second = (
        (one, two_page_two)
        if first_version == 1
        else (
            two_page_one,
            request_v1(page_id="page-2", revision=1, token="cursor-2", recorded=T1),
        )
    )
    db.ingest_event_page(first)
    assert error_code(lambda: db.ingest_event_page(second)) == "EVENT_IDENTITY_CONFLICT"
    assert db.read_cursor(scope()).revision == 1
    assert db.read_page_witness(scope(), second.page_id) is None


def test_v2_stale_revision_rolls_back_event_page_and_cursor(db):
    first = db.ingest_event_page(request_v2())
    stale_event = event_v2(remote_id="stale")
    stale = request_v2(page_id="stale", events=(stale_event,))
    assert first.current_cursor.revision == 1
    assert error_code(lambda: db.ingest_event_page(stale)) == "STALE_REVISION"
    assert db.read_cursor(scope()) == first.current_cursor
    assert db.read_page_witness(scope(), "stale") is None
    assert error_code(lambda: db.read_event(stale_event.identity)) == "EVENT_NOT_FOUND"


def test_v2_write_failure_rolls_back_events_page_and_cursor(db, monkeypatch):
    request = request_v2()
    original_insert = db._attention_insert_on_conn

    def fail_on_cursor(conn, key, text, ident):
        if key.startswith("attention:cursor:"):
            raise AttentionStoreError("INJECTED_FAILURE", "cursor insert")
        original_insert(conn, key, text, ident)

    monkeypatch.setattr(db, "_attention_insert_on_conn", fail_on_cursor)
    assert error_code(lambda: db.ingest_event_page(request)) == "INJECTED_FAILURE"
    assert db.read_cursor(scope()) is None
    assert db.read_page_witness(scope(), request.page_id) is None
    assert (
        error_code(lambda: db.read_event(request.events[0].identity))
        == "EVENT_NOT_FOUND"
    )


def test_v2_cursor_cas_failure_rolls_back_new_receipt_and_page(db, monkeypatch):
    first = db.ingest_event_page(request_v2())
    new_event = event_v2(remote_id="rollback")
    request = request_v2(
        page_id="page-2",
        revision=1,
        token="cursor-2",
        events=(new_event,),
        recorded=T1,
    )
    original_cas = db._attention_cas_on_conn

    def fail_on_cursor(conn, key, previous, updated):
        if key.startswith("attention:cursor:"):
            raise AttentionStoreError("INJECTED_FAILURE", "cursor CAS")
        original_cas(conn, key, previous, updated)

    monkeypatch.setattr(db, "_attention_cas_on_conn", fail_on_cursor)
    assert error_code(lambda: db.ingest_event_page(request)) == "INJECTED_FAILURE"
    assert db.read_cursor(scope()) == first.current_cursor
    assert db.read_page_witness(scope(), "page-2") is None
    assert error_code(lambda: db.read_event(new_event.identity)) == "EVENT_NOT_FOUND"


def test_read_event_dispatches_v2_receipt_and_rejects_unsupported_schema(db):
    request = request_v2()
    db.ingest_event_page(request)
    assert db.read_event(request.events[0].identity).event == request.events[0]
    db.set_meta(
        attention_event_key(request.events[0].identity),
        '{"schema":"ares.attention.event_receipt.v3"}',
    )
    assert (
        error_code(lambda: db.read_event(request.events[0].identity))
        == "RECORD_INVALID"
    )
