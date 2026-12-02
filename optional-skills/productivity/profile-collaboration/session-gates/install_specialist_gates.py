#!/usr/bin/env python3
"""Install per-specialist session-gate rules and their pre_tool_call hook.

The spec is declarative; this installer is the only writer. It is dry-run by
default, idempotent, and never promotes a rule to global on its own: promotion
is the operator's two-confirmation step, and the required commands are printed.

Scope note: each profile gets its own journal, so a `global` rule is global
within that profile, not across the whole installation.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCHEMA = "AresSpecialistGatePolicyV1"
DEFAULT_AREAS = Path.home() / ".ares"
MARKER = "session-gate-guard-failclosed.py"


class SpecError(RuntimeError):
    """The gate spec cannot be installed as written."""


def load_spec(path: Path) -> dict[str, Any]:
    try:
        spec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpecError(f"SPEC_UNREADABLE:{type(exc).__name__}") from exc
    if not isinstance(spec, dict) or spec.get("schema") != SCHEMA:
        raise SpecError("SPEC_SCHEMA_INVALID")
    profiles = spec.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise SpecError("SPEC_PROFILES_MISSING")
    seen: set[str] = set()
    for profile, row in profiles.items():
        if not isinstance(row, dict) or not isinstance(row.get("rules"), list):
            raise SpecError(f"SPEC_PROFILE_INVALID:{profile}")
        for rule in row["rules"]:
            if not isinstance(rule, dict):
                raise SpecError(f"SPEC_RULE_INVALID:{profile}")
            rule_id = rule.get("id")
            if not isinstance(rule_id, str) or not rule_id:
                raise SpecError(f"SPEC_RULE_ID_INVALID:{profile}")
            if rule_id in seen:
                raise SpecError(f"SPEC_RULE_DUPLICATE:{rule_id}")
            seen.add(rule_id)
            tools = rule.get("tools")
            matchers = rule.get("matchers")
            if not isinstance(tools, list) or not isinstance(matchers, list):
                raise SpecError(f"SPEC_RULE_COVERAGE_INVALID:{rule_id}")
            if not tools and not matchers:
                raise SpecError(f"SPEC_RULE_COVERAGE_EMPTY:{rule_id}")
            for matcher in matchers:
                if not isinstance(matcher, dict) or not matcher.get("tool") or not matcher.get("arg_pattern"):
                    raise SpecError(f"SPEC_MATCHER_INVALID:{rule_id}")
    return spec


def existing_rule_ids(cli: Path, store: Path) -> set[str]:
    if not (store / "rules.jsonl").is_file():
        return set()
    env = _store_env(store)
    proc = subprocess.run(
        [sys.executable, str(cli), "fold"], env=env,
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise SpecError(f"FOLD_FAILED:{store}")
    return {rule["id"] for rule in json.loads(proc.stdout)["rules"]}


def _store_env(store: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["SESSION_GATES_RULES"] = str(store / "rules.jsonl")
    env["SESSION_GATES_STATE"] = str(store / "state")
    return env


def hook_command(profile: str, areas: Path) -> str:
    store = areas / "profiles" / profile / "session-gates"
    guard = areas / "agent-hooks" / MARKER
    return (
        f"env SESSION_GATES_RULES={store / 'rules.jsonl'} "
        f"SESSION_GATES_STATE={store / 'state'} python3 {guard}"
    )


def hook_block(profile: str, areas: Path, spec: dict[str, Any]) -> str:
    hook = spec["hook"]
    lines = [
        "",
        "hooks:",
        "  pre_tool_call:",
        f"    - command: {hook_command(profile, areas)}",
        f"      fail_closed: {str(bool(hook['fail_closed'])).lower()}",
        f"      timeout: {int(hook['timeout'])}",
    ]
    return "\n".join(lines) + "\n"


def plan_profile(
    profile: str, row: dict[str, Any], spec: dict[str, Any], areas: Path, cli: Path
) -> dict[str, Any]:
    store = areas / "profiles" / profile / "session-gates"
    have = existing_rule_ids(cli, store)
    add = [rule for rule in row["rules"] if rule["id"] not in have]
    config = areas / "profiles" / profile / "config.yaml"
    text = config.read_text(encoding="utf-8") if config.is_file() else ""
    return {
        "profile": profile,
        "config": str(config),
        "config_present": config.is_file(),
        "hook_present": MARKER in text,
        "auto_accept": "hooks_auto_accept: true" in text,
        "rules_present": sorted(have & {rule["id"] for rule in row["rules"]}),
        "rules_to_add": add,
        "rule_block": hook_block(profile, areas, spec) if not MARKER in text else "",
    }


def apply_profile(plan: dict[str, Any], areas: Path, cli: Path) -> dict[str, Any]:
    profile = plan["profile"]
    store = areas / "profiles" / profile / "session-gates"
    (store / "state").mkdir(parents=True, exist_ok=True)
    if not plan["config_present"]:
        raise SpecError(f"PROFILE_CONFIG_MISSING:{profile}")
    config = Path(plan["config"])
    text = config.read_text(encoding="utf-8")
    backup = config.with_name(
        f"config.yaml.bak-gates-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    )
    shutil.copy2(config, backup)
    if "hooks_auto_accept: false" in text:
        text = text.replace("hooks_auto_accept: false", "hooks_auto_accept: true", 1)
    elif "hooks_auto_accept:" not in text:
        text = text.rstrip("\n") + "\nhooks_auto_accept: true\n"
    if MARKER not in text:
        text = text.rstrip("\n") + "\n" + plan["rule_block"]
    config.write_text(text, encoding="utf-8")

    added = []
    env = _store_env(store)
    for rule in plan["rules_to_add"]:
        cmd = [
            sys.executable, str(cli), "add",
            "--id", rule["id"], "--instruction", rule["instruction"],
            "--effect", rule["effect"], "--session", "installer-bootstrap",
        ]
        for tool in rule["tools"]:
            cmd += ["--tool", tool]
        for matcher in rule["matchers"]:
            cmd += ["--arg-matcher", matcher["tool"], matcher["arg_pattern"]]
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise SpecError(f"ADD_FAILED:{rule['id']}:{proc.stderr.strip()[:120]}")
        added.append(rule["id"])
    return {"profile": profile, "added": added, "config_backup": str(backup)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, default=Path(__file__).with_name("specialist-gates.json"))
    parser.add_argument("--areas", type=Path, default=DEFAULT_AREAS)
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--json", action="store_true", help="emit the plan as JSON")
    args = parser.parse_args(argv)

    spec = load_spec(args.spec)
    cli = args.areas / "session-gates" / "session-gates.py"
    guard = args.areas / "agent-hooks" / MARKER
    for required in (cli, guard):
        if not required.is_file():
            raise SystemExit(f"engine file missing: {required}")

    plans = [
        plan_profile(profile, row, spec, args.areas, cli)
        for profile, row in sorted(spec["profiles"].items())
    ]
    if not args.apply:
        if args.json:
            print(json.dumps({"apply": False, "plans": plans}, indent=2, sort_keys=True))
        else:
            for plan in plans:
                print(f"{plan['profile']:26} hook={'yes' if plan['hook_present'] else 'add'}"
                      f" auto_accept={'yes' if plan['auto_accept'] else 'set'}"
                      f" rules_to_add={len(plan['rules_to_add'])}")
            print("\ndry run — pass --apply to write")
        return 0

    results = [apply_profile(plan, args.areas, cli) for plan in plans]
    if args.json:
        print(json.dumps({"apply": True, "results": results}, indent=2, sort_keys=True))
    else:
        for result in results:
            print(f"{result['profile']:26} added={len(result['added'])}")
        print("\nrules are session-scoped until promoted. Promote each to global with")
        print("two confirmations at least 60s apart, using the digest printed by `show`.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
