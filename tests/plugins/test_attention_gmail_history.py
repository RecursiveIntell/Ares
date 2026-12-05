"""Gmail history projections are untrusted metadata, not coverage evidence."""

import pytest

from plugins.attention_gmail.history import GmailHistoryError, parse_history_page


def test_typed_changes_ignore_duplicate_generic_messages_without_inventing_time():
    page = parse_history_page({
        "historyId": "110",
        "nextPageToken": "next-page",
        "history": [
            {
                "id": "100",
                "messages": [{"id": "m1", "threadId": "t1"}],
                "messagesAdded": [{"message": {"id": "m1", "threadId": "t1"}}],
                "labelsAdded": [
                    {"message": {"id": "m1", "threadId": "t1"}, "labelIds": ["INBOX"]}
                ],
            }
        ],
    })
    assert page.mailbox_history_id == "110"
    assert page.next_page_token == "next-page"
    assert [
        (c.history_id, c.kind, c.message_id, c.thread_id, c.label_ids)
        for c in page.changes
    ] == [
        ("100", "message_added", "m1", "t1", ()),
        ("100", "label_added", "m1", "t1", ("INBOX",)),
    ]
    assert not hasattr(page.changes[0], "occurred_at_ms")


def test_same_history_and_message_need_distinct_change_identities():
    """A Gmail record can contain different changes to one message."""
    from ares_runtime.attention import (
        EventCoverageState,
        MatchDisposition,
        OccurrenceTimeV2,
        ProviderEventV2,
        SourceIdentityV1,
    )
    from ares_runtime.attention.matcher import replay_events_v2

    page = parse_history_page({
        "historyId": "110",
        "history": [
            {
                "id": "100",
                "messagesAdded": [{"message": {"id": "m1"}}],
                "labelsAdded": [{"message": {"id": "m1"}, "labelIds": ["INBOX"]}],
            }
        ],
    })
    events = tuple(
        ProviderEventV2(
            SourceIdentityV1(
                "gmail",
                "synthetic-account",
                "message",
                change.message_id,
                change.history_id,
            ),
            change.kind,
            OccurrenceTimeV2.unknown(),
            (),
        )
        for change in page.changes
    )
    result = replay_events_v2(
        events, (), evaluated_at_ms=200, coverage=EventCoverageState.COMPLETE
    )
    assert len(result.decisions) == 1
    assert result.decisions[0].disposition is MatchDisposition.IDENTITY_CONFLICT
    assert result.decisions[0].delivery_count == 2


def test_empty_page_is_not_coverage_or_cursor_authorization():
    page = parse_history_page({"historyId": "120"})
    assert page.changes == () and page.next_page_token is None
    assert not hasattr(page, "coverage")
    assert not hasattr(page, "cursor")


def test_deleted_messages_and_labels_removed_can_have_no_thread_id():
    page = parse_history_page({
        "historyId": "3",
        "history": [
            {
                "id": "2",
                "messagesDeleted": [{"message": {"id": "m"}}],
                "labelsRemoved": [{"message": {"id": "m"}, "labelIds": ["A", "B"]}],
            }
        ],
    })
    assert [(c.kind, c.thread_id, c.label_ids) for c in page.changes] == [
        ("message_deleted", None, ()),
        ("label_removed", None, ("A", "B")),
    ]


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"historyId": 123},
        {"historyId": "2", "nextPageToken": ""},
        {"historyId": "2", "history": [{"id": "1", "messages": [{"id": "m"}]}]},
        {"historyId": "2", "history": [{"id": "1", "futureChange": []}]},
        {
            "historyId": "2",
            "history": [{"id": "1", "messagesAdded": [{"message": {}}]}],
        },
        {
            "historyId": "2",
            "history": [
                {"id": "1", "labelsAdded": [{"message": {"id": "m"}, "labelIds": []}]}
            ],
        },
        {"historyId": "2", "history": [{"id": "2"}, {"id": "1"}]},
    ],
)
def test_malformed_unclassified_or_out_of_order_pages_are_refused(data):
    with pytest.raises(GmailHistoryError):
        parse_history_page(data)


def test_conflicting_thread_identity_in_generic_and_typed_changes_is_refused():
    data = {
        "historyId": "110",
        "history": [
            {
                "id": "100",
                "messages": [{"id": "m1", "threadId": "thread-a"}],
                "messagesAdded": [{"message": {"id": "m1", "threadId": "thread-b"}}],
            }
        ],
    }
    with pytest.raises(GmailHistoryError):
        parse_history_page(data)


def test_conflicting_thread_identity_in_two_typed_changes_is_refused():
    data = {
        "historyId": "110",
        "history": [
            {
                "id": "100",
                "messagesAdded": [{"message": {"id": "m1", "threadId": "thread-a"}}],
                "labelsAdded": [
                    {
                        "message": {"id": "m1", "threadId": "thread-b"},
                        "labelIds": ["INBOX"],
                    }
                ],
            }
        ],
    }
    with pytest.raises(GmailHistoryError):
        parse_history_page(data)


@pytest.mark.parametrize(
    "data",
    [
        {"historyId": "110", "nextPageToken": "\ud800"},
        {
            "historyId": "110",
            "history": [
                {"id": "105", "messagesAdded": [{"message": {"id": "\ud800"}}]}
            ],
        },
    ],
)
def test_unpaired_surrogates_are_refused_at_parser_boundary(data):
    with pytest.raises(GmailHistoryError):
        parse_history_page(data)


def test_aggregate_generic_message_work_is_bounded_across_records():
    record = {
        "id": "105",
        "messagesAdded": [{"message": {"id": "m1"}}],
        "messages": [{"id": "m1"} for _ in range(500)],
    }
    with pytest.raises(GmailHistoryError, match="too many"):
        parse_history_page({"historyId": "110", "history": [record] * 11})


def test_excessive_history_page_is_refused_not_truncated():
    with pytest.raises(GmailHistoryError):
        parse_history_page({
            "historyId": "600",
            "history": [{"id": str(i)} for i in range(1, 502)],
        })
