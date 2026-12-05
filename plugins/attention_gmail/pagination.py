"""Bounded in-memory traversal of an injected Gmail history source.

This is not a sync worker, credential owner, network client, durable cursor
owner, or evidence of provider coverage. No retries or writes occur here.
"""

from collections.abc import Callable
from dataclasses import dataclass

from .history import (
    GmailHistoryError,
    GmailHistoryPage,
    _history_id,
    parse_history_page,
)

MAX_TRAVERSAL_CHANGES = 5000


class GmailCursorExpired(GmailHistoryError):
    """The provider reported that the starting history ID is unavailable."""


class GmailAuthRevoked(GmailHistoryError):
    """The source reports that authorization is no longer usable."""


@dataclass(frozen=True)
class GmailHistoryTraversal:
    """Ephemeral observations, never authorization to advance durable state."""

    pages: tuple[GmailHistoryPage, ...]
    candidate_history_id: str


def _validate_page_limit(max_pages: object) -> int:
    if type(max_pages) is not int or not 1 <= max_pages <= 500:
        raise GmailHistoryError("invalid page limit")
    return max_pages


def collect_history_pages(
    fetch: Callable[[str, str | None], object],
    *,
    start_history_id: str,
    max_pages: int,
) -> GmailHistoryTraversal:
    """Traverse a bounded chain using the same start ID for every request.

    Propagates provider errors; a partial traversal never returns a watermark.
    Source identity, account, timestamp, durable acceptance, event identity,
    and coverage remain the responsibility of their respective owners.
    """
    anchor = _history_id(start_history_id)
    page_limit = _validate_page_limit(max_pages)
    pages: list[GmailHistoryPage] = []
    seen_tokens: set[str] = set()
    token: str | None = None
    prior_id: int | None = None
    prior_watermark = int(anchor)
    total_changes = 0
    for _ in range(page_limit):
        page = parse_history_page(fetch(anchor, token))
        watermark = int(page.mailbox_history_id)
        if watermark < prior_watermark:
            raise GmailHistoryError("history watermark regression")
        prior_watermark = watermark
        for history_id in page.history_ids:
            sequence = int(history_id)
            if sequence <= int(anchor):
                raise GmailHistoryError("history not after anchor")
            if prior_id is not None and sequence < prior_id:
                raise GmailHistoryError("history out of order")
            prior_id = sequence
        total_changes += len(page.changes)
        if total_changes > MAX_TRAVERSAL_CHANGES:
            raise GmailHistoryError("traversal change limit")
        pages.append(page)
        token = page.next_page_token
        if token is None:
            if int(page.mailbox_history_id) < int(anchor) or (
                prior_id is not None and int(page.mailbox_history_id) < prior_id
            ):
                raise GmailHistoryError("history watermark regression")
            return GmailHistoryTraversal(tuple(pages), page.mailbox_history_id)
        if token in seen_tokens:
            raise GmailHistoryError("repeated page token")
        seen_tokens.add(token)
    raise GmailHistoryError("page limit")
