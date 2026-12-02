"""Synthetic cold-start and mid-read pause checks for the actual attention CLI."""

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ares_runtime.attention import WatchState
from ares_runtime.attention.github_ci import GitHubReadError
from ares_runtime.attention.local_journal import LocalNoticeJournal
from test_attention_delivery import OWNER, count, forbid_read, stage
from test_attention_github_ci import TARGET, db, pull, run
from test_attention_outbox import arm

__all__ = ["db"]

CHILD = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
import ares_runtime.attention.__main__ as cli
from test_attention_github_ci import TARGET, pull, run

marker, release, clock, *argv = sys.argv[1:]
marker = Path(marker)
release = Path(release)
cli.time = SimpleNamespace(time_ns=lambda: int(clock) * 1_000_000, sleep=lambda _: None)
calls = 0
def source(path, **kwargs):
    global calls
    calls += 1
    with marker.open("a") as f:
        f.write(path + "\\n")
    if calls == 1:
        until = time.monotonic() + 6
        while not release.exists():
            if time.monotonic() > until:
                raise AssertionError("pause fixture did not release")
            time.sleep(.02)
    return run(conclusion="success") if path == TARGET.run_path else pull()
cli.read_github = source
sys.exit(cli.main(argv))
"""


def cmd(db, journal, jid, marker, release, clock):
    return [
        sys.executable, "-c", CHILD, str(marker), str(release), str(clock),
        "--db", str(db.db_path), "github-ci-loop-local",
        "--journal", str(journal), "--journal-id", jid, "--recipient-id", OWNER,
        "--repository", TARGET.repository, "--pr", "17", "--head", "a" * 40,
        "--workflow-id", "34", "--run-id", "70", "--deadline-ms", "10000",
        "--interval-ms", "1000", "--max-cycles", "2",
    ]


def test_pause_in_flight_stops_later_requests_and_survives_cold_restart(db, tmp_path, monkeypatch):
    arm(db)
    monkeypatch.setenv("PYTHONPATH", str(Path.cwd() / "tests/hermes_state"))
    journal = tmp_path / "journal.db"
    owner = LocalNoticeJournal(journal, OWNER, create=True)
    jid = owner.sink_id
    owner.close()
    marker, release = tmp_path / "source", tmp_path / "release"
    child = subprocess.Popen(
        cmd(db, journal, jid, marker, release, 200),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        end = time.monotonic() + 6
        while not marker.exists() or not marker.read_text().strip():
            assert child.poll() is None, child.communicate()
            assert time.monotonic() < end
            time.sleep(.02)
        db.transition_watch("watch", WatchState.PAUSED, expected_revision=1, now_ms=250)
        release.touch()
        out, err = child.communicate(timeout=6)
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=5)
    assert child.returncode == 0, err
    assert json.loads(out)["state"] == "inactive_arm"
    before_reopen = marker.read_text().splitlines()
    cold = subprocess.run(
        cmd(db, journal, jid, marker, release, 1200),
        capture_output=True, text=True, timeout=6,
    )
    assert cold.returncode == 0, cold.stderr
    assert json.loads(cold.stdout)["state"] == "inactive_arm"
    assert json.loads(cold.stdout)["cycles_used"] == 1
    assert marker.read_text().splitlines() == before_reopen
    assert count(journal) == 0
    assert before_reopen == [TARGET.pull_path]
    assert db.read_cursor(TARGET.scope) is None


@pytest.mark.parametrize("failure", [False, True])
def test_committed_pause_in_delivery_preflight_never_claims_or_sends(db, tmp_path, failure):
    from ares_runtime.attention.local_loop import run_local_ci_loop
    from test_attention_local_loop import Clock, plan_for

    stage(db)
    journal_path = tmp_path / "journal.db"
    journal = LocalNoticeJournal(journal_path, OWNER, create=True)
    calls = []
    clock = Clock(400)
    plan = plan_for(journal, limit=2)
    original = db.read_local_ci_notice_bundle(TARGET.scope)

    def read(path):
        calls.append(path)
        if len(calls) == 4:
            db.transition_watch("watch", WatchState.PAUSED, expected_revision=1, now_ms=450)
            clock.now = 450
            if failure:
                raise GitHubReadError("synthetic request failed as the watch paused")
        return run(conclusion="success") if path == TARGET.run_path else pull()

    try:
        report = run_local_ci_loop(
            db, TARGET, plan, read, journal, clock_ms=clock.get, sleep_ms=clock.sleep,
        )
        assert (report.state, report.cycles_used) == ("inactive_arm", 1)
        assert calls == [TARGET.pull_path, TARGET.run_path, TARGET.pull_path, TARGET.pull_path]
        assert db.read_local_ci_notice_bundle(TARGET.scope) == original
        assert count(journal_path) == 0
        from hermes_state import SessionDB
        cold = SessionDB(db_path=db.db_path)
        try:
            report = run_local_ci_loop(
                cold, TARGET, plan, forbid_read, journal,
                clock_ms=clock.get, sleep_ms=clock.sleep,
            )
            assert (report.state, report.cycles_used) == ("inactive_arm", 1)
            assert cold.read_local_ci_notice_bundle(TARGET.scope) == original
        finally:
            cold.close()
    finally:
        journal.close()


def test_authority_check_wait_cannot_start_request_after_deadline(db, tmp_path, monkeypatch):
    from ares_runtime.attention.local_loop import run_local_ci_loop
    from test_attention_local_loop import Clock, plan_for

    arm(db)
    journal = LocalNoticeJournal(tmp_path / "journal.db", OWNER, create=True)
    clock = Clock(9000)
    original = type(db).local_ci_loop_arm_is_current

    def delayed(self, plan, *, now_ms):
        ok = original(self, plan, now_ms=now_ms)
        clock.now = 10000
        return ok

    try:
        monkeypatch.setattr(type(db), "local_ci_loop_arm_is_current", delayed)
        report = run_local_ci_loop(
            db, TARGET, plan_for(journal), forbid_read, journal,
            clock_ms=clock.get, sleep_ms=clock.sleep,
        )
        assert (report.state, report.cycles_used) == ("deadline_reached", 1)
    finally:
        journal.close()


def test_parent_reactivation_cannot_revive_stale_arm(db, tmp_path):
    from ares_runtime.attention.local_loop import run_local_ci_loop
    from ares_runtime.attention.records import WorkItemState
    from test_attention_local_loop import Clock, plan_for

    arm(db)
    journal = LocalNoticeJournal(tmp_path / "journal.db", OWNER, create=True)
    clock = Clock(300)
    reads = []

    def read(path):
        reads.append(path)
        db.transition_work_item("goal", WorkItemState.PAUSED, expected_revision=1, now_ms=310)
        db.transition_work_item("goal", WorkItemState.ACTIVE, expected_revision=2, now_ms=320)
        clock.now = 320
        return pull()

    try:
        report = run_local_ci_loop(
            db, TARGET, plan_for(journal), read, journal,
            clock_ms=clock.get, sleep_ms=clock.sleep,
        )
        assert (report.state, report.cycles_used) == ("inactive_arm", 1)
        assert reads == [TARGET.pull_path]
        assert db.read_cursor(TARGET.scope) is None
    finally:
        journal.close()


def test_paused_expired_watch_can_reconcile_existing_receipt_without_source(db, tmp_path):
    from ares_runtime.attention.local_loop import run_local_ci_loop
    from hermes_state import SessionDB
    from test_attention_delivery import relay
    from test_attention_local_loop import Clock, plan_for

    stage(db)
    journal_path = tmp_path / "journal.db"
    journal = LocalNoticeJournal(journal_path, OWNER, create=True)
    try:
        assert relay(db, journal) == "sink_accepted"
        original = db.read_local_ci_notice_bundle(TARGET.scope)
        db.transition_watch("watch", WatchState.PAUSED, expected_revision=1, now_ms=450)
        clock = Clock(10001)
        cold = SessionDB(db_path=db.db_path)
        try:
            report = run_local_ci_loop(
                cold, TARGET, plan_for(journal), forbid_read, journal,
                clock_ms=clock.get, sleep_ms=clock.sleep,
            )
            assert (report.state, report.cycles_used) == ("sink_accepted", 0)
            assert cold.read_local_ci_notice_bundle(TARGET.scope) == original
            assert count(journal_path) == 1
        finally:
            cold.close()
    finally:
        journal.close()
