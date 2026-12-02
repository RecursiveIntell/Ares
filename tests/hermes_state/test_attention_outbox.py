"""Offline exact-CI outbox proof through the real SessionDB transaction."""

import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from ares_runtime.attention import WatchState
from ares_runtime.attention.github_ci import GitHubReadError, poll_github_ci
from ares_runtime.attention.outbox import LocalNoticeArmV1
from hermes_state import SessionDB
from hermes_state_attention import LOCAL_NOTICE_PREFIX, AttentionStoreError
from test_attention_github_ci import TARGET, db, pull, run

__all__ = ["db"]


def arm(db):
    opt_in = LocalNoticeArmV1(TARGET.scope, "watch", 1, "goal", 1, "owner-local")
    return db.arm_local_ci_notice(opt_in, now_ms=200)


def tick(db, row, *, now_ms, pulls=None):
    replies = iter([pull(), row, pull()] if pulls is None else pulls)

    def read(path):
        assert path in {TARGET.pull_path, TARGET.run_path}
        r = next(replies)
        if isinstance(r, Exception):
            raise r
        return r

    return poll_github_ci(db, TARGET, read, now_ms=now_ms)


def test_new_match_and_notice_same_transaction_and_cold_quiet_poll(db):
    consent = arm(db)
    assert arm(db) == consent
    tick(db, run(), now_ms=200)
    assert db.read_local_ci_notice(TARGET.scope) is None
    status, reviews = tick(db, run(conclusion="success"), now_ms=300)
    assert status == "completed"
    notice = db.read_local_ci_notice(TARGET.scope)
    assert notice.arm == consent
    assert notice.review_id == reviews[0].review_id
    assert notice.event_sha256 == reviews[0].event_sha256
    another = SessionDB(db_path=db.db_path)
    try:
        assert tick(another, run(conclusion="success"), now_ms=400) == ("quiet", ())
        assert another.read_local_ci_notice(TARGET.scope) == notice
        tick(another, run(2), now_ms=500)
        _, next_reviews = tick(another, run(2, conclusion="failure"), now_ms=600)
        assert next_reviews[0].review_id != notice.review_id
        assert another.read_local_ci_notice(TARGET.scope) == notice
    finally:
        another.close()


def test_outbox_failure_rolls_back_review_and_cursor(db, monkeypatch):
    arm(db)
    tick(db, run(), now_ms=200)
    original = db.read_cursor(TARGET.scope)
    insert = db._attention_insert_on_conn

    def fail(conn, key, value, ident):
        if key.startswith(LOCAL_NOTICE_PREFIX):
            raise AttentionStoreError("FIXTURE_FAILURE")
        insert(conn, key, value, ident)

    with monkeypatch.context() as m:
        m.setattr(db, "_attention_insert_on_conn", fail)
        with pytest.raises(AttentionStoreError, match="FIXTURE_FAILURE"):
            tick(db, run(conclusion="success"), now_ms=300)
    assert db.read_cursor(TARGET.scope) == original
    assert db.list_attention_reviews(TARGET.scope) == ()
    assert db.read_local_ci_notice(TARGET.scope) is None
    tick(db, run(conclusion="success"), now_ms=300)
    assert db.read_local_ci_notice(TARGET.scope) is not None


def test_default_ci_mode_cannot_stage_or_backfill_old_review(db):
    tick(db, run(), now_ms=200)
    tick(db, run(conclusion="success"), now_ms=300)
    assert len(db.list_attention_reviews(TARGET.scope)) == 1
    with pytest.raises(AttentionStoreError, match="LOCAL_NOTICE_REQUIRES_FRESH_SCOPE"):
        arm(db)
    assert tick(db, run(conclusion="success"), now_ms=400) == ("quiet", ())
    assert db.read_local_ci_notice(TARGET.scope) is None


def test_exact_opt_in_refuses_wrong_run_and_changed_recipient(db):
    consent = arm(db)
    with pytest.raises(AttentionStoreError, match="STALE_LOCAL_NOTICE_ARM"):
        db.arm_local_ci_notice(
            replace(consent, scope=replace(TARGET, run=71).scope), now_ms=201
        )
    with pytest.raises(AttentionStoreError, match="LOCAL_NOTICE_ARM_CONFLICT"):
        db.arm_local_ci_notice(replace(consent, recipient_id="other"), now_ms=201)


def test_gap_cannot_stage_even_with_armed_exact_target(db):
    arm(db)
    tick(db, run(), now_ms=200)
    state, reviews = tick(db, GitHubReadError("fixture"), now_ms=260)
    assert state == "coverage_unknown" and reviews
    assert db.read_local_ci_notice(TARGET.scope) is None


def test_same_watch_paused_then_resumed_does_not_reuse_old_arm(db):
    arm(db)
    tick(db, run(), now_ms=200)
    db.transition_watch("watch", WatchState.PAUSED, expected_revision=1, now_ms=210)
    db.transition_watch("watch", WatchState.ACTIVE, expected_revision=2, now_ms=220)
    assert len(tick(db, run(conclusion="success"), now_ms=300)[1]) == 1
    assert db.read_local_ci_notice(TARGET.scope) is None


def test_moved_head_never_stages_old_result(db):
    arm(db)
    tick(db, run(), now_ms=200)
    assert tick(
        db, None, now_ms=300, pulls=[pull(), run(conclusion="success"), pull("b" * 40)]
    ) == (
        "not_current",
        (),
    )
    assert db.read_local_ci_notice(TARGET.scope) is None


def test_process_exit_after_staging_recovers_from_normal_cli(db):
    arm(db)
    tick(db, run(), now_ms=200)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
from hermes_state import SessionDB
from ares_runtime.attention.github_ci import GitHubCITarget, poll_github_ci
from test_attention_github_ci import pull, run

