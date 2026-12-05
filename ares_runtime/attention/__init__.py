"""Offline synthetic attention-event contract and deterministic matcher."""

from .contracts import (
    AttentionContractError,
    EventCoverageState,
    EventDecisionV1,
    EventFactV1,
    EventReplayResultV1,
    MatchDisposition,
    OccurrenceTimeV2,
    ProviderEventV1,
    ProviderEventV2,
    SourceIdentityV1,
    WatchSpecV1,
    WatchState,
)
from .event_records import (
    CursorRecordV1,
    EventReceiptV1,
    EventReferenceV1,
    PageIngestResultV1,
    PageRequestV1,
    PageWitnessV1,
    StreamScopeV1,
)
from .matcher import replay_events, replay_events_v2
from .records import (
    EffectiveWatchState,
    WatchRecordV1,
    WorkItemRecordV1,
    WorkItemState,
)
from .wake import (
    QUIET_DISPOSITIONS,
    WakeBatchV1,
    WakeDecisionV1,
    WakeDisposition,
    evaluate_wakes,
)

__all__ = [
    "AttentionContractError",
    "CursorRecordV1",
    "EffectiveWatchState",
    "EventCoverageState",
    "EventDecisionV1",
    "EventFactV1",
    "EventReceiptV1",
    "EventReferenceV1",
    "EventReplayResultV1",
    "MatchDisposition",
    "OccurrenceTimeV2",
    "PageIngestResultV1",
    "PageRequestV1",
    "PageWitnessV1",
    "ProviderEventV1",
    "ProviderEventV2",
    "SourceIdentityV1",
    "StreamScopeV1",
    "WatchRecordV1",
    "WatchSpecV1",
    "WatchState",
    "WorkItemRecordV1",
    "WorkItemState",
    "QUIET_DISPOSITIONS",
    "WakeBatchV1",
    "WakeDecisionV1",
    "WakeDisposition",
    "evaluate_wakes",
    "replay_events",
    "replay_events_v2",
]
