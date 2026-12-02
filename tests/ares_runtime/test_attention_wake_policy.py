"""P04 deterministic wake policy: mandatory wakes and the zero-token quiet path.

Offline only: synthetic events/Watches, in-memory replay, no model, provider,
database, clock, or effect path. Asserts the plan's P04 gate properties.
"""

from __future__ import annotations

import pytest

from ares_runtime.attention import (
    EventCoverageState,
    EventDecisionV1,
    EventFactV1,
    EventReplayResultV1,
    MatchDisposition,
    ProviderEventV1,
    SourceIdentityV1,
    WatchSpecV1,
    WatchState,
    WakeDecisionV1,
    WakeDisposition,
    evaluate_wakes,
    replay_events,
)
from ares_runtime.attention.contracts import AttentionContractError

T0 = 1_000
NOW = 5_000
HORIZON = 10_000


def identity(remote_id="msg-1", revision="r1", account="acct-a"):
    return SourceIdentityV1(
        provider_id="synthetic",
        account_id=account,
        object_type="message",
        remote_id=remote_id,
        revision=revision,
    )


def evt(
    *,
    remote_id="msg-1",
    revision="r1",
    value="alpha",
    occurred_at_ms=T0,
    event_type="arrived",
    account="acct-a",
):
    return ProviderEventV1(
        identity=identity(remote_id, revision, account),
        event_type=event_type,
        occurred_at_ms=occurred_at_ms,
        facts=(EventFactV1("label", value),),
    )


def watch(
    watch_id="w-1",
    *,
    event_type="arrived",
    value="alpha",
    state=WatchState.ACTIVE,
    not_before_ms=0,
    expires_at_ms=HORIZON,
    account="acct-a",
):
    return WatchSpecV1(
        watch_id=watch_id,
        expectation_id=f"exp-{watch_id}",
        provider_id="synthetic",
        account_id=account,
        object_type="message",
        event_type=event_type,
        required_facts=(EventFactV1("label", value),),
        not_before_ms=not_before_ms,
        expires_at_ms=expires_at_ms,
        state=state,
    )


def replay_for(
    *events, coverage=EventCoverageState.COMPLETE, watches=(watch(),), now_ms=NOW
):
    return replay_events(
        tuple(events), tuple(watches), evaluated_at_ms=now_ms, coverage=coverage
    )


# --------------------------------------------------------------------------
# Mandatory wake for exact Watch matches
# --------------------------------------------------------------------------


def test_exact_match_is_mandatory_review():
    replay = replay_for(evt())
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    assert batch.quiet is False
    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.MATCHED
    assert decision.mandatory is True
    assert decision.watch_ids == ("w-1",)
    assert decision.reason_code == "EXACT_WATCH_MATCH"
    assert batch.wake_items() == (decision,)


def test_unmatched_events_are_the_only_quiet_result():
    replay = replay_for(evt(value="beta"))
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    assert batch.quiet is True
    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.UNMATCHED
    assert decision.mandatory is False
    assert batch.wake_items() == ()


def test_complete_empty_batch_is_quiet():
    batch = evaluate_wakes(replay_for(), [], now_ms=NOW)
    assert batch.quiet is True
    assert batch.decisions == ()


# --------------------------------------------------------------------------
# Explicit ambiguity
# --------------------------------------------------------------------------


