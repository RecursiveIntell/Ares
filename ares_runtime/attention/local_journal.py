"""Explicit local-only, file-backed notice journal with exact receipt readback."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from uuid import uuid4

from .contracts import AttentionContractError
from .delivery import LocalAcceptanceV1, LocalDeliveryV1, message_digest
from .event_records import _sha256_json
from .records import identifier

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS notice_identity ("
    "singleton INTEGER PRIMARY KEY CHECK(singleton=1), sink_id TEXT NOT NULL, "
    "recipient_id TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS notice_receipts ("
    "attempt_id TEXT PRIMARY KEY, message TEXT NOT NULL, receipt_sha256 TEXT NOT NULL)",
)


class LocalNoticeJournal:
    """No ambient destinations: uses only the separately selected local file."""

    def __init__(self, path: Path, recipient_id: str, *, create: bool = False):
        identifier(recipient_id, "recipient_id")
        fresh = False
        if create:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
                fresh = True
        self._db = sqlite3.connect(
            path.resolve().as_uri() + "?mode=rw",
            uri=True,
            isolation_level=None,
            timeout=5,
        )
        try:
            if fresh:
                self._db.execute("BEGIN IMMEDIATE")
                for sql in _SCHEMA:
                    self._db.execute(sql)
                self._db.execute(
                    "INSERT INTO notice_identity VALUES (1,?,?)",
                    ("journal-" + uuid4().hex, recipient_id),
                )
                self._db.commit()
            row = self._db.execute(
                "SELECT sink_id,recipient_id FROM notice_identity WHERE singleton=1"
            ).fetchone()
            if row is None or row[1] != recipient_id:
                raise AttentionContractError("LOCAL_SINK_RECIPIENT_MISMATCH")
            self.sink_id: str = identifier(row[0], "sink_id")
            self.recipient_id = recipient_id
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        self._db.close()

    def _check(self, attempt: LocalDeliveryV1) -> None:
        if (attempt.sink_id, attempt.recipient_id) != (self.sink_id, self.recipient_id):
            raise AttentionContractError("LOCAL_SINK_BINDING_MISMATCH")

    def _receipt(self, attempt: LocalDeliveryV1) -> str:
        return _sha256_json({
            "schema": "ares.attention.local_notice_acceptance.v1",
            "attempt_id": attempt.attempt_id,
            "message_sha256": attempt.message_sha256,
        })

    def lookup(self, attempt: LocalDeliveryV1) -> LocalAcceptanceV1 | None:
        self._check(attempt)
        row = self._db.execute(
            "SELECT message,receipt_sha256 FROM notice_receipts WHERE attempt_id=?",
            (attempt.attempt_id,),
        ).fetchone()
        if row is None:
            return None
        message, proof = row
        if (
            type(message) is not str
            or len(message) > 512
            or message_digest(message) != attempt.message_sha256
            or proof != self._receipt(attempt)
        ):
            raise AttentionContractError("LOCAL_SINK_RECEIPT_CORRUPT")
        return LocalAcceptanceV1(attempt.attempt_id, proof)

    def accept(self, attempt: LocalDeliveryV1, message: str) -> LocalAcceptanceV1:
        self._check(attempt)
        if (
            type(message) is not str
            or len(message) > 512
            or message_digest(message) != attempt.message_sha256
        ):
            raise AttentionContractError("LOCAL_SINK_MESSAGE_MISMATCH")
        self._db.execute(
            "INSERT OR IGNORE INTO notice_receipts VALUES (?,?,?)",
            (attempt.attempt_id, message, self._receipt(attempt)),
        )
        observed = self.lookup(attempt)
        if observed is None:
            raise AttentionContractError("LOCAL_SINK_RECEIPT_MISSING")
        return observed
