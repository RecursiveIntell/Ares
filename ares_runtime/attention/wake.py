"""Deterministic wake policy and the zero-token quiet path (plan P04).

This layer turns a matcher batch (:func:`replay_events`) plus the current
effective Watch view into operator-facing wake decisions. Decisions encoded
here:

* Six dispositions are defined by the plan: ``matched``, ``unmatched``,
  ``ambiguous``, ``stale_revised``, ``gap_reconciling``, ``needs_operator``.
  Only ``unmatched`` is quiet; every other disposition is mandatory review,
  and the decision record structurally rejects quiet-mandatory and
  review-optional combinations (this slice has no model or delivery path, so
  downstream consumers must themselves preserve mandatory review).
* An invalidated expectation never wakes as a live binding. A binding whose
  Watch is missing, non-active, or window-expired at evaluation time becomes
  ``stale_revised``. When the caller also supplies the Watch view the matcher
  actually used (``matched_watches``), a same-id Watch whose authored scope,
  event type, criteria, or window changed since matching is stale as well
  (``EXPECTATION_CHANGED``). Without the binding view, changed criteria are
  undetectable here and only the current-state checks apply.
* Matched, ambiguous, and operator-review results keep every binding visible:
  ``watch_ids`` is live-only on every branch and invalidated ids appear in
  ``stale_watch_ids``, including all-stale ``stale_revised`` results.
* Routine matched events are coalesced into one ordered wake projection per
  batch.
* Incomplete coverage never reads as "nothing happened": a batch over
  ``gap``/``cursor_expired``/``unavailable`` source state yields a visible
  ``gap_reconciling`` wake even when zero events were delivered, and a
  reconciliation-required replay under complete coverage still emits one.
* A genuinely complete, non-reconciling batch of purely unmatched events is
  the only quiet result.
* Every input boundary is type-checked and refused with a typed
  ``AttentionContractError``; nothing duck-types into a silent projection.

Projections here are derived state, rebuildable from durable Watch/Event
records; nothing in this module is canonical truth.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

from .contracts import (
    AttentionContractError,
    EventCoverageState,
    EventDecisionV1,
    EventReplayResultV1,
    MatchDisposition,
    SourceIdentityV1,
    WatchSpecV1,
    WatchState,
    _text,
    _timestamp,
)
from .matcher import _identity_key


class WakeDisposition(StrEnum):
    MATCHED = "matched"
    UNMATCHED = "unmatched"
    AMBIGUOUS = "ambiguous"
    STALE_REVISED = "stale_revised"
    GAP_RECONCILING = "gap_reconciling"
    NEEDS_OPERATOR = "needs_operator"


QUIET_DISPOSITIONS = frozenset({WakeDisposition.UNMATCHED})


@dataclass(frozen=True)
class WakeDecisionV1:
    identity: SourceIdentityV1 | None
    disposition: WakeDisposition
    watch_ids: tuple[str, ...]
    mandatory: bool
    reason_code: str
    stale_watch_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.disposition is not WakeDisposition.GAP_RECONCILING and (
            self.identity is None
        ):
            raise AttentionContractError("WAKE_REQUIRES_IDENTITY", self.reason_code)
        if self.identity is not None and type(self.identity) is not SourceIdentityV1:
            raise AttentionContractError("INVALID_EVENT_IDENTITY")
        if type(self.disposition) is not WakeDisposition:
            raise AttentionContractError("INVALID_WAKE_DISPOSITION")
        if type(self.watch_ids) is not tuple or (
            type(self.stale_watch_ids) is not tuple
        ):
            raise AttentionContractError("INVALID_WATCH_IDS")
        if any(type(w) is not str for w in self.watch_ids + self.stale_watch_ids):
            raise AttentionContractError("INVALID_WATCH_ID_MEMBER")
        if type(self.mandatory) is not bool:
            raise AttentionContractError("INVALID_MANDATORY_FLAG")
        if self.disposition in QUIET_DISPOSITIONS and self.mandatory:
            raise AttentionContractError("QUIET_CANNOT_BE_MANDATORY", self.reason_code)
        if self.disposition not in QUIET_DISPOSITIONS and not self.mandatory:
            raise AttentionContractError(
                "REVIEW_CANNOT_BE_SUPPRESSED", self.reason_code
            )
        if type(self.reason_code) is not str or not self.reason_code.strip():
            raise AttentionContractError("INVALID_TEXT", "wake.reason_code")


@dataclass(frozen=True)
class WakeBatchV1:
    coverage: EventCoverageState
    reconciliation_required: bool
    decisions: tuple[WakeDecisionV1, ...]

    def __post_init__(self) -> None:
        if type(self.coverage) is not EventCoverageState:
            raise AttentionContractError("INVALID_COVERAGE_STATE")
        if type(self.reconciliation_required) is not bool:
            raise AttentionContractError("INVALID_RECONCILIATION_FLAG")
        if type(self.decisions) is not tuple or any(
            type(d) is not WakeDecisionV1 for d in self.decisions
        ):
            raise AttentionContractError("INVALID_WAKE_DECISIONS")

    @property
    def quiet(self) -> bool:
        """True only for a complete, non-reconciling batch of unmatched events."""
        return (
            self.coverage is EventCoverageState.COMPLETE
            and not self.reconciliation_required
            and all(d.disposition in QUIET_DISPOSITIONS for d in self.decisions)
        )

    def wake_items(self) -> tuple[WakeDecisionV1, ...]:
        return tuple(
            sorted(
                (d for d in self.decisions if d.mandatory),
                key=lambda d: (
                    d.identity is None,
                    _identity_key(d.identity) if d.identity is not None else ("",) * 5,
                    d.disposition.value,
                    d.reason_code,
                ),
            )
        )


def _watch_view(watches: object, field: str) -> dict[str, WatchSpecV1]:
    if type(watches) not in (list, tuple):
        raise AttentionContractError("INVALID_WATCH_VIEW", field)
    by_id: dict[str, WatchSpecV1] = {}
    for watch in cast(Sequence[WatchSpecV1], watches):
        if type(watch) is not WatchSpecV1:
            raise AttentionContractError("INVALID_WATCH", field)
        if watch.watch_id in by_id:
            raise AttentionContractError(
                "DUPLICATE_WATCH_ID", f"{field}:{watch.watch_id}"
            )
        by_id[watch.watch_id] = watch
    return by_id


def _fingerprint(watch: WatchSpecV1) -> tuple[object, ...]:
    """Authored binding content; state and identity are compared separately."""
    return (
        watch.expectation_id,
        watch.provider_id,
        watch.account_id,
        watch.object_type,
        watch.event_type,
        tuple((fact.key, fact.value) for fact in watch.required_facts),
        watch.not_before_ms,
        watch.expires_at_ms,
    )


def _stale_reason(watch: WatchSpecV1 | None, now_ms: int) -> str | None:
    if watch is None:
        return "EXPECTATION_REMOVED"
    if watch.state is not WatchState.ACTIVE:
        return f"EXPECTATION_{watch.state.value.upper()}"
    if now_ms >= watch.expires_at_ms:
        return "EXPECTATION_EXPIRED"
    return None


def _binding_reason(
    binding: WatchSpecV1 | None, current: WatchSpecV1 | None, now_ms: int
) -> str | None:
    if binding is not None and binding.state is not WatchState.ACTIVE:
        # A non-active entry in the matcher's own binding view can never
        # ground a live wake, regardless of the current view.
        return f"BINDING_{binding.state.value.upper()}"
    reason = _stale_reason(current, now_ms)
    if reason is not None:
        return reason
    assert current is not None
    if binding is not None and _fingerprint(binding) != _fingerprint(current):
        return "EXPECTATION_CHANGED"
    return None


def _validate_decision(decision: object) -> EventDecisionV1:
    if type(decision) is not EventDecisionV1:
        raise AttentionContractError("INVALID_EVENT_DECISION")
    if type(decision.identity) is not SourceIdentityV1:
        raise AttentionContractError("INVALID_DECISION_IDENTITY")
    if type(decision.disposition) is not MatchDisposition:
        raise AttentionContractError("INVALID_MATCH_DISPOSITION")
    if type(decision.matched_watch_ids) is not tuple or any(
        type(w) is not str for w in decision.matched_watch_ids
    ):
        raise AttentionContractError("INVALID_DECISION_WATCH_IDS")
    if type(decision.delivery_count) is not int or decision.delivery_count < 1:
        raise AttentionContractError("INVALID_DELIVERY_COUNT")
    _text(decision.reason_code, "decision.reason_code")
    return decision


def evaluate_wakes(
    replay: EventReplayResultV1,
    watches: Sequence[WatchSpecV1],
    *,
    now_ms: int,
    matched_watches: Sequence[WatchSpecV1] | None = None,
) -> WakeBatchV1:
    """Project matcher decisions onto the plan's wake policy deterministically.

    ``replay`` must come from :func:`ares_runtime.attention.matcher.replay_events`
    for this batch; ``watches`` is the caller's current effective view.
    ``matched_watches`` is the Watch view the matcher was given; when supplied,
    same-id watches whose authored content changed between matching and now
    invalidate their bindings. No model, clock, provider, or filesystem input
    is consulted.
    """
    _timestamp(now_ms, "now_ms")
    if type(replay) is not EventReplayResultV1:
        raise AttentionContractError("INVALID_REPLAY_RESULT")
    if type(replay.coverage) is not EventCoverageState:
        raise AttentionContractError("INVALID_COVERAGE_STATE")
    if type(replay.reconciliation_required) is not bool:
        raise AttentionContractError("INVALID_RECONCILIATION_FLAG")
    if type(replay.decisions) is not tuple:
        raise AttentionContractError("INVALID_DECISIONS")
    decisions_in = tuple(_validate_decision(d) for d in replay.decisions)

    by_id = _watch_view(watches, "watches")
    bindings: dict[str, WatchSpecV1] | None = (
        None
        if matched_watches is None
        else _watch_view(matched_watches, "matched_watches")
    )

    if replay.coverage is not EventCoverageState.COMPLETE:
        if replay.decisions:
            raise AttentionContractError(
                "DECISIONS_UNDER_INCOMPLETE_COVERAGE",
                str(len(replay.decisions)),
            )
        gap = WakeDecisionV1(
            identity=None,
            disposition=WakeDisposition.GAP_RECONCILING,
            watch_ids=(),
            mandatory=True,
            reason_code=f"COVERAGE_{replay.coverage.value.upper()}",
        )
        return WakeBatchV1(
            coverage=replay.coverage,
            reconciliation_required=True,
            decisions=(gap,),
        )

    decisions: list[WakeDecisionV1] = []
    for event_decision in decisions_in:
        decisions.append(_project(event_decision, by_id, bindings, now_ms))
    if replay.reconciliation_required:
        # The matcher never raises this under complete coverage, but the
        # contract allows the combination; reconciliation-required must never
        # be silent, whatever its source.
        decisions.append(
            WakeDecisionV1(
                identity=None,
                disposition=WakeDisposition.GAP_RECONCILING,
                watch_ids=(),
                mandatory=True,
                reason_code="RECONCILIATION_REQUIRED",
            )
        )
    return WakeBatchV1(
        coverage=replay.coverage,
        reconciliation_required=replay.reconciliation_required,
        decisions=tuple(decisions),
    )


def _split_bindings(
    decision: EventDecisionV1,
    by_id: dict[str, WatchSpecV1],
    bindings: dict[str, WatchSpecV1] | None,
    now_ms: int,
) -> tuple[list[str], list[tuple[str, str]]]:
    live: list[str] = []
    stale: list[tuple[str, str]] = []
    for watch_id in decision.matched_watch_ids:
        current = by_id.get(watch_id)
        if bindings is not None and watch_id not in bindings:
            # The binding view claims to be authoritative for what the
            # matcher saw; a matched id it omits is unproven, never live.
            stale.append((watch_id, "MATCHED_VIEW_MISSING_BINDING"))
            continue
        reason = _binding_reason(
            None if bindings is None else bindings.get(watch_id), current, now_ms
        )
        if reason is None:
            live.append(watch_id)
        else:
            stale.append((watch_id, reason))
    return live, stale


def _project(
    decision: EventDecisionV1,
    by_id: dict[str, WatchSpecV1],
    bindings: dict[str, WatchSpecV1] | None,
    now_ms: int,
) -> WakeDecisionV1:
    if decision.disposition is MatchDisposition.UNMATCHED:
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.UNMATCHED,
            watch_ids=(),
            mandatory=False,
            reason_code="NO_EXACT_WATCH_MATCH",
        )
    if decision.disposition is MatchDisposition.IDENTITY_CONFLICT:
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.NEEDS_OPERATOR,
            watch_ids=(),
            mandatory=True,
            reason_code=decision.reason_code,
        )

    live, stale = _split_bindings(decision, by_id, bindings, now_ms)

    if decision.disposition is MatchDisposition.NEEDS_REVIEW:
        # Future-dated review precedence is preserved, but invalidated
        # bindings must not be presented as live.
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.NEEDS_OPERATOR,
            watch_ids=tuple(live),
            stale_watch_ids=tuple(sorted(watch_id for watch_id, _ in stale)),
            mandatory=True,
            reason_code=decision.reason_code,
        )

    if decision.disposition is MatchDisposition.AMBIGUOUS:
        # Ambiguity is mandatory operator review regardless of staleness of
        # individual watches: every matched binding stays visible, split
        # across live watch_ids and stale_watch_ids on all branches.
        if stale and not live:
            return WakeDecisionV1(
                identity=decision.identity,
                disposition=WakeDisposition.STALE_REVISED,
                watch_ids=(),
                stale_watch_ids=_stale_ids(stale),
                mandatory=True,
                reason_code=_merge_stale(stale),
            )
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.AMBIGUOUS,
            watch_ids=tuple(live),
            stale_watch_ids=_stale_ids(stale),
            mandatory=True,
            reason_code=(
                "MULTIPLE_WATCHES_MATCH_WITH_STALE_BINDING"
                if stale
                else "MULTIPLE_WATCHES_MATCH"
            ),
        )

    # MATCHED disposition.
    if stale and not live:
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.STALE_REVISED,
            watch_ids=(),
            stale_watch_ids=_stale_ids(stale),
            mandatory=True,
            reason_code=_merge_stale(stale),
        )
    if stale and live:
        # The live binding already forces the wake; stale ids stay visible in
        # the wake item so the operator sees the invalidated half.
        return WakeDecisionV1(
            identity=decision.identity,
            disposition=WakeDisposition.MATCHED,
            watch_ids=tuple(live),
            stale_watch_ids=_stale_ids(stale),
            mandatory=True,
            reason_code="EXACT_WATCH_MATCH_WITH_STALE_BINDING",
        )
    return WakeDecisionV1(
        identity=decision.identity,
        disposition=WakeDisposition.MATCHED,
        watch_ids=tuple(live),
        mandatory=True,
        reason_code="EXACT_WATCH_MATCH",
    )


def _stale_ids(stale: list[tuple[str, str]]) -> tuple[str, ...]:
    return tuple(sorted(watch_id for watch_id, _ in stale))


def _merge_stale(stale: list[tuple[str, str]]) -> str:
    reasons = sorted({reason for _, reason in stale})
    return "+".join(reasons)


__all__ = [
    "QUIET_DISPOSITIONS",
    "WakeBatchV1",
    "WakeDecisionV1",
    "WakeDisposition",
    "evaluate_wakes",
]
