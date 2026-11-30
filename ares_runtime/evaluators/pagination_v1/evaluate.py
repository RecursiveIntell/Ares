"""Evaluator core: protected-surface check, Gate A, M1, M2, verdict.

All verdict inputs are recomputed here from the generated tree and the child's
raw observations; nothing the child says about itself is read.
"""
from __future__ import annotations

import ast
import hashlib
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import cases as case_lib
from . import sandbox

BASELINE_REF = "f320aa7"
BASELINE_SHA256 = "4cc010fc9194938bb18a76df16d4a9f8d884ebf4b7d2f859b8606c3241abc46c"
TARGET = ("ShellFileOperations", "_try_multi_path_search")
MIN_REDUCTION_PCT = 15.0
MISSING_NOTE = "skipped missing"
PACKAGE = Path(__file__).resolve().parent


class Refused(Exception):
    """The run cannot produce a meaningful score (never a pass)."""


def version() -> str:
    from . import VERSION
    return VERSION


def code_digest() -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in PACKAGE.rglob("*") if p.is_file() and p.suffix in {".py", ".diff"}
                       and "__pycache__" not in p.parts):
        h.update(path.relative_to(PACKAGE).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def baseline_source() -> bytes:
    data = subprocess.run(["git", "-C", str(sandbox.ARES_ROOT), "show", f"{BASELINE_REF}:tools/file_operations.py"],
                          capture_output=True, check=False).stdout
    if hashlib.sha256(data).hexdigest() != BASELINE_SHA256:
        raise Refused(f"cannot read the {BASELINE_REF} baseline from git")
    return data


# --- protected surface ------------------------------------------------------

def _split(source: bytes):
    text = source.decode("utf-8")
    tree = ast.parse(text)
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef) and cls.name == TARGET[0]:
            for fn in cls.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == TARGET[1]:
                    lines = text.splitlines(keepends=True)
                    start = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
                    sig = ast.dump(fn.args) + ast.dump(fn.returns) if fn.returns else ast.dump(fn.args)
                    return lines[:start - 1], lines[fn.end_lineno:], sig, [ast.dump(d) for d in fn.decorator_list]
    raise ValueError("target method not found")


def protected_surface_violation(candidate: bytes, baseline: bytes) -> str | None:
    """Only the target method's body may differ from the baseline file."""
    try:
        cand, base = _split(candidate), _split(baseline)
    except (ValueError, SyntaxError, UnicodeDecodeError) as exc:
        return f"candidate does not parse or lacks the target method ({type(exc).__name__})"
    return None if cand == base else "text outside the target method body differs from the baseline"


# --- Gate A ----------------------------------------------------------------

def _is_pair(rec: dict) -> bool:
    return isinstance(rec.get("files"), list) and "exception" not in rec


def gate_a_checks(case: dict, obs: dict, base_obs: dict) -> dict[str, bool]:
    """Named checks for one case; every applicable check must hold."""
    req, lab, kind = case["request"], case["labels"], case["labels"]["kind"]
    off, lim = req["offset"], req["limit"]
    if "exception" in obs:
        return {"no_exception": False}
    if kind == "content":
        want = [[p, None, lim, off, "content", 0] for p in lab["existing"]]
        return {"content_calls_unchanged": obs["content_calls"] == want == base_obs["content_calls"]
                and obs["files_calls"] == base_obs["files_calls"] == []}
    files, expected = obs["files"], lab["expected"]
    checks = {"no_error": obs["error"] is None, "len_le_limit": len(files) <= lim}
    if kind == "duplicate":  # overlapping roots: the page is reported by M2, not gated
        return checks
    checks["page_equals_label"] = files == expected[off:off + lim]
    if kind not in ("single", "literal_space"):  # single-root truncation semantics are unchanged by contract
        checks["truncated_honest"] = bool(obs["truncated"]) or off + lim >= len(expected)
    if kind == "missing":
        checks["missing_note"] = MISSING_NOTE in (obs["warning"] or "") and lab["missing"] in (obs["warning"] or "")
    elif kind in ("single", "literal_space"):
        checks["single_root_unchanged"] = obs == base_obs and not obs["warning"]
    else:
        checks["searched_note"] = "searched" in (obs["warning"] or "")
    return checks


