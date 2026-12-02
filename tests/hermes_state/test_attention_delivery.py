"""Local-worker qualification: only an explicit disposable SQLite sink."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from ares_runtime.attention import AttentionContractError, WatchState
from ares_runtime.attention.delivery import (
    LocalAcceptanceV1,
    deliver_one_local_ci_notice,
)
from ares_runtime.attention.github_ci import GitHubReadError
from ares_runtime.attention.local_journal import LocalNoticeJournal
from hermes_state import SessionDB
from hermes_state_attention import AttentionStoreError
from test_attention_github_ci import TARGET, db, pull, run
from test_attention_outbox import arm, tick

__all__ = ["db"]

OWNER = "owner-local"


def stage(db):
    arm(db)
    tick(db, run(), now_ms=200)
    tick(db, run(conclusion="success"), now_ms=300)
    assert db.read_local_ci_notice(TARGET.scope) is not None


def relay(db, sink, *, run_row=None, pulls=None, clock=lambda: 400):
    values = iter(
        pulls
        if pulls is not None
        else [pull(), run_row or run(conclusion="success"), pull()]
    )
    return deliver_one_local_ci_notice(
        db, TARGET, lambda _: next(values), sink, clock_ms=clock
    )


def forbid_read(_):
    pytest.fail("reconciliation may not query GitHub or start a second send")


def count(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT COUNT(*) FROM notice_receipts").fetchone()[0]


def test_one_ready_notice_one_local_receipt_no_retry(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"
    sink = LocalNoticeJournal(path, OWNER, create=True)
    try:
        assert relay(db, sink) == "sink_accepted"
        _, _, attempt = db.read_local_ci_notice_bundle(TARGET.scope)
        assert attempt.receipt_sha256 == sink.lookup(attempt).receipt_sha256
        assert (
            deliver_one_local_ci_notice(
                db, TARGET, forbid_read, sink, clock_ms=lambda: 500
            )
            == "sink_accepted"
        )
        assert count(path) == 1
    finally:
        sink.close()


def test_timeout_before_acceptance_remains_unknown_without_redelivery(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"

    class Indeterminate(LocalNoticeJournal):
        calls = 0

        def accept(self, attempt, message):
            self.calls += 1
            raise TimeoutError("synthetic uncertain dispatch")

    sink = Indeterminate(path, OWNER, create=True)
    try:
        assert relay(db, sink) == "unknown"
        assert (
            deliver_one_local_ci_notice(
                db, TARGET, forbid_read, sink, clock_ms=lambda: 500
            )
            == "unknown"
        )
        assert sink.calls == 1 and count(path) == 0
        _, _, attempt = db.read_local_ci_notice_bundle(TARGET.scope)
        assert attempt.state.value == "unknown"
    finally:
        sink.close()


def test_crash_after_acceptance_resolves_same_receipt_from_cold_session(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"
    initial = LocalNoticeJournal(path, OWNER, create=True)
    init_id = initial.sink_id
    initial.close()
    child = """
import os, sys
from pathlib import Path
from ares_runtime.attention.local_journal import LocalNoticeJournal
from hermes_state import SessionDB
from test_attention_delivery import OWNER, relay

class HardExitAfterAccept(LocalNoticeJournal):
    def accept(self, attempt, message):
        super().accept(attempt, message)
        os._exit(71)