def test_multiple_live_watches_produce_one_ambiguous_wake():
    watches = [watch("w-1"), watch("w-2")]
    replay = replay_for(evt(), watches=watches)
    batch = evaluate_wakes(replay, watches, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.AMBIGUOUS
    assert decision.mandatory is True
    assert decision.watch_ids == ("w-1", "w-2")


# --------------------------------------------------------------------------
# Changed/cancelled expectations invalidate the prior binding
# --------------------------------------------------------------------------


def test_cancelled_expectation_turns_match_into_stale_wake():
    # Matcher saw the watch as active at eval time; the current view shows it
    # cancelled: the wake must invalidate the binding, not silently stay quiet.
    replay = replay_for(evt())
    batch = evaluate_wakes(replay, [watch(state=WatchState.CANCELLED)], now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.STALE_REVISED
    assert decision.mandatory is True
    assert decision.watch_ids == ()
    assert decision.stale_watch_ids == ("w-1",)
    assert "CANCELLED" in decision.reason_code


def test_expired_expectation_reports_stale_and_lists_all_expired_bindings():
    stale = [
        watch("w-1", expires_at_ms=NOW),  # window elapsed at exactly NOW
        watch("w-2", state=WatchState.PAUSED),
    ]
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.MATCHED,
                matched_watch_ids=("w-1", "w-2"),
                delivery_count=1,
                reason_code="EXACT_WATCH_MATCH",
            ),
        ),
    )
    batch = evaluate_wakes(replay, stale, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.STALE_REVISED
    assert decision.watch_ids == ()
    assert decision.stale_watch_ids == ("w-1", "w-2")
    assert decision.reason_code == "EXPECTATION_EXPIRED+EXPECTATION_PAUSED"


def test_removed_expectation_invalidates_binding():
    replay = replay_for(evt())
    batch = evaluate_wakes(replay, [], now_ms=NOW)  # Watch no longer exists

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.STALE_REVISED
    assert decision.mandatory is True
    assert decision.reason_code == "EXPECTATION_REMOVED"


def test_partially_stale_match_still_wakes_and_keeps_stale_ids_visible():
    watches = [watch("w-live"), watch("w-dead", state=WatchState.CANCELLED)]
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.MATCHED,
                matched_watch_ids=("w-live", "w-dead"),
                delivery_count=1,
                reason_code="EXACT_WATCH_MATCH",
            ),
        ),
    )
    batch = evaluate_wakes(replay, watches, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.MATCHED
    assert decision.watch_ids == ("w-live",)
    assert decision.stale_watch_ids == ("w-dead",)
    assert decision.reason_code == "EXACT_WATCH_MATCH_WITH_STALE_BINDING"
    assert decision.mandatory is True


def test_partially_stale_ambiguous_wake_keeps_every_binding_visible():
    watches = [
        watch("w-live-a"),
        watch("w-live-b"),
        watch("w-dead", state=WatchState.CANCELLED),
    ]
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.AMBIGUOUS,
                matched_watch_ids=("w-live-a", "w-live-b", "w-dead"),
                delivery_count=1,
                reason_code="MULTIPLE_WATCHES_MATCH",
            ),
        ),
    )
    batch = evaluate_wakes(replay, watches, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.AMBIGUOUS
    assert decision.watch_ids == ("w-live-a", "w-live-b")
    assert decision.stale_watch_ids == ("w-dead",)
    assert decision.mandatory is True
    assert decision.reason_code == "MULTIPLE_WATCHES_MATCH_WITH_STALE_BINDING"


def test_complete_reconciliation_required_never_sleeps():
    # The matcher never produces this combination, but the contract allows it;
    # a reconciliation-required batch must carry an operator-visible wake.
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=True,
        decisions=(),
    )
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    assert batch.quiet is False
    (decision,) = batch.wake_items()
    assert decision.disposition is WakeDisposition.GAP_RECONCILING
    assert decision.mandatory is True
    assert decision.reason_code == "RECONCILIATION_REQUIRED"


def test_complete_reconciliation_appends_wake_beside_decisions():
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=True,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.UNMATCHED,
                matched_watch_ids=(),
                delivery_count=1,
                reason_code="NO_EXACT_WATCH_MATCH",
            ),
        ),
    )
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    assert len(batch.decisions) == 2
    assert batch.quiet is False
    assert [d.disposition for d in batch.wake_items()] == [
        WakeDisposition.GAP_RECONCILING
    ]


# --------------------------------------------------------------------------
# Gap reconciliation is never hidden by an empty result
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "coverage",
    [
        EventCoverageState.GAP,
        EventCoverageState.CURSOR_EXPIRED,
        EventCoverageState.UNAVAILABLE,
    ],
)
def test_incomplete_coverage_wakes_even_with_zero_events(coverage):
    replay = replay_for(coverage=coverage)  # empty decisions by matcher design
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    assert batch.quiet is False
    assert batch.reconciliation_required is True
    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.GAP_RECONCILING
    assert decision.identity is None
    assert decision.mandatory is True
    assert decision.reason_code == f"COVERAGE_{coverage.value.upper()}"
    assert batch.wake_items() == (decision,)


# --------------------------------------------------------------------------
# Operator-forced review paths (needs_operator, identity conflicts)
# --------------------------------------------------------------------------