class CrashAfterWrite(SessionDB):
    def supervise_attention_page(self, *args, **kwargs):
        result = super().supervise_attention_page(*args, **kwargs)
        if result[1]:
            os._exit(71)
        return result

target = GitHubCITarget("owner/repo", 17, "a" * 40, 34, 70)
db = CrashAfterWrite(db_path=Path(sys.argv[1]))
replies = iter([pull(), run(conclusion="success"), pull()])
poll_github_ci(db, target, lambda _: next(replies), now_ms=300)
os._exit(99)
""",
            str(db.db_path),
        ],
        env={**os.environ, "PYTHONPATH": "tests/hermes_state:."},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 71, result.stderr
    observed = subprocess.run(
        [
            sys.executable,
            "-m",
            "ares_runtime.attention",
            "--db",
            str(db.db_path),
            "github-ci-notice",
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
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert observed.returncode == 0, observed.stderr
    local = db.read_local_ci_notice(TARGET.scope)
    assert json.loads(observed.stdout)["notice"]["notice_id"] == local.notice_id
    assert tick(db, run(conclusion="success"), now_ms=400) == ("quiet", ())
    assert db.read_local_ci_notice(TARGET.scope) == local


def test_corrupt_notice_is_not_silently_treated_as_absent(db):
    arm(db)
    tick(db, run(), now_ms=200)
    tick(db, run(conclusion="success"), now_ms=300)
    review = db.list_attention_reviews(TARGET.scope)[0]
    db.set_meta(LOCAL_NOTICE_PREFIX + review.scope_sha256, "{}")
    with pytest.raises(AttentionStoreError, match="RECORD_INVALID"):
        db.read_local_ci_notice(TARGET.scope)


def test_generic_uploaded_page_cannot_stage_a_notice_even_for_exact_target(db):
    arm(db)
    tick(db, run(), now_ms=200)

    class CapturedPage(Exception):
        pass

    class InMemoryTap:
        def read_cursor(self, scope):
            return db.read_cursor(scope)

        def supervise_attention_page(self, request, **kwargs):
            raise CapturedPage(request)

    with pytest.raises(CapturedPage) as captured:
        tick(InMemoryTap(), run(conclusion="success"), now_ms=300)
    request = captured.value.args[0]
    # The generic routes deliberately carry no exact-provider provenance.
    for write in (db.supervise_attention_page, db.ingest_event_page):
        with pytest.raises(AttentionStoreError, match="LOCAL_NOTICE_SCOPE_RESERVED"):
            write(request)
    assert db.list_attention_reviews(TARGET.scope) == ()
    assert db.read_local_ci_notice(TARGET.scope) is None
    assert tick(db, run(conclusion="success"), now_ms=310)[0] == "completed"
    assert db.read_local_ci_notice(TARGET.scope) is not None


def test_ambiguous_match_never_stages(db):
    from ares_runtime.attention.records import WatchRecordV1

    arm(db)
    template = db.read_watch("watch")
    other = WatchRecordV1.create(
        replace(template.to_spec(), watch_id="other-watch"),
        now_ms=200,
    )
    db.create_watch(other, now_ms=200)
    tick(db, run(), now_ms=210)
    _, reviews = tick(db, run(conclusion="success"), now_ms=300)
    assert reviews[0].watch_ids == ("other-watch", "watch")
    assert db.read_local_ci_notice(TARGET.scope) is None


def test_cli_arm_and_pending_read_do_not_use_github(db, monkeypatch, capsys):
    from ares_runtime.attention import __main__ as cli

    monkeypatch.setattr(cli.time, "time_ns", lambda: 200 * 1_000_000)
    monkeypatch.setattr(
        cli, "read_github", lambda *_a, **_k: pytest.fail("unexpected provider read")
    )
    root = ["--db", str(db.db_path)]
    target = [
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
    args = [
        "--watch-id",
        "watch",
        "--watch-revision",
        "1",
        "--work-item-id",
        "goal",
        "--work-item-revision",
        "1",
        "--recipient-id",
        "owner-local",
    ]
    assert cli.main(root + ["github-ci-arm"] + target + args) == 0
    assert json.loads(capsys.readouterr().out)["arm"]["recipient_id"] == "owner-local"
    assert cli.main(root + ["github-ci-notice"] + target) == 0
    assert json.loads(capsys.readouterr().out)["notice"] is None


def test_two_exact_polls_of_same_page_stage_only_once(db):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    arm(db)
    tick(db, run(), now_ms=200)
    gate = Barrier(2)

    class ConcurrentReader(SessionDB):
        def read_cursor(self, scope):
            row = super().read_cursor(scope)
            gate.wait(timeout=5)
            return row

    def complete():
        owner = ConcurrentReader(db_path=db.db_path)
        try:
            return tick(owner, run(conclusion="success"), now_ms=300)
        finally:
            owner.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(complete), pool.submit(complete)
        assert left.result(timeout=10) == right.result(timeout=10)
    reviews = db.list_attention_reviews(TARGET.scope)
    assert len(reviews) == 1
    notice = db.read_local_ci_notice(TARGET.scope)
    assert notice.review_id == reviews[0].review_id
    assert db.read_cursor(TARGET.scope).revision == 2


def test_changed_work_item_revision_prevents_staging(db):
    from ares_runtime.attention.records import WorkItemState

    arm(db)
    tick(db, run(), now_ms=200)
    db.transition_work_item(
        "goal", WorkItemState.PAUSED, expected_revision=1, now_ms=210
    )
    db.transition_work_item(
        "goal", WorkItemState.ACTIVE, expected_revision=2, now_ms=220
    )
    assert len(tick(db, run(conclusion="success"), now_ms=300)[1]) == 1
    assert db.read_local_ci_notice(TARGET.scope) is None
