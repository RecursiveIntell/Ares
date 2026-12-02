"""Explicit, bounded local-only CI supervisor, not an installed scheduler."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from .contracts import AttentionContractError, _timestamp
from .delivery import LocalDeliveryStore, LocalNoticeSink, deliver_one_local_ci_notice
from .event_records import StreamScopeV1, _strict_dict
from .github_ci import GitHubCITarget, poll_github_ci
from .records import identifier

MAX_WINDOW_MS = 24 * 60 * 60 * 1000


class LocalLoopDeadline(Exception):
    """Expired before using a provider observation."""


class LocalLoopClockRegressed(Exception):
    """Clock fell back within a worker run; no more reads are allowed."""


class LocalLoopArmInactive(Exception):
    """Current scoped source authorization no longer matches this plan."""


@dataclass(frozen=True)
class LocalLoopPlanV1:
    scope: StreamScopeV1
    sink_id: str
    recipient_id: str
    deadline_ms: int
    interval_ms: int
    max_cycles: int

    _SCHEMA = "ares.attention.local_ci_loop_plan.v1"
    _FIELDS = frozenset({
        "schema",
        "scope",
        "sink_id",
        "recipient_id",
        "deadline_ms",
        "interval_ms",
        "max_cycles",
    })

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1 or self.scope.provider_id != "github":
            raise AttentionContractError("INVALID_LOCAL_LOOP_SCOPE")
        identifier(self.sink_id, "sink_id")
        identifier(self.recipient_id, "recipient_id")
        _timestamp(self.deadline_ms, "deadline_ms")
        if (
            type(self.interval_ms) is not int
            or not 1000 <= self.interval_ms <= 60 * 60 * 1000
        ):
            raise AttentionContractError("INVALID_LOCAL_LOOP_INTERVAL")
        if type(self.max_cycles) is not int or not 1 <= self.max_cycles <= 360:
            raise AttentionContractError("INVALID_LOCAL_LOOP_BUDGET")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self._SCHEMA,
            "scope": self.scope.to_dict(),
            "sink_id": self.sink_id,
            "recipient_id": self.recipient_id,
            "deadline_ms": self.deadline_ms,
            "interval_ms": self.interval_ms,
            "max_cycles": self.max_cycles,
        }

    @classmethod
    def parse(cls, raw: object) -> LocalLoopPlanV1:
        d = _strict_dict(raw, cls._FIELDS, "local_ci_loop_plan")
        if d["schema"] != cls._SCHEMA:
            raise AttentionContractError("INVALID_LOCAL_LOOP_PLAN")
        return cls(
            StreamScopeV1.parse(d["scope"]),
            d["sink_id"],
            d["recipient_id"],
            d["deadline_ms"],
            d["interval_ms"],
            d["max_cycles"],
        )


@dataclass(frozen=True)
class LocalLoopBudgetV1:
    plan: LocalLoopPlanV1
    cycles_used: int
    last_cycle_ms: int

    _SCHEMA = "ares.attention.local_ci_loop_budget.v1"
    _FIELDS = frozenset({"schema", "plan", "cycles_used", "last_cycle_ms"})

    def __post_init__(self) -> None:
        if type(self.plan) is not LocalLoopPlanV1:
            raise AttentionContractError("INVALID_LOCAL_LOOP_PLAN")
        if (
            type(self.cycles_used) is not int
            or not 1 <= self.cycles_used <= self.plan.max_cycles
        ):
            raise AttentionContractError("INVALID_LOCAL_LOOP_BUDGET")
        _timestamp(self.last_cycle_ms, "last_cycle_ms")
        if self.last_cycle_ms >= self.plan.deadline_ms:
            raise AttentionContractError("INVALID_LOCAL_LOOP_BUDGET")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self._SCHEMA,
            "plan": self.plan.to_dict(),
            "cycles_used": self.cycles_used,
            "last_cycle_ms": self.last_cycle_ms,
        }

    @classmethod
    def parse(cls, raw: object) -> LocalLoopBudgetV1:
        d = _strict_dict(raw, cls._FIELDS, "local_ci_loop_budget")
        if d["schema"] != cls._SCHEMA:
            raise AttentionContractError("INVALID_LOCAL_LOOP_BUDGET")
        return cls(
            LocalLoopPlanV1.parse(d["plan"]), d["cycles_used"], d["last_cycle_ms"]
        )

    @property
    def next_cycle_ms(self) -> int:
        return min(self.last_cycle_ms + self.plan.interval_ms, self.plan.deadline_ms)

    def next(self, now_ms: int) -> LocalLoopBudgetV1:
        return replace(self, cycles_used=self.cycles_used + 1, last_cycle_ms=now_ms)


class LocalLoopStore(LocalDeliveryStore, Protocol):
    def local_ci_loop_arm_is_current(self, plan: LocalLoopPlanV1, *, now_ms: int) -> bool: ...

    def reserve_local_ci_loop_cycle(
        self,
        plan: LocalLoopPlanV1,
        *,
        now_ms: int,
    ) -> tuple[str, LocalLoopBudgetV1 | None]: ...


@dataclass(frozen=True)
class LocalLoopResult:
    state: str
    cycles_used: int
    last_source_state: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "cycles_used": self.cycles_used,
            "last_source_state": self.last_source_state,
        }


def run_local_ci_loop(
    db: LocalLoopStore,
    target: GitHubCITarget,
    plan: LocalLoopPlanV1,
    read: Callable[[str], dict],
    sink: LocalNoticeSink,
    *,
    clock_ms: Callable[[], int],
    sleep_ms: Callable[[int], None],
) -> LocalLoopResult:
    """Poll within a durable finite plan. Recovery alone never contacts GitHub."""
    if (target.scope, sink.sink_id, sink.recipient_id) != (
        plan.scope,
        plan.sink_id,
        plan.recipient_id,
    ):
        raise AttentionContractError("LOCAL_LOOP_BINDING_MISMATCH")
    last_source: str | None = None
    cycles_used = 0
    last_clock: int | None = None

    def observed_clock() -> int:
        nonlocal last_clock
        now = clock_ms()
        if last_clock is not None and now < last_clock:
            raise LocalLoopClockRegressed()
        last_clock = now
        return now

    def within_window() -> int:
        now = observed_clock()
        if now >= plan.deadline_ms:
            raise LocalLoopDeadline()
        return now

    def check_read_authority() -> None:
        now = within_window()
        current = db.local_ci_loop_arm_is_current(plan, now_ms=now)
        within_window()
        if not current:
            raise LocalLoopArmInactive()

    def bounded_read(path: str) -> dict:
        check_read_authority()
        try:
            return read(path)
        finally:
            check_read_authority()

    def no_read(_: str) -> dict:
        raise AttentionContractError("LOCAL_LOOP_RECOVERY_WOULD_POLL")

    while True:
        try:
            now = observed_clock()
        except LocalLoopClockRegressed:
            return LocalLoopResult("clock_regressed", cycles_used, last_source)
        status, budget = db.reserve_local_ci_loop_cycle(plan, now_ms=now)
        if budget is not None:
            cycles_used = budget.cycles_used
        if status == "waiting" and budget is not None:
            delay = budget.next_cycle_ms - now
            sleep_ms(delay)
            if clock_ms() <= now:
                return LocalLoopResult(
                    "clock_not_progressing", cycles_used, last_source
                )
            continue
        if status == "reconcile_only":
            state = deliver_one_local_ci_notice(
                db, target, no_read, sink, clock_ms=clock_ms
            )
            return LocalLoopResult(state, cycles_used, last_source)
        if status != "reserved":
            return LocalLoopResult(status, cycles_used, last_source)
        try:
            last_source, _ = poll_github_ci(
                db, target, bounded_read, now_ms=within_window()
            )
            if last_source == "not_current":
                return LocalLoopResult(last_source, cycles_used, last_source)
            if last_source == "coverage_unknown":
                continue
            state = deliver_one_local_ci_notice(
                db,
                target,
                bounded_read,
                sink,
                clock_ms=within_window,
            )
        except LocalLoopDeadline:
            return LocalLoopResult("deadline_reached", cycles_used, last_source)
        except LocalLoopArmInactive:
            return LocalLoopResult("inactive_arm", cycles_used, last_source)
        except LocalLoopClockRegressed:
            return LocalLoopResult("clock_regressed", cycles_used, last_source)
        if state not in {"no_notice", "coverage_unknown", "not_claimed"}:
            return LocalLoopResult(state, cycles_used, last_source)
