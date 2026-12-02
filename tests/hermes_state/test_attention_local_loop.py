"""Exact CI supervisor with deterministic clock, fake source, real local DBs."""

from dataclasses import replace

import pytest

from ares_runtime.attention.github_ci import GitHubReadError
from ares_runtime.attention.local_journal import LocalNoticeJournal
from ares_runtime.attention.local_loop import LocalLoopPlanV1, run_local_ci_loop
from hermes_state import SessionDB
from hermes_state_attention import AttentionStoreError
from test_attention_delivery import OWNER, count, forbid_read, stage
from test_attention_github_ci import TARGET, db, pull, run
from test_attention_outbox import arm

__all__ = ["db"]


class Clock:
    def __init__(self, now=200):
        self.now = now
        self.sleeps = []

    def get(self):
        return self.now

    def sleep(self, amount):
        self.sleeps.append(amount)
        self.now += amount


def plan_for(journal, *, limit=4, stop=10000):
    return LocalLoopPlanV1(TARGET.scope, journal.sink_id, OWNER, stop, 1000, limit)


def sample(db, plan, sink, clock, answers):
    data = iter(answers)
    reads = []

    def read(path):
        reads.append(path)
        value = next(data)
        if isinstance(value, Exception):
            raise value
        return value

    result = run_local_ci_loop(
        db, TARGET, plan, read, sink, clock_ms=clock.get, sleep_ms=clock.sleep
    )
    return result, reads


def batch(row):
    return [pull(), row, pull()]


def test_pending_to_local_receipt_stops_without_more_polls(db, tmp_path):
    arm(db)
    path = tmp_path / "journal.db"
    journal = LocalNoticeJournal(path, OWNER, create=True)
    try:
        plan = plan_for(journal)
        clock = Clock()
        terminal = run(conclusion="success")
        result, reads = sample(
            db, plan, journal, clock, batch(run()) + batch(terminal) + batch(terminal)
        )
        assert (result.state, result.cycles_used, result.last_source_state) == (
            "sink_accepted",
            2,
            "completed",
        )
        assert len(reads) == 9 and clock.sleeps == [1000]
        assert count(path) == 1
        cold = SessionDB(db_path=db.db_path)
        try:
            result, reads = sample(cold, plan, journal, Clock(11000), [])
            assert (result.state, result.cycles_used) == ("sink_accepted", 2)
            assert not reads and count(path) == 1
        finally:
            cold.close()
    finally:
        journal.close()


def test_reservation_survives_restart_and_cannot_reset_plan(db, tmp_path):
    arm(db)
    path = tmp_path / "journal.db"
    journal = LocalNoticeJournal(path, OWNER, create=True)
    try:
        plan = plan_for(journal, limit=2)
        # Equivalent to process death before its first source request: a
        # reserved cycle was durable but no provider call was made.
        assert db.reserve_local_ci_loop_cycle(plan, now_ms=200)[0] == "reserved"
        cold = SessionDB(db_path=db.db_path)
        try:
            clock = Clock(400)
            result, reads = sample(cold, plan, journal, clock, batch(run()))
            assert (result.state, result.cycles_used) == ("budget_exhausted", 2)
            assert len(reads) == 3 and clock.sleeps == [800]
            assert count(path) == 0
            with pytest.raises(AttentionStoreError, match="LOCAL_LOOP_PLAN_CONFLICT"):
                sample(cold, replace(plan, max_cycles=3), journal, clock, [])
        finally:
            cold.close()
    finally:
        journal.close()


def test_over_deadline_io_does_not_commit_late_observation(db, tmp_path):
    arm(db)
    journal = LocalNoticeJournal(tmp_path / "journal.db", OWNER, create=True)
    p = plan_for(journal, stop=500)
    clock = Clock()
    paths = []
    try:

        def late_read(path):
            paths.append(path)
            clock.now = 507
            raise GitHubReadError("late reply")

        result = run_local_ci_loop(
            db, TARGET, p, late_read, journal, clock_ms=clock.get, sleep_ms=clock.sleep
        )
        assert (result.state, result.cycles_used) == ("deadline_reached", 1)
        assert paths == [TARGET.pull_path]
        assert db.read_cursor(TARGET.scope) is None
        assert db.read_local_ci_notice(TARGET.scope) is None
    finally:
        journal.close()


