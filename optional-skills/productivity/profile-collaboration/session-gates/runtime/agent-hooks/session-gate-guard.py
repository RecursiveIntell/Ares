#!/usr/bin/env python3
"""pre_tool_call shell hook: enforce session-gate deny rules (fail-closed).

Wire contract (agent/shell_hooks.py):
  stdin:  {"hook_event_name": "pre_tool_call", "tool_name": ..., "tool_input":
           {...}, "session_id": ..., "cwd": ..., "extra": {...}}
  stdout: {"action": "block", "message": "..."} to block; empty to allow.

Fail-closed policy (plan §4.2 / criterion 2): if the rules journal exists but
cannot be parsed, this hook still blocks tool calls whose names are extractable
from the raw journal text (raw coverage fallback). A journal that yields no
coverage at all cannot be enforced and is reported on stderr instead — the
operator must repair the store; silent failure is never emitted as an allow
decision the runtime would trust for a *covered* effect.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

SESSION_GATES_DIR = Path(__file__).resolve().parent  # guard lives in agent-hooks/
sys.path.insert(0, str(SESSION_GATES_DIR.parent / "session-gates"))

import session_gate_lib  # noqa: E402  (path set up above)

ENFORCED_STATES = {"active", "promotion_pending", "global"}


class _StoreFault(Exception):
    """The rules store cannot be read/parsed — fail-closed territory."""


def _load_fold(rules_file: Path) -> dict:
    """Fold with a content-digest-keyed cache in the external state dir.

    Cache trust (audit8 H4, honestly stated): the cache is a CONSISTENCY
    CHECK, not an integrity control. A cache whose recorded journal digest
    matches the journal's current content is used; anything else is rebuilt.
    An attacker who can write the journal can also forge a matching cache —
    same trust domain, so the cache adds no integrity guarantee.
    """
    try:
        journal_bytes = rules_file.read_bytes()
    except OSError as exc:
        raise _StoreFault(f"journal unreadable: {type(exc).__name__}") from exc
    journal_digest = hashlib.sha256(journal_bytes).hexdigest()
    # Read path: mkdir-free resolver (audit14 FD1). If the cache is absent or
    # stale we rebuild the fold; writing the cache is best-effort and must not
    # fabricate the state dir on a read (it can only write if it exists).
    cache_file = session_gate_lib.fold_cache_path()
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        if cached.get("journal_sha256") == journal_digest:
            fold = cached["fold"]
            if isinstance(fold, dict) and "rules" in fold:
                return fold
    except (OSError, ValueError, KeyError):
        pass
    fold = session_gate_lib.fold_rules(rules_file)
    try:
        if cache_file.parent.is_dir():  # never mkdir on a read path
            cache_file.write_text(
                json.dumps({"journal_sha256": journal_digest, "fold": fold}),
                encoding="utf-8",
            )
    except OSError:
        pass
    return fold


def _tool_matches(rule: dict, tool_name: str, tool_input: dict | None) -> bool:
    """Coverage match. Malformed coverage raises — callers decide fail-closed."""
    coverage = rule.get("coverage")
    if not isinstance(coverage, dict):
        raise ValueError(f"rule {rule.get('id')}: coverage is not a mapping")
    tools = coverage.get("tools")
    if not isinstance(tools, list):
        raise ValueError(f"rule {rule.get('id')}: coverage.tools is not a list")
    if any(not isinstance(t, str) for t in tools):
        raise ValueError(f"rule {rule.get('id')}: coverage.tools has non-string entries")
    if tool_name in tools:
        return True
    matchers = coverage.get("matchers")
    if matchers is None:
        matchers = []
    if not isinstance(matchers, list):
        raise ValueError(f"rule {rule.get('id')}: coverage.matchers is not a list")
    for matcher in matchers:
        if not isinstance(matcher, dict):
            raise ValueError(f"rule {rule.get('id')}: matcher is not a mapping")
        if matcher.get("tool") != tool_name:
            continue
        pattern = matcher.get("arg_pattern")
        if not pattern:
            continue
        if not isinstance(pattern, str):
            raise ValueError(f"rule {rule.get('id')}: arg_pattern is not a string")
        try:
            if re.search(pattern, json.dumps(tool_input or {}, ensure_ascii=False)):
                return True
        except re.error as exc:
            # Operator-authored pattern that does not compile: fail closed on
            # this tool rather than silently skipping the matcher.
            raise ValueError(f"rule {rule.get('id')}: invalid arg_pattern: {exc}") from exc
    return False


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        return 0  # malformed hook payload is not the gate's call to make
    tool_name = str(payload.get("tool_name") or "")
    if not tool_name:
        return 0
    tool_input = payload.get("tool_input")
    session_id = str(payload.get("session_id") or "")
    rules_file = session_gate_lib.rules_path()

    fold: dict = {}
    store_fault = False
    # Store-configured detection (audit8 W7/M3 + W6): three-state probe —
    # Path.exists() swallows PermissionError, so a chmod-000 directory must be
    # probed with os.stat to distinguish "never configured" from "cannot tell"
    # (indeterminate = configured, fail closed).
    store_marker = session_gate_lib.store_marker_path()
    journal_state = session_gate_lib.probe_exists(rules_file)
    if journal_state is True:
        try:
            fold = _load_fold(rules_file)
        except (
            _StoreFault,
            session_gate_lib.JournalError,
            OSError,  # audit9 F5: unusable state dir raises OSError in _load_fold
        ):
            store_fault = True
    elif journal_state is None:
        store_fault = True  # cannot read the journal: fail closed
    else:
        marker_state = session_gate_lib.probe_exists(store_marker)
        if marker_state is not False:
            store_fault = True  # marker present OR indeterminate: configured
        else:
            return 0  # determinately never configured: nothing to enforce

    if store_fault:
        # Fail closed per plan §4.2 / criterion 2. Coverage comes from the
        # CLI-maintained coverage index (external state dir, updated at every
        # add/edit — never stale, readable even when the store dir is not),
        # then the last-known-good cached fold, then raw journal extraction.
        # Every read here is best-effort: the state dir itself may be the
        # thing that's broken (audit9 F5).
        fallback_tools = set(session_gate_lib.raw_coverage_tool_fallback(rules_file))
        try:
            index = json.loads(
                session_gate_lib.coverage_index_path().read_text(encoding="utf-8")
            )
            for tool in index.get("tools") or []:
                if isinstance(tool, str):
                    fallback_tools.add(tool)
            for matcher in index.get("matchers") or []:
                if isinstance(matcher, dict) and matcher.get("tool"):
                    fallback_tools.add(str(matcher["tool"]))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            cached = json.loads(
                session_gate_lib.fold_cache_path().read_text(encoding="utf-8")
            )
            for rule in (cached.get("fold") or {}).get("rules") or []:
                coverage = rule.get("coverage") or {}
                if isinstance(coverage, dict):
                    fallback_tools.update(
                        t for t in coverage.get("tools") or [] if isinstance(t, str)
                    )
                    for matcher in coverage.get("matchers") or []:
                        if isinstance(matcher, dict) and matcher.get("tool"):
                            fallback_tools.add(str(matcher["tool"]))
        except (OSError, ValueError, AttributeError):
            pass
        if tool_name in fallback_tools:
            print(
                json.dumps(
                    {
                        "action": "block",
                        "message": (
                            "SESSION-GATE: rules store unreadable — fail-closed "
                            f"block for covered tool '{tool_name}'; repair "
                            f"{rules_file}"
                        ),
                    }
                )
            )
        else:
            print(
                f"session-gate-guard: rules store unreadable/unparseable and "
                f"coverage unextractable — tool '{tool_name}' not enforceable "
                f"(FAIL-CLOSED GAP, repair {rules_file})",
                file=sys.stderr,
            )
        return 0

    for rule in fold.get("rules", []):
        if rule.get("state") not in ENFORCED_STATES:
            continue
        scope = str(rule.get("scope") or "")
        if rule.get("state") == "global":
            pass  # promoted: enforce in every session (origin scope no longer binds)
        elif scope.startswith("session:"):
            bound = scope.split(":", 1)[1]
            # Strict grammar (audit8 H1): a bound that fails the session-id
            # grammar (whitespace, uppercase, colons, empty) is MALFORMED.
            # Fail closed = treat the scope as MATCHING this session and let
            # the rule's declared coverage decide — the deny can only
            # over-block within its declared coverage, never silently disable.
            if not session_gate_lib.valid_session_id(bound):
                pass  # scope_matches stays True
            elif bound != session_id:
                continue
        else:
            # Unknown scope form: fail closed (enforce everywhere).
            pass
        try:
            matched = _tool_matches(rule, tool_name, tool_input)
        except ValueError:
            # Malformed coverage (audit7 F3): fail closed on this tool.
            print(
                json.dumps(
                    {
                        "action": "block",
                        "message": (
                            f"SESSION-GATE {rule['id']}: malformed coverage — "
                            f"fail-closed block; repair {rules_file}"
                        ),
                    }
                )
            )
            return 0
        if matched:
            print(
                json.dumps(
                    {
                        "action": "block",
                        "message": (
                            f"SESSION-GATE {rule['id']}: {rule.get('instruction')} "
                            f"(effect={rule.get('effect')}, state={rule.get('state')})"
                        ),
                    }
                )
            )
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
