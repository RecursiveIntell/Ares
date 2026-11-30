"""Seed custody and the append-only query log. Lives outside the repository."""
from __future__ import annotations

import fcntl
import json
import os
import secrets
from contextlib import contextmanager
from pathlib import Path

SEEDED = ("selection", "confirm")


class CustodyError(Exception):
    pass


def init(custody: Path) -> None:
    """Create seeds once (0600). Re-running never rotates them."""
    custody.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = custody / "seeds.json"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({name: secrets.token_hex(16) for name in SEEDED}, fh)


def load_seed(custody: Path, partition: str) -> str:
    try:
        return json.loads((custody / "seeds.json").read_text(encoding="utf-8"))[partition]
    except (OSError, KeyError, ValueError) as exc:
        raise CustodyError(f"no sealed seed for {partition!r}; run init on {custody}") from exc


def read_log(custody: Path) -> list[dict]:
    path = custody / "queries.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@contextmanager
def locked(custody: Path):
    with open(custody / ".lock", "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def check_confirm_unused(custody: Path, candidate_sha256: str) -> None:
    for row in read_log(custody):
        if row.get("partition") == "confirm" and row.get("candidate_sha256") == candidate_sha256:
            raise CustodyError("confirmation partition already used for this candidate")


def append_log(custody: Path, row: dict) -> None:
    fd = os.open(custody / "queries.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")


def write_run_details(custody: Path, stamp: str, candidate_sha256: str, details: list[dict]) -> Path:
    runs = custody / "runs"
    runs.mkdir(exist_ok=True, mode=0o700)
    path = runs / f"{stamp}-{candidate_sha256[:8]}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        for row in details:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    return path
