"""Durable WorkItem/Watch store owned by SessionDB.

Records live in the existing ``state_meta`` key/value table under the
``attention:`` namespace; there is no second database and no table migration.
Each record is strict, versioned, canonical JSON, and every mutation is a
byte-exact compare-and-set inside one ``BEGIN IMMEDIATE`` transaction.

Keys::

    attention:work_item:<work_item_id>
    attention:watch:<work_item_id>:<watch_id>

The parent is part of a Watch key so that parent-scoped operations (cancel
cascade, per-parent cap) are key-range scans.  A corrupt row therefore blocks
only operations that must *read or transition that row* (its own parent's
cancellation, a direct read of it, or the matcher feed); it cannot block
unrelated WorkItems or the creation of unrelated Watches.  ``watch_id`` is
unique across parents.

Boundaries (see P02 decisions): a WorkItem is provider-neutral, only the
current record plus a monotonic revision is kept, expiry is derived at read
time, and nothing here prunes, expires, or deletes a record.  ``GoalManager``
(``goal:<session_id>``) and the context-input inbox are untouched.

Clock: ``now_ms`` is a trusted caller input.  This module neither owns nor
authenticates a clock; ``TIME_REGRESSION`` only keeps a record's own timeline
monotonic.  A caller that supplies a stale time can make an elapsed Watch look
active, so expiry correctness depends on the caller (or a later phase's
authoritative clock owner), not on this store.

Not established here: backup/restore of this namespace beyond the cases in
``tests/hermes_state/test_attention_store.py``, scan cost at scale, and any
operator repair path for a corrupt record (it is refused, never skipped).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from ares_runtime.attention.contracts import (
    AttentionContractError,
    EventCoverageState,
    WatchSpecV1,
    WatchState,
    _timestamp,
)
from ares_runtime.attention.delivery import (
    LocalAcceptanceV1,
    LocalDeliveryState,
    LocalDeliveryV1,
    message_digest,
    render_staged_ci_message,
)
from ares_runtime.attention.event_records import (
    CursorRecordV1,
    EventReceiptV1,
    PageIngestResultV1,
    PageRequestV1,
    PageWitnessV1,
    SourceIdentityV1,
    StreamScopeV1,
    attention_event_identity_digest,
    attention_stream_scope_digest,
    opaque_cursor_token_digest,
)
from ares_runtime.attention.local_loop import MAX_WINDOW_MS, LocalLoopBudgetV1, LocalLoopPlanV1
from ares_runtime.attention.matcher import replay_events
from ares_runtime.attention.outbox import LocalNoticeArmV1, PendingLocalNoticeV1
from ares_runtime.attention.review import AttentionReviewV1
from ares_runtime.attention.wake import WakeDisposition, evaluate_wakes
from ares_runtime.attention.records import (
    EffectiveWatchState,
    WatchRecordV1,
    WorkItemRecordV1,
    WorkItemState,
    canonical_json,
    identifier,
)

WORK_ITEM_PREFIX = "attention:work_item:"
WATCH_PREFIX = "attention:watch:"
EVENT_PREFIX = "attention:event:"
CURSOR_PREFIX = "attention:cursor:"
PAGE_PREFIX = "attention:page:"
REVIEW_PREFIX = "attention:review:"
SUPERVISED_PAGE_PREFIX = "attention:supervised_page:"
LOCAL_NOTICE_ARM_PREFIX = "attention:local_notice_arm:"
LOCAL_NOTICE_PREFIX = "attention:local_notice:"
LOCAL_DELIVERY_PREFIX = "attention:local_delivery:"
LOCAL_LOOP_BUDGET_PREFIX = "attention:local_loop_budget:"
MAX_LOCAL_NOTICE_ARMS = 256

MAX_WORK_ITEMS = 1024
MAX_WATCHES = 2048
MAX_WATCHES_PER_WORK_ITEM = 64
MAX_EVENT_RECEIPTS = 16_384
MAX_CURSORS = 1_024
MAX_PAGE_WITNESSES = 8_192
MAX_REVIEWS = 16_384


class AttentionStoreError(RuntimeError):
    """Typed refusal from the durable attention-record owner."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(code + (": " + detail if detail else ""))


def _ident(value: object) -> str:
    try:
        return identifier(value, "id")
    except AttentionContractError as exc:
        raise AttentionStoreError("INVALID_IDENTIFIER", exc.code) from exc


def attention_work_item_key(work_item_id: str) -> str:
    return WORK_ITEM_PREFIX + _ident(work_item_id)


def attention_watch_parent_prefix(work_item_id: str) -> str:
    """Key prefix shared by every Watch of one WorkItem (ends in ``:``)."""
    return WATCH_PREFIX + _ident(work_item_id) + ":"


def attention_watch_key(work_item_id: str, watch_id: str) -> str:
    return attention_watch_parent_prefix(work_item_id) + _ident(watch_id)


