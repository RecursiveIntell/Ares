"""Session-gate rule store: append-only journal + deterministic fold.

Single source of truth for instruction-derived deny rules (plan:
~/.ares/session-gates/2026-10-26-session-gate-plan.md, sections 4.1/4.3).

Journal line shapes (one JSON object per line):
  {"op":"add",    "id":..., "ts":..., "instruction":..., "effect":...,
   "coverage":{"tools":[...],"matchers":[{"tool":...,"arg_pattern":...}]},
   "scope":"session:<sid>"|"global"}
  {"op":"edit",   ...same content fields as add...}          # content reset
  {"op":"confirm","id":..., "ts":..., "digest":..., "actor":...}
  {"op":"revoke", "id":..., "ts":..., "digest":"revoke:<content-digest>",
   "actor":...}                                              # revoke confirm

Fold semantics (v4 plan, criteria 3):
- Content = latest add/edit for the id. digest = sha256(canonical json(content)).
- Confirmations bind to the CURRENT content digest; any content mutation after
  a confirmation invalidates it (edit resets promotion state).
- Two eligible confirmations of the content digest with >= 60s between them
  (single-owner mode: same actor) -> state "global".
- Two eligible confirmations of "revoke:<digest>" -> state "revoked"
  (the restriction stays enforced while revocation is pending).
- Any pending confirmation -> state "promotion_pending" (still enforced).
- Otherwise -> "active".
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

PROMOTION_GAP_SECONDS = 60.0
REVOKE_PREFIX = "revoke:"


class JournalError(RuntimeError):
    """The rules journal exists but cannot be parsed (fail-closed trigger)."""


class CoverageIndexError(RuntimeError):
    """The coverage index is corrupt — mutations refuse rather than reset it.

    A silent reset would permanently drop earlier rules' coverage from the
    guard's store-fault fallback (audit10 H2), so the operator must repair or
    explicitly remove the file.
    """


def rules_path() -> Path:
    return Path(
        os.environ.get(
            "SESSION_GATES_RULES",
            str(Path.home() / ".ares" / "session-gates" / "rules.jsonl"),
        )
    )


import re

# Strict id grammar (audit8 H1 / audit9 F1): lowercase alnum start, then
# lowercase alnum . _ - only. Matched with fullmatch — a `$`-anchored pattern
# would accept a trailing newline ($ matches before the final \n), which is
# exactly the silent-disable class H1 closes.
SESSION_ID_GRAMMAR = re.compile(r"[a-z0-9][a-z0-9._-]*")


def valid_session_id(session_id: str) -> bool:
    return bool(SESSION_ID_GRAMMAR.fullmatch(session_id or ""))


def state_dir() -> Path:
    """Guard-side state (fold cache, coverage index) OUTSIDE the store dir.

    A permission fault on the store directory must not blind the fail-closed
    path (audit8 W6), so the cache and the CLI-maintained coverage index live
    in a separate state directory.
    """
    override = os.environ.get("SESSION_GATES_STATE")
    base = Path(override) if override else Path.home() / ".local" / "state" / "ares-session-gates"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    return base


def coverage_index_path() -> Path:
    """Coverage index path WITHOUT creating the state dir.

    Guard-side reads must not mkdir (audit9 F5: an unusable state parent must
    surface as a caught OSError, not a crash inside the fault path). Creation
    happens only in state_dir().
    """
    override = os.environ.get("SESSION_GATES_STATE")
    base = Path(override) if override else Path.home() / ".local" / "state" / "ares-session-gates"
    return base / "coverage-index.json"


def _merge_coverage_index(coverage: dict[str, Any]) -> None:
    """Record rule coverage at mutation time so the index is never stale.

    The guard's fail-closed path reads this when the journal is unreadable;
    because every add/edit updates it synchronously, it reflects the newest
    rules even when the fold cache predates them (audit8 W5). This is a
    CLI-side mutation helper: it CREATES the state dir (state_dir()), unlike
    the guard's read paths (audit9 F5).

    Durability (audit10 H2/M3): writes are ATOMIC (tmp + os.replace, so a
    crash can never truncate the index), and a corrupt index is NEVER silently
    reset — the mutation refuses with CoverageIndexError so prior coverage is
    preserved and the operator repairs the file. Write errors surface loudly
    instead of being swallowed.
    """
    if not isinstance(coverage, dict):
        # Malformed coverage shape: nothing structured to index; the journal
        # fault path will surface it. Do not crash the mutation itself.
        return
    base = state_dir()  # CLI-side: creates the dir
    path = base / "coverage-index.json"
    try:
        raw = path.read_text(encoding="utf-8")
        existing = json.loads(raw)
    except FileNotFoundError:
        existing = {"tools": [], "matchers": []}
    except ValueError as exc:
        raise CoverageIndexError(
            f"coverage index {path} is corrupt ({exc}); repair or remove it "
            "manually — refusing to reset it silently, prior rule coverage "
            "must not be lost (audit10 H2)"
        ) from exc
    tools = set(existing.get("tools") or [])
    matchers = {
        json.dumps(m, sort_keys=True) for m in existing.get("matchers") or []
        if isinstance(m, dict)
    }
    for tool in coverage.get("tools") or []:
        if isinstance(tool, str):
            tools.add(tool)
    for matcher in coverage.get("matchers") or []:
        if isinstance(matcher, dict):
            matchers.add(json.dumps(matcher, sort_keys=True))
    payload = {
        "tools": sorted(tools),
        "matchers": [json.loads(m) for m in sorted(matchers)],
    }
    # Atomic replace: a crash mid-write leaves the OLD index intact.
    tmp = path.with_name(f".coverage-index.json.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def line_bytes(op: dict[str, Any]) -> bytes:
    """Exact journal-line bytes for an op (must match append_op's writer)."""
    return json.dumps(op, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\n"


def fold_rules_text(journal_bytes: bytes) -> dict[str, Any]:
    """Fold a journal given as raw bytes (no disk access).

    Identical semantics to fold_rules — the append path folds the PROJECTED
    journal (current bytes + the new op) so the cache written before the
    commit digest-matches the journal the instant the commit lands.
    """
    entries: list[dict[str, Any]] = []
    for lineno, raw in enumerate(journal_bytes.decode("utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise JournalError(f"<projected journal>:{lineno}: {exc}") from exc
        if not isinstance(entry, dict) or "op" not in entry:
            raise JournalError(f"<projected journal>:{lineno}: not a journal op")
        entries.append(entry)
    return _fold_entries(entries)


def fold_cache_path() -> Path:
    """Fold-cache path WITHOUT creating the state dir (audit14 FD1).

    Pure resolver for guard read paths. Creation happens only in state_dir(),
    which only CLI mutation helpers call.
    """
    override = os.environ.get("SESSION_GATES_STATE")
    base = Path(override) if override else Path.home() / ".local" / "state" / "ares-session-gates"
    return base / "fold-cache.json"


def store_marker_path() -> Path:
    """Marker proving the store was configured at least once.

    Lives in the EXTERNAL state dir (audit9 F2): a marker inside the store
    directory dies with the directory, so store-dir deletion read as "never
    configured" and failed open. With the marker outside, a deleted store dir
    or journal is detected as a store fault. Resolution does NOT mkdir
    (audit9 F5) — callers either probe existence or touch inside try/except.
    """
    override = os.environ.get("SESSION_GATES_STATE")
    base = Path(override) if override else Path.home() / ".local" / "state" / "ares-session-gates"
    return base / "store-active"


def probe_exists(path: Path) -> bool | None:
    """Three-state existence probe (audit8 W6).

    ``Path.exists()`` swallows PermissionError and returns False, which makes
    a permission-faulted store directory look like "never configured" and
    fails OPEN. This probe distinguishes: True (exists), False (determinately
    absent), None (indeterminate — treat as configured and fail closed).
    """
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return None


def canonical_digest(content: dict[str, Any]) -> str:
    payload = json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def read_journal(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise JournalError(f"{path}:{lineno}: {exc}") from exc
        if not isinstance(entry, dict) or "op" not in entry:
            raise JournalError(f"{path}:{lineno}: not a journal op")
        entries.append(entry)
    return entries


def _eligible_pair(timestamps: list[float]) -> bool:
    """Two distinct confirmations, ordered, at least PROMOTION_GAP_SECONDS apart."""
    if len(timestamps) < 2:
        return False
    ordered = sorted(timestamps)
    for i in range(len(ordered) - 1):
        first, second = ordered[i], ordered[i + 1]
        if second - first >= PROMOTION_GAP_SECONDS:
            return True
    return False


def fold_rules(path: Path | None = None) -> dict[str, Any]:
    """Fold the journal into effective rule state. Raises JournalError."""
    path = path or rules_path()
    return _fold_entries(read_journal(path))


def _fold_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Fold core shared by fold_rules (disk) and fold_rules_text (projected)."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        rule_id = str(entry.get("id") or "")
        if not rule_id:
            raise JournalError(f"{path}: journal op without id")
        by_id.setdefault(rule_id, []).append(entry)
        # Audit9 F4: NaN/Infinity parse as float() but break the fold's
        # ordering invariants (NaN comparisons are always False, so a stale
        # confirmation counts). JSON accepts NaN/Infinity literals — reject
        # any non-finite timestamp as a corrupt journal.
        try:
            ts_value = float(entry.get("ts"))
        except (TypeError, ValueError):
            raise JournalError(
                f"journal op {entry.get('op')!r} (id {entry.get('id')!r}) has malformed ts"
            ) from None
        if not math.isfinite(ts_value):
            raise JournalError(
                f"journal op {entry.get('op')!r} (id {entry.get('id')!r}) has non-finite ts"
            ) from None

    rules: list[dict[str, Any]] = []
    for rule_id, rule_entries in by_id.items():
        content_entry = None
        for entry in rule_entries:
            if entry.get("op") in ("add", "edit"):
                content_entry = entry
        if content_entry is None:
            continue
        content = {
            "id": rule_id,
            "instruction": content_entry.get("instruction"),
            "effect": content_entry.get("effect"),
            "coverage": content_entry.get("coverage"),
            "scope": content_entry.get("scope"),
        }
        content_ts = float(content_entry.get("ts") or 0.0)
        digest = canonical_digest(content)

        promo_ts: list[float] = []
        promo_actors: set[str] = set()
        revoke_ts: list[float] = []
        revoke_actors: set[str] = set()
        for entry in rule_entries:
            if entry.get("op") not in ("confirm", "revoke"):
                continue
            try:
                ts = float(entry.get("ts") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts <= content_ts:
                continue  # confirmation predates current content: invalid
            actor = str(entry.get("actor") or "unknown")
            entry_digest = str(entry.get("digest") or "")
            if entry.get("op") == "confirm" and entry_digest == digest:
                promo_ts.append(ts)
                promo_actors.add(actor)
            elif entry.get("op") == "revoke" and entry_digest == REVOKE_PREFIX + digest:
                revoke_ts.append(ts)
                revoke_actors.add(actor)

        # Single-owner mode: both confirmations from the same actor.
        if len(promo_actors) > 1 or len(revoke_actors) > 1:
            # Mixed actors: treat as not eligible (fail closed toward session scope).
            promo_ts, revoke_ts = [], []

        if _eligible_pair(revoke_ts):
            state = "revoked"
        elif _eligible_pair(promo_ts):
            state = "global"
        elif promo_ts or revoke_ts:
            state = "promotion_pending"
        else:
            state = "active"

        rules.append(
            {
                "id": rule_id,
                "instruction": content["instruction"],
                "effect": content["effect"],
                "coverage": content["coverage"] or {},
                "scope": content["scope"],
                "state": state,
                "digest": digest,
                "promotion_confirms": len(promo_ts),
                "revoke_confirms": len(revoke_ts),
            }
        )

    rules.sort(key=lambda r: r["id"])
    return {"rules": rules, "journal_ops": len(entries)}


def append_op(path: Path, op: dict[str, Any]) -> None:
    """Append one journal op atomically (single line, fsync).

    Ordering (audit11 F1 / audit14 FD2+FD5): for add/edit ops, ALL auxiliary
    state — coverage index merge AND fold-cache warm with the post-append
    digest — is computed and written BEFORE the journal line is committed.
    Any auxiliary failure raises before the append: a rule can never be
    committed without complete, warm supporting state, and a corrupt journal
    parse cannot strand a line after the error. The journal append itself is
    the last, atomic step.
    """
    if op.get("op") in ("add", "edit"):
        # 1) Index merge first: CoverageIndexError refuses the whole mutation.
        _merge_coverage_index(op.get("coverage"))
    path.parent.mkdir(parents=True, exist_ok=True)

    if op.get("op") in ("add", "edit"):
        # 2) Compute the post-append fold and ACTIVATE the warm cache BEFORE
        # the journal commit (audit14 FD2/FD5, audit15 F1): the projected
        # journal is what the cache will digest-match against. Both the tmp
        # write AND the rename to the live cache path happen here, so a
        # non-replaceable cache destination (e.g. a directory) refuses the
        # whole mutation before anything is committed. Failure windows:
        # - before commit: nothing committed, journal byte-identical.
        # - between rename and commit: the cache digest matches a journal
        #   that does not exist yet; a guard read in that window sees a
        #   digest mismatch and rebuilds the fold from the on-disk (pre-
        #   append) journal — correct by construction.
        projected = path.read_bytes() if path.exists() else b""
        projected += line_bytes(op)
        projected_digest = hashlib.sha256(projected).hexdigest()
        projected_fold = fold_rules_text(projected)
        base = state_dir()  # CLI-side: creates the dir
        cache = base / "fold-cache.json"
        cache_tmp = cache.with_name(f".fold-cache.json.{os.getpid()}.tmp")
        cache_tmp.write_text(
            json.dumps({"journal_sha256": projected_digest, "fold": projected_fold}),
            encoding="utf-8",
        )
        os.replace(cache_tmp, cache)  # activation BEFORE commit: raise = refuse

    # 3) Commit the journal line (last, atomic step).
    line = line_bytes(op).decode("utf-8")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())

    if op.get("op") in ("add", "edit"):
        # 4) Marker is advisory: touch after commit, surface failures loudly.
        marker = store_marker_path()
        try:
            marker.touch(mode=0o600, exist_ok=True)
        except OSError as exc:
            print(f"session-gates: WARNING could not write store marker: {exc}",
                  file=sys.stderr)


def add_rule(
    *,
    rule_id: str,
    instruction: str,
    effect: str,
    coverage: dict[str, Any],
    scope: str,
) -> None:
    if scope.startswith("session:"):
        bound = scope.split(":", 1)[1]
        # Reject typo'd scopes at creation (audit8 H1 witness set).
        if not valid_session_id(bound):
            raise ValueError(
                f"invalid session id {bound!r}: must match {SESSION_ID_GRAMMAR.pattern} "
                "(lowercase alnum/._-; no whitespace, colons, or uppercase)"
            )
    append_op(
        rules_path(),
        {
            "op": "add",
            "id": rule_id,
            "ts": time.time(),
            "instruction": instruction,
            "effect": effect,
            "coverage": coverage,
            "scope": scope,
        },
    )
    _merge_coverage_index(coverage)
    try:
        store_marker_path().touch(mode=0o600, exist_ok=True)
    except OSError:
        pass


def confirm(rule_id: str, digest: str, actor: str = "operator") -> None:
    append_op(
        rules_path(),
        {"op": "confirm", "id": rule_id, "ts": time.time(), "digest": digest, "actor": actor},
    )


def revoke(rule_id: str, digest: str, actor: str = "operator") -> None:
    append_op(
        rules_path(),
        {
            "op": "revoke",
            "id": rule_id,
            "ts": time.time(),
            "digest": REVOKE_PREFIX + digest,
            "actor": actor,
        },
    )


def raw_coverage_tool_fallback(path: Path) -> set[str]:
    """Last-resort coverage extraction from an unparseable journal (fail closed).

    Regex-scrapes tool names out of the raw text so the guard can still block
    the declared subset instead of failing open.
    """
    import re

    tools: set[str] = set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return tools
    for match in re.finditer(r'"tools"\s*:\s*\[([^\]]*)\]', text):
        for name in re.finditer(r'"([^"]+)"', match.group(1)):
            tools.add(name.group(1))
    for match in re.finditer(r'"tool"\s*:\s*"([^"]+)"', text):
        tools.add(match.group(1))
    return tools
