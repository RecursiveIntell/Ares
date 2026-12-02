"""Local-only CI notice custody. Nothing in this module sends a message."""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import AttentionContractError
from .event_records import StreamScopeV1, _digest, _revision, _sha256_json, _strict_dict
from .records import identifier


@dataclass(frozen=True)
class LocalNoticeArmV1:
    """Explicit pre-poll opt-in to stage the first new matching terminal result."""

    scope: StreamScopeV1
    watch_id: str
    watch_revision: int
    work_item_id: str
    work_item_revision: int
    recipient_id: str

    _SCHEMA = "ares.attention.local_notice_arm.v1"
    _FIELDS = frozenset({
        "schema",
        "scope",
        "watch_id",
        "watch_revision",
        "work_item_id",
        "work_item_revision",
        "recipient_id",
    })

    def __post_init__(self) -> None:
        if type(self.scope) is not StreamScopeV1 or self.scope.provider_id != "github":
            raise AttentionContractError("INVALID_LOCAL_NOTICE_SCOPE")
        identifier(self.watch_id, "watch_id")
        _revision(self.watch_revision)
        identifier(self.work_item_id, "work_item_id")
        _revision(self.work_item_revision)
        identifier(self.recipient_id, "recipient_id")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self._SCHEMA,
            "scope": self.scope.to_dict(),
            "watch_id": self.watch_id,
            "watch_revision": self.watch_revision,
            "work_item_id": self.work_item_id,
            "work_item_revision": self.work_item_revision,
            "recipient_id": self.recipient_id,
        }

    @classmethod
    def parse(cls, raw: object) -> LocalNoticeArmV1:
        d = _strict_dict(raw, cls._FIELDS, "local_notice_arm")
        if d["schema"] != cls._SCHEMA:
            raise AttentionContractError("INVALID_LOCAL_NOTICE_ARM")
        return cls(
            StreamScopeV1.parse(d["scope"]),
            d["watch_id"],
            d["watch_revision"],
            d["work_item_id"],
            d["work_item_revision"],
            d["recipient_id"],
        )


@dataclass(frozen=True)
class PendingLocalNoticeV1:
    """A local handoff, never an external send permit or delivery receipt."""

    arm: LocalNoticeArmV1
    review_id: str
    event_sha256: str
    event_content_sha256: str

    _SCHEMA = "ares.attention.pending_local_notice.v1"
    _FIELDS = frozenset({
        "schema",
        "arm",
        "review_id",
        "event_sha256",
        "event_content_sha256",
    })

    def __post_init__(self) -> None:
        if type(self.arm) is not LocalNoticeArmV1:
            raise AttentionContractError("INVALID_LOCAL_NOTICE_ARM")
        _digest(self.review_id, "review_id")
        _digest(self.event_sha256, "event_sha256")
        _digest(self.event_content_sha256, "event_content_sha256")

    @property
    def notice_id(self) -> str:
        return _sha256_json({
            "route": "local_review_only",
            "scope": self.arm.scope.to_dict(),
            "recipient_id": self.arm.recipient_id,
            "review_id": self.review_id,
        })

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": self._SCHEMA,
            "arm": self.arm.to_dict(),
            "review_id": self.review_id,
            "event_sha256": self.event_sha256,
            "event_content_sha256": self.event_content_sha256,
        }

    @classmethod
    def parse(cls, raw: object) -> PendingLocalNoticeV1:
        d = _strict_dict(raw, cls._FIELDS, "pending_local_notice")
        if d["schema"] != cls._SCHEMA:
            raise AttentionContractError("INVALID_LOCAL_NOTICE")
        return cls(
            LocalNoticeArmV1.parse(d["arm"]),
            d["review_id"],
            d["event_sha256"],
            d["event_content_sha256"],
        )
