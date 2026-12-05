"""Project parsed Gmail changes into metadata-only attention event candidates."""

import hashlib

from ares_runtime.attention.contracts import (
    EventFactV1,
    OccurrenceTimeV2,
    ProviderEventV2,
    SourceIdentityV1,
)
from ares_runtime.attention.event_records import (
    MAX_FACT_CHARS,
    MAX_PAGE_EVENTS,
    MAX_SCOPE_CHARS,
    StreamScopeV1,
)

from .history import (
    MAX_LABELS_PER_CHANGE,
    GmailHistoryChange,
    GmailHistoryError,
    _history_id,
    _text,
)
from .pagination import MAX_TRAVERSAL_CHANGES

_OPPOSITE = {
    "message_added": "message_deleted",
    "message_deleted": "message_added",
    "label_added": "label_removed",
    "label_removed": "label_added",
}


def project_history_events(
    scope: StreamScopeV1, changes: tuple[GmailHistoryChange, ...]
) -> tuple[ProviderEventV2, ...]:
    """Map a bounded batch to one page's worth of stable event candidates.

    The caller owns account verification, coverage and durable admission.
    History IDs give sequence, not occurrence time. Label operations are split
    per label so different provider grouping/order cannot change identities.
    Optional thread IDs are checked for contradictions, but do not enter the
    payload: a delivery omitting this metadata must still replay identically.
    """
    if type(scope) is not StreamScopeV1 or scope.provider_id != "gmail":
        raise GmailHistoryError("invalid Gmail scope")
    _text(scope.account_id)
    if type(changes) is not tuple or len(changes) > MAX_TRAVERSAL_CHANGES:
        raise GmailHistoryError("invalid Gmail change batch")

    events: dict[SourceIdentityV1, ProviderEventV2] = {}
    threads: dict[tuple[str, str], str] = {}
    operations: set[tuple[str, str, str, str | None]] = set()
    for change in changes:
        if type(change) is not GmailHistoryChange:
            raise GmailHistoryError("invalid Gmail change")
        history_id = _history_id(change.history_id)
        if history_id != str(int(history_id)):
            raise GmailHistoryError("noncanonical history id")
        message_id = _text(change.message_id)
        if len(message_id) > MAX_SCOPE_CHARS:
            raise GmailHistoryError("message id exceeds attention limit")
        kind = change.kind
        if type(kind) is not str or kind not in _OPPOSITE:
            raise GmailHistoryError("unsupported Gmail change")
        thread_key = (history_id, message_id)
        if change.thread_id is not None:
            thread_id = _text(change.thread_id)
            if threads.setdefault(thread_key, thread_id) != thread_id:
                raise GmailHistoryError("conflicting thread identity")

        labels = change.label_ids
        labelled = kind.startswith("label_")
        if (
            type(labels) is not tuple
            or len(labels) > MAX_LABELS_PER_CHANGE
            or bool(labels) != labelled
        ):
            raise GmailHistoryError("invalid labels for Gmail change")
        if labelled:
            labels = tuple(_text(label) for label in labels)
            if len(set(labels)) != len(labels) or any(
                len(label) > MAX_FACT_CHARS for label in labels
            ):
                raise GmailHistoryError("invalid labels for Gmail change")
        members: tuple[str | None, ...] = labels if labelled else (None,)
        for label in members:
            op = (history_id, message_id, kind, label)
            if (history_id, message_id, _OPPOSITE[kind], label) in operations:
                raise GmailHistoryError("opposing Gmail changes in one history record")
            if op in operations:
                continue
            if len(events) == MAX_PAGE_EVENTS:
                raise GmailHistoryError("attention page event limit")
            operations.add(op)
            revision = f"gmail-history-v1:{history_id}:{kind}"
            facts = ()
            if label is not None:
                revision += ":" + hashlib.sha256(label.encode("utf-8")).hexdigest()
                facts = (EventFactV1("label_id", label),)
            identity = SourceIdentityV1(
                "gmail", scope.account_id, "message", message_id, revision
            )
            event = ProviderEventV2(identity, kind, OccurrenceTimeV2.unknown(), facts)
            if identity in events:
                raise GmailHistoryError("Gmail change identity conflict")
            events[identity] = event
    return tuple(events[identity] for identity in sorted(events))
