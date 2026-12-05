"""Strict provider-neutral event receipt, cursor, and page witness records.

Only metadata admitted by ``ProviderEventV1`` or ``ProviderEventV2`` is persisted. These contracts
have no provider, network, model, clock, or effect behavior.  Caller-supplied
``recorded_at_ms`` is an observation timestamp, not a trusted clock.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Mapping, cast

from .contracts import (
    AttentionContractError,
    EventCoverageState,
    EventFactV1,
    OccurrenceTimeKind,
    OccurrenceTimeV2,
    ProviderEventV1,
    ProviderEventV2,
    SourceIdentityV1,
    _timestamp,
)
from .records import MAX_FACTS, canonical_json, identifier

STREAM_SCOPE_SCHEMA = "ares.attention.stream_scope.v1"
EVENT_RECEIPT_SCHEMA = "ares.attention.event_receipt.v1"
EVENT_RECEIPT_SCHEMA_V2 = "ares.attention.event_receipt.v2"
CURSOR_SCHEMA = "ares.attention.cursor.v1"
PAGE_REQUEST_SCHEMA = "ares.attention.page_request.v1"
PAGE_WITNESS_SCHEMA = "ares.attention.page_witness.v1"
PAGE_WITNESS_SCHEMA_V2 = "ares.attention.page_witness.v2"
EVENT_REFERENCE_SCHEMA = "ares.attention.event_reference.v1"

MAX_SCOPE_CHARS = 256
MAX_EVENT_TYPE_CHARS = 256
MAX_FACT_CHARS = 1024
MAX_PAGE_EVENTS = 256
MAX_CURSOR_TOKEN_BYTES = 4096
MAX_STREAM_ID_CHARS = 256
MAX_DIGEST_CHARS = 64
_HEX_SHA256 = re.compile(r"[0-9a-f]{64}")


def _bounded_text(value: object, field: str, limit: int) -> str:
    if type(value) is not str or not value.strip():
        raise AttentionContractError("INVALID_TEXT", field)
    if len(value) > limit:
        raise AttentionContractError("TEXT_TOO_LONG", field)
    return value


def _opaque_token(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise AttentionContractError("INVALID_CURSOR_TOKEN")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise AttentionContractError("INVALID_CURSOR_TOKEN") from exc
    if len(encoded) > MAX_CURSOR_TOKEN_BYTES:
        raise AttentionContractError("CURSOR_TOKEN_TOO_LONG")
    return value


def _revision(value: object, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if type(value) is not int or value < minimum:
        raise AttentionContractError("INVALID_REVISION")
    return value


def _digest(value: object, field: str) -> str:
    if type(value) is not str or not _HEX_SHA256.fullmatch(value):
        raise AttentionContractError("INVALID_DIGEST", field)
    return value


def _strict_dict(value: object, fields: frozenset[str], field: str) -> dict[str, Any]:
    if type(value) is not dict or set(value) != fields:
        raise AttentionContractError("INVALID_RECORD_FIELDS", field)
    return cast(dict[str, Any], value)


def _sha256_json(value: Mapping[str, Any]) -> str:
    try:
        encoded = canonical_json(value).encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise AttentionContractError("INVALID_UNICODE") from exc
    return hashlib.sha256(encoded).hexdigest()


def _identity_dict(identity: SourceIdentityV1) -> dict[str, str]:
    if type(identity) is not SourceIdentityV1:
        raise AttentionContractError("INVALID_EVENT_IDENTITY")
    result: dict[str, str] = {}
    for field in ("provider_id", "account_id", "object_type", "remote_id", "revision"):
        result[field] = _bounded_text(getattr(identity, field), field, MAX_SCOPE_CHARS)
    return result


def _identity_parse(value: object) -> SourceIdentityV1:
    fields = frozenset({
        "provider_id",
        "account_id",
        "object_type",
        "remote_id",
        "revision",
    })
    data = _strict_dict(value, fields, "identity")
    return SourceIdentityV1(**{field: data[field] for field in fields})


def _event_dict(event: ProviderEventV1) -> dict[str, Any]:
    if type(event) is not ProviderEventV1:
        raise AttentionContractError("INVALID_EVENT")
    event_type = _bounded_text(event.event_type, "event_type", MAX_EVENT_TYPE_CHARS)
    if type(event.occurred_at_ms) is not int or event.occurred_at_ms < 0:
        raise AttentionContractError("INVALID_TIMESTAMP", "occurred_at_ms")
    if type(event.facts) is not tuple or len(event.facts) > MAX_FACTS:
        raise AttentionContractError("INVALID_FACTS")
    facts: list[dict[str, str]] = []
    for fact in event.facts:
        if type(fact) is not EventFactV1:
            raise AttentionContractError("INVALID_FACTS")
        facts.append({
            "key": _bounded_text(fact.key, "fact.key", MAX_FACT_CHARS),
            "value": _bounded_text(fact.value, "fact.value", MAX_FACT_CHARS),
        })
    return {
        "identity": _identity_dict(event.identity),
        "event_type": event_type,
        "occurred_at_ms": event.occurred_at_ms,
        "facts": facts,
    }


def _event_parse(value: object) -> ProviderEventV1:
    data = _strict_dict(
        value,
        frozenset({"identity", "event_type", "occurred_at_ms", "facts"}),
        "event",
    )
    facts_raw = data["facts"]
    if type(facts_raw) is not list or len(facts_raw) > MAX_FACTS:
        raise AttentionContractError("INVALID_FACTS")
    facts: list[EventFactV1] = []
    for raw in facts_raw:
        fact = _strict_dict(raw, frozenset({"key", "value"}), "fact")
        facts.append(EventFactV1(fact["key"], fact["value"]))
    return ProviderEventV1(
        identity=_identity_parse(data["identity"]),
        event_type=data["event_type"],
        occurred_at_ms=data["occurred_at_ms"],
        facts=tuple(facts),
    )


def _event_dict_v2(event: ProviderEventV2) -> dict[str, Any]:
    if type(event) is not ProviderEventV2:
        raise AttentionContractError("INVALID_EVENT")
    event_type = _bounded_text(event.event_type, "event_type", MAX_EVENT_TYPE_CHARS)
    if type(event.facts) is not tuple or len(event.facts) > MAX_FACTS:
        raise AttentionContractError("INVALID_FACTS")
    facts = []
    for fact in event.facts:
        if type(fact) is not EventFactV1:
            raise AttentionContractError("INVALID_FACTS")
        facts.append({
            "key": _bounded_text(fact.key, "fact.key", MAX_FACT_CHARS),
            "value": _bounded_text(fact.value, "fact.value", MAX_FACT_CHARS),
        })
    if type(event.occurrence) is not OccurrenceTimeV2:
        raise AttentionContractError("INVALID_OCCURRENCE")
    occurrence: dict[str, Any] = {"kind": event.occurrence.kind.value}
    if event.occurrence.kind is OccurrenceTimeKind.KNOWN:
        occurrence["timestamp_ms"] = _timestamp(
            event.occurrence.timestamp_ms, "occurrence.timestamp_ms"
        )
    return {
        "identity": _identity_dict(event.identity),
        "event_type": event_type,
        "occurrence": occurrence,
        "facts": facts,
    }


def _event_parse_v2(value: object) -> ProviderEventV2:
    data = _strict_dict(
        value, frozenset({"identity", "event_type", "occurrence", "facts"}), "event"
    )
    raw = data["occurrence"]
    if type(raw) is not dict:
        raise AttentionContractError("INVALID_OCCURRENCE")
    kind = raw.get("kind")
    if kind == "known":
        occurrence_data = _strict_dict(
            raw, frozenset({"kind", "timestamp_ms"}), "occurrence"
        )
        occurrence = OccurrenceTimeV2.known(
            _timestamp(occurrence_data["timestamp_ms"], "occurrence.timestamp_ms")
        )
    elif kind == "unknown":
        _strict_dict(raw, frozenset({"kind"}), "occurrence")
        occurrence = OccurrenceTimeV2.unknown()
    else:
        raise AttentionContractError("INVALID_OCCURRENCE_KIND")
    facts_raw = data["facts"]
    if type(facts_raw) is not list or len(facts_raw) > MAX_FACTS:
        raise AttentionContractError("INVALID_FACTS")
    facts = []
    for item in facts_raw:
        fact = _strict_dict(item, frozenset({"key", "value"}), "fact")
        facts.append(EventFactV1(fact["key"], fact["value"]))
    event = ProviderEventV2(
        _identity_parse(data["identity"]), data["event_type"], occurrence, tuple(facts)
    )
    if tuple(facts) != event.facts:
        raise AttentionContractError("NON_CANONICAL_EVENT_FACTS")
    return event


def attention_event_identity_digest(identity: SourceIdentityV1) -> str:
    """Digest the exact versioned identity tuple; no normalization is applied."""
    return _sha256_json({
        "schema": "ares.attention.source_identity.v1",
        **_identity_dict(identity),
    })


def attention_stream_scope_digest(scope: StreamScopeV1) -> str:
    return _sha256_json(scope.to_dict())


def opaque_cursor_token_digest(token: str | None) -> str:
    """Hash token presence and bytes without interpreting or normalizing it."""
    checked = _opaque_token(token)
    return _sha256_json({"present": checked is not None, "token": checked})


@dataclass(frozen=True)
class StreamScopeV1:
    """Provider/account/stream identity that owns one opaque cursor."""

    provider_id: str
    account_id: str
    stream_id: str

    _FIELDS = frozenset({"schema", "provider_id", "account_id", "stream_id"})

    def __post_init__(self) -> None:
        _bounded_text(self.provider_id, "provider_id", MAX_SCOPE_CHARS)
        _bounded_text(self.account_id, "account_id", MAX_SCOPE_CHARS)
        _bounded_text(self.stream_id, "stream_id", MAX_STREAM_ID_CHARS)

    def to_dict(self) -> dict[str, str]:
        return {
            "schema": STREAM_SCOPE_SCHEMA,
            "provider_id": self.provider_id,
            "account_id": self.account_id,
            "stream_id": self.stream_id,
        }

    @classmethod
    def parse(cls, raw: object) -> StreamScopeV1:
        data = _strict_dict(raw, cls._FIELDS, "stream_scope")
        if data["schema"] != STREAM_SCOPE_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "stream_scope")
        return cls(data["provider_id"], data["account_id"], data["stream_id"])


@dataclass(frozen=True)
class EventReceiptV1:
    """Immutable metadata-only receipt for one exact source identity."""

    event: ProviderEventV1
    content_sha256: str
    recorded_at_ms: int

    _FIELDS = frozenset({"schema", "event", "content_sha256", "recorded_at_ms"})

    def __post_init__(self) -> None:
        payload = _event_dict(self.event)
        _digest(self.content_sha256, "content_sha256")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        expected = _sha256_json({"schema": EVENT_RECEIPT_SCHEMA, "event": payload})
        if self.content_sha256 != expected:
            raise AttentionContractError("DIGEST_MISMATCH", "content_sha256")

    @classmethod
    def create(cls, event: ProviderEventV1, *, recorded_at_ms: int) -> EventReceiptV1:
        payload = _event_dict(event)
        digest = _sha256_json({"schema": EVENT_RECEIPT_SCHEMA, "event": payload})
        return cls(event=event, content_sha256=digest, recorded_at_ms=recorded_at_ms)

    @property
    def identity_sha256(self) -> str:
        return attention_event_identity_digest(self.event.identity)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVENT_RECEIPT_SCHEMA,
            "event": _event_dict(self.event),
            "content_sha256": self.content_sha256,
            "recorded_at_ms": self.recorded_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> EventReceiptV1:
        data = _strict_dict(raw, cls._FIELDS, "event_receipt")
        if data["schema"] != EVENT_RECEIPT_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "event_receipt")
        return cls(
            event=_event_parse(data["event"]),
            content_sha256=data["content_sha256"],
            recorded_at_ms=data["recorded_at_ms"],
        )


@dataclass(frozen=True)
class EventReceiptV2:
    """Immutable metadata-only receipt with explicit occurrence-time certainty."""

    event: ProviderEventV2
    content_sha256: str
    recorded_at_ms: int

    _FIELDS = frozenset({"schema", "event", "content_sha256", "recorded_at_ms"})

    def __post_init__(self) -> None:
        payload = _event_dict_v2(self.event)
        _digest(self.content_sha256, "content_sha256")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        if self.content_sha256 != _sha256_json({
            "schema": EVENT_RECEIPT_SCHEMA_V2,
            "event": payload,
        }):
            raise AttentionContractError("DIGEST_MISMATCH", "content_sha256")

    @classmethod
    def create(cls, event: ProviderEventV2, *, recorded_at_ms: int) -> EventReceiptV2:
        payload = _event_dict_v2(event)
        return cls(
            event,
            _sha256_json({"schema": EVENT_RECEIPT_SCHEMA_V2, "event": payload}),
            recorded_at_ms,
        )

    @property
    def identity_sha256(self) -> str:
        return attention_event_identity_digest(self.event.identity)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EVENT_RECEIPT_SCHEMA_V2,
            "event": _event_dict_v2(self.event),
            "content_sha256": self.content_sha256,
            "recorded_at_ms": self.recorded_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> EventReceiptV2:
        data = _strict_dict(raw, cls._FIELDS, "event_receipt")
        if data["schema"] != EVENT_RECEIPT_SCHEMA_V2:
            raise AttentionContractError("UNKNOWN_SCHEMA", "event_receipt")
        return cls(
            _event_parse_v2(data["event"]),
            data["content_sha256"],
            data["recorded_at_ms"],
        )


def parse_event_receipt(raw: object) -> EventReceiptV1 | EventReceiptV2:
    """Decode exactly the declared receipt schema; never infer or fall back."""
    if type(raw) is not dict:
        raise AttentionContractError("INVALID_RECORD_FIELDS", "event_receipt")
    schema = cast(dict[str, object], raw).get("schema")
    if schema == EVENT_RECEIPT_SCHEMA:
        return EventReceiptV1.parse(raw)
    if schema == EVENT_RECEIPT_SCHEMA_V2:
        return EventReceiptV2.parse(raw)
    raise AttentionContractError("UNKNOWN_SCHEMA", "event_receipt")


@dataclass(frozen=True)
class CursorRecordV1:
    """Current opaque cursor and local revision for one exact stream scope."""

    scope: StreamScopeV1
    token: str | None
    revision: int
    coverage: EventCoverageState
    updated_at_ms: int

    _FIELDS = frozenset({
        "schema",
        "scope",
        "token",
        "revision",
        "coverage",
        "updated_at_ms",
    })

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        _opaque_token(self.token)
        _revision(self.revision)
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE")
        _timestamp(self.updated_at_ms, "updated_at_ms")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CURSOR_SCHEMA,
            "scope": self.scope.to_dict(),
            "token": self.token,
            "revision": self.revision,
            "coverage": self.coverage.value,
            "updated_at_ms": self.updated_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> CursorRecordV1:
        data = _strict_dict(raw, cls._FIELDS, "cursor")
        if data["schema"] != CURSOR_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "cursor")
        try:
            coverage = EventCoverageState(data["coverage"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_COVERAGE") from exc
        return cls(
            scope=StreamScopeV1.parse(data["scope"]),
            token=data["token"],
            revision=data["revision"],
            coverage=coverage,
            updated_at_ms=data["updated_at_ms"],
        )


@dataclass(frozen=True, order=True)
class EventReferenceV1:
    """Page-witness reference to an event identity and admitted content digest."""

    identity_sha256: str
    content_sha256: str

    _FIELDS = frozenset({"schema", "identity_sha256", "content_sha256"})

    def __post_init__(self) -> None:
        _digest(self.identity_sha256, "identity_sha256")
        _digest(self.content_sha256, "content_sha256")

    def to_dict(self) -> dict[str, str]:
        return {
            "schema": EVENT_REFERENCE_SCHEMA,
            "identity_sha256": self.identity_sha256,
            "content_sha256": self.content_sha256,
        }

    @classmethod
    def parse(cls, raw: object) -> EventReferenceV1:
        data = _strict_dict(raw, cls._FIELDS, "event_reference")
        if data["schema"] != EVENT_REFERENCE_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "event_reference")
        return cls(data["identity_sha256"], data["content_sha256"])


def _event_references(
    events: tuple[ProviderEventV1, ...], recorded_at_ms: int
) -> tuple[EventReferenceV1, ...]:
    refs: dict[str, EventReferenceV1] = {}
    for event in events:
        receipt = EventReceiptV1.create(event, recorded_at_ms=recorded_at_ms)
        reference = EventReferenceV1(receipt.identity_sha256, receipt.content_sha256)
        previous = refs.get(reference.identity_sha256)
        if previous is not None and previous.content_sha256 != reference.content_sha256:
            raise AttentionContractError("EVENT_IDENTITY_CONFLICT")
        refs[reference.identity_sha256] = reference
    return tuple(sorted(refs.values()))


@dataclass(frozen=True)
class PageRequestV1:
    """Caller-supplied metadata page; incomplete coverage cannot advance token."""

    scope: StreamScopeV1
    page_id: str
    expected_cursor_revision: int
    next_cursor_token: str | None
    coverage: EventCoverageState
    events: tuple[ProviderEventV1, ...]
    recorded_at_ms: int

    _FIELDS = frozenset({
        "schema",
        "scope",
        "page_id",
        "expected_cursor_revision",
        "next_cursor_token",
        "coverage",
        "events",
        "recorded_at_ms",
    })

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        identifier(self.page_id, "page_id")
        _revision(self.expected_cursor_revision, allow_zero=True)
        _opaque_token(self.next_cursor_token)
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE")
        if (
            self.coverage is EventCoverageState.COMPLETE
            and self.next_cursor_token is None
        ):
            raise AttentionContractError("COMPLETE_PAGE_REQUIRES_CURSOR_TOKEN")
        if (
            self.coverage is not EventCoverageState.COMPLETE
            and self.next_cursor_token is not None
        ):
            raise AttentionContractError("INCOMPLETE_COVERAGE_CURSOR_ADVANCE")
        if type(self.events) is not tuple or len(self.events) > MAX_PAGE_EVENTS:
            raise AttentionContractError("INVALID_EVENT_PAGE_SIZE")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        for event in self.events:
            _event_dict(event)
            if (
                event.identity.provider_id != self.scope.provider_id
                or event.identity.account_id != self.scope.account_id
            ):
                raise AttentionContractError("EVENT_SCOPE_MISMATCH")
        _event_references(self.events, self.recorded_at_ms)

    @property
    def event_references(self) -> tuple[EventReferenceV1, ...]:
        return _event_references(self.events, self.recorded_at_ms)

    @property
    def request_sha256(self) -> str:
        return _sha256_json({
            "schema": PAGE_REQUEST_SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token_sha256": opaque_cursor_token_digest(
                self.next_cursor_token
            ),
            "coverage": self.coverage.value,
            "event_references": [item.to_dict() for item in self.event_references],
        })

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PAGE_REQUEST_SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token": self.next_cursor_token,
            "coverage": self.coverage.value,
            "events": [_event_dict(event) for event in self.events],
            "recorded_at_ms": self.recorded_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> PageRequestV1:
        data = _strict_dict(raw, cls._FIELDS, "page_request")
        if data["schema"] != PAGE_REQUEST_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "page_request")
        events_raw = data["events"]
        if type(events_raw) is not list:
            raise AttentionContractError("INVALID_EVENT_PAGE_SIZE")
        try:
            coverage = EventCoverageState(data["coverage"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_COVERAGE") from exc
        return cls(
            scope=StreamScopeV1.parse(data["scope"]),
            page_id=data["page_id"],
            expected_cursor_revision=data["expected_cursor_revision"],
            next_cursor_token=data["next_cursor_token"],
            coverage=coverage,
            events=tuple(_event_parse(event) for event in events_raw),
            recorded_at_ms=data["recorded_at_ms"],
        )


@dataclass(frozen=True)
class PageRequestV2:
    """Caller-supplied metadata page with explicit occurrence-time certainty."""

    scope: StreamScopeV1
    page_id: str
    expected_cursor_revision: int
    next_cursor_token: str | None
    coverage: EventCoverageState
    events: tuple[ProviderEventV2, ...]
    recorded_at_ms: int

    _SCHEMA = "ares.attention.page_request.v2"
    _FIELDS = PageRequestV1._FIELDS

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        identifier(self.page_id, "page_id")
        _revision(self.expected_cursor_revision, allow_zero=True)
        _opaque_token(self.next_cursor_token)
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE")
        if (
            self.coverage is EventCoverageState.COMPLETE
            and self.next_cursor_token is None
        ):
            raise AttentionContractError("COMPLETE_PAGE_REQUIRES_CURSOR_TOKEN")
        if (
            self.coverage is not EventCoverageState.COMPLETE
            and self.next_cursor_token is not None
        ):
            raise AttentionContractError("INCOMPLETE_COVERAGE_CURSOR_ADVANCE")
        if type(self.events) is not tuple or len(self.events) > MAX_PAGE_EVENTS:
            raise AttentionContractError("INVALID_EVENT_PAGE_SIZE")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        for event in self.events:
            _event_dict_v2(event)
            if (
                event.identity.provider_id != self.scope.provider_id
                or event.identity.account_id != self.scope.account_id
            ):
                raise AttentionContractError("EVENT_SCOPE_MISMATCH")
        self.event_references

    @property
    def event_references(self) -> tuple[EventReferenceV1, ...]:
        refs: dict[str, EventReferenceV1] = {}
        for event in self.events:
            receipt = EventReceiptV2.create(event, recorded_at_ms=self.recorded_at_ms)
            ref = EventReferenceV1(receipt.identity_sha256, receipt.content_sha256)
            previous = refs.get(ref.identity_sha256)
            if previous is not None and previous.content_sha256 != ref.content_sha256:
                raise AttentionContractError("EVENT_IDENTITY_CONFLICT")
            refs[ref.identity_sha256] = ref
        return tuple(sorted(refs.values()))

    @property
    def request_sha256(self) -> str:
        return _sha256_json({
            "schema": self._SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token_sha256": opaque_cursor_token_digest(
                self.next_cursor_token
            ),
            "coverage": self.coverage.value,
            "event_references": [ref.to_dict() for ref in self.event_references],
        })

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self._SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token": self.next_cursor_token,
            "coverage": self.coverage.value,
            "events": [_event_dict_v2(event) for event in self.events],
            "recorded_at_ms": self.recorded_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> PageRequestV2:
        data = _strict_dict(raw, cls._FIELDS, "page_request")
        if data["schema"] != cls._SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "page_request")
        if type(data["events"]) is not list or len(data["events"]) > MAX_PAGE_EVENTS:
            raise AttentionContractError("INVALID_EVENT_PAGE_SIZE")
        try:
            coverage = EventCoverageState(data["coverage"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_COVERAGE") from exc
        return cls(
            StreamScopeV1.parse(data["scope"]),
            data["page_id"],
            data["expected_cursor_revision"],
            data["next_cursor_token"],
            coverage,
            tuple(_event_parse_v2(event) for event in data["events"]),
            data["recorded_at_ms"],
        )


@dataclass(frozen=True)
class PageWitnessV1:
    """Durable adapter assertion; not proof of provider-page completeness."""

    scope: StreamScopeV1
    page_id: str
    expected_cursor_revision: int
    resulting_cursor_revision: int
    prior_cursor_token_sha256: str
    resulting_cursor_token_sha256: str
    coverage: EventCoverageState
    event_references: tuple[EventReferenceV1, ...]
    request_sha256: str
    witness_sha256: str
    recorded_at_ms: int

    _FIELDS = frozenset({
        "schema",
        "scope",
        "page_id",
        "expected_cursor_revision",
        "resulting_cursor_revision",
        "prior_cursor_token_sha256",
        "resulting_cursor_token_sha256",
        "coverage",
        "event_references",
        "request_sha256",
        "witness_sha256",
        "recorded_at_ms",
    })

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        identifier(self.page_id, "page_id")
        _revision(self.expected_cursor_revision, allow_zero=True)
        _revision(self.resulting_cursor_revision)
        if self.resulting_cursor_revision != self.expected_cursor_revision + 1:
            raise AttentionContractError("INVALID_CURSOR_TRANSITION")
        _digest(self.prior_cursor_token_sha256, "prior_cursor_token_sha256")
        _digest(self.resulting_cursor_token_sha256, "resulting_cursor_token_sha256")
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE")
        if type(self.event_references) is not tuple or any(
            type(item) is not EventReferenceV1 for item in self.event_references
        ):
            raise AttentionContractError("INVALID_EVENT_REFERENCES")
        if tuple(sorted(set(self.event_references))) != self.event_references:
            raise AttentionContractError("NON_CANONICAL_EVENT_REFERENCES")
        _digest(self.request_sha256, "request_sha256")
        _digest(self.witness_sha256, "witness_sha256")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        if (
            self.coverage is not EventCoverageState.COMPLETE
            and self.prior_cursor_token_sha256 != self.resulting_cursor_token_sha256
        ):
            raise AttentionContractError("INCOMPLETE_COVERAGE_CURSOR_ADVANCE")
        request_token_digest = (
            self.resulting_cursor_token_sha256
            if self.coverage is EventCoverageState.COMPLETE
            else opaque_cursor_token_digest(None)
        )
        expected_request_digest = _sha256_json({
            "schema": PAGE_REQUEST_SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token_sha256": request_token_digest,
            "coverage": self.coverage.value,
            "event_references": [item.to_dict() for item in self.event_references],
        })
        if self.request_sha256 != expected_request_digest:
            raise AttentionContractError("DIGEST_MISMATCH", "request_sha256")
        if self.witness_sha256 != _sha256_json(self._unsigned_dict()):
            raise AttentionContractError("DIGEST_MISMATCH", "witness_sha256")

    @classmethod
    def create(
        cls,
        *,
        scope: StreamScopeV1,
        page_id: str,
        expected_cursor_revision: int,
        resulting_cursor_revision: int,
        prior_cursor_token_sha256: str,
        resulting_cursor_token_sha256: str,
        coverage: EventCoverageState,
        event_references: tuple[EventReferenceV1, ...],
        request_sha256: str,
        recorded_at_ms: int,
    ) -> PageWitnessV1:
        unsigned = {
            "schema": PAGE_WITNESS_SCHEMA,
            "scope": scope.to_dict(),
            "page_id": page_id,
            "expected_cursor_revision": expected_cursor_revision,
            "resulting_cursor_revision": resulting_cursor_revision,
            "prior_cursor_token_sha256": prior_cursor_token_sha256,
            "resulting_cursor_token_sha256": resulting_cursor_token_sha256,
            "coverage": coverage.value,
            "event_references": [item.to_dict() for item in event_references],
            "request_sha256": request_sha256,
            "recorded_at_ms": recorded_at_ms,
        }
        return cls(
            scope=scope,
            page_id=page_id,
            expected_cursor_revision=expected_cursor_revision,
            resulting_cursor_revision=resulting_cursor_revision,
            prior_cursor_token_sha256=prior_cursor_token_sha256,
            resulting_cursor_token_sha256=resulting_cursor_token_sha256,
            coverage=coverage,
            event_references=event_references,
            request_sha256=request_sha256,
            witness_sha256=_sha256_json(unsigned),
            recorded_at_ms=recorded_at_ms,
        )

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": PAGE_WITNESS_SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "resulting_cursor_revision": self.resulting_cursor_revision,
            "prior_cursor_token_sha256": self.prior_cursor_token_sha256,
            "resulting_cursor_token_sha256": self.resulting_cursor_token_sha256,
            "coverage": self.coverage.value,
            "event_references": [item.to_dict() for item in self.event_references],
            "request_sha256": self.request_sha256,
            "recorded_at_ms": self.recorded_at_ms,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "witness_sha256": self.witness_sha256}

    @classmethod
    def parse(cls, raw: object) -> PageWitnessV1:
        data = _strict_dict(raw, cls._FIELDS, "page_witness")
        if data["schema"] != PAGE_WITNESS_SCHEMA:
            raise AttentionContractError("UNKNOWN_SCHEMA", "page_witness")
        references_raw = data["event_references"]
        if type(references_raw) is not list:
            raise AttentionContractError("INVALID_EVENT_REFERENCES")
        try:
            coverage = EventCoverageState(data["coverage"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_COVERAGE") from exc
        return cls(
            scope=StreamScopeV1.parse(data["scope"]),
            page_id=data["page_id"],
            expected_cursor_revision=data["expected_cursor_revision"],
            resulting_cursor_revision=data["resulting_cursor_revision"],
            prior_cursor_token_sha256=data["prior_cursor_token_sha256"],
            resulting_cursor_token_sha256=data["resulting_cursor_token_sha256"],
            coverage=coverage,
            event_references=tuple(
                EventReferenceV1.parse(item) for item in references_raw
            ),
            request_sha256=data["request_sha256"],
            witness_sha256=data["witness_sha256"],
            recorded_at_ms=data["recorded_at_ms"],
        )


@dataclass(frozen=True)
class PageWitnessV2:
    """Durable V2 witness with the shared stream/page key identity."""

    scope: StreamScopeV1
    page_id: str
    expected_cursor_revision: int
    resulting_cursor_revision: int
    prior_cursor_token_sha256: str
    resulting_cursor_token_sha256: str
    coverage: EventCoverageState
    event_references: tuple[EventReferenceV1, ...]
    request_sha256: str
    witness_sha256: str
    recorded_at_ms: int

    _FIELDS = PageWitnessV1._FIELDS

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1:
            raise AttentionContractError("INVALID_STREAM_SCOPE")
        identifier(self.page_id, "page_id")
        _revision(self.expected_cursor_revision, allow_zero=True)
        _revision(self.resulting_cursor_revision)
        if self.resulting_cursor_revision != self.expected_cursor_revision + 1:
            raise AttentionContractError("INVALID_CURSOR_TRANSITION")
        _digest(self.prior_cursor_token_sha256, "prior_cursor_token_sha256")
        _digest(self.resulting_cursor_token_sha256, "resulting_cursor_token_sha256")
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE")
        if type(self.event_references) is not tuple or any(
            type(item) is not EventReferenceV1 for item in self.event_references
        ):
            raise AttentionContractError("INVALID_EVENT_REFERENCES")
        if tuple(sorted(set(self.event_references))) != self.event_references:
            raise AttentionContractError("NON_CANONICAL_EVENT_REFERENCES")
        _digest(self.request_sha256, "request_sha256")
        _digest(self.witness_sha256, "witness_sha256")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        if self.coverage is not EventCoverageState.COMPLETE and (
            self.prior_cursor_token_sha256 != self.resulting_cursor_token_sha256
        ):
            raise AttentionContractError("INCOMPLETE_COVERAGE_CURSOR_ADVANCE")
        request_token_digest = (
            self.resulting_cursor_token_sha256
            if self.coverage is EventCoverageState.COMPLETE
            else opaque_cursor_token_digest(None)
        )
        expected_request_digest = _sha256_json({
            "schema": PageRequestV2._SCHEMA,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "next_cursor_token_sha256": request_token_digest,
            "coverage": self.coverage.value,
            "event_references": [item.to_dict() for item in self.event_references],
        })
        if self.request_sha256 != expected_request_digest:
            raise AttentionContractError("DIGEST_MISMATCH", "request_sha256")
        if self.witness_sha256 != _sha256_json(self._unsigned_dict()):
            raise AttentionContractError("DIGEST_MISMATCH", "witness_sha256")

    @classmethod
    def create(cls, **values: Any) -> PageWitnessV2:
        unsigned = {
            "schema": PAGE_WITNESS_SCHEMA_V2,
            "scope": values["scope"].to_dict(),
            "page_id": values["page_id"],
            "expected_cursor_revision": values["expected_cursor_revision"],
            "resulting_cursor_revision": values["resulting_cursor_revision"],
            "prior_cursor_token_sha256": values["prior_cursor_token_sha256"],
            "resulting_cursor_token_sha256": values["resulting_cursor_token_sha256"],
            "coverage": values["coverage"].value,
            "event_references": [item.to_dict() for item in values["event_references"]],
            "request_sha256": values["request_sha256"],
            "recorded_at_ms": values["recorded_at_ms"],
        }
        return cls(**values, witness_sha256=_sha256_json(unsigned))

    def _unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": PAGE_WITNESS_SCHEMA_V2,
            "scope": self.scope.to_dict(),
            "page_id": self.page_id,
            "expected_cursor_revision": self.expected_cursor_revision,
            "resulting_cursor_revision": self.resulting_cursor_revision,
            "prior_cursor_token_sha256": self.prior_cursor_token_sha256,
            "resulting_cursor_token_sha256": self.resulting_cursor_token_sha256,
            "coverage": self.coverage.value,
            "event_references": [item.to_dict() for item in self.event_references],
            "request_sha256": self.request_sha256,
            "recorded_at_ms": self.recorded_at_ms,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self._unsigned_dict(), "witness_sha256": self.witness_sha256}

    @classmethod
    def parse(cls, raw: object) -> PageWitnessV2:
        data = _strict_dict(raw, cls._FIELDS, "page_witness")
        if data["schema"] != PAGE_WITNESS_SCHEMA_V2:
            raise AttentionContractError("UNKNOWN_SCHEMA", "page_witness")
        if type(data["event_references"]) is not list:
            raise AttentionContractError("INVALID_EVENT_REFERENCES")
        try:
            coverage = EventCoverageState(data["coverage"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_COVERAGE") from exc
        return cls(
            StreamScopeV1.parse(data["scope"]),
            data["page_id"],
            data["expected_cursor_revision"],
            data["resulting_cursor_revision"],
            data["prior_cursor_token_sha256"],
            data["resulting_cursor_token_sha256"],
            coverage,
            tuple(EventReferenceV1.parse(x) for x in data["event_references"]),
            data["request_sha256"],
            data["witness_sha256"],
            data["recorded_at_ms"],
        )


def parse_page_witness(raw: object) -> PageWitnessV1 | PageWitnessV2:
    if type(raw) is not dict:
        raise AttentionContractError("INVALID_RECORD_FIELDS", "page_witness")
    schema = cast(dict[str, object], raw).get("schema")
    if schema == PAGE_WITNESS_SCHEMA:
        return PageWitnessV1.parse(raw)
    if schema == PAGE_WITNESS_SCHEMA_V2:
        return PageWitnessV2.parse(raw)
    raise AttentionContractError("UNKNOWN_SCHEMA", "page_witness")


@dataclass(frozen=True)
class PageIngestResultV1:
    """An immutable page witness plus the stream cursor current at return time.

    ``current_cursor`` is not a historical cursor snapshot for
    ``page_witness``. On replay, later page ingests may have advanced it; callers
    must use the witness's resulting revision and token digest for page-specific
    transition evidence. The witness intentionally does not retain a historical
    opaque token value.
    """

    current_cursor: CursorRecordV1
    page_witness: PageWitnessV1
    event_receipts: tuple[EventReceiptV1, ...]
    replayed: bool

    def __post_init__(self) -> None:
        if (
            type(self.current_cursor) is not CursorRecordV1
            or type(self.page_witness) is not PageWitnessV1
        ):
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")
        if type(self.event_receipts) is not tuple or any(
            type(item) is not EventReceiptV1 for item in self.event_receipts
        ):
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")
        if type(self.replayed) is not bool:
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")


@dataclass(frozen=True)
class PageIngestResultV2:
    current_cursor: CursorRecordV1
    page_witness: PageWitnessV2
    event_receipts: tuple[EventReceiptV2, ...]
    replayed: bool

    def __post_init__(self) -> None:
        if (
            type(self.current_cursor) is not CursorRecordV1
            or type(self.page_witness) is not PageWitnessV2
        ):
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")
        if type(self.event_receipts) is not tuple or any(
            type(x) is not EventReceiptV2 for x in self.event_receipts
        ):
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")
        if type(self.replayed) is not bool:
            raise AttentionContractError("INVALID_PAGE_INGEST_RESULT")


__all__ = [
    "CursorRecordV1",
    "EventReceiptV1",
    "EventReferenceV1",
    "PageIngestResultV1",
    "PageRequestV1",
    "PageWitnessV1",
    "StreamScopeV1",
    "attention_event_identity_digest",
    "attention_stream_scope_digest",
    "opaque_cursor_token_digest",
]
