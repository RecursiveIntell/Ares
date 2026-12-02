"""Opt-in, read-only polling for one GitHub PR head and one Actions run."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .contracts import (
    AttentionContractError,
    EventCoverageState,
    EventFactV1,
    ProviderEventV1,
    SourceIdentityV1,
    _timestamp,
)
from .event_records import PageRequestV1, StreamScopeV1, _sha256_json
from .review import AttentionReviewV1

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}")
_PENDING = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
_TERMINAL = frozenset({
    "success",
    "failure",
    "cancelled",
    "skipped",
    "neutral",
    "timed_out",
    "action_required",
    "stale",
    "startup_failure",
})
_LIMIT = 1_048_576


class GitHubReadError(RuntimeError):
    """The exact source read did not establish coverage."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def read_github(path: str, *, token: str | None = None) -> dict[str, Any]:
    """Fetch only an explicitly selected GitHub REST object; no redirects."""
    if not re.fullmatch(
        r"/repos/[a-z0-9][a-z0-9-]{0,38}/[a-z0-9_.-]{1,100}/(?:pulls|actions/runs)/[1-9][0-9]{0,18}",
        path,
    ) or any(part in {".", ".."} for part in path.split("/")):
        raise GitHubReadError("invalid GitHub path")
    if token and not re.fullmatch(r"[A-Za-z0-9_.-]{1,512}", token):
        raise GitHubReadError("invalid GitHub token shape")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Ares-Attention",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request("https://api.github.com" + path, headers=headers, method="GET")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=10) as response:
            raw = response.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise GitHubReadError("GitHub response exceeds read budget")
        data = json.loads(raw, object_pairs_hook=_unique)
        if type(data) is not dict:
            raise GitHubReadError("GitHub response did not contain an object")
        return data
    except (OSError, ValueError, RecursionError) as exc:
        raise GitHubReadError("GitHub request unavailable") from exc


def _positive(value: object) -> bool:
    return type(value) is int and 0 < value < 10**19


@dataclass(frozen=True)
class GitHubCITarget:
    repository: str
    pr: int
    head: str
    workflow: int
    run: int

    def __post_init__(self) -> None:
        if type(self.repository) is not str or not _REPO.fullmatch(self.repository):
            raise AttentionContractError("INVALID_GITHUB_REPOSITORY")
        if self.repository.split("/")[1] in {".", ".."}:
            raise AttentionContractError("INVALID_GITHUB_REPOSITORY")
        if type(self.head) is not str or not _SHA.fullmatch(self.head):
            raise AttentionContractError("INVALID_GITHUB_HEAD")
        if not all(_positive(v) for v in (self.pr, self.workflow, self.run)):
            raise AttentionContractError("INVALID_GITHUB_SELECTOR")
        object.__setattr__(self, "repository", self.repository.lower())

    @property
    def scope(self) -> StreamScopeV1:
        return StreamScopeV1(
            "github",
            self.repository,
            f"ci-pr-{self.pr}-head-{self.head}-workflow-{self.workflow}-run-{self.run}",
        )

    @property
    def pull_path(self) -> str:
        return f"/repos/{self.repository}/pulls/{self.pr}"

    @property
    def run_path(self) -> str:
        return f"/repos/{self.repository}/actions/runs/{self.run}"


def _nested(row: Any, *fields: str) -> Any:
    for field in fields:
        if type(row) is not dict:
            return None
        row = row.get(field)
    return row


def _repo_is(row: object, repo: str) -> bool:
    return isinstance(row, str) and row.lower() == repo


def _pull_matches(pull: dict, target: GitHubCITarget) -> bool:
    if (
        not _positive(pull.get("number"))
        or pull["number"] != target.pr
        or not _repo_is(_nested(pull, "base", "repo", "full_name"), target.repository)
    ):
        raise GitHubReadError("GitHub PR identity unverified")
    state = pull.get("state")
    head = _nested(pull, "head", "sha")
    if (
        state not in ("open", "closed")
        or type(head) is not str
        or not _SHA.fullmatch(head)
    ):
        raise GitHubReadError("GitHub PR head unverified")
    return state == "open" and head == target.head