def test_unknown_delivery_is_local_recovery_only_not_another_poll(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"

    class NoAck(LocalNoticeJournal):
        calls = 0

        def accept(self, attempt, message):
            self.calls += 1
            raise TimeoutError("fixture no acknowledgement")

    journal = NoAck(path, OWNER, create=True)
    try:
        plan = plan_for(journal)
        clock = Clock(400)
        final = run(conclusion="success")
        result, reads = sample(db, plan, journal, clock, batch(final) + batch(final))
        assert result.state == "unknown" and len(reads) == 6
        second = run_local_ci_loop(
            db,
            TARGET,
            plan,
            forbid_read,
            journal,
            clock_ms=clock.get,
            sleep_ms=clock.sleep,
        )
        assert second.state == "unknown"
        assert journal.calls == 1 and count(path) == 0
    finally:
        journal.close()


def test_unarmed_or_expired_run_cannot_contact_source(db, tmp_path):
    journal = LocalNoticeJournal(tmp_path / "journal.db", OWNER, create=True)
    try:
        plan = plan_for(journal)
        with pytest.raises(
            AttentionStoreError, match="LOCAL_LOOP_REQUIRES_MATCHING_ARM"
        ):
            sample(db, plan, journal, Clock(), [])
        arm(db)
        result, reads = sample(db, plan, journal, Clock(11000), [])
        assert result.state == "deadline_reached"
        assert not reads
    finally:
        journal.close()


def test_budget_exhausted_keeps_source_gap_visible(db, tmp_path):
    arm(db)
    journal = LocalNoticeJournal(tmp_path / "journal.db", OWNER, create=True)
    try:
        result, reads = sample(
            db,
            plan_for(journal, limit=1),
            journal,
            Clock(),
            [pull(), GitHubReadError("fixture source unavailable")],
        )
        assert (result.state, result.last_source_state) == (
            "budget_exhausted",
            "coverage_unknown",
        )
        assert len(reads) == 2
        assert db.read_cursor(TARGET.scope).token is None
    finally:
        journal.close()


def test_cli_bounded_local_supervisor(db, tmp_path, monkeypatch, capsys):
    from ares_runtime.attention import __main__ as cli

    arm(db)
    clock = Clock()
    journal_path = tmp_path / "journal.db"
    journal = LocalNoticeJournal(journal_path, OWNER, create=True)
    jar = journal.sink_id
    journal.close()
    reply = run(conclusion="success")
    fake = iter(batch(run()) + batch(reply) + batch(reply))
    monkeypatch.setattr(cli, "read_github", lambda *_a, **_b: next(fake))
    monkeypatch.setattr(cli.time, "time_ns", lambda: clock.get() * 1_000_000)
    monkeypatch.setattr(cli.time, "sleep", lambda s: clock.sleep(int(s * 1000)))
    assert (
        cli.main([
            "--db",
            str(db.db_path),
            "github-ci-loop-local",
            "--repository",
            TARGET.repository,
            "--pr",
            str(TARGET.pr),
            "--head",
            TARGET.head,
            "--workflow-id",
            str(TARGET.workflow),
            "--run-id",
            str(TARGET.run),
            "--journal",
            str(journal_path),
            "--journal-id",
            jar,
            "--recipient-id",
            OWNER,
            "--deadline-ms",
            "6000",
            "--interval-ms",
            "1000",
            "--max-cycles",
            "4",
        ])
        == 0
    )
    import json

    output = json.loads(capsys.readouterr().out)
    assert output["state"] == "sink_accepted" and output["cycles_used"] == 2
    assert count(journal_path) == 1


def test_hard_exit_after_reservation_does_not_reset_budget(db, tmp_path):
    import os
    import subprocess
    import sys

    arm(db)
    path = tmp_path / "hard-exit.db"
    created = LocalNoticeJournal(path, OWNER, create=True)
    plan = plan_for(created, limit=1)
    created.close()
    child = """
import os, sys
from pathlib import Path
from ares_runtime.attention.local_journal import LocalNoticeJournal
from ares_runtime.attention.local_loop import run_local_ci_loop
from hermes_state import SessionDB
from test_attention_local_loop import OWNER, TARGET, plan_for

store = SessionDB(db_path=Path(sys.argv[1]))
journal = LocalNoticeJournal(Path(sys.argv[2]), OWNER)
run_local_ci_loop(store, TARGET, plan_for(journal, limit=1),
                  lambda _: os._exit(71), journal,
                  clock_ms=lambda: 200, sleep_ms=lambda _: os._exit(72))
os._exit(99)
"""
    checked = subprocess.run(
        [sys.executable, "-c", child, str(db.db_path), str(path)],
        env={**os.environ, "PYTHONPATH": "tests/hermes_state:."},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert checked.returncode == 71, checked.stderr
    assert db.read_cursor(TARGET.scope) is None
    cold = SessionDB(db_path=db.db_path)
    sink = LocalNoticeJournal(path, OWNER)
    try:
        result, reads = sample(cold, plan, sink, Clock(400), [])
        assert (result.state, result.cycles_used) == ("budget_exhausted", 1)
        assert not reads and count(path) == 0
    finally:
        sink.close()
        cold.close()