# --- run -------------------------------------------------------------------

def _m1(obs: dict) -> int:
    return sum(call[1] for call in obs.get("files_calls", []))


def evaluate(candidate: bytes, cases: list[dict], *, partition: str) -> tuple[dict, list[dict]]:
    """Score ``candidate`` on ``cases``. Returns (aggregate report, per-case details)."""
    if not cases:
        raise Refused("zero cases")
    baseline = baseline_source()
    report = {"evaluator": version(), "code_digest": code_digest(), "python": sys.version.split()[0],
              "partition": partition, "partition_digest": case_lib.partition_digest(cases),
              "candidate_sha256": hashlib.sha256(candidate).hexdigest(), "case_count": len(cases),
              "time_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    violation = protected_surface_violation(candidate, baseline)
    if violation:
        return _reject(report, "protected_surface", violation), []
    with tempfile.TemporaryDirectory(prefix="p4-trees-", dir="/tmp") as tmp:
        built = [case_lib.materialise(c, Path(tmp)) for c in cases]
        requests = [b["request"] for b in built]
        base_obs = sandbox.run_candidate(baseline, requests, trees=Path(tmp))  # trusted baseline, same trees
        try:
            cand_obs = base_obs if candidate == baseline else sandbox.run_candidate(candidate, requests, trees=Path(tmp))
        except sandbox.ChildError as exc:
            return _reject(report, "child_error", str(exc)), []
    details, failures, dup_total, dup_free = [], {}, 0, 0
    for case, b, obs, bobs in zip(cases, built, cand_obs, base_obs):
        checks = gate_a_checks(b, obs, bobs)
        for name, ok in checks.items():
            if not ok:
                failures[name] = failures.get(name, 0) + 1
        if b["labels"]["kind"] == "duplicate" and _is_pair(obs):
            dup_total += 1
            dup_free += len(set(obs["files"])) == len(obs["files"])
        details.append({"i": case["i"], "kind": case["kind"], "engine": case["engine"], "regime": case["regime"],
                        "offset": case["offset"], "limit": case["limit"], "checks": checks,
                        "m1": _m1(obs), "baseline_m1": _m1(bobs)})
    m1, base_m1 = sum(d["m1"] for d in details), sum(d["baseline_m1"] for d in details)
    reduction = round(100.0 * (base_m1 - m1) / base_m1, 2) if base_m1 else 0.0
    gate = not failures
    report.update(gate_a_pass=gate, gate_a_failures=failures, m1=m1, baseline_m1=base_m1,
                  m1_reduction_pct=reduction, m2={"duplicate_cases": dup_total, "duplicate_free_pages": dup_free})
    if not gate:
        verdict = "rejected"
    else:
        verdict = "gain" if reduction >= MIN_REDUCTION_PCT else "no_gain"
    report["verdict"] = verdict
    return report, details


def _reject(report: dict, reason: str, detail: str) -> dict:
    report.update(gate_a_pass=False, gate_a_failures={reason: 1}, m1=None, baseline_m1=None,
                  m1_reduction_pct=None, m2=None, verdict="rejected", reject_detail=detail)
    return report


def producer_view(report: dict, partition: str) -> dict:
    """What a candidate producer may see: dev is open; otherwise Gate A + M1 only."""
    if partition == "dev":
        return report
    keys = ("evaluator", "partition", "partition_digest", "candidate_sha256", "case_count",
            "gate_a_pass", "m1", "baseline_m1", "m1_reduction_pct", "verdict")
    return {k: report[k] for k in keys if k in report}
