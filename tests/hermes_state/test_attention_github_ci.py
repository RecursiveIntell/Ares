"""Exact-source terminal polling tests with real local cursor and inbox."""

from dataclasses import replace

import pytest

from ares_runtime.attention import (
    EventCoverageState,
    EventFactV1,
    WatchSpecV1,
    WatchState,
)
from ares_runtime.attention.github_ci import (
    GitHubCITarget,
    GitHubReadError,
    poll_github_ci,
    read_github,
)
from ares_runtime.attention.records import WatchRecordV1, WorkItemRecordV1
from ares_runtime.attention.wake import WakeDisposition
from hermes_state import SessionDB

HEAD = "a" * 40
TARGET = GitHubCITarget("Owner/Repo", 17, HEAD, 34, 70)


def pull(head=HEAD):
    return {
        "number": 17,
        "state": "open",
        "head": {"sha": head},
        "base": {"repo": {"full_name": "Owner/Repo"}},
    }


def run(attempt=1, conclusion=None, **extra):
    return {
        "id": 70,
        "workflow_id": 34,
        "head_sha": HEAD,
        "run_attempt": attempt,
        "event": "pull_request",
        "repository": {"full_name": "OWNER/repo"},
        "status": "completed" if conclusion else "in_progress",
        "conclusion": conclusion,
        "pull_requests": [{"number": 17, "head": {"sha": HEAD}}],
        **extra,
    }


@pytest.fixture
def db(tmp_path):
    value = SessionDB(db_path=tmp_path / "state.db")
    value.create_work_item(
        WorkItemRecordV1.create(
            work_item_id="goal",
            goal="Await the selected CI run",
            criteria=("terminal state for the exact head",),
            now_ms=100,
        )
    )
    value.create_watch(
        WatchRecordV1.create(
            WatchSpecV1(
                watch_id="watch",
                expectation_id="goal",
                provider_id="github",
                account_id=TARGET.repository,
                object_type="actions_run",
                event_type="github_actions_completed",
                required_facts=tuple(
                    EventFactV1(k, v)
                    for k, v in {
                        "pr": str(TARGET.pr),
                        "head": TARGET.head,
                        "workflow": str(TARGET.workflow),
                        "run": str(TARGET.run),
                    }.items()
                ),
                not_before_ms=100,
                expires_at_ms=10000,
                state=WatchState.ACTIVE,
            ),
            now_ms=100,
        ),
        now_ms=100,
    )
    try:
        yield value
    finally:
        value.close()


def poll(db, row, now=200, pulls=None):
    balances = iter([pull(), row, pull()] if pulls is None else pulls)

    def read(path):
        assert path in (TARGET.pull_path, TARGET.run_path)
        value = next(balances)
        if isinstance(value, Exception):
            raise value
        return value

    return poll_github_ci(db, TARGET, read, now_ms=now)


def test_pending_to_terminal_and_rerun_are_separate(db):
    assert poll(db, run()) == ("baseline", ())
    state, items = poll(db, run(conclusion="failure"), 300)
    assert state == "completed"
    assert len(items) == 1 and items[0].disposition is WakeDisposition.MATCHED
    assert poll(
        db, run(conclusion="failure", updated_at="changed", name="not retained"), 400
    ) == ("quiet", ())
    assert db.list_attention_reviews(TARGET.scope) == items
    assert poll(db, run(2), 500) == ("quiet", ())
    state, new = poll(db, run(2, "success"), 600)
    assert state == "completed"
    assert new[0].event_sha256 != items[0].event_sha256
    assert len(db.list_attention_reviews(TARGET.scope)) == 2


