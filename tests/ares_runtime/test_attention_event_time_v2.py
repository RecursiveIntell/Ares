"""Synthetic, in-memory V2 time semantics; no provider or durable admission."""

import pytest

from ares_runtime.attention import (
    AttentionContractError,
    EventCoverageState,
    EventFactV1,
    MatchDisposition,
    ProviderEventV1,
    ProviderEventV2,
    OccurrenceTimeV2,
    SourceIdentityV1,
    WatchSpecV1,
    WatchState,
    WakeDisposition,
    evaluate_wakes,
    replay_events,
    replay_events_v2,
)
from ares_runtime.attention.event_records import EventReceiptV1


def identity(account="account-a"):
    return SourceIdentityV1("synthetic", account, "message", "message-1", "rev-1")


def watch(account="account-a", watch_id="watch-a"):
    return WatchSpecV1(
        watch_id,
        "expectation-a",
        "synthetic",
        account,
        "message",
        "message.added",
        (EventFactV1("kind", "outreach"),),
        100,
        200,
        WatchState.ACTIVE,
    )


def event(occurrence, account="account-a", facts=None):
    if facts is None:
        facts = (EventFactV1("kind", "outreach"),)
    return ProviderEventV2(identity(account), "message.added", occurrence, facts)


def evaluate(events, watches=None, coverage=EventCoverageState.COMPLETE):
    if watches is None:
        watches = (watch(),)
    return replay_events_v2(events, watches, evaluated_at_ms=150, coverage=coverage)


def test_unknown_time_never_becomes_quiet_for_otherwise_matching_watch():
    result = evaluate((event(OccurrenceTimeV2.unknown()),))
    decision = result.decisions[0]
    assert decision.disposition is MatchDisposition.NEEDS_REVIEW
    assert decision.reason_code == "EVENT_TIME_UNKNOWN"
    assert decision.matched_watch_ids == ("watch-a",)
    projected = evaluate_wakes(result, (watch(),), now_ms=150)
    assert projected.decisions[0].disposition is WakeDisposition.NEEDS_OPERATOR
    assert projected.decisions[0].mandatory is True
    assert projected.quiet is False


def test_unknown_event_before_matching_watch_start_requires_review():
    result = replay_events_v2(
        (event(OccurrenceTimeV2.unknown()),),
        (watch(),),
        evaluated_at_ms=50,
        coverage=EventCoverageState.COMPLETE,
    )
    batch = evaluate_wakes(result, (watch(),), now_ms=50, matched_watches=(watch(),))
    assert result.decisions[0].reason_code == "EVENT_TIME_UNKNOWN"
    assert batch.quiet is False
    assert batch.decisions[0].mandatory is True


@pytest.mark.parametrize("evaluated_at", [0, 99, 100, 199, 200, 250])
def test_known_v2_matches_v1_across_watch_evaluation_boundaries(evaluated_at):
    facts = (EventFactV1("kind", "outreach"),)
    old = ProviderEventV1(identity(), "message.added", 150, facts)
    new = ProviderEventV2(
        identity(), "message.added", OccurrenceTimeV2.known(150), facts
    )
    args = {"evaluated_at_ms": evaluated_at, "coverage": EventCoverageState.COMPLETE}
    assert replay_events((old,), (watch(),), **args) == replay_events_v2(
        (new,), (watch(),), **args
    )


def test_unknown_event_with_expired_matching_watch_is_never_quiet():
    """A late observation cannot prove the event occurred outside the watch."""
    result = replay_events_v2(
        (event(OccurrenceTimeV2.unknown()),),
        (watch(),),
        evaluated_at_ms=200,
        coverage=EventCoverageState.COMPLETE,
    )
    batch = evaluate_wakes(result, (watch(),), now_ms=200, matched_watches=(watch(),))
    assert batch.quiet is False
    assert batch.decisions[0].mandatory is True
    assert batch.decisions[0].reason_code == "EVENT_TIME_UNKNOWN"
    assert batch.decisions[0].stale_watch_ids == ("watch-a",)


def test_unknown_time_does_not_match_wrong_account_or_wrong_facts():
    result = evaluate((event(OccurrenceTimeV2.unknown(), account="account-b"),))
    assert result.decisions[0].disposition is MatchDisposition.UNMATCHED
    assert result.decisions[0].matched_watch_ids == ()
    result = evaluate((event(OccurrenceTimeV2.unknown(), facts=()),))
    assert result.decisions[0].disposition is MatchDisposition.UNMATCHED


def test_unknown_time_retains_all_candidate_watches_as_mandatory_review():
    watches = (watch(watch_id="watch-b"), watch(watch_id="watch-a"))
    decision = evaluate((event(OccurrenceTimeV2.unknown()),), watches).decisions[0]
    assert decision.disposition is MatchDisposition.NEEDS_REVIEW
    assert decision.reason_code == "EVENT_TIME_UNKNOWN"
    assert decision.matched_watch_ids == ("watch-a", "watch-b")


@pytest.mark.parametrize(
    ("time", "expected"),
    [
        (99, MatchDisposition.UNMATCHED),
        (100, MatchDisposition.MATCHED),
        (199, MatchDisposition.NEEDS_REVIEW),
        (200, MatchDisposition.UNMATCHED),
    ],
)
def test_known_v2_time_preserves_v1_window_and_future_behavior(time, expected):
    assert (
        evaluate((event(OccurrenceTimeV2.known(time)),)).decisions[0].disposition
        is expected
    )