def test_future_event_wake_is_operator_review():
    watches = [watch(not_before_ms=0, expires_at_ms=HORIZON)]
    replay = replay_for(evt(occurred_at_ms=NOW + 1), watches=watches, now_ms=NOW)
    batch = evaluate_wakes(replay, watches, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.NEEDS_OPERATOR
    assert decision.mandatory is True
    assert decision.reason_code == "EVENT_AFTER_EVALUATION_TIME"
    assert decision.watch_ids == ("w-1",)
    assert decision.stale_watch_ids == ()


def test_future_event_with_cancelled_binding_keeps_review_but_marks_ids_stale():
    watches = [watch(not_before_ms=0, expires_at_ms=HORIZON)]
    replay = replay_for(evt(occurred_at_ms=NOW + 1), watches=watches, now_ms=NOW)
    # Current view: the matched watch was cancelled after matching.
    current = [watch(state=WatchState.CANCELLED)]
    batch = evaluate_wakes(replay, current, now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.NEEDS_OPERATOR
    assert decision.mandatory is True
    # The invalidated id must not be presented as a live binding.
    assert decision.watch_ids == ()
    assert decision.stale_watch_ids == ("w-1",)


def test_changed_active_criteria_invalidates_binding_via_matched_view():
    binding = watch("w-1", value="alpha")
    current_changed = watch("w-1", value="renamed-criterion")
    replay = replay_for(evt(value="alpha"), watches=[binding], now_ms=NOW)

    # Without the matcher's binding view, state checks alone still say live.
    live_batch = evaluate_wakes(replay, [current_changed], now_ms=NOW)
    (live,) = live_batch.decisions
    assert live.disposition is WakeDisposition.MATCHED

    # With the binding view, changed authored criteria invalidate the binding:
    # STALE_REVISED keeps watch_ids live-only (empty here) and lists the
    # invalidated ids in stale_watch_ids.
    batch = evaluate_wakes(
        replay, [current_changed], now_ms=NOW, matched_watches=[binding]
    )
    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.STALE_REVISED
    assert decision.watch_ids == ()
    assert decision.stale_watch_ids == ("w-1",)
    assert decision.reason_code == "EXPECTATION_CHANGED"
    assert decision.mandatory is True


def test_changed_criteria_with_removed_current_watch_reports_removal():
    # When the current view no longer lists the watch at all, removal takes
    # precedence over the change reason.
    binding = watch("w-1", value="alpha")
    replay = replay_for(evt(value="alpha"), watches=[binding], now_ms=NOW)
    batch = evaluate_wakes(replay, [], now_ms=NOW, matched_watches=[binding])

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.STALE_REVISED
    assert decision.reason_code == "EXPECTATION_REMOVED"
    assert decision.watch_ids == ()
    assert decision.stale_watch_ids == ("w-1",)


def test_unchanged_matched_view_keeps_binding_live():
    binding = watch("w-1", value="alpha")
    same_copy = watch("w-1", value="alpha")
    replay = replay_for(evt(value="alpha"), watches=[binding], now_ms=NOW)
    batch = evaluate_wakes(replay, [same_copy], now_ms=NOW, matched_watches=[binding])

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.MATCHED
    assert decision.reason_code == "EXACT_WATCH_MATCH"
    assert decision.stale_watch_ids == ()


def test_identity_conflict_is_operator_review():
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.IDENTITY_CONFLICT,
                matched_watch_ids=(),
                delivery_count=2,
                reason_code="SAME_IDENTITY_DIFFERENT_PAYLOAD",
            ),
        ),
    )
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW)

    (decision,) = batch.decisions
    assert decision.disposition is WakeDisposition.NEEDS_OPERATOR
    assert decision.mandatory is True
    assert decision.reason_code == "SAME_IDENTITY_DIFFERENT_PAYLOAD"


# --------------------------------------------------------------------------
# Suppression is structurally impossible
# --------------------------------------------------------------------------


def test_quiet_and_mandatory_are_exclusive_by_construction():
    with pytest.raises(AttentionContractError, match="QUIET_CANNOT_BE_MANDATORY"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.UNMATCHED,
            watch_ids=(),
            mandatory=True,
            reason_code="model_said_suppress",
        )
    with pytest.raises(AttentionContractError, match="REVIEW_CANNOT_BE_SUPPRESSED"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.AMBIGUOUS,
            watch_ids=("w-1",),
            mandatory=False,
            reason_code="model_said_lower_risk",
        )


def test_mandatory_flag_must_be_strict_bool():
    # A truthy non-bool must not smuggle a review wake through the structural
    # boundary (e.g. mandatory=1 or "true").
    with pytest.raises(AttentionContractError, match="INVALID_MANDATORY_FLAG"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.AMBIGUOUS,
            watch_ids=("w-1",),
            mandatory=1,  # type: ignore[assignment]
            reason_code="truthy_non_bool",
        )
    with pytest.raises(AttentionContractError, match="INVALID_MANDATORY_FLAG"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.UNMATCHED,
            watch_ids=(),
            mandatory=0,  # type: ignore[assignment]
            reason_code="falsy_non_bool",
        )


