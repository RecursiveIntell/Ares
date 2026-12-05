"""Offline observation and supervised admission for injected Gmail sources.

The injected reader is trusted to honor the supplied account; this module does
not own credentials, verify OAuth identity, provide HTTP, or run a scheduler.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from ares_runtime.attention import EventCoverageState
from ares_runtime.attention.event_records import (
    CursorRecordV1,
    PageIngestResultV2,
    PageRequestV1,
    PageRequestV2,
    StreamScopeV1,
)
from ares_runtime.attention.records import identifier
from ares_runtime.attention.review import AttentionReviewV1

from .events import project_history_events
from .expiry import (
    SupervisedExpiryStore,
    record_expired_cursor,
    record_unavailable_source,
)
from .history import GmailHistoryError, _history_id
from .pagination import (
    GmailAuthRevoked,
    GmailCursorExpired,
    GmailHistoryTraversal,
    _validate_page_limit,
    collect_history_pages,
)


@dataclass(frozen=True)
class GmailObservation:
    status: Literal["requires_event_admission", "cursor_expired"]
    traversal: GmailHistoryTraversal | None
    reviews: tuple[AttentionReviewV1, ...]


def observe_history(
    store: SupervisedExpiryStore,
    scope: StreamScopeV1,
    expected_cursor: CursorRecordV1,
    fetch: Callable[[str, str, str | None], object],
    *,
    max_pages: int,
    failure_page_id: str,
    recorded_at_ms: int,
) -> GmailObservation:
    """Observe a bound cursor, but do not promote a successful traversal.

    Successful results remain unadmitted candidate data, not provider coverage
    or permission to advance a cursor. Cursor equality checks detect some races,
    but the returned candidate is not a lease and can become stale immediately.
    The caller must bind source identity and expiry evidence independently.
    """
    if (
        type(scope) is not StreamScopeV1
        or type(expected_cursor) is not CursorRecordV1
        or scope.provider_id != "gmail"
        or expected_cursor.scope != scope
    ):
        raise GmailHistoryError("invalid Gmail scope")
    anchor = _history_id(expected_cursor.token)
    # An unavailable read retained its last anchor; a new caller-driven
    # traversal can cover the same interval from scratch. An explicitly
    # expired anchor needs full reconciliation and must not be retried here.
    if expected_cursor.coverage not in (
        EventCoverageState.COMPLETE,
        EventCoverageState.UNAVAILABLE,
    ):
        raise GmailHistoryError("cursor requires reconciliation")
    if store.read_cursor(scope) != expected_cursor:
        raise GmailHistoryError("stale cursor observation")
    _validate_page_limit(max_pages)
    # Validate the exact failure write before contacting the source. Constructing
    # this request is pure; it does not create a witness or advance a cursor.
    PageRequestV1(
        scope=scope,
        page_id=failure_page_id,
        expected_cursor_revision=expected_cursor.revision,
        next_cursor_token=None,
        coverage=EventCoverageState.UNAVAILABLE,
        events=(),
        recorded_at_ms=recorded_at_ms,
    )
    if recorded_at_ms < expected_cursor.updated_at_ms:
        raise GmailHistoryError("observation time regression")
    try:
        candidate = collect_history_pages(
            lambda start, token: fetch(scope.account_id, start, token),
            start_history_id=anchor,
            max_pages=max_pages,
        )
    except GmailAuthRevoked:
        record_unavailable_source(
            store,
            expected_cursor,
            page_id=failure_page_id,
            recorded_at_ms=recorded_at_ms,
        )
        raise
    except GmailCursorExpired:
        _, reviews = record_expired_cursor(
            store,
            expected_cursor,
            page_id=failure_page_id,
            recorded_at_ms=recorded_at_ms,
        )
        return GmailObservation("cursor_expired", None, reviews)
    except Exception:
        # No cause is persisted; preserve the original exception after recording
        # the generic inability to establish source coverage. Store failures
        # propagate instead, with the original exception as their context.
        record_unavailable_source(
            store,
            expected_cursor,
            page_id=failure_page_id,
            recorded_at_ms=recorded_at_ms,
        )
        raise
    if store.read_cursor(scope) != expected_cursor:
        raise GmailHistoryError("stale cursor observation")
    return GmailObservation("requires_event_admission", candidate, ())


class SupervisedGmailStore(SupervisedExpiryStore, Protocol):
    def supervise_attention_page_v2(
        self, request: PageRequestV2
    ) -> tuple[PageIngestResultV2, tuple[AttentionReviewV1, ...]]: ...


@dataclass(frozen=True)
class GmailTickResult:
    status: Literal["admitted", "cursor_expired"]
    admission: PageIngestResultV2 | None
    reviews: tuple[AttentionReviewV1, ...]


def sync_history_tick(
    store: SupervisedGmailStore,
    scope: StreamScopeV1,
    expected_cursor: CursorRecordV1,
    fetch: Callable[[str, str, str | None], object],
    *,
    max_pages: int,
    page_id: str,
    failure_page_id: str,
    recorded_at_ms: int,
) -> GmailTickResult:
    """Admit one bounded traversal from an already bound, unfiltered source.

    An injected reader is trusted to honor the mailbox and cursor arguments;
    COMPLETE is an assertion under that contract, not authenticated evidence.
    There is no production source or credential owner in this module.
    """
    identifier(page_id, "page_id")
    if page_id == failure_page_id:
        raise GmailHistoryError("success and gap identities must differ")
    observation = observe_history(
        store,
        scope,
        expected_cursor,
        fetch,
        max_pages=max_pages,
        failure_page_id=failure_page_id,
        recorded_at_ms=recorded_at_ms,
    )
    if observation.status == "cursor_expired":
        return GmailTickResult("cursor_expired", None, observation.reviews)
    traversal = observation.traversal
    assert traversal is not None
    try:
        events = project_history_events(
            scope, tuple(change for page in traversal.pages for change in page.changes)
        )
    except GmailHistoryError:
        record_unavailable_source(
            store,
            expected_cursor,
            page_id=failure_page_id,
            recorded_at_ms=recorded_at_ms,
        )
        raise
    request = PageRequestV2(
        scope=scope,
        page_id=page_id,
        expected_cursor_revision=expected_cursor.revision,
        next_cursor_token=traversal.candidate_history_id,
        coverage=EventCoverageState.COMPLETE,
        events=events,
        recorded_at_ms=recorded_at_ms,
    )
    admission, reviews = store.supervise_attention_page_v2(request)
    return GmailTickResult("admitted", admission, reviews)