@pytest.mark.parametrize("time", [0, 99, 100, 150, 199, 200])
@pytest.mark.parametrize("coverage", list(EventCoverageState))
@pytest.mark.parametrize("account", ["account-a", "account-b"])
@pytest.mark.parametrize("watch_count", [0, 1, 2])
@pytest.mark.parametrize("deliveries", [1, 2])
def test_known_v2_replay_matches_v1_exactly(
    time, coverage, account, watch_count, deliveries
):
    facts = (EventFactV1("kind", "outreach"),)
    old = ProviderEventV1(identity(account), "message.added", time, facts)
    new = ProviderEventV2(
        identity(account), "message.added", OccurrenceTimeV2.known(time), facts
    )
    watches = tuple(watch(watch_id=f"watch-{i}") for i in range(watch_count))
    assert replay_events(
        (old,) * deliveries, watches, evaluated_at_ms=150, coverage=coverage
    ) == replay_events_v2(
        (new,) * deliveries, watches, evaluated_at_ms=150, coverage=coverage
    )


def test_v1_and_v2_are_not_interchangeable_at_v1_boundaries():
    unknown = event(OccurrenceTimeV2.unknown())
    with pytest.raises(AttentionContractError):
        replay_events(
            (unknown,),
            (watch(),),
            evaluated_at_ms=150,
            coverage=EventCoverageState.COMPLETE,
        )
    with pytest.raises(AttentionContractError):
        EventReceiptV1.create(unknown, recorded_at_ms=150)
    with pytest.raises(AttentionContractError):
        evaluate((ProviderEventV1(identity(), "message.added", 150, ()),))


def test_v2_duplicate_and_conflicting_identity_are_visible():
    original = event(OccurrenceTimeV2.unknown())
    duplicate = evaluate((original, original)).decisions[0]
    assert duplicate.delivery_count == 2
    assert duplicate.disposition is MatchDisposition.NEEDS_REVIEW
    other = event(OccurrenceTimeV2.known(150))
    conflict = evaluate((original, other)).decisions[0]
    assert conflict.disposition is MatchDisposition.IDENTITY_CONFLICT
    assert conflict.reason_code == "SAME_IDENTITY_DIFFERENT_PAYLOAD"


def test_incomplete_coverage_never_emits_candidate_decisions():
    result = evaluate(
        (event(OccurrenceTimeV2.unknown()),), coverage=EventCoverageState.GAP
    )
    assert result.reconciliation_required is True
    assert result.decisions == ()


@pytest.mark.parametrize("bad", [True, -1, None, "100"])
def test_known_occurrence_rejects_non_timestamp_values(bad):
    with pytest.raises(AttentionContractError):
        OccurrenceTimeV2.known(bad)


def test_unknown_time_preserves_time_signal_with_binding_invalidation():
    """Keep the unknown-time reason and visibly invalidate a changed binding."""
    from ares_runtime.attention import (
        EventCoverageState,
        EventFactV1,
        MatchDisposition,
        OccurrenceTimeV2,
        ProviderEventV2,
        SourceIdentityV1,
        WatchSpecV1,
        WatchState,
        WakeDisposition,
        evaluate_wakes,
        replay_events_v2,
    )

    identity = SourceIdentityV1(
        "synthetic", "account-a", "message", "message-1", "rev-1"
    )
    watch = WatchSpecV1(
        "watch-a",
        "expectation-a",
        "synthetic",
        "account-a",
        "message",
        "message.added",
        (EventFactV1("kind", "outreach"),),
        100,
        200,
        WatchState.ACTIVE,
    )
    # Matcher sees unknown time + matching watch -> NEEDS_REVIEW/EVENT_TIME_UNKNOWN
    event_v2 = ProviderEventV2(
        identity,
        "message.added",
        OccurrenceTimeV2.unknown(),
        (EventFactV1("kind", "outreach"),),
    )
    replay = replay_events_v2(
        (event_v2,), (watch,), evaluated_at_ms=150, coverage=EventCoverageState.COMPLETE
    )
    assert replay.decisions[0].disposition is MatchDisposition.NEEDS_REVIEW
    assert replay.decisions[0].reason_code == "EVENT_TIME_UNKNOWN"
    assert replay.decisions[0].matched_watch_ids == ("watch-a",)

    # The current Watch has changed since the matcher observed its binding.
    changed_watch = WatchSpecV1(
        "watch-a",
        "expectation-a",
        "synthetic",
        "account-a",
        "message",
        "message.added",
        (EventFactV1("kind", "job-offer"),),
        100,
        200,
        WatchState.ACTIVE,
    )
    batch = evaluate_wakes(
        replay, (changed_watch,), now_ms=150, matched_watches=(watch,)
    )
    decision = batch.decisions[0]
    assert decision.disposition is WakeDisposition.NEEDS_OPERATOR
    assert decision.mandatory is True
    assert decision.reason_code == "EVENT_TIME_UNKNOWN"
    assert decision.stale_watch_ids == ("watch-a",)
    assert decision.watch_ids == ()