def test_wake_batch_validates_construction():
    from ares_runtime.attention import WakeBatchV1

    with pytest.raises(AttentionContractError, match="INVALID_COVERAGE_STATE"):
        WakeBatchV1(
            coverage="complete",  # type: ignore[arg-type]
            reconciliation_required=False,
            decisions=(),
        )
    with pytest.raises(AttentionContractError, match="INVALID_RECONCILIATION_FLAG"):
        WakeBatchV1(
            coverage=EventCoverageState.COMPLETE,
            reconciliation_required=1,  # type: ignore[assignment]
            decisions=(),
        )
    with pytest.raises(AttentionContractError, match="INVALID_WAKE_DECISIONS"):
        WakeBatchV1(
            coverage=EventCoverageState.COMPLETE,
            reconciliation_required=False,
            decisions=("not-a-decision",),  # type: ignore[arg-type]
        )


def test_watch_id_members_must_be_strings():
    with pytest.raises(AttentionContractError, match="INVALID_WATCH_ID_MEMBER"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.MATCHED,
            watch_ids=("w-1", 3),  # type: ignore[tuple-item]
            mandatory=True,
            reason_code="EXACT_WATCH_MATCH",
        )
    with pytest.raises(AttentionContractError, match="INVALID_WATCH_ID_MEMBER"):
        WakeDecisionV1(
            identity=identity(),
            disposition=WakeDisposition.MATCHED,
            watch_ids=("w-1",),
            stale_watch_ids=(4,),  # type: ignore[tuple-item]
            mandatory=True,
            reason_code="EXACT_WATCH_MATCH",
        )


# --------------------------------------------------------------------------
# Batch determinism: coalescing is one ordered list per evaluation, stable
# --------------------------------------------------------------------------


def wake_remote_ids(batch) -> list[str]:
    ids: list[str] = []
    for decision in batch.wake_items():
        assert decision.identity is not None
        ids.append(decision.identity.remote_id)
    return ids


def test_wake_order_is_deterministic_across_input_orderings():
    events = (
        evt(remote_id="msg-2", value="beta"),
        evt(remote_id="msg-1", value="alpha"),
        evt(remote_id="msg-3", value="gamma"),
    )
    watches = [
        watch("w-a", value="alpha"),
        watch("w-b", value="beta"),
        watch("w-g", value="gamma"),
    ]
    batch_one = evaluate_wakes(
        replay_for(*events, watches=watches), watches, now_ms=NOW
    )
    batch_two = evaluate_wakes(
        replay_for(*reversed(events), watches=watches),
        list(reversed(watches)),
        now_ms=NOW,
    )

    assert batch_one.wake_items() == batch_two.wake_items()
    assert wake_remote_ids(batch_one) == ["msg-1", "msg-2", "msg-3"]


def test_unmatched_under_batch_with_match_stays_quiet_and_never_wakes():
    watches = [watch("w-a", value="alpha")]
    events = (
        evt(remote_id="msg-1", value="alpha"),
        evt(remote_id="msg-9", value="noise"),
    )
    batch = evaluate_wakes(replay_for(*events, watches=watches), watches, now_ms=NOW)

    assert len(batch.decisions) == 2
    assert wake_remote_ids(batch) == ["msg-1"]


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------


def test_rejects_bad_inputs():
    with pytest.raises(AttentionContractError, match="INVALID_TIMESTAMP"):
        evaluate_wakes(replay_for(), [watch()], now_ms=-1)
    with pytest.raises(AttentionContractError, match="INVALID_REPLAY_RESULT"):
        evaluate_wakes("not-a-replay", [watch()], now_ms=NOW)  # type: ignore[arg-type]
    with pytest.raises(AttentionContractError, match="INVALID_WATCH"):
        evaluate_wakes(replay_for(), ["not-a-watch"], now_ms=NOW)  # type: ignore[list-item]
    with pytest.raises(AttentionContractError, match="DUPLICATE_WATCH_ID"):
        evaluate_wakes(replay_for(), [watch("w-1"), watch("w-1")], now_ms=NOW)


