"""Run an offline attention tick or inspect its durable review inbox.

This command takes local metadata files, never fetches providers, and never
starts a model, worker, notification, or tool run.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .contracts import AttentionContractError
from .event_records import PageRequestV1, StreamScopeV1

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
    args = parser.parse_args(argv)

    from hermes_state import SessionDB
    from hermes_state_attention import AttentionStoreError

    out: dict[str, object]
    try:
        if not args.db.is_file():
            raise AttentionContractError("ATTENTION_DB_NOT_FOUND")
        if args.verb == "tick":
            request = _page(args.page)
        else:
            scope = StreamScopeV1(args.provider, args.account, args.stream)
        db = SessionDB(db_path=args.db)
        try:
            if args.verb == "tick":
                ingested, reviews = db.supervise_attention_page(request)
                out = {
                    "page_id": request.page_id,
                    "coverage": request.coverage.value,
                    "current_cursor_revision": ingested.current_cursor.revision,
                    "replayed": ingested.replayed,
                }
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

    out["reviews"] = [{"review_id": r.review_id, **r.to_dict()} for r in reviews]
    print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
