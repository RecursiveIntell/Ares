"""Offline Gmail change identities; no credentials or network."""

from dataclasses import replace

import pytest

from ares_runtime.attention.contracts import OccurrenceTimeV2
from ares_runtime.attention.event_records import (
    MAX_PAGE_EVENTS,
    PageRequestV2,
    StreamScopeV1,
)
from ares_runtime.attention import EventCoverageState
from plugins.attention_gmail.events import project_history_events
from plugins.attention_gmail.history import GmailHistoryChange, GmailHistoryError

SCOPE = StreamScopeV1("gmail", "test-account-a", "inbox")


def change(kind="message_added", *, labels=(), thread=None, msg="m1"):
    return GmailHistoryChange("105", kind, msg, thread, labels)


def test_typed_changes_have_distinct_stable_identities():
    added = change(thread="t1")
    labelled = change("label_added", labels=("B", "A"))
    events = project_history_events(SCOPE, (added, labelled))
    assert len({event.identity for event in events}) == 3
    assert {event.event_type for event in events} == {"message_added", "label_added"}
    assert {event.identity.object_type for event in events} == {"message"}
    assert all(event.occurrence == OccurrenceTimeV2.unknown() for event in events)
    assert {f.value for event in events for f in event.facts} == {"A", "B"}
    assert events == project_history_events(
        SCOPE,
        (
            change("label_added", labels=("A",)),
            change("label_added", labels=("B",)),
            replace(added, thread_id=None),
            added,
        ),
    )
    request = PageRequestV2(
        SCOPE, "page1", 0, "110", EventCoverageState.COMPLETE, events, 200
    )
    assert PageRequestV2.parse(request.to_dict()) == request
    assert {event.identity for event in events}.isdisjoint(
        event.identity
        for event in project_history_events(
            replace(SCOPE, account_id="test-account-b"), (added, labelled)
        )
    )


@pytest.mark.parametrize(
    "changes",
    [
        (change(), change("message_deleted")),
        (change("label_added", labels=("A",)), change("label_removed", labels=("A",))),
        (change(thread="t1"), change("label_added", labels=("A",), thread="t2")),
        (change("unsupported"),),
        (change("label_added", labels=("A", "A")),),
        (replace(change(), history_id="0105"),),
        (change(msg="\ud800"),),
        (change(msg="m" * 257),),
    ],
)
def test_ambiguous_or_malformed_changes_are_refused(changes):
    with pytest.raises(GmailHistoryError):
        project_history_events(SCOPE, changes)


def test_unique_label_expansion_must_fit_one_durable_page():
    with pytest.raises(GmailHistoryError, match="event limit"):
        project_history_events(
            SCOPE,
            (
                change(
                    "label_added",
                    labels=tuple(f"L{i}" for i in range(MAX_PAGE_EVENTS + 1)),
                ),
            ),
        )


def test_non_gmail_scope_is_refused():
    with pytest.raises(GmailHistoryError, match="scope"):
        project_history_events(replace(SCOPE, provider_id="other"), (change(),))