def test_rejects_malformed_decision_members():
    bad_members = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=("not-a-decision",),  # type: ignore[arg-type]
    )
    with pytest.raises(AttentionContractError, match="INVALID_EVENT_DECISION"):
        evaluate_wakes(bad_members, [watch()], now_ms=NOW)

    bad_disposition = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition="matched",  # type: ignore[arg-type]  # raw str, not the enum member
                matched_watch_ids=(),
                delivery_count=1,
                reason_code="EXACT_WATCH_MATCH",
            ),
        ),
    )
    with pytest.raises(AttentionContractError, match="INVALID_MATCH_DISPOSITION"):
        evaluate_wakes(bad_disposition, [watch()], now_ms=NOW)


def test_rejects_malformed_replay_fields_and_decision_contents():
    with pytest.raises(AttentionContractError, match="INVALID_COVERAGE_STATE"):
        evaluate_wakes(
            EventReplayResultV1(
                coverage="complete",  # type: ignore[arg-type]
                reconciliation_required=False,
                decisions=(),
            ),
            [watch()],
            now_ms=NOW,
        )
    with pytest.raises(AttentionContractError, match="INVALID_RECONCILIATION_FLAG"):
        evaluate_wakes(
            EventReplayResultV1(
                coverage=EventCoverageState.COMPLETE,
                reconciliation_required="yes",  # type: ignore[arg-type]
                decisions=(),
            ),
            [watch()],
            now_ms=NOW,
        )
    with pytest.raises(AttentionContractError, match="INVALID_DECISIONS"):
        evaluate_wakes(
            EventReplayResultV1(
                coverage=EventCoverageState.COMPLETE,
                reconciliation_required=False,
                decisions=[  # type: ignore[arg-type]
                    EventDecisionV1(
                        identity=identity(),
                        disposition=MatchDisposition.UNMATCHED,
                        matched_watch_ids=(),
                        delivery_count=1,
                        reason_code="NO_EXACT_WATCH_MATCH",
                    )
                ],
            ),
            [watch()],
            now_ms=NOW,
        )
    with pytest.raises(AttentionContractError, match="INVALID_DECISION_WATCH_IDS"):
        evaluate_wakes(
            EventReplayResultV1(
                coverage=EventCoverageState.COMPLETE,
                reconciliation_required=False,
                decisions=(
                    EventDecisionV1(
                        identity=identity(),
                        disposition=MatchDisposition.MATCHED,
                        matched_watch_ids=("w-1", 3),  # type: ignore[tuple-item]
                        delivery_count=1,
                        reason_code="EXACT_WATCH_MATCH",
                    ),
                ),
            ),
            [watch()],
            now_ms=NOW,
        )
    with pytest.raises(AttentionContractError, match="INVALID_DELIVERY_COUNT"):
        evaluate_wakes(
            EventReplayResultV1(
                coverage=EventCoverageState.COMPLETE,
                reconciliation_required=False,
                decisions=(
                    EventDecisionV1(
                        identity=identity(),
                        disposition=MatchDisposition.UNMATCHED,
                        matched_watch_ids=(),
                        delivery_count=0,
                        reason_code="NO_EXACT_WATCH_MATCH",
                    ),
                ),
            ),
            [watch()],
            now_ms=NOW,
        )


def test_rejects_malformed_matched_view():
    replay = replay_for(evt())
    with pytest.raises(AttentionContractError, match="INVALID_WATCH"):
        evaluate_wakes(
            replay,
            [watch()],
            now_ms=NOW,
            matched_watches=["junk"],  # type: ignore[list-item]
        )
    with pytest.raises(AttentionContractError, match="DUPLICATE_WATCH_ID"):
        evaluate_wakes(
            replay,
            [watch()],
            now_ms=NOW,
            matched_watches=[watch("w-1"), watch("w-1")],
        )


def test_rejects_non_container_watch_views_with_typed_error():
    replay = replay_for(evt())
    with pytest.raises(AttentionContractError, match="INVALID_WATCH_VIEW"):
        evaluate_wakes(replay, 42, now_ms=NOW)  # type: ignore[arg-type]
    with pytest.raises(AttentionContractError, match="INVALID_WATCH_VIEW"):
        evaluate_wakes(
            replay,
            [watch()],
            now_ms=NOW,
            matched_watches=42,  # type: ignore[arg-type]
        )