db = SessionDB(db_path=Path(sys.argv[1]))
sink = HardExitAfterAccept(Path(sys.argv[2]), OWNER)
relay(db, sink)
os._exit(99)
"""
    proc = subprocess.run(
        [sys.executable, "-c", child, str(db.db_path), str(path)],
        env={**os.environ, "PYTHONPATH": "tests/hermes_state:."},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 71, proc.stderr
    with sqlite3.connect(path) as journal:
        [(attempt_id, body)] = journal.execute(
            "SELECT attempt_id,message FROM notice_receipts"
        ).fetchall()
        assert "attempt 1: success" in body
    sink = LocalNoticeJournal(path, OWNER)
    cold = SessionDB(db_path=db.db_path)
    try:
        assert sink.sink_id == init_id
        assert count(path) == 1
        _, _, attempt = cold.read_local_ci_notice_bundle(TARGET.scope)
        assert attempt.state.value == "in_flight" and attempt.attempt_id == attempt_id
        # Revocation after the effect permits receipt reconciliation, not a new send.
        cold.transition_watch(
            "watch", WatchState.PAUSED, expected_revision=1, now_ms=450
        )
        assert (
            deliver_one_local_ci_notice(
                cold, TARGET, forbid_read, sink, clock_ms=lambda: 500
            )
            == "sink_accepted"
        )
        assert count(path) == 1
    finally:
        sink.close()
        cold.close()


@pytest.mark.parametrize(
    "kind",
    ["moved", "new_attempt", "unavailable", "withdrawn", "expired", "cursor_gap"],
)
def test_unverified_or_stale_source_never_claims(db, tmp_path, kind):
    stage(db)
    path = tmp_path / "journal.db"
    sink = LocalNoticeJournal(path, OWNER, create=True)
    try:
        if kind == "moved":
            got = relay(
                db, sink, pulls=[pull(), run(conclusion="success"), pull("b" * 40)]
            )
        elif kind == "new_attempt":
            got = relay(db, sink, run_row=run(2, conclusion="success"))
        elif kind == "unavailable":

            def unavailable(_):
                raise GitHubReadError("fixture")

            got = deliver_one_local_ci_notice(
                db, TARGET, unavailable, sink, clock_ms=lambda: 400
            )
        elif kind == "withdrawn":
            db.transition_watch(
                "watch", WatchState.PAUSED, expected_revision=1, now_ms=350
            )
            got = relay(db, sink)
        elif kind == "expired":
            got = relay(db, sink, clock=lambda: 10001)
        else:
            tick(db, GitHubReadError("coverage gap"), now_ms=350)
            got = relay(db, sink)
        assert got in {"not_current", "coverage_unknown", "not_claimed"}
        assert db.read_local_ci_notice_bundle(TARGET.scope)[2] is None
        assert count(path) == 0
    finally:
        sink.close()


def test_proof_and_route_mismatch_refuse(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"

    class WrongProof(LocalNoticeJournal):
        def accept(self, attempt, message):
            return LocalAcceptanceV1("1" * 64, "2" * 64)

    sink = WrongProof(path, OWNER, create=True)
    other = LocalNoticeJournal(tmp_path / "different.db", OWNER, create=True)
    try:
        with pytest.raises(
            AttentionStoreError, match="LOCAL_ACCEPTANCE_BINDING_MISMATCH"
        ):
            relay(db, sink)
        _, _, attempt = db.read_local_ci_notice_bundle(TARGET.scope)
        assert attempt.state.value == "in_flight"
        with pytest.raises(AttentionContractError, match="LOCAL_SINK_ID_MISMATCH"):
            deliver_one_local_ci_notice(
                db, TARGET, forbid_read, other, clock_ms=lambda: 500
            )
        assert count(path) == 0
        assert count(tmp_path / "different.db") == 0
    finally:
        sink.close()
        other.close()


def test_accepted_record_is_immutable_including_concurrent_unknown(db, tmp_path):
    stage(db)
    path = tmp_path / "journal.db"
    sink = LocalNoticeJournal(path, OWNER, create=True)
    try:
        assert relay(db, sink) == "sink_accepted"
        _, _, attempt = db.read_local_ci_notice_bundle(TARGET.scope)
        assert (
            db.settle_local_ci_delivery(TARGET.scope, attempt.attempt_id, None)
            == attempt
        )
        other = LocalAcceptanceV1(attempt.attempt_id, "1" * 64)
        with pytest.raises(
            AttentionStoreError, match="LOCAL_ACCEPTANCE_BINDING_MISMATCH"
        ):
            db.settle_local_ci_delivery(TARGET.scope, attempt.attempt_id, other)
        assert count(path) == 1
    finally:
        sink.close()


def test_racing_workers_one_claim_and_one_receipt(db, tmp_path):
    stage(db)
    path = tmp_path / "race.db"
    LocalNoticeJournal(path, OWNER, create=True).close()
    go = Barrier(2)

    def worker():
        state = SessionDB(db_path=db.db_path)
        sink = LocalNoticeJournal(path, OWNER)
        try:

            def claim_clock():
                go.wait(timeout=5)
                return 400

            return relay(state, sink, clock=claim_clock)
        finally:
            sink.close()
            state.close()

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.submit(worker), pool.submit(worker)
        assert {a.result(timeout=8), b.result(timeout=8)} == {
            "sink_accepted",
            "not_claimed",
        }
    assert count(path) == 1


def test_cli_local_worker_requires_exact_separate_journal_id(
    db, tmp_path, monkeypatch, capsys
):
    from ares_runtime.attention import __main__ as cli

    stage(db)
    path = tmp_path / "journal.db"
    root = ["--db", str(db.db_path)]
    route = ["--journal", str(path), "--recipient-id", OWNER]
    selector = [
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
    ]
    assert cli.main(root + ["journal-init"] + route) == 0
    jar = json.loads(capsys.readouterr().out)["journal_id"]
    assert (
        cli.main(
            root
            + ["github-ci-deliver-local"]
            + route
            + selector
            + ["--journal-id", "different"]
        )
        == 2
    )
    assert "LOCAL_SINK_ID_MISMATCH" in capsys.readouterr().err
    responses = iter([pull(), run(conclusion="success"), pull()])
    monkeypatch.setattr(cli, "read_github", lambda _, **_kw: next(responses))
    monkeypatch.setattr(cli.time, "time_ns", lambda: 400 * 1_000_000)
    assert (
        cli.main(
            root
            + ["github-ci-deliver-local"]
            + route
            + selector
            + ["--journal-id", jar]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["state"] == "sink_accepted"
    assert cli.main(root + ["github-ci-notice"] + selector) == 0
    assert json.loads(capsys.readouterr().out)["delivery"]["state"] == "sink_accepted"
    assert count(path) == 1
    # Do not initialize an existing unrelated SQLite database or use state as sink.
    stranger = tmp_path / "stranger.db"
    with sqlite3.connect(stranger) as unrelated:
        unrelated.execute("CREATE TABLE untouched (id TEXT)")
    assert (
        cli.main(
            root + ["journal-init", "--journal", str(stranger), "--recipient-id", OWNER]
        )
        == 2
    )
    capsys.readouterr()
    with sqlite3.connect(stranger) as unrelated:
        assert unrelated.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("untouched",)]
    assert (
        cli.main(
            root
            + ["journal-init", "--journal", str(db.db_path), "--recipient-id", OWNER]
        )
        == 2
    )
    assert "LOCAL_SINK_REQUIRES_SEPARATE_DB" in capsys.readouterr().err


def test_custody_refuses_changed_local_message_digest(db, tmp_path):
    from ares_runtime.attention.event_records import attention_stream_scope_digest
    from hermes_state_attention import LOCAL_DELIVERY_PREFIX

    stage(db)
    path = tmp_path / "journal.db"
    sink = LocalNoticeJournal(path, OWNER, create=True)
    try:
        assert relay(db, sink) == "sink_accepted"
        _, _, attempt = db.read_local_ci_notice_bundle(TARGET.scope)
        value = attempt.to_dict()
        value["message_sha256"] = "f" * 64
        db.set_meta(
            LOCAL_DELIVERY_PREFIX + attention_stream_scope_digest(TARGET.scope),
            json.dumps(value),
        )
        with pytest.raises(AttentionStoreError, match="RECORD_INVALID"):
            deliver_one_local_ci_notice(
                db, TARGET, forbid_read, sink, clock_ms=lambda: 500
            )
        assert count(path) == 1
    finally:
        sink.close()
