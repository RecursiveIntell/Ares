"""Run one attention tick or inspect its durable review inbox.

The local tick and inbox are offline. The opt-in github-ci command only reads
one explicitly selected PR head and workflow run. Local delivery is a separate
explicit command and only writes a local journal. No command runs a model,
starts a background service, or sends a message to an external destination.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from .contracts import AttentionContractError
from .delivery import deliver_one_local_ci_notice
from .event_records import PageRequestV1, StreamScopeV1
from .github_ci import GitHubCITarget, poll_github_ci, read_github
from .local_journal import LocalNoticeJournal
from .local_loop import LocalLoopPlanV1, run_local_ci_loop
from .local_worker import local_worker
from .outbox import LocalNoticeArmV1

_MAX_INPUT_BYTES = 1_048_576


def _page(path: Path) -> PageRequestV1:
    with path.open("rb") as stream:
        data = stream.read(_MAX_INPUT_BYTES + 1)
    if len(data) > _MAX_INPUT_BYTES:
        raise AttentionContractError("PAGE_FILE_TOO_LARGE")
    try:
        return PageRequestV1.parse(json.loads(data))
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AttentionContractError("INVALID_PAGE_JSON") from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path, required=True, help="Existing local SessionDB file"
    )
    commands = parser.add_subparsers(dest="verb", required=True)
    tick = commands.add_parser(
        "tick", help="Process one local PageRequestV1 metadata file"
    )
    tick.add_argument("--page", type=Path, required=True)
    inbox = commands.add_parser("inbox", help="Read review metadata for one stream")
    inbox.add_argument("--provider", required=True)
    inbox.add_argument("--account", required=True)
    inbox.add_argument("--stream", required=True)
    inbox.add_argument("--after")
    inbox.add_argument("--limit", type=int, default=100)
    github = commands.add_parser("github-ci", help="Read one exact GitHub Actions run")
    arm = commands.add_parser("github-ci-arm", help="Opt in to one local-only notice")
    arm.add_argument("--watch-id", required=True)
    arm.add_argument("--watch-revision", type=int, required=True)
    arm.add_argument("--work-item-id", required=True)
    arm.add_argument("--work-item-revision", type=int, required=True)
    arm.add_argument("--recipient-id", required=True, help="Local recipient label, not a delivery address")
    notice = commands.add_parser("github-ci-notice", help="Read one local pending notice")
    deliver = commands.add_parser("github-ci-deliver-local", help="Commit one notice to a separate local journal")
    loop = commands.add_parser("github-ci-loop-local", help="Run a bounded local CI supervisor in this process")
    loop.add_argument("--deadline-ms", type=int, required=True, help="Absolute UTC Unix time in milliseconds")
    loop.add_argument("--interval-ms", type=int, required=True)
    loop.add_argument("--max-cycles", type=int, required=True)
    for command in (deliver, loop):
        command.add_argument("--journal-id", required=True, help="Exact journal ID returned by journal-init")
    init = commands.add_parser("journal-init", help="Explicitly create a local notice journal")
    for command in (deliver, loop, init):
        command.add_argument("--journal", type=Path, required=True)
        command.add_argument("--recipient-id", required=True)
    for command in (github, arm, notice, deliver, loop):
        command.add_argument("--repository", required=True)
        command.add_argument("--pr", type=int, required=True)
        command.add_argument("--head", required=True)
        command.add_argument("--workflow-id", type=int, required=True)
        command.add_argument("--run-id", type=int, required=True)
    args = parser.parse_args(argv)

    from hermes_state import SessionDB
    from hermes_state_attention import AttentionStoreError

    out: dict[str, object]
    resources = ExitStack()
    try:
        if not args.db.is_file():
            raise AttentionContractError("ATTENTION_DB_NOT_FOUND")
        if args.verb == "tick":
            request = _page(args.page)
        elif args.verb in {"github-ci", "github-ci-arm", "github-ci-notice", "github-ci-deliver-local", "github-ci-loop-local"}:
            target = GitHubCITarget(
                args.repository, args.pr, args.head, args.workflow_id, args.run_id
            )
        elif args.verb == "inbox":
            scope = StreamScopeV1(args.provider, args.account, args.stream)
        if args.verb in {"journal-init", "github-ci-deliver-local", "github-ci-loop-local"} and (
            args.journal.resolve() == args.db.resolve()
            or (args.journal.exists() and args.journal.samefile(args.db))
        ):
            raise AttentionContractError("LOCAL_SINK_REQUIRES_SEPARATE_DB")
        db_path = args.db
        if args.verb == "github-ci-loop-local":
            db_path = resources.enter_context(local_worker(db_path, args.journal))
        db = SessionDB(db_path=db_path)
        try:
            if args.verb == "tick":
                ingested, reviews = db.supervise_attention_page(request)
                out = {
                    "page_id": request.page_id,
                    "coverage": request.coverage.value,
                    "current_cursor_revision": ingested.current_cursor.revision,
                    "replayed": ingested.replayed,
                }
            elif args.verb == "github-ci":
                token = os.getenv("GH_TOKEN")
                state, reviews = poll_github_ci(
                    db,
                    target,
                    lambda path: read_github(path, token=token),
                    now_ms=time.time_ns() // 1_000_000,
                )
                out = {"state": state, "scope": target.scope.to_dict()}
            elif args.verb == "github-ci-arm":
                record = db.arm_local_ci_notice(
                    LocalNoticeArmV1(
                        target.scope, args.watch_id, args.watch_revision,
                        args.work_item_id, args.work_item_revision, args.recipient_id,
                    ),
                    now_ms=time.time_ns() // 1_000_000,
                )
                out = {"arm": record.to_dict()}
                reviews = ()
            elif args.verb == "github-ci-notice":
                bundle = db.read_local_ci_notice_bundle(target.scope)
                pending, _, attempt = bundle if bundle is not None else (None, None, None)
                out = {"notice": (
                    {"notice_id": pending.notice_id, **pending.to_dict()}
                    if pending is not None else None
                ), "delivery": (
                    {"attempt_id": attempt.attempt_id, **attempt.to_dict()}
                    if attempt is not None else None
                )}
                reviews = ()
            elif args.verb in {"journal-init", "github-ci-deliver-local", "github-ci-loop-local"}:
                journal = LocalNoticeJournal(
                    args.journal, args.recipient_id, create=args.verb == "journal-init",
                )
                try:
                    if args.verb == "journal-init":
                        out = {"journal_id": journal.sink_id, "recipient_id": journal.recipient_id}
                    else:
                        if journal.sink_id != args.journal_id:
                            raise AttentionContractError("LOCAL_SINK_ID_MISMATCH")
                        token = os.getenv("GH_TOKEN")
                        def read(path: str) -> dict:
                            return read_github(path, token=token)

                        def clock_ms() -> int:
                            return time.time_ns() // 1_000_000

                        if args.verb == "github-ci-loop-local":
                            plan = LocalLoopPlanV1(
                                target.scope, journal.sink_id, journal.recipient_id,
                                args.deadline_ms, args.interval_ms, args.max_cycles,
                            )
                            result = run_local_ci_loop(
                                db, target, plan, read, journal, clock_ms=clock_ms,
                                sleep_ms=lambda ms: time.sleep(ms / 1000),
                            )
                            out = {**result.to_dict(), "scope": target.scope.to_dict()}
                        else:
                            state = deliver_one_local_ci_notice(
                                db, target, read, journal, clock_ms=clock_ms,
                            )
                            out = {"state": state, "scope": target.scope.to_dict()}
                finally:
                    journal.close()
                reviews = ()
            else:
                reviews = db.list_attention_reviews(
                    scope, after=args.after, limit=args.limit
                )
                out = {
                    "next_after": reviews[-1].review_id
                    if len(reviews) == args.limit
                    else None
                }
        finally:
            db.close()
    except (AttentionContractError, AttentionStoreError) as exc:
        print(exc.code, file=sys.stderr)
        return 2
    except OSError, sqlite3.Error:
        print("ATTENTION_IO_ERROR", file=sys.stderr)
        return 2
    finally:
        resources.close()

    out["reviews"] = [{"review_id": r.review_id, **r.to_dict()} for r in reviews]
    print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