def test_authoritative_binding_view_omitting_matched_id_never_reads_live():
    # The binding view claims to be what the matcher saw; a matched id it
    # omits is unproven and must be classified stale, never live.
    binding_view = [watch("w-other", value="alpha")]
    decision = EventDecisionV1(
        identity=identity(),
        disposition=MatchDisposition.MATCHED,
        matched_watch_ids=("w-1",),
        delivery_count=1,
        reason_code="EXACT_WATCH_MATCH",
    )
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(decision,),
    )
    batch = evaluate_wakes(replay, [watch()], now_ms=NOW, matched_watches=binding_view)

    (only_decision,) = batch.decisions
    assert only_decision.disposition is WakeDisposition.STALE_REVISED
    assert only_decision.watch_ids == ()
    assert only_decision.stale_watch_ids == ("w-1",)
    assert only_decision.reason_code == "MATCHED_VIEW_MISSING_BINDING"
    assert batch.quiet is False


def test_missing_binding_id_alongside_live_binding_splits_correctly():
    decision = EventDecisionV1(
        identity=identity(),
        disposition=MatchDisposition.MATCHED,
        matched_watch_ids=("w-live", "w-ghost"),
        delivery_count=1,
        reason_code="EXACT_WATCH_MATCH",
    )
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(decision,),
    )
    batch = evaluate_wakes(
        replay,
        [watch("w-live"), watch("w-ghost")],
        now_ms=NOW,
        matched_watches=[watch("w-live")],
    )

    (only_decision,) = batch.decisions
    assert only_decision.disposition is WakeDisposition.MATCHED
    assert only_decision.watch_ids == ("w-live",)
    assert only_decision.stale_watch_ids == ("w-ghost",)
    assert only_decision.reason_code == "EXACT_WATCH_MATCH_WITH_STALE_BINDING"


def test_inactive_entry_in_binding_view_never_grounds_live_wake():
    # A PAUSED entry in the matcher's own binding view must classify the
    # binding stale even when the current view lists the same id as ACTIVE
    # with unchanged authored content.
    paused_binding = watch("w-1", value="alpha", state=WatchState.PAUSED)
    current_active = watch("w-1", value="alpha")
    decision = EventDecisionV1(
        identity=identity(),
        disposition=MatchDisposition.MATCHED,
        matched_watch_ids=("w-1",),
        delivery_count=1,
        reason_code="EXACT_WATCH_MATCH",
    )
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(decision,),
    )
    batch = evaluate_wakes(
        replay, [current_active], now_ms=NOW, matched_watches=[paused_binding]
    )

    (only_decision,) = batch.decisions
    assert only_decision.disposition is WakeDisposition.STALE_REVISED
    assert only_decision.watch_ids == ()
    assert only_decision.stale_watch_ids == ("w-1",)
    assert only_decision.reason_code == "BINDING_PAUSED"
    assert batch.quiet is False


def test_cancelled_entry_in_binding_view_never_grounds_live_wake():
    cancelled_binding = watch("w-1", value="alpha", state=WatchState.CANCELLED)
    current_active = watch("w-1", value="alpha")
    decision = EventDecisionV1(
        identity=identity(),
        disposition=MatchDisposition.AMBIGUOUS,
        matched_watch_ids=("w-1", "w-2"),
        delivery_count=1,
        reason_code="MULTIPLE_WATCHES_MATCH",
    )
    replay = EventReplayResultV1(
        coverage=EventCoverageState.COMPLETE,
        reconciliation_required=False,
        decisions=(decision,),
    )
    batch = evaluate_wakes(
        replay,
        [current_active, watch("w-2", value="alpha")],
        now_ms=NOW,
        matched_watches=[cancelled_binding, watch("w-2", value="alpha")],
    )

    (only_decision,) = batch.decisions
    assert only_decision.disposition is WakeDisposition.AMBIGUOUS
    # w-1 is dead at binding level; only the genuinely live w-2 wakes live.
    assert only_decision.watch_ids == ("w-2",)
    assert only_decision.stale_watch_ids == ("w-1",)
    assert only_decision.reason_code == "MULTIPLE_WATCHES_MATCH_WITH_STALE_BINDING"


def test_decisions_under_incomplete_coverage_refuse():
    replay = EventReplayResultV1(
        coverage=EventCoverageState.GAP,
        reconciliation_required=True,
        decisions=(
            EventDecisionV1(
                identity=identity(),
                disposition=MatchDisposition.MATCHED,
                matched_watch_ids=("w-1",),
                delivery_count=1,
                reason_code="EXACT_WATCH_MATCH",
            ),
        ),
    )
    with pytest.raises(AttentionContractError, match="DECISIONS_UNDER_INCOMPLETE"):
        evaluate_wakes(replay, [watch()], now_ms=NOW)
