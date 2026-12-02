"""Tests for the profile-collaboration specialist hard-gate artifact."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE_ROOT = (
    REPO_ROOT
    / "optional-skills"
    / "productivity"
    / "profile-collaboration"
    / "session-gates"
)
SPEC_PATH = GATE_ROOT / "specialist-gates.json"
INSTALLER_PATH = GATE_ROOT / "install_specialist_gates.py"
ENGINE_DIR = GATE_ROOT / "runtime" / "session-gates"
GUARD_DIR = GATE_ROOT / "runtime" / "agent-hooks"

EXPECTED_PROFILES = {
    "public",
    "verifier",
    "explorer",
    "psychometrician",
    "cognitive-scientist",
    "inbox-manager",
    "job-scout",
    "statistician",
    "longmemeval-bench",
    "ml-evaluation-researcher",
}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _spec() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


def test_artifact_files_exist():
    for path in (SPEC_PATH, INSTALLER_PATH, ENGINE_DIR / "session_gate_lib.py",
                 GUARD_DIR / "session-gate-guard-failclosed.py"):
        assert path.is_file(), f"missing {path}"


def test_spec_covers_roster_once():
    spec = _spec()
    assert spec["schema"] == "AresSpecialistGatePolicyV1"
    assert set(spec["profiles"]) == EXPECTED_PROFILES
    ids = [rule["id"] for row in spec["profiles"].values() for rule in row["rules"]]
    assert len(ids) == len(set(ids))
    assert len(ids) == 28


def test_every_rule_has_coverage_or_matcher():
    for profile, row in _spec()["profiles"].items():
        assert row["desired_state"] == "global"
        for rule in row["rules"]:
            assert rule["tools"] or rule["matchers"], f"{profile}:{rule['id']} uncov"
            for matcher in rule["matchers"]:
                assert matcher["tool"] and matcher["arg_pattern"]


def test_hook_is_profile_scoped(tmp_path):
    installer = _load(INSTALLER_PATH, "install_specialist_gates")
    command = installer.hook_command("verifier", tmp_path)
    assert "profiles/verifier/session-gates/rules.jsonl" in command
    assert "session-gate-guard-failclosed.py" in command
    assert "SESSION_GATES_STATE" in command


def test_dry_run_writes_nothing(tmp_path):
    installer = _load(INSTALLER_PATH, "install_specialist_gates")
    areas = tmp_path / "areas"
    (areas / "session-gates").mkdir(parents=True)
    (areas / "agent-hooks").mkdir(parents=True)
    for name in ("session-gates.py", "session_gate_lib.py"):
        (areas / "session-gates" / name).touch()
    (areas / "agent-hooks" / "session-gate-guard-failclosed.py").touch()
    for profile in EXPECTED_PROFILES:
        profile_dir = areas / "profiles" / profile
        profile_dir.mkdir(parents=True)
        (profile_dir / "config.yaml").write_text("model:\n  default: test\n", encoding="utf-8")

    assert installer.main(["--spec", str(SPEC_PATH), "--areas", str(areas), "--json"]) == 0
    for profile in EXPECTED_PROFILES:
        profile_dir = areas / "profiles" / profile
        assert not (profile_dir / "session-gates" / "rules.jsonl").exists()
        assert "session-gate-guard" not in (profile_dir / "config.yaml").read_text(encoding="utf-8")


def test_promotion_requires_two_confirmations(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ENGINE_DIR))
    sys.modules.pop("session_gate_lib", None)
    lib = importlib.import_module("session_gate_lib")

    store = tmp_path / "gate"
    store.mkdir()
    monkeypatch.setenv("SESSION_GATES_RULES", str(store / "rules.jsonl"))
    monkeypatch.setenv("SESSION_GATES_STATE", str(store / "state"))
    monkeypatch.setattr(lib, "PROMOTION_GAP_SECONDS", 0.0)

    lib.add_rule(
        rule_id="sg-test-ro",
        instruction="test only",
        effect="test",
        coverage={"tools": ["write_file"], "matchers": []},
        scope="session:test-session",
    )
    fold = lib.fold_rules()
    rule = fold["rules"][0]
    assert rule["state"] == "active"

    lib.confirm("sg-test-ro", rule["digest"], actor="operator")
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"

    lib.confirm("sg-test-ro", rule["digest"], actor="operator")
    promoted = lib.fold_rules()["rules"][0]
    assert promoted["state"] == "global"
    assert promoted["promotion_confirms"] == 2


def test_stale_digest_is_rejected(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ENGINE_DIR))
    sys.modules.pop("session_gate_lib", None)
    lib = importlib.import_module("session_gate_lib")

    store = tmp_path / "gate"
    store.mkdir()
    monkeypatch.setenv("SESSION_GATES_RULES", str(store / "rules.jsonl"))
    monkeypatch.setenv("SESSION_GATES_STATE", str(store / "state"))

    lib.add_rule(
        rule_id="sg-test-stale",
        instruction="test only",
        effect="test",
        coverage={"tools": ["terminal"], "matchers": []},
        scope="session:test-session",
    )
    rule = lib.fold_rules()["rules"][0]
    # A stale digest is recorded but cannot satisfy the fold; the rule stays
    # session-scoped rather than promoting.
    lib.confirm("sg-test-stale", "0" * 64, actor="operator")
    after = lib.fold_rules()["rules"][0]
    assert after["state"] == "active"
    assert after["promotion_confirms"] == 0
    assert rule["digest"] != "0" * 64


def test_guard_resolves_sibling_engine():
    guard = GUARD_DIR / "session-gate-guard.py"
    text = guard.read_text(encoding="utf-8")
    assert 'parent / "session-gates"' in text
    assert (GUARD_DIR.parent / "session-gates" / "session_gate_lib.py").is_file()