def _normalize(run: dict, target: GitHubCITarget) -> tuple[int, str]:
    bound = run.get("pull_requests")
    if (
        not _positive(run.get("id"))
        or run["id"] != target.run
        or not _positive(run.get("workflow_id"))
        or run["workflow_id"] != target.workflow
        or not _positive(run.get("run_attempt"))
        or run.get("event") != "pull_request"
        or run.get("head_sha") != target.head
        or not _repo_is(_nested(run, "repository", "full_name"), target.repository)
        or type(bound) is not list
        or not any(
            _positive(_nested(pr, "number"))
            and _nested(pr, "number") == target.pr
            and _nested(pr, "head", "sha") == target.head
            for pr in bound
        )
    ):
        raise GitHubReadError("GitHub workflow identity unverified")
    status = run.get("status")
    conclusion = run.get("conclusion")
    if status == "completed" and type(conclusion) is str and conclusion in _TERMINAL:
        return run["run_attempt"], conclusion
    if type(status) is str and status in _PENDING and conclusion is None:
        return run["run_attempt"], "pending"
    raise GitHubReadError("GitHub workflow state unverified")


def _cursor_value(token: str | None) -> tuple[int, str] | None:
    if token is None:
        return None
    match = re.fullmatch(r"github-ci-v1:([1-9][0-9]{0,18}):([a-z_]+)", token)
    if match is None or match[2] not in (_TERMINAL | {"pending"}):
        raise AttentionContractError("INVALID_GITHUB_CURSOR")
    return int(match[1]), match[2]


def poll_github_ci(
    db,
    target: GitHubCITarget,
    read: Callable[[str], dict[str, Any]],
    *,
    now_ms: int,
) -> tuple[str, tuple[AttentionReviewV1, ...]]:
    """Poll one target using three bounded reads and the existing cursor CAS.

    A first valid poll establishes a quiet baseline, including if the run is
    already terminal. Equal observations skip writes. An unavailable or
    contradictory feed retains its cursor and records at most one open gap.
    A moved head never gets retargeted, even if the original run succeeds.
    """
    _timestamp(now_ms, "now_ms")
    cursor = db.read_cursor(target.scope)
    previous = _cursor_value(cursor.token) if cursor else None
    state = "baseline" if previous is None else "quiet"
    coverage = EventCoverageState.COMPLETE
    events = ()
    token = None
    try:
        if not _pull_matches(read(target.pull_path), target):
            return "not_current", ()
        latest = _normalize(read(target.run_path), target)
        if not _pull_matches(read(target.pull_path), target):
            return "not_current", ()
        if previous is not None:
            if (
                latest[0] < previous[0]
                or latest[0] > previous[0] + 1
                or (latest[0] > previous[0] and previous[1] == "pending")
                or (
                    latest[0] == previous[0]
                    and previous[1] != "pending"
                    and latest != previous
                )
            ):
                raise GitHubReadError("GitHub run continuity unverified")
            if latest != previous and latest[1] != "pending":
                state = "completed"
                attempt, conclusion = latest
                events = (
                    ProviderEventV1(
                        identity=SourceIdentityV1(
                            "github",
                            target.repository,
                            "actions_run",
                            str(target.run),
                            f"attempt-{attempt}-terminal",
                        ),
                        event_type="github_actions_completed",
                        occurred_at_ms=now_ms,  # first observed, not provider-completion time
                        facts=tuple(
                            EventFactV1(k, v)
                            for k, v in {
                                "pr": str(target.pr),
                                "head": target.head,
                                "workflow": str(target.workflow),
                                "run": str(target.run),
                                "attempt": str(attempt),
                                "conclusion": conclusion,
                            }.items()
                        ),
                    ),
                )
        token = f"github-ci-v1:{latest[0]}:{latest[1]}"
    except GitHubReadError:
        state = "coverage_unknown"
        coverage = EventCoverageState.UNAVAILABLE
    if cursor and cursor.coverage is coverage and cursor.token == token:
        return state, ()
    if (
        cursor
        and coverage is not EventCoverageState.COMPLETE
        and cursor.coverage is coverage
    ):
        return state, ()
    revision = 0 if cursor is None else cursor.revision
    page_id = "github-ci-" + _sha256_json({
        "scope": target.scope.to_dict(),
        "revision": revision,
        "token": token,
        "coverage": coverage.value,
        "poll_ms": now_ms,
    })
    _, reviews = db.supervise_attention_page(
        PageRequestV1(
            scope=target.scope,
            page_id=page_id,
            expected_cursor_revision=revision,
            next_cursor_token=token,
            coverage=coverage,
            events=events,
            recorded_at_ms=now_ms,
        ),
        _verified_github_ci_route=True,
    )
    return state, reviews
