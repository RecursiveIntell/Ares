"""End-to-end worker guard tests, no real GitHub calls."""

import json
from importlib import import_module
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ares_runtime.attention.contracts import AttentionContractError
from ares_runtime.attention.local_journal import LocalNoticeJournal
from test_attention_delivery import OWNER
from test_attention_github_ci import TARGET, db
from test_attention_outbox import arm

__all__ = ["db"]

CHILD = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
import ares_runtime.attention.__main__ as cli

tag, clock, marker, *argv = sys.argv[1:]
cli.time = SimpleNamespace(time_ns=lambda: int(clock) * 1_000_000, sleep=lambda _: os._exit(77))
def source(*args, **kwargs):
    Path(marker).touch()
    if tag == "a":
        while True:
            time.sleep(.04)
    os._exit(71)
cli.read_github = source
if tag == "b":
    import hermes_state
    hermes_state.SessionDB = lambda **kwargs: os._exit(76)
sys.exit(cli.main(argv))
"""


def command(tmp_path, db_path, journal, journal_id, tag, now):
    return [
        sys.executable, "-c", CHILD, tag, str(now), str(tmp_path / f"source-{tag}"),
        "--db", str(db_path), "github-ci-loop-local", "--journal", str(journal),
        "--journal-id", journal_id, "--recipient-id", OWNER,
        "--repository", TARGET.repository, "--pr", "17", "--head", "a" * 40,
        "--workflow-id", "34", "--run-id", "70", "--deadline-ms", "10000",
        "--interval-ms", "1000", "--max-cycles", "2",
    ]


def _assert_actual_cli_refuses_duplicate_then_recovers(db, tmp_path, alias):
    arm(db)
    journal_path = tmp_path / "destination.db"
    journal = LocalNoticeJournal(journal_path, OWNER, create=True)
    jid = journal.sink_id
    journal.close()
    first = subprocess.Popen(
        command(tmp_path, db.db_path, journal_path, jid, "a", 200),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        until = time.monotonic() + 6
        while not (tmp_path / "source-a").exists():
            assert first.poll() is None, first.communicate()
            assert time.monotonic() < until
            time.sleep(.02)
        second = subprocess.run(
            command(tmp_path, alias, journal_path, jid, "b", 1200),
            capture_output=True, text=True, timeout=5,
        )
        assert (second.returncode, second.stderr.strip()) == (2, "LOCAL_WORKER_ALREADY_RUNNING")
        assert not (tmp_path / "source-b").exists()
    finally:
        first.kill()
        first.communicate(timeout=5)

    for tag, now in [("c", 2200), ("d", 3200), ("e", 4200)]:
        until = time.monotonic() + 4
        while True:
            result = subprocess.run(
                command(tmp_path, db.db_path, journal_path, jid, tag, now),
                capture_output=True, text=True, timeout=5,
            )
            if not (
                os.name == "nt" and tag == "c"
                and result.stderr.strip() == "LOCAL_WORKER_ALREADY_RUNNING"
                and time.monotonic() < until
            ):
                break
            assert not (tmp_path / "source-c").exists()
            time.sleep(.05)

        if tag == "c":
            assert result.returncode == 71, (result.stdout, result.stderr)
            assert (tmp_path / f"source-{tag}").exists()
        else:
            assert result.returncode == 0, result.stderr
            report = json.loads(result.stdout)
            assert (report["state"], report["cycles_used"]) == ("budget_exhausted", 2)
            assert not (tmp_path / f"source-{tag}").exists()



def _traversal_alias(db):
    path = Path(db.db_path)
    intermediate = path.parent / "nested"
    intermediate.mkdir()
    return intermediate / ".." / path.name


@pytest.mark.skipif(os.name != "posix", reason="POSIX subprocess test")
def test_actual_cli_refuses_duplicate_then_recovers(db, tmp_path):
    _assert_actual_cli_refuses_duplicate_then_recovers(db, tmp_path, _traversal_alias(db))


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="requires native Windows file locks")
def test_windows_actual_cli_refuses_duplicate_then_recovers(db, tmp_path):
    _assert_actual_cli_refuses_duplicate_then_recovers(db, tmp_path, _traversal_alias(db))


@pytest.mark.macos_only
@pytest.mark.skipif(sys.platform != "darwin", reason="requires native macOS file locks")
def test_macos_actual_cli_refuses_duplicate_then_recovers(db, tmp_path):
    _assert_actual_cli_refuses_duplicate_then_recovers(db, tmp_path, _traversal_alias(db))


def test_unsupported_backend_does_not_enter_context(db, tmp_path, monkeypatch):
    module = import_module("ares_runtime.attention.local_worker")
    monkeypatch.setattr(module, "os", SimpleNamespace(name="unsupported", **{
        attr: getattr(os, attr)
        for attr in ("O_RDWR", "O_CREAT", "open", "fstat", "path", "close")
    }))
    with pytest.raises(AttentionContractError) as result:
        with module.local_worker(Path(db.db_path), tmp_path / "journal.db"):
            pytest.fail("unsupported backend proceeded")
    assert result.value.code == "LOCAL_WORKER_LOCK_UNSUPPORTED"


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem alias controls")
@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("database_hard_link", "LOCAL_WORKER_DB_ALIAS_OR_INVALID"),
        ("sidecar_symlink", "LOCAL_WORKER_LOCK_ALIAS_OR_INVALID"),
        ("sidecar_hard_link", "LOCAL_WORKER_LOCK_ALIAS_OR_INVALID"),
        ("sidecar_fifo", "LOCAL_WORKER_LOCK_ALIAS_OR_INVALID"),
        ("sidecar_populated", "LOCAL_WORKER_LOCK_ALIAS_OR_INVALID"),
    ],
)
def test_actual_cli_refuses_file_aliases_before_open(db, tmp_path, fault, expected):
    path = Path(db.db_path)
    lock = path.with_name(path.name + ".attention-worker.lock")
    target = tmp_path / "sentinel"
    target.write_bytes(b"unchanged")
    if fault == "database_hard_link":
        os.link(path, tmp_path / "hard")
    elif fault == "sidecar_symlink":
        lock.symlink_to(target)
    elif fault == "sidecar_hard_link":
        os.link(target, lock)
    elif fault == "sidecar_fifo":
        os.mkfifo(lock)
    elif fault == "sidecar_populated":
        lock.write_bytes(b"not a sidecar")
    result = subprocess.run(
        command(tmp_path, path, tmp_path / "not-opened.db", "fake", "b", 200),
        capture_output=True, text=True, timeout=5,
    )
    assert (result.returncode, result.stderr.strip()) == (2, expected)
    assert target.read_bytes() == b"unchanged"
    if fault == "sidecar_populated":
        assert lock.read_bytes() == b"not a sidecar"


@pytest.mark.parametrize("existing", [False, True])
def test_cli_rejects_reserving_the_journal_path_as_the_lock(db, tmp_path, existing):
    path = Path(db.db_path)
    sidecar = path.with_name(path.name + ".attention-worker.lock")
    if existing:
        sidecar.write_bytes(b"unrelated")
    result = subprocess.run(
        command(tmp_path, path, sidecar, "fake", "b", 200),
        capture_output=True, text=True, timeout=5,
    )
    assert (result.returncode, result.stderr.strip()) == (2, "LOCAL_WORKER_JOURNAL_LOCK_CONFLICT")
    if existing:
        assert sidecar.read_bytes() == b"unrelated"
    else:
        assert not sidecar.exists()


def test_clean_expiry_releases_worker_without_poll_or_budget_charge(db, tmp_path):
    arm(db)
    journal_path = tmp_path / "destination.db"
    journal = LocalNoticeJournal(journal_path, OWNER, create=True)
    jid = journal.sink_id
    journal.close()
    for tag in ("x", "y"):
        result = subprocess.run(
            command(tmp_path, db.db_path, journal_path, jid, tag, 10000),
            capture_output=True, text=True, timeout=5,
        )
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert (report["state"], report["cycles_used"]) == ("deadline_reached", 0)
        assert not (tmp_path / f"source-{tag}").exists()
