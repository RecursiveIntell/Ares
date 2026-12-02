#!/usr/bin/env python3
"""Session-gate management tool: add / confirm / revoke / show / fold / detect-family.

Controller-side journal mutations (the guard hook is a read-only enforcer).
Implements plan §4.1 (schema), §4.3 (two-confirmation promotion), and D3
(auto-family detection for the cross-family audit recipe).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import session_gate_lib as lib

PROVIDER_FAMILY = {
    "anthropic": "anthropic",
    "openai": "openai",
    "openai-codex": "openai",
    "google": "google",
    "xai": "xai",
    "xai-oauth": "xai",
    "deepseek": "deepseek",
    "zhipu": "zhipu",
    "qwen": "qwen",
    "meta": "meta",
    "mistral": "mistral",
}


def cmd_add(args) -> int:
    existing = {r["id"] for r in lib.fold_rules()["rules"]}
    if args.id in existing:
        print(f"error: rule {args.id} already exists", file=sys.stderr)
        return 2
    tools = args.tool or []
    matchers = [{"tool": t, "arg_pattern": p} for t, p in (args.arg_matcher or [])]
    coverage = {
        "tools": tools,
        "matchers": matchers,
        "coverage_complete": not args.incomplete,
        "coverage_note": (
            "operator acknowledged arbitrary-code residual risk for execute_code"
            if ("execute_code" in tools or args.incomplete)
            else ""
        ),
    }
    if not tools and not matchers:
        print("error: a rule must declare at least one tool or arg matcher", file=sys.stderr)
        return 2
    if not args.session:
        print(
            "error: rules are born session-scoped (plan R3); pass --session <sid>. "
            "Global scope is reachable ONLY through the two-confirmation promotion flow.",
            file=sys.stderr,
        )
        return 2
    lib.add_rule(
        rule_id=args.id,
        instruction=args.instruction,
        effect=args.effect,
        coverage=coverage,
        scope=f"session:{args.session}",
    )
    rule = next(r for r in lib.fold_rules()["rules"] if r["id"] == args.id)
    print(json.dumps(rule, indent=2))
    print(
        f"\nrule {args.id} created. "
        f"scope={'session:' + args.session if args.session else 'global'}. "
        f"Global promotion: two confirmations of digest {rule['digest']}, "
        f">= {int(lib.PROMOTION_GAP_SECONDS)}s apart.\n"
        f"  session-gates.py confirm {args.id} --digest {rule['digest']} --actor <you>"
    )
    return 0


def cmd_confirm(args) -> int:
    rules = {r["id"]: r for r in lib.fold_rules()["rules"]}
    rule = rules.get(args.id)
    if rule is None:
        print(f"error: unknown rule {args.id}", file=sys.stderr)
        return 2
    if args.digest != rule["digest"]:
        print(
            f"error: digest mismatch for {args.id}: provided {args.digest[:16]}…, "
            f"current {rule['digest'][:16]}… (content changed since the confirmation "
            f"was shown — re-show the rule, never confirm a stale digest)",
            file=sys.stderr,
        )
        return 2
    lib.confirm(args.id, args.digest, actor=args.actor)
    fold = lib.fold_rules()
    updated = next(r for r in fold["rules"] if r["id"] == args.id)
    print(json.dumps(updated, indent=2))
    return 0


def cmd_revoke(args) -> int:
    rules = {r["id"]: r for r in lib.fold_rules()["rules"]}
    rule = rules.get(args.id)
    if rule is None:
        print(f"error: unknown rule {args.id}", file=sys.stderr)
        return 2
    if args.digest != f"revoke:{rule['digest']}":
        print(
            f"error: revoke digest must be revoke:{rule['digest'][:16]}… "
            f"(content-bound like promotion)",
            file=sys.stderr,
        )
        return 2
    lib.revoke(args.id, rule["digest"], actor=args.actor)
    updated = next(r for r in lib.fold_rules()["rules"] if r["id"] == args.id)
    print(json.dumps(updated, indent=2))
    return 0


def cmd_show(args) -> int:
    fold = lib.fold_rules()
    if args.id:
        rules = [r for r in fold["rules"] if r["id"] == args.id]
        print(json.dumps(rules, indent=2))
    else:
        print(json.dumps(fold, indent=2))
    return 0


def cmd_fold(args) -> int:
    print(json.dumps(lib.fold_rules(), indent=2))
    return 0


def cmd_detect_family(args) -> int:
    """Map an explicitly supplied model ID; this does not attest authorship."""
    import os

    raw = args.model_id if args.model_id is not None else os.environ.get("HERMES_MODEL", "")
    source = "arg:model_id" if args.model_id is not None else "env:HERMES_MODEL"
    candidates = [(source, raw)] if raw else []
    # These patterns are advisory model-name mapping, not an authenticated
    # model registry. Do not use provider labels, config defaults or DB state.
    patterns = (
        ("openai", r"(?:openai/)?gpt-[0-9][a-z0-9._:-]*"),
        ("anthropic", r"(?:anthropic/)?claude-[a-z0-9][a-z0-9._:-]*"),
        ("google", r"(?:google/)?gemini-[a-z0-9][a-z0-9._:-]*"),
        ("xai", r"(?:xai/)?grok-[a-z0-9][a-z0-9._:-]*"),
        ("deepseek", r"(?:deepseek/)?deepseek-[a-z0-9][a-z0-9._:-]*"),
        ("zhipu", r"(?:zhipu/)?glm-[a-z0-9][a-z0-9._:-]*"),
        ("qwen", r"(?:qwen/)?qwen[0-9][a-z0-9._:-]*"),
        ("meta", r"(?:meta/)?llama-[a-z0-9][a-z0-9._:-]*"),
        ("mistral", r"(?:mistral/)?mistral-[a-z0-9][a-z0-9._:-]*"),
    )
    lowered = raw  # Preserve the identifier; malformed casing is not repaired.
    tokens = re.findall(r"(?<![a-z0-9])(?:gpt|claude|gemini|grok|deepseek|glm|qwen|mistral|llama)(?=[0-9._:-]|$)", lowered)
    matches = [fam for fam, pattern in patterns if re.fullmatch(pattern, lowered)] if len(tokens) == 1 else []
    family = matches[0] if len(matches) == 1 else None
    matched = f"{source}={raw}" if family else None
    if args.json:
        print(json.dumps({"family": family, "matched": matched, "candidates": candidates}))
    else:
        print(family or "unknown")
        if matched:
            print(f"  (from {matched})", file=sys.stderr)
    return 0 if family else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="create a deny rule (journal add op)")
    p_add.add_argument("--id", required=True, help="rule id, e.g. sg-20261026-noemail")
    p_add.add_argument("--instruction", required=True, help="operator's verbatim words")
    p_add.add_argument("--effect", required=True, help="what is being denied, e.g. send_email")
    p_add.add_argument("--tool", action="append", help="covered tool name (repeatable)")
    p_add.add_argument(
        "--arg-matcher", nargs=2, action="append", metavar=("TOOL", "REGEX"),
        help="cover TOOL when its serialized args match REGEX (repeatable)",
    )
    p_add.add_argument("--session", help="bind scope to this session id (default: global)")
    p_add.add_argument(
        "--incomplete", action="store_true",
        help="declare coverage explicitly incomplete (blocking subset only)",
    )
    p_add.set_defaults(func=cmd_add)

    p_confirm = sub.add_parser("confirm", help="record a promotion confirmation")
    p_confirm.add_argument("--id", required=True)
    p_confirm.add_argument("--digest", required=True)
    p_confirm.add_argument("--actor", default="operator")
    p_confirm.set_defaults(func=cmd_confirm)

    p_revoke = sub.add_parser("revoke", help="record a revocation confirmation")
    p_revoke.add_argument("--id", required=True)
    p_revoke.add_argument("--digest", required=True, help="must be revoke:<content-digest>")
    p_revoke.add_argument("--actor", default="operator")
    p_revoke.set_defaults(func=cmd_revoke)

    p_show = sub.add_parser("show", help="show effective folded rules")
    p_show.add_argument("--id")
    p_show.set_defaults(func=cmd_show)

    sub.add_parser("fold", help="print the raw fold (debug)").set_defaults(func=cmd_fold)

    p_family = sub.add_parser("detect-family", help="map a declared model ID to an advisory family")
    p_family.add_argument("--json", action="store_true")
    p_family.add_argument("--model-id", help="explicit model ID; obtain author identity independently")
    p_family.set_defaults(func=cmd_detect_family)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
