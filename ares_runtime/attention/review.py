"""Durable metadata-only attention review. Records are not execution authority."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from .contracts import AttentionContractError, EventCoverageState, _timestamp
from .event_records import _strict_dict
from .records import canonical_json, identifier
from .wake import WakeDecisionV1, WakeDisposition

_SCHEMA = "ares.attention.review.v1"
_FIELDS = frozenset({
    "schema",
    "page_id",
    "scope_sha256",
    "event_sha256",
    "coverage",
    "disposition",
    "watch_ids",
    "stale_watch_ids",
    "reason_code",
    "recorded_at_ms",
})
_SHA = re.compile(r"[0-9a-f]{64}")
_REASON = re.compile(r"[A-Z0-9_]{1,128}")


@dataclass(frozen=True)
class AttentionReviewV1:
    """One local review record; it never embeds provider content or a permit."""

    page_id: str
    scope_sha256: str
    event_sha256: str | None
    coverage: EventCoverageState
    disposition: WakeDisposition
    watch_ids: tuple[str, ...]
    stale_watch_ids: tuple[str, ...]
    reason_code: str
    recorded_at_ms: int

    def __post_init__(self) -> None:
        identifier(self.page_id, "page_id")
        _timestamp(self.recorded_at_ms, "recorded_at_ms")
        if type(self.scope_sha256) is not str or not _SHA.fullmatch(self.scope_sha256):
            raise AttentionContractError("INVALID_REVIEW_SCOPE")
        if self.event_sha256 is not None and (
            type(self.event_sha256) is not str or not _SHA.fullmatch(self.event_sha256)
        ):
            raise AttentionContractError("INVALID_REVIEW_EVENT")
        if type(self.coverage) is not EventCoverageState or (
            type(self.disposition) is not WakeDisposition
            or self.disposition is WakeDisposition.UNMATCHED
        ):
            raise AttentionContractError("INVALID_REVIEW_DISPOSITION")
        gap = self.disposition is WakeDisposition.GAP_RECONCILING
        if gap != (self.event_sha256 is None) or gap != (
            self.coverage is not EventCoverageState.COMPLETE
        ):
            raise AttentionContractError("INVALID_REVIEW_COVERAGE")
        for watches in (self.watch_ids, self.stale_watch_ids):
            if type(watches) is not tuple:
                raise AttentionContractError("INVALID_REVIEW_WATCHES")
            for watch_id in watches:
                identifier(watch_id, "watch_id")
            if tuple(sorted(set(watches))) != watches:
                raise AttentionContractError("INVALID_REVIEW_WATCHES")
        if set(self.watch_ids) & set(self.stale_watch_ids) or (
            gap and (self.watch_ids or self.stale_watch_ids)
        ):
            raise AttentionContractError("INVALID_REVIEW_WATCHES")
        if type(self.reason_code) is not str or not _REASON.fullmatch(self.reason_code):
            raise AttentionContractError("INVALID_REVIEW_REASON")

    @property
    def review_id(self) -> str:
        # Same event + effective match in a stream does not enqueue again
        # on adjacent/cached pages; a genuinely revised event is distinct.
        binding = (
            [
                self.scope_sha256,
                "event",
                self.event_sha256,
                self.disposition.value,
                self.watch_ids,
                self.stale_watch_ids,
            ]
            if self.event_sha256 is not None
            else [self.scope_sha256, "gap", self.page_id]
        )
        return hashlib.sha256(canonical_json({"binding": binding}).encode()).hexdigest()

    @classmethod
    def from_wake(
        cls,
        wake: WakeDecisionV1,
        *,
        page_id: str,
        scope_sha256: str,
        event_sha256: str | None,
        coverage: EventCoverageState,
        recorded_at_ms: int,
    ) -> AttentionReviewV1:
        return cls(
            page_id,
            scope_sha256,
            event_sha256,
            coverage,
            wake.disposition,
            wake.watch_ids,
            wake.stale_watch_ids,
            wake.reason_code,
            recorded_at_ms,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": _SCHEMA,
            "page_id": self.page_id,
            "scope_sha256": self.scope_sha256,
            "event_sha256": self.event_sha256,
            "coverage": self.coverage.value,
            "disposition": self.disposition.value,
            "watch_ids": list(self.watch_ids),
            "stale_watch_ids": list(self.stale_watch_ids),
            "reason_code": self.reason_code,
            "recorded_at_ms": self.recorded_at_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> AttentionReviewV1:
        data = _strict_dict(raw, _FIELDS, "attention_review")
        if data["schema"] != _SCHEMA:
            raise AttentionContractError("INVALID_REVIEW_RECORD")
        if (
            type(data["watch_ids"]) is not list
            or type(data["stale_watch_ids"]) is not list
        ):
            raise AttentionContractError("INVALID_REVIEW_WATCHES")
        try:
            coverage = EventCoverageState(data["coverage"])
            disposition = WakeDisposition(data["disposition"])
        except (TypeError, ValueError) as exc:
            raise AttentionContractError("INVALID_REVIEW_DISPOSITION") from exc
        return cls(
            data["page_id"],
            data["scope_sha256"],
            data["event_sha256"],
            coverage,
            disposition,
            tuple(data["watch_ids"]),
            tuple(data["stale_watch_ids"]),
            data["reason_code"],
            data["recorded_at_ms"],
        )
