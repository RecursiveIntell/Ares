"""One local CI notice delivery attempt, with explicit uncertain outcomes."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol

from .contracts import AttentionContractError, _timestamp
from .event_records import (
    EventReceiptV1,
    StreamScopeV1,
    _digest,
    _sha256_json,
    _strict_dict,
)
from .github_ci import (
    GitHubCITarget,
    GitHubReadError,
    _TERMINAL,
    _normalize,
    _positive,
    _pull_matches,
)
from .outbox import PendingLocalNoticeV1
from .records import identifier


class LocalDeliveryState(StrEnum):
    IN_FLIGHT = "in_flight"
    UNKNOWN = "unknown"
    SINK_ACCEPTED = "sink_accepted"


@dataclass(frozen=True)
class LocalDeliveryV1:
    """Immutable effect binding plus mutable attempt state, not user read receipt."""

    notice_id: str
    sink_id: str
    recipient_id: str
    message_sha256: str
    claimed_at_ms: int
    state: LocalDeliveryState
    receipt_sha256: str | None = None

    _SCHEMA = "ares.attention.local_delivery.v1"
    _FIELDS = frozenset({
        "schema",
        "notice_id",
        "sink_id",
        "recipient_id",
        "message_sha256",
        "claimed_at_ms",
        "state",
        "receipt_sha256",
    })

    def __post_init__(self) -> None:
        _digest(self.notice_id, "notice_id")
        identifier(self.sink_id, "sink_id")
        identifier(self.recipient_id, "recipient_id")
        _digest(self.message_sha256, "message_sha256")
        _timestamp(self.claimed_at_ms, "claimed_at_ms")
        if type(self.state) is not LocalDeliveryState or (
            (self.state is LocalDeliveryState.SINK_ACCEPTED)
            != (self.receipt_sha256 is not None)
        ):
            raise AttentionContractError("INVALID_LOCAL_DELIVERY_STATE")
        if self.receipt_sha256 is not None:
            _digest(self.receipt_sha256, "receipt_sha256")

    @property
    def attempt_id(self) -> str:
        return _sha256_json({
            "notice_id": self.notice_id,
            "sink_id": self.sink_id,
            "recipient_id": self.recipient_id,
            "message_sha256": self.message_sha256,
            "attempt": 1,
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self._SCHEMA,
            "notice_id": self.notice_id,
            "sink_id": self.sink_id,
            "recipient_id": self.recipient_id,
            "message_sha256": self.message_sha256,
            "claimed_at_ms": self.claimed_at_ms,
            "state": self.state.value,
            "receipt_sha256": self.receipt_sha256,
        }

    @classmethod
    def parse(cls, raw: object) -> LocalDeliveryV1:
        d = _strict_dict(raw, cls._FIELDS, "local_delivery")
        if d["schema"] != cls._SCHEMA:
            raise AttentionContractError("INVALID_LOCAL_DELIVERY")
        return cls(
            d["notice_id"],
            d["sink_id"],
            d["recipient_id"],
            d["message_sha256"],
            d["claimed_at_ms"],
            LocalDeliveryState(d["state"]),
            d["receipt_sha256"],
        )

    def settled(self, receipt: LocalAcceptanceV1 | None) -> LocalDeliveryV1:
        if receipt is None:
            return replace(self, state=LocalDeliveryState.UNKNOWN, receipt_sha256=None)
        if (
            type(receipt) is not LocalAcceptanceV1
            or receipt.attempt_id != self.attempt_id
        ):
            raise AttentionContractError("LOCAL_ACCEPTANCE_BINDING_MISMATCH")
        return replace(
            self,
            state=LocalDeliveryState.SINK_ACCEPTED,
            receipt_sha256=receipt.receipt_sha256,
        )


@dataclass(frozen=True)
class LocalAcceptanceV1:
    attempt_id: str
    receipt_sha256: str

    def __post_init__(self) -> None:
        _digest(self.attempt_id, "attempt_id")
        _digest(self.receipt_sha256, "receipt_sha256")


class LocalNoticeSink(Protocol):
    """One explicitly selected local sink; does not route to an external service."""

    sink_id: str
    recipient_id: str

    def accept(self, attempt: LocalDeliveryV1, message: str) -> LocalAcceptanceV1: ...
    def lookup(self, attempt: LocalDeliveryV1) -> LocalAcceptanceV1 | None: ...


class LocalDeliveryStore(Protocol):
    def read_local_ci_notice_bundle(
        self,
        scope: StreamScopeV1,
    ) -> tuple[PendingLocalNoticeV1, EventReceiptV1, LocalDeliveryV1 | None] | None: ...

    def claim_local_ci_delivery(
        self,
        scope: StreamScopeV1,
        expected: LocalDeliveryV1,
    ) -> bool: ...

    def settle_local_ci_delivery(
        self,
        scope: StreamScopeV1,
        attempt_id: str,
        receipt: LocalAcceptanceV1 | None,
    ) -> LocalDeliveryV1: ...


def message_digest(message: str) -> str:
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _message(
    target: GitHubCITarget,
    receipt: EventReceiptV1,
    attempt: int,
    conclusion: str,
) -> str | None:
    event = receipt.event
    expected = {
        "pr": str(target.pr),
        "head": target.head,
        "workflow": str(target.workflow),
        "run": str(target.run),
        "attempt": str(attempt),
        "conclusion": conclusion,
    }
    if (
        conclusion not in _TERMINAL
        or not _positive(attempt)
        or event.identity.provider_id != "github"
        or event.identity.account_id != target.repository
        or event.identity.object_type != "actions_run"
        or event.identity.remote_id != str(target.run)
        or event.identity.revision != f"attempt-{attempt}-terminal"
        or event.event_type != "github_actions_completed"
        or {f.key: f.value for f in event.facts} != expected
    ):
        return None
    return (
        f"{target.repository} PR #{target.pr} at {target.head}: "
        f"workflow {target.workflow}, run {target.run}, attempt {attempt}: {conclusion}."
    )


def render_staged_ci_message(
    scope: StreamScopeV1, receipt: EventReceiptV1
) -> str | None:
    """Render solely from the immutable exact-scope event, not provider text."""
    facts = {fact.key: fact.value for fact in receipt.event.facts}
    try:
        target = GitHubCITarget(
            scope.account_id,
            int(facts["pr"]),
            facts["head"],
            int(facts["workflow"]),
            int(facts["run"]),
        )
        attempt, conclusion = int(facts["attempt"]), facts["conclusion"]
    except KeyError, ValueError:
        return None
    if target.scope != scope:
        return None
    return _message(target, receipt, attempt, conclusion)


def deliver_one_local_ci_notice(
    db: LocalDeliveryStore,
    target: GitHubCITarget,
    read: Callable[[str], dict],
    sink: LocalNoticeSink,
    *,
    clock_ms: Callable[[], int],
) -> str:
    """Run one exact local attempt or recover it; never retry an uncertain send."""
    bundle = db.read_local_ci_notice_bundle(target.scope)
    if bundle is None:
        return "no_notice"
    notice, event, previous = bundle
    if sink.recipient_id != notice.arm.recipient_id:
        raise AttentionContractError("LOCAL_SINK_RECIPIENT_MISMATCH")
    if previous is not None:
        if previous.sink_id != sink.sink_id:
            raise AttentionContractError("LOCAL_SINK_ID_MISMATCH")
        if previous.state is LocalDeliveryState.SINK_ACCEPTED:
            return previous.state.value
        try:
            confirmed = sink.lookup(previous)
        except OSError, sqlite3.Error:
            confirmed = None
        return db.settle_local_ci_delivery(
            target.scope, previous.attempt_id, confirmed
        ).state.value
    try:
        if not _pull_matches(read(target.pull_path), target):
            return "not_current"
        attempt, conclusion = _normalize(read(target.run_path), target)
        if not _pull_matches(read(target.pull_path), target):
            return "not_current"
    except GitHubReadError:
        return "coverage_unknown"
    message = _message(target, event, attempt, conclusion)
    if message is None:
        return "not_current"
    record = LocalDeliveryV1(
        notice.notice_id,
        sink.sink_id,
        sink.recipient_id,
        message_digest(message),
        clock_ms(),
        LocalDeliveryState.IN_FLIGHT,
    )
    if not db.claim_local_ci_delivery(target.scope, record):
        return "not_claimed"
    try:
        confirmation = sink.accept(record, message)
    except OSError, sqlite3.Error:
        confirmation = None
    return db.settle_local_ci_delivery(
        target.scope, record.attempt_id, confirmation
    ).state.value
