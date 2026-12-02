"""Synthetic paging tests: no Gmail, credentials, or durable state."""

import pytest

from plugins.attention_gmail.history import GmailHistoryError
from plugins.attention_gmail.pagination import (
    GmailAuthRevoked,
    GmailCursorExpired,
    collect_history_pages,
)


def test_collector_preserves_anchor_and_returns_only_final_watermark():
    calls = []
    pages = {
        None: {
            "historyId": "104",
            "nextPageToken": "p2",
            "history": [{"id": "101", "messagesAdded": [{"message": {"id": "a"}}]}],
        },
        "p2": {
            "historyId": "110",
            "history": [{"id": "105", "messagesDeleted": [{"message": {"id": "b"}}]}],
        },
    }

    def fetch(anchor, token):
        calls.append((anchor, token))
        return pages[token]

    result = collect_history_pages(fetch, start_history_id="100", max_pages=2)
    assert calls == [("100", None), ("100", "p2")]
    assert [c.message_id for page in result.pages for c in page.changes] == ["a", "b"]
    assert result.candidate_history_id == "110"
    assert not hasattr(result, "coverage")
    assert not hasattr(result, "committed_cursor")


def test_repeated_token_is_refused_not_treated_as_completion():
    with pytest.raises(GmailHistoryError, match="repeated page token"):
        collect_history_pages(
            lambda _a, _t: {"historyId": "11", "nextPageToken": "p"},
            start_history_id="10",
            max_pages=3,
        )


def test_page_limit_refuses_without_fetching_an_extra_page():
    calls = []

    def fetch(anchor, token):
        calls.append((anchor, token))
        return {"historyId": "12", "nextPageToken": "next"}

    with pytest.raises(GmailHistoryError, match="page limit"):
        collect_history_pages(fetch, start_history_id="10", max_pages=1)
    assert calls == [("10", None)]


@pytest.mark.parametrize(
    "error", [GmailCursorExpired("expired"), GmailAuthRevoked("revoked")]
)
def test_source_failures_remain_typed_and_never_become_empty_results(error):
    def fetch(_anchor, _token):
        raise error

    with pytest.raises(type(error)):
        collect_history_pages(fetch, start_history_id="10", max_pages=2)


def test_expiry_after_first_page_returns_no_partial_traversal():
    calls = []

    def fetch(anchor, token):
        calls.append((anchor, token))
        if token is None:
            return {"historyId": "11", "nextPageToken": "p2"}
        raise GmailCursorExpired("expired")

    with pytest.raises(GmailCursorExpired):
        collect_history_pages(fetch, start_history_id="10", max_pages=2)
    assert calls == [("10", None), ("10", "p2")]


def test_terminal_watermark_before_anchor_is_refused_even_when_empty():
    with pytest.raises(GmailHistoryError, match="watermark regression"):
        collect_history_pages(
            lambda _a, _t: {"historyId": "9"}, start_history_id="10", max_pages=1
        )


def test_mailbox_watermark_regression_across_empty_pages_is_refused():
    pages = iter([
        {"historyId": "20", "nextPageToken": "next"},
        {"historyId": "19"},
    ])
    with pytest.raises(GmailHistoryError, match="watermark regression"):
        collect_history_pages(
            lambda _a, _t: next(pages), start_history_id="10", max_pages=2
        )


def test_cross_page_history_regression_is_refused():
    pages = iter([
        {"historyId": "20", "nextPageToken": "next", "history": [{"id": "15"}]},
        {"historyId": "20", "history": [{"id": "14"}]},
    ])
    with pytest.raises(GmailHistoryError, match="history out of order"):
        collect_history_pages(
            lambda _a, _t: next(pages), start_history_id="10", max_pages=2
        )


@pytest.mark.parametrize("budget", [0, True, 501, "2"])
def test_invalid_page_budget_is_rejected_before_source_call(budget):
    calls = []
    with pytest.raises(GmailHistoryError):
        collect_history_pages(
            lambda a, t: calls.append((a, t)), start_history_id="10", max_pages=budget
        )
    assert calls == []
