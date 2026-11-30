"""``python -m ares_runtime.evaluators.pagination_v1 --candidate FILE --partition P --custody DIR``."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import cases as case_lib
from . import custody as custody_lib
from . import evaluate as ev

EXIT = {"gain": 0, "no_gain": 1, "rejected": 3}


def seed_for(partition: str, custody: Path | None) -> str:
    if partition == "dev":
        return case_lib.DEV_SEED
    if custody is None:
        raise custody_lib.CustodyError(f"{partition} needs --custody")
    return custody_lib.load_seed(custody, partition)


def run(candidate: Path, partition: str, custody: Path | None) -> dict:
    """Run one partition; selection/confirm are logged to custody. Returns the producer view."""
    source = candidate.read_bytes()
    sha = hashlib.sha256(source).hexdigest()
    cases = case_lib.generate_cases(seed_for(partition, custody), case_lib.PARTITION_SIZES[partition])
    if partition == "dev":
        report, details = ev.evaluate(source, cases, partition=partition)
        return {**report, "cases": details}
    with custody_lib.locked(custody):
        if partition == "confirm":
            custody_lib.check_confirm_unused(custody, sha)
        report, details = ev.evaluate(source, cases, partition=partition)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")  # microseconds: unique per run
        if details:
            custody_lib.write_run_details(custody, stamp, sha, details)
        custody_lib.append_log(custody, {
            "evaluator_version": report["evaluator"], "code_digest": report["code_digest"],
            "python": report["python"], "partition": partition, "partition_digest": report["partition_digest"],
            "candidate_sha256": sha, "case_count": report["case_count"], "gate_a_pass": report["gate_a_pass"],
            "m1": report["m1"], "m2": report["m2"], "verdict": report["verdict"], "time_utc": report["time_utc"]})
    return ev.producer_view(report, partition)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pagination_v1", description=__doc__)
    ap.add_argument("--candidate", type=Path, help="full replacement tools/file_operations.py")
    ap.add_argument("--partition", choices=sorted(case_lib.PARTITION_SIZES))
    ap.add_argument("--custody", type=Path, help="custody directory (seeds, query log, per-case runs)")
    ap.add_argument("--init", action="store_true", help="create custody seeds once, then exit")
    args = ap.parse_args(argv)
    try:
        if args.init:
            if not args.custody:
                ap.error("--init needs --custody")
            custody_lib.init(args.custody)
            print(json.dumps({"custody": str(args.custody), "initialised": True}))
            return 0
        if not (args.candidate and args.partition):
            ap.error("--candidate and --partition are required")
        out = run(args.candidate, args.partition, args.custody)
    except (custody_lib.CustodyError, ev.Refused, OSError) as exc:
        print(json.dumps({"refused": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(out, indent=1, sort_keys=True))
    return EXIT[out["verdict"]]