def test_terminal_baseline_is_quiet_and_absent_details_do_not_mean_unmatched(db):
    assert poll(db, run(conclusion="success")) == ("baseline", ())
    first = db.read_cursor(TARGET.scope)
    bad = run(conclusion="success")
    bad["pull_requests"] = []
    state, reviews = poll(db, bad, 300)
    assert state == "coverage_unknown"
    assert reviews[0].disposition is WakeDisposition.GAP_RECONCILING
    current = db.read_cursor(TARGET.scope)
    assert current.token == first.token
    assert current.coverage is EventCoverageState.UNAVAILABLE
    assert poll(db, bad, 400) == ("coverage_unknown", ())
    assert db.list_attention_reviews(TARGET.scope) == reviews
    assert poll(db, run(conclusion="success"), 500) == ("quiet", ())
    assert db.read_cursor(TARGET.scope).coverage is EventCoverageState.COMPLETE


@pytest.mark.parametrize("row", [run(2, "success"), run(3), GitHubReadError("timeout")])
def test_losing_a_pending_attempt_is_a_gap_not_a_pass(db, row):
    poll(db, run())
    old = db.read_cursor(TARGET.scope)
    assert poll(db, row, 300)[0] == "coverage_unknown"
    assert db.read_cursor(TARGET.scope).token == old.token


def test_moved_head_never_ingests_old_success(db):
    poll(db, run())
    old = db.read_cursor(TARGET.scope)
    assert poll(db, None, 300, [pull(), run(conclusion="success"), pull("b" * 40)]) == (
        "not_current",
        (),
    )
    assert db.read_cursor(TARGET.scope) == old
    assert db.list_attention_reviews(TARGET.scope) == ()


def test_selected_url_validation_uses_explicit_restriction():
    assert TARGET.pull_path == "/repos/owner/repo/pulls/17"
    assert TARGET.run_path == "/repos/owner/repo/actions/runs/70"
    assert TARGET.scope != replace(TARGET, run=71).scope
    for invalid in [
        "https://example.test/",
        "/repos/owner/../pulls/1",
        "/repos/owner/repo/pulls/1?x=y",
    ]:
        with pytest.raises(GitHubReadError):
            read_github(invalid)


def test_cli_source_ingest_has_no_token_in_any_output(db, monkeypatch, capsys):
    import json
    from ares_runtime.attention import __main__ as cli

    seen = []
    available = [run(), run(conclusion="success")]

    def read(path, *, token=None):
        seen.append((path, token))
        return pull() if path == TARGET.pull_path else available.pop(0)

    monkeypatch.setattr(cli, "read_github", read)
    monkeypatch.setattr(cli.time, "time_ns", lambda: 300 * 1_000_000)
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    args = [
        "--db",
        str(db.db_path),
        "github-ci",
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
    assert cli.main(args) == 0
    baseline = capsys.readouterr()
    assert json.loads(baseline.out)["state"] == "baseline"
    assert cli.main(args) == 0
    done = capsys.readouterr()
    assert json.loads(done.out)["reviews"][0]["disposition"] == "matched"
    assert "fixture-token" not in baseline.out + baseline.err + done.out + done.err
    assert seen == [
        (p, "fixture-token")
        for p in (
            TARGET.pull_path,
            TARGET.run_path,
            TARGET.pull_path,
            TARGET.pull_path,
            TARGET.run_path,
            TARGET.pull_path,
        )
    ]


def test_github_rest_reader_requests_exact_https_without_redirects(monkeypatch):
    import io
    from ares_runtime.attention import github_ci

    seen = []

    class Opener:
        def open(self, request, timeout):
            seen.append((request.full_url, request.get_method(), timeout))
            assert request.get_header("Authorization") == "Bearer test-token"
            return io.BytesIO(b'{"ok":true}')

    def build(handler):
        assert isinstance(handler, github_ci._NoRedirect)
        assert (
            handler.redirect_request(None, None, 302, "", {}, "https://outside.example")
            is None
        )
        return Opener()

    monkeypatch.setattr(github_ci, "build_opener", build)
    assert read_github(TARGET.run_path, token="test-token") == {"ok": True}
    assert seen == [("https://api.github.com" + TARGET.run_path, "GET", 10)]
