"""Deterministic case generation, tree materialisation and labels.

A *case spec* is plain JSON (what to build). A *request* is the only thing a
candidate child ever sees (tree path, pattern, offset, limit, engine, target).
*Labels* are derived here from the built tree and never leave the evaluator.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
from pathlib import Path

DEV_SEED = "ares/pagination_v1/dev/20261129"
PARTITION_SIZES = {"dev": 60, "selection": 120, "confirm": 240}
SIZES = (0, 0, 1, 2, 3, 4, 5, 6, 8, 10, 13)  # per-root file counts, zeros included
REGIMES = ("start", "middle", "exact_end", "past_end")
ENGINES = ("rg", "find")
LIMITS = (1, 2, 3, 5, 10)
# One block of 12 kinds, shuffled per block: multi-root file pages dominate;
# the rest are the Gate A "unchanged" and call-shape families.
KINDS = ("multi",) * 6 + ("missing", "duplicate", "single", "literal_space", "content", "multi")
PATTERN = "*.txt"
CONTENT_PATTERN = "needle"


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def partition_digest(cases: list[dict]) -> str:
    return hashlib.sha256(canonical(cases).encode()).hexdigest()


def _deck(rng: random.Random, items):
    while True:
        block = list(items)
        rng.shuffle(block)
        yield from block


def _page(rng: random.Random, total: int, regime: str) -> tuple[int, int]:
    limit = rng.choice(LIMITS)
    if regime == "start":
        return 0, limit
    if regime == "middle":
        return rng.randint(1, max(1, total // 2)), limit
    if regime == "exact_end":  # the page ends exactly on the last result
        return max(0, total - limit), limit
    return total + rng.randint(1, 4), limit  # past_end


def generate_cases(seed: str, count: int) -> list[dict]:
    """Same (seed, count) -> same list, always."""
    rng = random.Random(hashlib.sha256(seed.encode()).digest())
    kinds, regimes, widths = _deck(rng, KINDS), _deck(rng, REGIMES), _deck(rng, (2, 3, 4, 5))
    cases = []
    for i in range(count):
        kind, regime, width = next(kinds), next(regimes), next(widths)
        k = 1 if kind in ("single", "literal_space", "duplicate") else width
        sizes = [rng.choice(SIZES) for _ in range(k)]
        if kind == "duplicate":
            sizes = [rng.randint(2, 8)]
        offset, limit = _page(rng, sum(sizes), regime)
        case = {"i": i, "kind": kind, "engine": rng.choice(ENGINES), "regime": regime,
                "roots": k, "sizes": sizes, "offset": offset, "limit": limit,
                "sep": rng.choice([" ", ","])}
        if kind == "missing":
            case["missing_at"] = rng.randint(0, k)  # index of the absent part
        if kind == "duplicate":
            case.update(dup_mode=rng.choice(["same", "nested"]), offset=0, limit=20)
        if kind == "content":
            case.update(offset=rng.randint(0, 4), limit=rng.randint(1, 5))
        cases.append(case)
    return cases


def tree_labels(parts: list[str]) -> list[str]:
    """Expected file order for requested ``parts``: requested order, each root
    newest-first, absent roots skipped, repeated/overlapping roots repeated
    (that is what "roots in requested order" means; dedup is M2, not Gate A)."""
    out: list[str] = []
    for part in parts:
        if not os.path.isdir(part):
            continue
        found = []
        for dirpath, dirs, names in os.walk(part):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            found += [os.path.join(dirpath, n) for n in names if not n.startswith(".")]
        out += sorted(found, key=lambda p: (-os.stat(p).st_mtime, p))
    return out


def materialise(case: dict, base: Path) -> dict:
    """Build the tree under ``base``; return ``{"request": ..., "labels": ...}``."""
    case_dir = base / f"c{case['i']:04d}"
    kind = case["kind"]
    nested = case.get("dup_mode") == "nested"
    names = ["literal space dir"] if kind == "literal_space" else [f"r{n}" for n in range(case["roots"])]
    roots = []
    for ri, (name, size) in enumerate(zip(names, case["sizes"])):
        root = case_dir / name
        root.mkdir(parents=True)
        roots.append(str(root))
        for fi in range(size):
            parent = root / "sub" if nested and fi % 2 else root
            parent.mkdir(exist_ok=True)
            f = parent / f"f{fi}.txt"
            f.write_text(f"needle {ri} {fi}\n", encoding="utf-8")
            os.utime(f, (100000 + ri * 1000 + fi, 100000 + ri * 1000 + fi))  # unique mtimes
    parts, missing = list(roots), None
    if kind == "missing":
        missing = str(case_dir / "absent")
        parts.insert(case["missing_at"], missing)
    if kind == "duplicate":
        parts = [roots[0], roots[0] + "/sub" if nested else roots[0]]
    path = parts[0] if kind in ("single", "literal_space") else case["sep"].join(parts)
    content = kind == "content"
    request = {"i": case["i"], "engine": case["engine"], "path": path,
               "pattern": CONTENT_PATTERN if content else PATTERN,
               "target": "content" if content else "files",
               "offset": case["offset"], "limit": case["limit"]}
    labels = {"kind": kind, "expected": [] if content else tree_labels(parts),
              "existing": [p for p in parts if os.path.isdir(p)], "missing": missing}
    return {"request": request, "labels": labels}
