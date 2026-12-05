"""Record a caller-observed Gmail cursor expiry via supervised SessionDB.

This does not contact Gmail, validate credentials, prove a provider response,
start a worker, or reconcile a gap. It operates only on an existing cursor.
"""

from typing import Protocol

from ares_runtime.attention import EventCoverageState
from ares_runtime.attention.event_records import (
    CursorRecordV1,
    PageIngestResultV1,
    PageRequestV1,
    PageWitnessV1,
    PageWitnessV2,
    StreamScopeV1,
    opaque_cursor_token_digest,
)
from ares_runtime.attention.review import AttentionReviewV1

from .history import GmailHistoryError, _history_id


class SupervisedExpiryStore(Protocol):
    def read_cursor(self, scope: StreamScopeV1) -> CursorRecordV1 | None: ...

    def read_page_witness(
        self, scope: StreamScopeV1, page_id: str
    ) -> PageWitnessV1 | PageWitnessV2 | None: ...

    def supervise_attention_page(
        self, request: PageRequestV1
    ) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]: ...


def _record_source_gap(
    store: SupervisedExpiryStore,
    expected_cursor: CursorRecordV1,
    *,
    page_id: str,
    recorded_at_ms: int,
    coverage: EventCoverageState,
) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]:
    """Record an explicit, caller-observed gap; not proof of its cause."""
    if coverage not in (
        EventCoverageState.CURSOR_EXPIRED,
        EventCoverageState.UNAVAILABLE,
    ):
        raise GmailHistoryError("invalid gap coverage")
    if type(expected_cursor) is not CursorRecordV1:
        raise GmailHistoryError("invalid expected cursor")
    scope = expected_cursor.scope
    if scope.provider_id != "gmail":
        raise GmailHistoryError("invalid Gmail scope")
    _history_id(expected_cursor.token)
    request = PageRequestV1(
        scope=scope,
        page_id=page_id,
        expected_cursor_revision=expected_cursor.revision,
        next_cursor_token=None,
        coverage=coverage,
        events=(),
        recorded_at_ms=recorded_at_ms,
    )
    witness = store.read_page_witness(scope, page_id)
    if witness is not None:
        if (
            witness.request_sha256 != request.request_sha256
            or witness.prior_cursor_token_sha256
            != opaque_cursor_token_digest(expected_cursor.token)
        ):
            raise GmailHistoryError("stale or conflicting expiry witness")
    elif store.read_cursor(scope) != expected_cursor:
        raise GmailHistoryError("stale cursor observation")
    return store.supervise_attention_page(request)


def record_expired_cursor(
    store: SupervisedExpiryStore,
    expected_cursor: CursorRecordV1,
    *,
    page_id: str,
    recorded_at_ms: int,
) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]:
    """Record a caller-observed expiry using the supervised owner."""
    return _record_source_gap(
        store,
        expected_cursor,
        page_id=page_id,
        recorded_at_ms=recorded_at_ms,
        coverage=EventCoverageState.CURSOR_EXPIRED,
    )


def record_unavailable_source(
    store: SupervisedExpiryStore,
    expected_cursor: CursorRecordV1,
    *,
    page_id: str,
    recorded_at_ms: int,
) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]:
    """Record generic unavailable coverage; the reason is not persisted."""
    return _record_source_gap(
        store,
        expected_cursor,
        page_id=page_id,
        recorded_at_ms=recorded_at_ms,
        coverage=EventCoverageState.UNAVAILABLE,
    )