def _digest_identifier(value: str, field: str) -> str:
    if (
        type(value) is not str
        or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise AttentionStoreError("INVALID_DIGEST", field)
    return value


def attention_event_key(identity: SourceIdentityV1) -> str:
    try:
        return EVENT_PREFIX + attention_event_identity_digest(identity)
    except AttentionContractError as exc:
        raise AttentionStoreError("INVALID_EVENT_IDENTITY", exc.code) from exc


def _attention_event_key_from_digest(identity_sha256: str) -> str:
    return EVENT_PREFIX + _digest_identifier(identity_sha256, "identity_sha256")


def attention_cursor_key(scope: object) -> str:
    try:
        if type(scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        return CURSOR_PREFIX + attention_stream_scope_digest(scope)
    except AttentionContractError as exc:
        raise AttentionStoreError("INVALID_STREAM_SCOPE", exc.code) from exc


def attention_page_scope_prefix(scope: object) -> str:
    try:
        if type(scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        return PAGE_PREFIX + attention_stream_scope_digest(scope) + ":"
    except AttentionContractError as exc:
        raise AttentionStoreError("INVALID_STREAM_SCOPE", exc.code) from exc


def attention_page_key(scope: object, page_id: str) -> str:
    prefix = attention_page_scope_prefix(scope)
    try:
        page_identifier = identifier(page_id, "page_id")
        page_digest = hashlib.sha256(page_identifier.encode("ascii")).hexdigest()
    except (AttentionContractError, UnicodeEncodeError) as exc:
        code = getattr(exc, "code", "INVALID_IDENTIFIER")
        raise AttentionStoreError("INVALID_PAGE_ID", code) from exc
    return prefix + page_digest


def _split_watch_key(key: str) -> tuple[str, str] | None:
    """Return ``(work_item_id, watch_id)`` or None for a malformed key."""
    parts = key[len(WATCH_PREFIX) :].split(":")
    if len(parts) != 2:
        return None
    try:
        return identifier(parts[0], "id"), identifier(parts[1], "id")
    except AttentionContractError:
        return None


def _upper_bound(prefix: str) -> str:
    # Prefixes end in ':'; the next code point bounds an exact range scan with
    # no LIKE wildcards to escape.
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _cell(row: Any, index: int) -> str:
    return row[index]


class SessionAttentionMixin:
    """SessionDB mixin for WorkItem and Watch records."""

    _execute_write: Callable[..., Any]
    _read_ctx: Callable[..., Any]

    # -- strict decode/encode ------------------------------------------------

    @staticmethod
    def _attention_decode(text: str, parser: Any, expect_id: str, id_field: str) -> Any:
        # Strictness comes from the byte-exact canonical comparison below: any
        # duplicate key, NaN/Infinity constant, or non-canonical spelling can
        # never re-serialize to the stored text, so it is refused.
        try:
            raw = json.loads(text)
            record = parser.parse(raw)
            if getattr(record, id_field) != expect_id:
                raise AttentionContractError("KEY_RECORD_MISMATCH")
            if canonical_json(record.to_dict()) != text:
                raise AttentionContractError("NOT_CANONICAL")
        except (TypeError, ValueError, AttentionContractError) as exc:
            detail = getattr(exc, "code", type(exc).__name__)
            raise AttentionStoreError(
                "RECORD_INVALID", f"{expect_id}: {detail}"
            ) from exc
        return record

    def _attention_decode_watch(self, key: str, text: str) -> WatchRecordV1:
        ids = _split_watch_key(key)
        if ids is None:
            raise AttentionStoreError("RECORD_INVALID", f"{key}: BAD_KEY")
        parent_id, watch_id = ids
        record = self._attention_decode(text, WatchRecordV1, watch_id, "watch_id")
        if record.expectation_id != parent_id:
            raise AttentionStoreError(
                "RECORD_INVALID", f"{watch_id}: KEY_RECORD_MISMATCH"
            )
        return record

    @staticmethod
    def _attention_decode_typed(
        text: str,
        parser: Any,
        expected_key_identity: str,
        record_identity: Callable[[Any], str],
    ) -> Any:
        try:
            record = parser.parse(json.loads(text))
            if record_identity(record) != expected_key_identity:
                raise AttentionContractError("KEY_RECORD_MISMATCH")
            if canonical_json(record.to_dict()) != text:
                raise AttentionContractError("NOT_CANONICAL")
        except (TypeError, ValueError, AttentionContractError) as exc:
            detail = getattr(exc, "code", type(exc).__name__)
            raise AttentionStoreError(
                "RECORD_INVALID", f"{expected_key_identity}: {detail}"
            ) from exc
        return record

    @staticmethod
    def _attention_event_identity(record: EventReceiptV1) -> str:
        return record.identity_sha256

    @staticmethod
    def _attention_cursor_identity(record: CursorRecordV1) -> str:
        return attention_stream_scope_digest(record.scope)

    @staticmethod
    def _attention_page_identity(record: PageWitnessV1) -> str:
        return (
            attention_stream_scope_digest(record.scope)
            + ":"
            + hashlib.sha256(record.page_id.encode("ascii")).hexdigest()
        )

    def _attention_decode_event(self, key: str, text: str) -> EventReceiptV1:
        digest = key[len(EVENT_PREFIX) :] if key.startswith(EVENT_PREFIX) else ""
        _digest_identifier(digest, "event_key")
        return self._attention_decode_typed(
            text, EventReceiptV1, digest, self._attention_event_identity
        )

    def _attention_decode_cursor(
        self, key: str, text: str, expected_scope: StreamScopeV1
    ) -> CursorRecordV1:
        digest = key[len(CURSOR_PREFIX) :] if key.startswith(CURSOR_PREFIX) else ""
        _digest_identifier(digest, "cursor_key")
        record = self._attention_decode_typed(
            text, CursorRecordV1, digest, self._attention_cursor_identity
        )
        if record.scope != expected_scope:
            raise AttentionStoreError("RECORD_INVALID", f"{digest}: SCOPE_MISMATCH")
        return record

    def _attention_decode_page(
        self, key: str, text: str, expected_scope: StreamScopeV1, expected_page_id: str
    ) -> PageWitnessV1:
        prefix = attention_page_scope_prefix(expected_scope)
        if not key.startswith(prefix):
            raise AttentionStoreError("RECORD_INVALID", f"{key}: BAD_KEY")
        suffix = key[len(prefix) :]
        _digest_identifier(suffix, "page_key")
        expected_identity = attention_stream_scope_digest(expected_scope) + ":" + suffix
        record = self._attention_decode_typed(
            text, PageWitnessV1, expected_identity, self._attention_page_identity
        )
        if record.scope != expected_scope or record.page_id != expected_page_id:
            raise AttentionStoreError(
                "RECORD_INVALID", f"{suffix}: KEY_RECORD_MISMATCH"
            )
        return record

    def _attention_read_optional_text_on_conn(
        self, conn: sqlite3.Connection, key: str
    ) -> str | None:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key=?", (key,)
        ).fetchone()
        return None if row is None else _cell(row, 0)

    def _attention_read_event_on_conn(
        self, conn: sqlite3.Connection, identity_sha256: str
    ) -> EventReceiptV1 | None:
        key = _attention_event_key_from_digest(identity_sha256)
        text = self._attention_read_optional_text_on_conn(conn, key)
        return None if text is None else self._attention_decode_event(key, text)

    def _attention_read_cursor_on_conn(
        self, conn: sqlite3.Connection, scope: StreamScopeV1
    ) -> tuple[CursorRecordV1 | None, str | None]:
        key = attention_cursor_key(scope)
        text = self._attention_read_optional_text_on_conn(conn, key)
        if text is None:
            return None, None
        return self._attention_decode_cursor(key, text, scope), text

    def _attention_read_page_on_conn(
        self, conn: sqlite3.Connection, scope: StreamScopeV1, page_id: str
    ) -> PageWitnessV1 | None:
        key = attention_page_key(scope, page_id)
        text = self._attention_read_optional_text_on_conn(conn, key)
        return (
            None
            if text is None
            else self._attention_decode_page(key, text, scope, page_id)
        )

    def _attention_replayed_page_result_on_conn(
        self,
        conn: sqlite3.Connection,
        request: PageRequestV1,
        witness: PageWitnessV1,
    ) -> PageIngestResultV1:
        cursor, _ = self._attention_read_cursor_on_conn(conn, request.scope)
        if cursor is None or cursor.revision < witness.resulting_cursor_revision:
            raise AttentionStoreError("RECORD_INVALID", "page_without_resulting_cursor")
        receipts: list[EventReceiptV1] = []
        for reference in witness.event_references:
            receipt = self._attention_read_event_on_conn(
                conn, reference.identity_sha256
            )
            if receipt is None or receipt.content_sha256 != reference.content_sha256:
                raise AttentionStoreError(
                    "RECORD_INVALID", "page_event_reference_mismatch"
                )
            receipts.append(receipt)
        return PageIngestResultV1(
            current_cursor=cursor,
            page_witness=witness,
            event_receipts=tuple(receipts),
            replayed=True,
        )

    def _attention_contract_call(self, call: Callable[[], Any]) -> Any:
        return self._attention_contract(call)

    def _attention_event_receipt_on_conn(
        self,
        conn: sqlite3.Connection,
        event: Any,
        recorded_at_ms: int,
    ) -> tuple[EventReceiptV1, bool]:
        receipt = self._attention_contract_call(
            lambda: EventReceiptV1.create(event, recorded_at_ms=recorded_at_ms)
        )
        key = _attention_event_key_from_digest(receipt.identity_sha256)
        existing_text = self._attention_read_optional_text_on_conn(conn, key)
        if existing_text is None:
            return receipt, True
        existing = self._attention_decode_event(key, existing_text)
        if existing.content_sha256 != receipt.content_sha256:
            raise AttentionStoreError(
                "EVENT_IDENTITY_CONFLICT", receipt.identity_sha256
            )
        return existing, False

    def _attention_read_event_receipts_for_request_on_conn(
        self, conn: sqlite3.Connection, request: PageRequestV1
    ) -> tuple[EventReceiptV1, ...]:
        receipts: list[EventReceiptV1] = []
        for reference in request.event_references:
            receipt = self._attention_read_event_on_conn(
                conn, reference.identity_sha256
            )
            if receipt is None or receipt.content_sha256 != reference.content_sha256:
                raise AttentionStoreError(
                    "RECORD_INVALID", "page_event_reference_mismatch"
                )
            receipts.append(receipt)
        return tuple(receipts)

    def _attention_read_page_witness(
        self, scope: StreamScopeV1, page_id: str
    ) -> PageWitnessV1 | None:
        with self._read_ctx() as conn:
            return self._attention_read_page_on_conn(conn, scope, page_id)

    def _attention_read_cursor(self, scope: StreamScopeV1) -> CursorRecordV1 | None:
        with self._read_ctx() as conn:
            return self._attention_read_cursor_on_conn(conn, scope)[0]

    def _attention_read_event(self, identity: SourceIdentityV1) -> EventReceiptV1:
        identity_sha256 = self._attention_contract_call(
            lambda: attention_event_identity_digest(identity)
        )
        with self._read_ctx() as conn:
            receipt = self._attention_read_event_on_conn(conn, identity_sha256)
        if receipt is None:
            raise AttentionStoreError("EVENT_NOT_FOUND", identity_sha256)
        return receipt

    def ingest_event_page(self, request: PageRequestV1) -> PageIngestResultV1:
        """Atomically persist immutable event receipts, page witness, and cursor CAS.

        ``complete`` is only the caller/adapter's coverage assertion.  On any
        other coverage state the opaque token is retained verbatim; the local
        revision and visible coverage still advance for the recorded witness.
        This method has no provider or external-effect path.
        """
        return self._execute_write(
            lambda conn: self._ingest_attention_page_on_conn(conn, request)
        )

    def _ingest_attention_page_on_conn(
        self,
        conn: sqlite3.Connection,
        request: PageRequestV1,
        *,
        _verified_github_ci_route: bool = False,
    ) -> PageIngestResultV1:
        if type(request) is not PageRequestV1:
            raise AttentionStoreError("INVALID_PAGE_REQUEST")
        if (
            not _verified_github_ci_route
            and request.scope.provider_id == "github"
            and self._read_local_notice_arm_on_conn(conn, request.scope) is not None
        ):
            raise AttentionStoreError("LOCAL_NOTICE_SCOPE_RESERVED")
        try:
            request_sha256 = request.request_sha256
            event_references = request.event_references
        except AttentionContractError as exc:
            raise AttentionStoreError(exc.code, str(exc)) from exc
        cursor_key = attention_cursor_key(request.scope)
        page_key = attention_page_key(request.scope, request.page_id)

        stored_page_text = self._attention_read_optional_text_on_conn(conn, page_key)
        if stored_page_text is not None:
            stored_page = self._attention_decode_page(
                page_key, stored_page_text, request.scope, request.page_id
            )
            if stored_page.request_sha256 != request_sha256:
                raise AttentionStoreError("PAGE_IDENTITY_CONFLICT", request.page_id)
            return self._attention_replayed_page_result_on_conn(
                conn, request, stored_page
            )

        current_cursor, current_cursor_text = self._attention_read_cursor_on_conn(
            conn, request.scope
        )
        current_revision = 0 if current_cursor is None else current_cursor.revision
        self._attention_expected_cursor(
            current_revision, request.expected_cursor_revision, request.page_id
        )
        prior_token = None if current_cursor is None else current_cursor.token
        prior_revision = current_revision
        if (
            current_cursor is not None
            and request.recorded_at_ms < current_cursor.updated_at_ms
        ):
            raise AttentionStoreError("TIME_REGRESSION", request.page_id)

        pending_receipts: list[EventReceiptV1] = []
        inserted_events = 0
        for reference in event_references:
            source_event = next(
                event
                for event in request.events
                if attention_event_identity_digest(event.identity)
                == reference.identity_sha256
            )
            receipt, is_new = self._attention_event_receipt_on_conn(
                conn, source_event, request.recorded_at_ms
            )
            if receipt.content_sha256 != reference.content_sha256:
                raise AttentionStoreError(
                    "EVENT_IDENTITY_CONFLICT", reference.identity_sha256
                )
            pending_receipts.append(receipt)
            inserted_events += int(is_new)

        event_keys = self._attention_keys_on_conn(conn, EVENT_PREFIX)
        if len(event_keys) + inserted_events > MAX_EVENT_RECEIPTS:
            raise AttentionStoreError("LIMIT_EXCEEDED", "event_receipts")
        if (
            current_cursor is None
            and len(self._attention_keys_on_conn(conn, CURSOR_PREFIX)) >= MAX_CURSORS
        ):
            raise AttentionStoreError("LIMIT_EXCEEDED", "cursors")
        if len(self._attention_keys_on_conn(conn, PAGE_PREFIX)) >= MAX_PAGE_WITNESSES:
            raise AttentionStoreError("LIMIT_EXCEEDED", "page_witnesses")

        next_token = (
            request.next_cursor_token
            if request.coverage is EventCoverageState.COMPLETE
            else prior_token
        )
        next_cursor = CursorRecordV1(
            scope=request.scope,
            token=next_token,
            revision=prior_revision + 1,
            coverage=request.coverage,
            updated_at_ms=request.recorded_at_ms,
        )
        witness = PageWitnessV1.create(
            scope=request.scope,
            page_id=request.page_id,
            expected_cursor_revision=request.expected_cursor_revision,
            resulting_cursor_revision=next_cursor.revision,
            prior_cursor_token_sha256=opaque_cursor_token_digest(prior_token),
            resulting_cursor_token_sha256=opaque_cursor_token_digest(next_token),
            coverage=request.coverage,
            event_references=event_references,
            request_sha256=request_sha256,
            recorded_at_ms=request.recorded_at_ms,
        )

        for receipt in pending_receipts:
            if (
                self._attention_read_optional_text_on_conn(
                    conn, _attention_event_key_from_digest(receipt.identity_sha256)
                )
                is None
            ):
                self._attention_insert_on_conn(
                    conn,
                    _attention_event_key_from_digest(receipt.identity_sha256),
                    canonical_json(receipt.to_dict()),
                    receipt.identity_sha256,
                )
        self._attention_insert_on_conn(
            conn, page_key, canonical_json(witness.to_dict()), request.page_id
        )
        cursor_text = canonical_json(next_cursor.to_dict())
        if current_cursor_text is None:
            self._attention_insert_on_conn(
                conn,
                cursor_key,
                cursor_text,
                attention_stream_scope_digest(request.scope),
            )
        else:
            self._attention_cas_on_conn(
                conn, cursor_key, current_cursor_text, cursor_text
            )
        return PageIngestResultV1(
            current_cursor=next_cursor,
            page_witness=witness,
            event_receipts=tuple(pending_receipts),
            replayed=False,
        )

    def supervise_attention_page(
        self,
        request: PageRequestV1,
        *,
        _verified_github_ci_route: bool = False,
    ) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]:
        """Commit cursor and reviews together, optionally staging a local notice.

        Only the exact-source GitHub adapter requests notice staging; generic
        uploaded pages are metadata and never stage an intent.

        The store takes one Watch snapshot in the same write transaction.
        Old pages ingested through the lower-level API are not reinterpreted
        under newer Watches: replays need a retained supervisor record.
        Reported reviews are historical observations, not deliverable effects.
        """
        if type(request) is not PageRequestV1 or type(_verified_github_ci_route) is not bool:
            raise AttentionStoreError("INVALID_PAGE_REQUEST")
        if _verified_github_ci_route and request.scope.provider_id != "github":
            raise AttentionStoreError("INVALID_LOCAL_NOTICE_SCOPE")
        scope_digest = attention_stream_scope_digest(request.scope)
        prefix = f"{REVIEW_PREFIX}{scope_digest}:"
        tick_key = f"{SUPERVISED_PAGE_PREFIX}{scope_digest}:{request.page_id}"

        def _do(
            conn: sqlite3.Connection,
        ) -> tuple[PageIngestResultV1, tuple[AttentionReviewV1, ...]]:
            ingested = self._ingest_attention_page_on_conn(
                conn, request, _verified_github_ci_route=_verified_github_ci_route,
            )
            previous = self._attention_read_optional_text_on_conn(conn, tick_key)
            if ingested.replayed:
                if previous is None:
                    raise AttentionStoreError("PAGE_NOT_SUPERVISED", request.page_id)
                try:
                    tick_row = json.loads(previous)
                    if (
                        type(tick_row) is not dict
                        or set(tick_row) != {"reviews", "page_sha256"}
                        or tick_row["page_sha256"]
                        != ingested.page_witness.request_sha256
                    ):
                        raise ValueError("invalid supervised page")
                    ids = tick_row["reviews"]
                    if (
                        type(ids) is not list
                        or len(ids) > len(request.events) + 1
                        or any(type(i) is not str for i in ids)
                        or len(ids) != len(set(ids))
                    ):
                        raise ValueError("invalid review references")
                    reviews = tuple(
                        self._attention_read_review(conn, prefix, review_id)
                        for review_id in ids
                    )
                except ValueError as exc:
                    raise AttentionStoreError(
                        "RECORD_INVALID", "supervised_page"
                    ) from exc
                if (
                    request.coverage is not EventCoverageState.COMPLETE
                    and len(reviews) != 1
                ) or any(review.coverage is not request.coverage for review in reviews):
                    raise AttentionStoreError(
                        "RECORD_INVALID", "supervised_page_coverage"
                    )
                observed = {r.identity_sha256 for r in ingested.event_receipts}
                if any(
                    (
                        r.page_id != request.page_id
                        if r.event_sha256 is None
                        else r.event_sha256 not in observed
                    )
                    for r in reviews
                ):
                    raise AttentionStoreError("RECORD_INVALID", "supervised_page_event")
                return ingested, reviews
            if previous is not None:
                raise AttentionStoreError("RECORD_INVALID", "orphan_supervisor_record")
            # Timestamp is caller-supplied just as for the underlying store.
            now_ms = request.recorded_at_ms
            watches = tuple(self._active_attention_specs_on_conn(conn, now_ms))
            batch = evaluate_wakes(
                replay_events(
                    request.events,
                    watches,
                    evaluated_at_ms=now_ms,
                    coverage=request.coverage,
                ),
                watches,
                now_ms=now_ms,
                matched_watches=watches,
            )
            reviews = []
            review_count: int | None = None
            for wake in batch.wake_items():
                review = AttentionReviewV1.from_wake(
                    wake,
                    page_id=request.page_id,
                    scope_sha256=scope_digest,
                    event_sha256=(
                        attention_event_identity_digest(wake.identity)
                        if wake.identity is not None
                        else None
                    ),
                    coverage=request.coverage,
                    recorded_at_ms=now_ms,
                )
                key = prefix + review.review_id
                stored = self._attention_read_optional_text_on_conn(conn, key)
                if stored is not None:
                    review = self._attention_decode_review(
                        prefix, review.review_id, stored
                    )
                else:
                    if review_count is None:
                        review_count = conn.execute(
                            "SELECT COUNT(*) FROM state_meta WHERE key >= ? AND key < ?",
                            (REVIEW_PREFIX, _upper_bound(REVIEW_PREFIX)),
                        ).fetchone()[0]
                    if review_count >= MAX_REVIEWS:
                        raise AttentionStoreError("LIMIT_EXCEEDED", "attention_reviews")
                    self._attention_insert_on_conn(
                        conn, key, canonical_json(review.to_dict()), review.review_id
                    )
                    review_count += 1
                    if _verified_github_ci_route and review.event_sha256 is not None:
                        self._stage_local_notice_on_conn(
                            conn, request.scope, review, now_ms=now_ms,
                        )
                reviews.append(review)
            self._attention_insert_on_conn(
                conn,
                tick_key,
                canonical_json({
                    "reviews": [r.review_id for r in reviews],
                    "page_sha256": ingested.page_witness.request_sha256,
                }),
                request.page_id,
            )
            return ingested, tuple(reviews)

        return self._attention_contract(lambda: self._execute_write(_do))

    def _read_local_notice_arm_on_conn(
        self, conn: sqlite3.Connection, scope: StreamScopeV1,
    ) -> LocalNoticeArmV1 | None:
        key = LOCAL_NOTICE_ARM_PREFIX + attention_stream_scope_digest(scope)
        raw = self._attention_read_optional_text_on_conn(conn, key)
        if raw is None:
            return None
        try:
            arm = LocalNoticeArmV1.parse(json.loads(raw))
            if arm.scope != scope:
                raise ValueError("arm scope mismatch")
        except (ValueError, RecursionError) as exc:
            raise AttentionStoreError("RECORD_INVALID", "local_notice_arm") from exc
        return arm

    def _local_notice_arm_is_current(
        self, conn: sqlite3.Connection, arm: LocalNoticeArmV1, now_ms: int,
    ) -> bool:
        watch, _, _ = self._read_watch_on_conn(conn, arm.watch_id)
        work, _ = self._read_work_item_on_conn(conn, arm.work_item_id)
        selectors = {fact.key: fact.value for fact in watch.required_facts}
        exact_stream = (
            f"ci-pr-{selectors['pr']}-head-{selectors['head']}"
            f"-workflow-{selectors['workflow']}-run-{selectors['run']}"
            if {"pr", "head", "workflow", "run"} <= selectors.keys()
            else None
        )
        return (
            exact_stream == arm.scope.stream_id
            and watch.expectation_id == work.work_item_id
            and watch.revision == arm.watch_revision
            and work.revision == arm.work_item_revision
            and watch.provider_id == arm.scope.provider_id
            and watch.account_id == arm.scope.account_id
            and watch.object_type == "actions_run"
            and watch.event_type == "github_actions_completed"
            and work.state is WorkItemState.ACTIVE
            and watch.effective_state(now_ms) is EffectiveWatchState.ACTIVE
            and now_ms >= max(watch.not_before_ms, watch.updated_at_ms, work.updated_at_ms)
        )

    def arm_local_ci_notice(
        self, arm: LocalNoticeArmV1, *, now_ms: int,
    ) -> LocalNoticeArmV1:
        """Reserve one metadata-only local notice. No mutation of existing arms."""
        if type(arm) is not LocalNoticeArmV1:
            raise AttentionStoreError("INVALID_LOCAL_NOTICE_ARM")
        self._attention_contract(lambda: _timestamp(now_ms, "now_ms"))
        key = LOCAL_NOTICE_ARM_PREFIX + attention_stream_scope_digest(arm.scope)

        def _do(conn: sqlite3.Connection) -> LocalNoticeArmV1:
            if not self._local_notice_arm_is_current(conn, arm, now_ms):
                raise AttentionStoreError("STALE_LOCAL_NOTICE_ARM")
            existing = self._read_local_notice_arm_on_conn(conn, arm.scope)
            if existing is not None:
                if existing != arm:
                    raise AttentionStoreError("LOCAL_NOTICE_ARM_CONFLICT")
                return existing
            cursor, _ = self._attention_read_cursor_on_conn(conn, arm.scope)
            if cursor is not None:
                raise AttentionStoreError("LOCAL_NOTICE_REQUIRES_FRESH_SCOPE")
            if len(self._attention_keys_on_conn(conn, LOCAL_NOTICE_ARM_PREFIX)) >= MAX_LOCAL_NOTICE_ARMS:
                raise AttentionStoreError("LIMIT_EXCEEDED", "local_notice_arms")
            self._attention_insert_on_conn(conn, key, canonical_json(arm.to_dict()), arm.watch_id)
            return arm

        return self._execute_write(_do)

    def _stage_local_notice_on_conn(
        self, conn: sqlite3.Connection, scope: StreamScopeV1, review: AttentionReviewV1,
        *, now_ms: int,
    ) -> None:
        if review.disposition is not WakeDisposition.MATCHED or review.event_sha256 is None:
            return
        arm = self._read_local_notice_arm_on_conn(conn, scope)
        if arm is None or review.watch_ids != (arm.watch_id,) or review.stale_watch_ids:
            return
        if not self._local_notice_arm_is_current(conn, arm, now_ms):
            return
        key = LOCAL_NOTICE_PREFIX + review.scope_sha256
        if self._attention_read_optional_text_on_conn(conn, key) is not None:
            # The first result owns this one-shot scope. Validate stored custody
            # before treating it as an existing pending notice.
            self._read_local_ci_notice_on_conn(conn, scope)
            return
        event = self._attention_read_event_on_conn(conn, review.event_sha256)
        if event is None:
            raise AttentionStoreError("RECORD_INVALID", "local_notice_event")
        notice = PendingLocalNoticeV1(arm, review.review_id, review.event_sha256, event.content_sha256)
        self._attention_insert_on_conn(conn, key, canonical_json(notice.to_dict()), notice.notice_id)

    def _read_local_ci_notice_on_conn(
        self, conn: sqlite3.Connection, scope: StreamScopeV1,
    ) -> PendingLocalNoticeV1 | None:
        digest = attention_stream_scope_digest(scope)
        raw = self._attention_read_optional_text_on_conn(conn, LOCAL_NOTICE_PREFIX + digest)
        if raw is None:
            return None
        try:
            notice = PendingLocalNoticeV1.parse(json.loads(raw))
            if notice.arm != self._read_local_notice_arm_on_conn(conn, scope):
                raise ValueError("notice arm mismatch")
            review = self._attention_read_review(conn, REVIEW_PREFIX + digest + ":", notice.review_id)
            event = self._attention_read_event_on_conn(conn, notice.event_sha256)
            if (
                review.disposition is not WakeDisposition.MATCHED
                or review.watch_ids != (notice.arm.watch_id,)
                or review.stale_watch_ids
                or review.event_sha256 != notice.event_sha256
                or event is None
                or event.content_sha256 != notice.event_content_sha256
            ):
                raise ValueError("notice evidence mismatch")
        except (ValueError, RecursionError) as exc:
            raise AttentionStoreError("RECORD_INVALID", "local_notice") from exc
        return notice

    def read_local_ci_notice(self, scope: StreamScopeV1) -> PendingLocalNoticeV1 | None:
        """Read exact offline custody, even if the Watch was later paused."""
        with self._read_ctx() as conn:
            return self._read_local_ci_notice_on_conn(conn, scope)

    def _read_local_delivery_on_conn(
        self, conn: sqlite3.Connection, notice: PendingLocalNoticeV1,
    ) -> tuple[LocalDeliveryV1 | None, str | None]:
        key = LOCAL_DELIVERY_PREFIX + attention_stream_scope_digest(notice.arm.scope)
        raw = self._attention_read_optional_text_on_conn(conn, key)
        if raw is None:
            return None, None
        try:
            attempt = LocalDeliveryV1.parse(json.loads(raw))
            event = self._attention_read_event_on_conn(conn, notice.event_sha256)
            body = render_staged_ci_message(notice.arm.scope, event) if event is not None else None
            if (
                attempt.notice_id != notice.notice_id
                or attempt.recipient_id != notice.arm.recipient_id
                or event is None
                or body is None
                or message_digest(body) != attempt.message_sha256
                or event.recorded_at_ms > attempt.claimed_at_ms
            ):
                raise ValueError("local delivery notice mismatch")
        except (ValueError, RecursionError) as exc:
            raise AttentionStoreError("RECORD_INVALID", "local_delivery") from exc
        return attempt, raw

    def read_local_ci_notice_bundle(
        self, scope: StreamScopeV1,
    ) -> tuple[PendingLocalNoticeV1, EventReceiptV1, LocalDeliveryV1 | None] | None:
        """Read the immutable staging custody and current attempt state."""
        with self._read_ctx() as conn:
            # The state-meta receipts/witnesses are immutable. The only mutable
            # member in the bundle is delivery status; commits use an exact CAS.
            notice = self._read_local_ci_notice_on_conn(conn, scope)
            if notice is None:
                orphan = self._attention_read_optional_text_on_conn(
                    conn, LOCAL_DELIVERY_PREFIX + attention_stream_scope_digest(scope),
                )
                if orphan is not None:
                    raise AttentionStoreError("RECORD_INVALID", "orphan_local_delivery")
                return None
            event = self._attention_read_event_on_conn(conn, notice.event_sha256)
            if event is None:
                raise AttentionStoreError("RECORD_INVALID", "local_notice_event")
            delivery, _ = self._read_local_delivery_on_conn(conn, notice)
            return notice, event, delivery

    def claim_local_ci_delivery(
        self, scope: StreamScopeV1, expected: LocalDeliveryV1,
    ) -> bool:
        """One local attempt under current Watch/WorkItem; no I/O in transaction."""
        if type(expected) is not LocalDeliveryV1 or expected.state is not LocalDeliveryState.IN_FLIGHT:
            raise AttentionStoreError("INVALID_LOCAL_DELIVERY")
        now_ms = expected.claimed_at_ms
        key = LOCAL_DELIVERY_PREFIX + attention_stream_scope_digest(scope)

        def _do(conn: sqlite3.Connection) -> bool:
            notice = self._read_local_ci_notice_on_conn(conn, scope)
            if (
                notice is None
                or notice.notice_id != expected.notice_id
                or notice.arm.recipient_id != expected.recipient_id
            ):
                raise AttentionStoreError("LOCAL_DELIVERY_NOTICE_MISMATCH")
            previous, _ = self._read_local_delivery_on_conn(conn, notice)
            if previous is not None:
                if previous.attempt_id != expected.attempt_id:
                    raise AttentionStoreError("LOCAL_DELIVERY_BINDING_CONFLICT")
                return False
            if not self._local_notice_arm_is_current(conn, notice.arm, now_ms):
                return False
            cursor, _ = self._attention_read_cursor_on_conn(conn, scope)
            event = self._attention_read_event_on_conn(conn, notice.event_sha256)
            if cursor is None or event is None:
                raise AttentionStoreError("RECORD_INVALID", "local_delivery_source")
            message = render_staged_ci_message(scope, event)
            if message is None or message_digest(message) != expected.message_sha256:
                raise AttentionStoreError("LOCAL_DELIVERY_MESSAGE_MISMATCH")
            facts = {f.key: f.value for f in event.event.facts}
            if (
                cursor.coverage is not EventCoverageState.COMPLETE
                or cursor.token != f"github-ci-v1:{facts.get('attempt')}:{facts.get('conclusion')}"
                or cursor.updated_at_ms > now_ms
            ):
                return False
            self._attention_insert_on_conn(
                conn, key, canonical_json(expected.to_dict()), expected.attempt_id,
            )
            return True

        return self._execute_write(_do)

    def settle_local_ci_delivery(
        self, scope: StreamScopeV1, attempt_id: str, receipt: LocalAcceptanceV1 | None,
    ) -> LocalDeliveryV1:
        """Bind a previously performed lookup to this exact immutable attempt."""
        _digest_identifier(attempt_id, "attempt_id")
        key = LOCAL_DELIVERY_PREFIX + attention_stream_scope_digest(scope)

        def _do(conn: sqlite3.Connection) -> LocalDeliveryV1:
            notice = self._read_local_ci_notice_on_conn(conn, scope)
            if notice is None:
                raise AttentionStoreError("LOCAL_DELIVERY_NOTICE_MISMATCH")
            prior, text = self._read_local_delivery_on_conn(conn, notice)
            if prior is None or text is None or prior.attempt_id != attempt_id:
                raise AttentionStoreError("LOCAL_DELIVERY_ATTEMPT_MISMATCH")
            if prior.state is LocalDeliveryState.SINK_ACCEPTED and receipt is None:
                return prior
            updated = self._attention_contract(lambda: prior.settled(receipt))
            if prior.state is LocalDeliveryState.SINK_ACCEPTED and updated != prior:
                raise AttentionStoreError("LOCAL_ACCEPTANCE_BINDING_MISMATCH")
            if updated != prior:
                self._attention_cas_on_conn(conn, key, text, canonical_json(updated.to_dict()))
            return updated

        return self._execute_write(_do)

    def local_ci_loop_arm_is_current(
        self, plan: LocalLoopPlanV1, *, now_ms: int,
    ) -> bool:
        """Check a reserved loop's current source authority without another charge."""
        if type(plan) is not LocalLoopPlanV1:
            raise AttentionStoreError("INVALID_LOCAL_LOOP_PLAN")
        self._attention_contract(lambda: _timestamp(now_ms, "now_ms"))

        def _do(conn: sqlite3.Connection) -> bool:
            arm = self._read_local_notice_arm_on_conn(conn, plan.scope)
            return (
                arm is not None
                and arm.recipient_id == plan.recipient_id
                and self._local_notice_arm_is_current(conn, arm, now_ms)
            )

        # Keep the exact Watch and WorkItem reads on one snapshot, without
        # reserving the writer slot or holding a transaction across I/O.
        with self._read_ctx() as conn:
            conn.execute("BEGIN")
            try:
                return _do(conn)
            finally:
                conn.rollback()

    def reserve_local_ci_loop_cycle(
        self, plan: LocalLoopPlanV1, *, now_ms: int,
    ) -> tuple[str, LocalLoopBudgetV1 | None]:
        """Durably charge a bounded cycle before any read from the provider."""
        if type(plan) is not LocalLoopPlanV1:
            raise AttentionStoreError("INVALID_LOCAL_LOOP_PLAN")
        self._attention_contract(lambda: _timestamp(now_ms, "now_ms"))
        key = LOCAL_LOOP_BUDGET_PREFIX + attention_stream_scope_digest(plan.scope)

        def _do(conn: sqlite3.Connection) -> tuple[str, LocalLoopBudgetV1 | None]:
            text = self._attention_read_optional_text_on_conn(conn, key)
            prior = None
            if text is not None:
                try:
                    prior = LocalLoopBudgetV1.parse(json.loads(text))
                    if prior.plan.scope != plan.scope:
                        raise ValueError("budget scope mismatch")
                except (ValueError, RecursionError) as exc:
                    raise AttentionStoreError("RECORD_INVALID", "local_loop_budget") from exc
                if prior.plan != plan:
                    raise AttentionStoreError("LOCAL_LOOP_PLAN_CONFLICT")
            notice = self._read_local_ci_notice_on_conn(conn, plan.scope)
            if notice is not None and self._read_local_delivery_on_conn(conn, notice)[0] is not None:
                return "reconcile_only", prior
            if now_ms >= plan.deadline_ms:
                return "deadline_reached", prior
            if prior is None and plan.deadline_ms - now_ms > MAX_WINDOW_MS:
                raise AttentionStoreError("LOCAL_LOOP_WINDOW_TOO_LONG")
            arm = self._read_local_notice_arm_on_conn(conn, plan.scope)
            if arm is None or arm.recipient_id != plan.recipient_id:
                raise AttentionStoreError("LOCAL_LOOP_REQUIRES_MATCHING_ARM")
            if not self._local_notice_arm_is_current(conn, arm, now_ms):
                return "inactive_arm", prior
            if prior is not None:
                if now_ms < prior.last_cycle_ms:
                    return "clock_regressed", prior
                if prior.cycles_used >= plan.max_cycles:
                    return "budget_exhausted", prior
                if now_ms < prior.next_cycle_ms:
                    return "waiting", prior
                updated = prior.next(now_ms)
            else:
                updated = LocalLoopBudgetV1(plan, 1, now_ms)
            payload = canonical_json(updated.to_dict())
            if text is None:
                self._attention_insert_on_conn(conn, key, payload, plan.scope.stream_id)
            else:
                self._attention_cas_on_conn(conn, key, text, payload)
            return "reserved", updated

        return self._execute_write(_do)

    @staticmethod
    def _attention_decode_review(
        prefix: str, review_id: str, text: str
    ) -> AttentionReviewV1:
        try:
            review = AttentionReviewV1.parse(json.loads(text))
            if (
                prefix != f"{REVIEW_PREFIX}{review.scope_sha256}:"
                or review_id != review.review_id
            ):
                raise ValueError("review key mismatch")
        except ValueError as exc:
            raise AttentionStoreError("RECORD_INVALID", "attention_review") from exc
        return review

    def _attention_read_review(
        self,
        conn: sqlite3.Connection,
        prefix: str,
        review_id: str,
    ) -> AttentionReviewV1:
        _digest_identifier(review_id, "review_id")
        text = self._attention_read_text_on_conn(
            conn, prefix + review_id, "RECORD_INVALID", "missing_attention_review"
        )
        return self._attention_decode_review(prefix, review_id, text)

    def list_attention_reviews(
        self,
        scope: StreamScopeV1,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> tuple[AttentionReviewV1, ...]:
        """Read a bounded page in lexical review-id order; no acknowledgement."""
        prefix = f"{REVIEW_PREFIX}{attention_stream_scope_digest(scope)}:"
        lower = prefix if after is None else prefix + _digest_identifier(after, "after")
        if type(limit) is not int or not 1 <= limit <= 256:
            raise AttentionStoreError("INVALID_LIMIT", "attention_reviews")
        with self._read_ctx() as conn:
            rows = conn.execute(
                "SELECT key, value FROM state_meta WHERE key > ? AND key < ? ORDER BY key LIMIT ?",
                (lower, _upper_bound(prefix), limit),
            ).fetchall()
        return tuple(
            self._attention_decode_review(
                prefix, _cell(row, 0)[len(prefix) :], _cell(row, 1)
            )
            for row in rows
        )

    def read_event(self, identity: SourceIdentityV1) -> EventReceiptV1:
        return self._attention_read_event(identity)

    def read_cursor(self, scope: StreamScopeV1) -> CursorRecordV1 | None:
        return self._attention_read_cursor(scope)

    def read_page_witness(
        self, scope: StreamScopeV1, page_id: str
    ) -> PageWitnessV1 | None:
        return self._attention_read_page_witness(scope, page_id)

    def _attention_rows_on_conn(
        self, conn: sqlite3.Connection, prefix: str
    ) -> list[tuple[str, str]]:
        rows = conn.execute(
            "SELECT key, value FROM state_meta WHERE key >= ? AND key < ? ORDER BY key",
            (prefix, _upper_bound(prefix)),
        ).fetchall()
        return [(_cell(row, 0), _cell(row, 1)) for row in rows]

    def _attention_keys_on_conn(
        self, conn: sqlite3.Connection, prefix: str
    ) -> list[str]:
        """Keys only: counting and lookup never decode (or trip on) a value."""
        rows = conn.execute(
            "SELECT key FROM state_meta WHERE key >= ? AND key < ? ORDER BY key",
            (prefix, _upper_bound(prefix)),
        ).fetchall()
        return [_cell(row, 0) for row in rows]

    def _attention_work_items_on_conn(
        self, conn: sqlite3.Connection
    ) -> list[WorkItemRecordV1]:
        return [
            self._attention_decode(
                value, WorkItemRecordV1, key[len(WORK_ITEM_PREFIX) :], "work_item_id"
            )
            for key, value in self._attention_rows_on_conn(conn, WORK_ITEM_PREFIX)
        ]

    def _attention_watches_on_conn(
        self, conn: sqlite3.Connection, work_item_id: str | None = None
    ) -> list[WatchRecordV1]:
        prefix = (
            WATCH_PREFIX
            if work_item_id is None
            else attention_watch_parent_prefix(work_item_id)
        )
        return [
            self._attention_decode_watch(key, value)
            for key, value in self._attention_rows_on_conn(conn, prefix)
        ]

    def _attention_read_text_on_conn(
        self, conn: sqlite3.Connection, key: str, missing_code: str, detail: str
    ) -> str:
        row = conn.execute(
            "SELECT value FROM state_meta WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            raise AttentionStoreError(missing_code, detail)
        return _cell(row, 0)

    def _read_work_item_on_conn(
        self, conn: sqlite3.Connection, work_item_id: str
    ) -> tuple[WorkItemRecordV1, str]:
        text = self._attention_read_text_on_conn(
            conn,
            attention_work_item_key(work_item_id),
            "WORK_ITEM_NOT_FOUND",
            work_item_id,
        )
        return (
            self._attention_decode(
                text, WorkItemRecordV1, work_item_id, "work_item_id"
            ),
            text,
        )

    def _attention_watch_keys_for_on_conn(
        self, conn: sqlite3.Connection, watch_id: str
    ) -> list[str]:
        """Keys whose watch_id matches; malformed unrelated keys are ignored here."""
        _ident(watch_id)
        matches = []
        for key in self._attention_keys_on_conn(conn, WATCH_PREFIX):
            ids = _split_watch_key(key)
            if ids is not None and ids[1] == watch_id:
                matches.append(key)
        return matches

    def _read_watch_on_conn(
        self, conn: sqlite3.Connection, watch_id: str
    ) -> tuple[WatchRecordV1, str, str]:
        keys = self._attention_watch_keys_for_on_conn(conn, watch_id)
        if not keys:
            raise AttentionStoreError("WATCH_NOT_FOUND", watch_id)
        if len(keys) > 1:
            raise AttentionStoreError("RECORD_INVALID", f"{watch_id}: DUPLICATE_ID")
        text = self._attention_read_text_on_conn(
            conn, keys[0], "WATCH_NOT_FOUND", watch_id
        )
        return self._attention_decode_watch(keys[0], text), text, keys[0]

    # -- write primitives ----------------------------------------------------

    def _attention_insert_on_conn(
        self, conn: sqlite3.Connection, key: str, text: str, ident: str
    ) -> None:
        try:
            conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?)", (key, text))
        except sqlite3.IntegrityError as exc:
            raise AttentionStoreError("ALREADY_EXISTS", ident) from exc

    def _attention_cas_on_conn(
        self, conn: sqlite3.Connection, key: str, previous_text: str, new_text: str
    ) -> None:
        cursor = conn.execute(
            "UPDATE state_meta SET value=? WHERE key=? AND value=?",
            (new_text, key, previous_text),
        )
        if cursor.rowcount != 1:
            raise AttentionStoreError("STALE_REVISION", key)

    @staticmethod
    def _attention_contract(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except AttentionContractError as exc:
            raise AttentionStoreError(
                exc.code, exc.args[0] if exc.args else ""
            ) from exc

    @staticmethod
    def _attention_expected(
        current_revision: int, expected: object, ident: str
    ) -> None:
        if type(expected) is not int or expected < 1:
            raise AttentionStoreError("INVALID_REVISION", ident)
        if current_revision != expected:
            raise AttentionStoreError("STALE_REVISION", ident)

    @staticmethod
    def _attention_expected_cursor(
        current_revision: int, expected: object, ident: str
    ) -> None:
        if type(expected) is not int or expected < 0:
            raise AttentionStoreError("INVALID_REVISION", ident)
        if current_revision != expected:
            raise AttentionStoreError("STALE_REVISION", ident)

    # -- WorkItem API --------------------------------------------------------

    def create_work_item(self, record: WorkItemRecordV1) -> WorkItemRecordV1:
        if type(record) is not WorkItemRecordV1:
            raise AttentionStoreError("INVALID_RECORD")
        if record.state is not WorkItemState.ACTIVE or record.revision != 1:
            raise AttentionStoreError(
                "WORK_ITEM_MUST_START_ACTIVE", record.work_item_id
            )
        key = attention_work_item_key(record.work_item_id)

        def _do(conn: sqlite3.Connection) -> WorkItemRecordV1:
            if len(self._attention_keys_on_conn(conn, WORK_ITEM_PREFIX)) >= (
                MAX_WORK_ITEMS
            ):
                raise AttentionStoreError("LIMIT_EXCEEDED", "work_items")
            self._attention_insert_on_conn(
                conn, key, canonical_json(record.to_dict()), record.work_item_id
            )
            return record

        return self._execute_write(_do)

    def read_work_item(self, work_item_id: str) -> WorkItemRecordV1:
        with self._read_ctx() as conn:
            return self._read_work_item_on_conn(conn, work_item_id)[0]

    def list_work_items(self) -> list[WorkItemRecordV1]:
        with self._read_ctx() as conn:
            return self._attention_work_items_on_conn(conn)

    def transition_work_item(
        self,
        work_item_id: str,
        new_state: WorkItemState,
        *,
        expected_revision: int,
        now_ms: int,
    ) -> WorkItemRecordV1:
        def _do(conn: sqlite3.Connection) -> WorkItemRecordV1:
            current, current_text = self._read_work_item_on_conn(conn, work_item_id)
            self._attention_expected(current.revision, expected_revision, work_item_id)
            updated = self._attention_contract(
                lambda: current.transition(new_state, now_ms=now_ms)
            )
            self._attention_cas_on_conn(
                conn,
                attention_work_item_key(work_item_id),
                current_text,
                canonical_json(updated.to_dict()),
            )
            if updated.state is WorkItemState.CANCELLED:
                # Cancellation is the only cascading transition and shares this
                # transaction: either every child watch is cancelled or none is.
                # Only this WorkItem's key range is read, so an unrelated
                # corrupt watch cannot block it; a corrupt *child* still does.
                for watch in self._attention_watches_on_conn(conn, work_item_id):
                    if watch.state is WatchState.CANCELLED:
                        continue
                    cancelled = self._attention_contract(
                        lambda w=watch: w.transition(
                            WatchState.CANCELLED, now_ms=now_ms
                        )
                    )
                    self._attention_cas_on_conn(
                        conn,
                        attention_watch_key(work_item_id, watch.watch_id),
                        canonical_json(watch.to_dict()),
                        canonical_json(cancelled.to_dict()),
                    )
            return updated

        return self._execute_write(_do)

    # -- Watch API -----------------------------------------------------------

    def create_watch(self, record: WatchRecordV1, *, now_ms: int) -> WatchRecordV1:
        if type(record) is not WatchRecordV1:
            raise AttentionStoreError("INVALID_RECORD")
        if record.state is not WatchState.ACTIVE or record.revision != 1:
            raise AttentionStoreError("WATCH_MUST_START_ACTIVE", record.watch_id)
        stamp = self._attention_contract(lambda: record.effective_state(now_ms))
        if stamp is EffectiveWatchState.EXPIRED:
            raise AttentionStoreError("WATCH_EXPIRED", record.watch_id)
        key = attention_watch_key(record.expectation_id, record.watch_id)
        sibling_prefix = attention_watch_parent_prefix(record.expectation_id)

        def _do(conn: sqlite3.Connection) -> WatchRecordV1:
            parent, _ = self._read_work_item_on_conn(conn, record.expectation_id)
            if parent.state is not WorkItemState.ACTIVE:
                raise AttentionStoreError("WORK_ITEM_NOT_ACTIVE", record.expectation_id)
            # Keys only: counting and uniqueness never decode a stored value,
            # so an unrelated corrupt Watch cannot block creation.
            keys = self._attention_keys_on_conn(conn, WATCH_PREFIX)
            if self._attention_watch_keys_for_on_conn(conn, record.watch_id):
                raise AttentionStoreError("ALREADY_EXISTS", record.watch_id)
            if len(keys) >= MAX_WATCHES:
                raise AttentionStoreError("LIMIT_EXCEEDED", "watches")
            if sum(1 for k in keys if k.startswith(sibling_prefix)) >= (
                MAX_WATCHES_PER_WORK_ITEM
            ):
                raise AttentionStoreError("LIMIT_EXCEEDED", "watches_per_work_item")
            self._attention_insert_on_conn(
                conn, key, canonical_json(record.to_dict()), record.watch_id
            )
            return record

        return self._execute_write(_do)

    def read_watch(self, watch_id: str) -> WatchRecordV1:
        with self._read_ctx() as conn:
            return self._read_watch_on_conn(conn, watch_id)[0]

    def list_watches(self, work_item_id: str | None = None) -> list[WatchRecordV1]:
        """All Watches, or only one WorkItem's (a scoped scan that ignores others)."""
        with self._read_ctx() as conn:
            return self._attention_watches_on_conn(conn, work_item_id)

    def transition_watch(
        self,
        watch_id: str,
        new_state: WatchState,
        *,
        expected_revision: int,
        now_ms: int,
    ) -> WatchRecordV1:
        def _do(conn: sqlite3.Connection) -> WatchRecordV1:
            current, current_text, key = self._read_watch_on_conn(conn, watch_id)
            self._attention_expected(current.revision, expected_revision, watch_id)
            updated = self._attention_contract(
                lambda: current.transition(new_state, now_ms=now_ms)
            )
            if updated.state is WatchState.ACTIVE:
                parent, _ = self._read_work_item_on_conn(conn, current.expectation_id)
                if parent.state is not WorkItemState.ACTIVE:
                    raise AttentionStoreError(
                        "WORK_ITEM_NOT_ACTIVE", current.expectation_id
                    )
            self._attention_cas_on_conn(
                conn, key, current_text, canonical_json(updated.to_dict())
            )
            return updated

        return self._execute_write(_do)

    def list_active_watch_specs(self, *, now_ms: int) -> list[WatchSpecV1]:
        """Specs the P01 matcher may consume at ``now_ms``.

        Excludes paused, cancelled, and elapsed watches and any watch whose
        WorkItem is not active.  Both namespaces come from one SQL statement so
        the result is a single consistent snapshot.  This is the matcher feed:
        any corrupt row in either namespace refuses the whole listing rather
        than being skipped, because a silently shortened feed would read as
        "nothing to match".
        """
        with self._read_ctx() as conn:
            return self._active_attention_specs_on_conn(conn, now_ms)

    def _active_attention_specs_on_conn(
        self,
        conn: sqlite3.Connection,
        now_ms: int,
    ) -> list[WatchSpecV1]:
        if type(now_ms) is not int or now_ms < 0:
            raise AttentionStoreError("INVALID_TIMESTAMP", "now_ms")
        rows = conn.execute(
            "SELECT key, value FROM state_meta "
            "WHERE (key >= ? AND key < ?) OR (key >= ? AND key < ?) ORDER BY key",
            (
                WATCH_PREFIX,
                _upper_bound(WATCH_PREFIX),
                WORK_ITEM_PREFIX,
                _upper_bound(WORK_ITEM_PREFIX),
            ),
        ).fetchall()
        active_items: set[str] = set()
        watches: list[WatchRecordV1] = []
        for row in rows:
            key, value = _cell(row, 0), _cell(row, 1)
            if key.startswith(WORK_ITEM_PREFIX):
                item = self._attention_decode(
                    value,
                    WorkItemRecordV1,
                    key[len(WORK_ITEM_PREFIX) :],
                    "work_item_id",
                )
                if item.state is WorkItemState.ACTIVE:
                    active_items.add(item.work_item_id)
            else:
                watches.append(self._attention_decode_watch(key, value))
        return [
            w.to_spec()
            for w in sorted(watches, key=lambda w: w.watch_id)
            if w.expectation_id in active_items
            and w.effective_state(now_ms) is EffectiveWatchState.ACTIVE
        ]


__all__ = [
    "AttentionStoreError",
    "MAX_WATCHES",
    "MAX_WATCHES_PER_WORK_ITEM",
    "MAX_WORK_ITEMS",
    "SessionAttentionMixin",
    "WATCH_PREFIX",
    "WORK_ITEM_PREFIX",
    "attention_watch_key",
    "attention_watch_parent_prefix",
    "attention_work_item_key",
]
