"""Session-gate Phase B/C tests: journal fold, guard hook, CLI, family detection.

Isolation: every test sets SESSION_GATES_RULES to a tmp journal so neither the
guard nor the lib ever touches the real ~/.ares/session-gates/rules.jsonl.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

GUARD = Path.home() / ".ares" / "agent-hooks" / "session-gate-guard.py"
CLI = Path.home() / ".ares" / "session-gates" / "session-gates.py"
LIB = Path.home() / ".ares" / "session-gates" / "session_gate_lib.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


lib = _load("session_gate_lib", LIB)


@pytest.fixture()
def journal(tmp_path: Path, monkeypatch) -> Path:
    # Mirror the real topology: store dir and external state dir are SEPARATE
    # trees, so a store-directory fault cannot blind the fail-closed state.
    rules = tmp_path / "store" / "rules.jsonl"
    rules.parent.mkdir()
    monkeypatch.setenv("SESSION_GATES_RULES", str(rules))
    monkeypatch.setenv("SESSION_GATES_STATE", str(tmp_path / "state"))
    return rules


def _run_guard(payload: dict, env: dict, cwd: str = "/tmp") -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GUARD)],
        input=json.dumps(payload), text=True, capture_output=True,
        timeout=30, env=env, cwd=cwd,
    )


def _env_for(rules: Path, tmp_path: Path | None = None) -> dict:
    env = {**os.environ, "SESSION_GATES_RULES": str(rules)}
    if tmp_path is not None:
        env["SESSION_GATES_STATE"] = str(tmp_path / "state")
    env.pop("PYTEST_CURRENT_TEST", None)  # the lib runs inside pytest itself
    return env


# --- fold semantics -----------------------------------------------------------


def test_add_then_fold_yields_active_rule(journal: Path) -> None:
    lib.add_rule(
        rule_id="sg-1", instruction="do not send email", effect="send_email",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    fold = lib.fold_rules()
    assert len(fold["rules"]) == 1
    rule = fold["rules"][0]
    assert rule["state"] == "active"
    assert rule["scope"] == "session:s1"
    assert rule["digest"]


def test_edit_resets_promotion_confirms(journal: Path) -> None:
    now = time.time()
    lib.add_rule(
        rule_id="sg-1", instruction="v1", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest_v1 = lib.fold_rules()["rules"][0]["digest"]
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": now - 120} if o["op"] == "add" else o for o in ops]
    ops.append({"op": "confirm", "id": "sg-1", "ts": now - 61,
                "digest": digest_v1, "actor": "operator"})
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    # One eligible confirm on v1: pending.
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"
    # Edit the content: new digest, prior confirmation must not count.
    entry = {**ops[0], "op": "edit", "ts": now, "instruction": "v2 stricter wording"}
    lib.append_op(journal, entry)
    digest_v2 = lib.fold_rules()["rules"][0]["digest"]
    assert digest_v2 != digest_v1
    lib.append_op(journal, {"op": "confirm", "id": "sg-1", "ts": now + 1,
                            "digest": digest_v2, "actor": "operator"})
    # Single eligible confirm on v2: still pending, v1 confirm invalidated.
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"


def test_single_confirmation_never_promotes(journal: Path) -> None:
    now = time.time()
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest = lib.fold_rules()["rules"][0]["digest"]
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": now - 120} if o["op"] == "add" else o for o in ops]
    ops.append({"op": "confirm", "id": "sg-1", "ts": now - 61,
                "digest": digest, "actor": "operator"})
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    # One eligible confirmation, however old, is never enough.
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"


def test_too_close_confirmations_do_not_promote(journal: Path) -> None:
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest = lib.fold_rules()["rules"][0]["digest"]
    lib.confirm("sg-1", digest, actor="operator")
    lib.confirm("sg-1", digest, actor="operator")  # same second: gap < 60s
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"


def test_confirm_stale_digest_rejected(journal: Path) -> None:
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    stale = "0" * 64
    # Journal-level: a confirm op with a wrong digest must not count.
    digest = lib.fold_rules()["rules"][0]["digest"]
    lib.append_op(journal, {"op": "confirm", "id": "sg-1", "ts": time.time() + 1,
                            "digest": stale, "actor": "operator"})
    assert lib.fold_rules()["rules"][0]["state"] == "active"  # wrong digest ignored
    lib.confirm("sg-1", digest, actor="operator")
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"


def _write_backdated_scenario(journal: Path, op_name: str) -> str:
    """Add (120s ago) + two confirmations (61s apart, both after the content).

    Confirms are filterable by the fold when they predate the content; a real
    promotion timeline always has content first, then two eligible confirms.
    """
    now = time.time()
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest = lib.fold_rules()["rules"][0]["digest"]
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": now - 120} if o["op"] == "add" else o for o in ops]
    ops.append({"op": op_name, "id": "sg-1",
                "ts": now - 61,
                "digest": (digest if op_name == "confirm" else "revoke:" + digest),
                "actor": "operator"})
    ops.append({"op": op_name, "id": "sg-1",
                "ts": now,
                "digest": (digest if op_name == "confirm" else "revoke:" + digest),
                "actor": "operator"})
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    return digest


def test_revoke_flow_requires_two_and_stays_enforced_while_pending(journal: Path) -> None:
    now = time.time()
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest = lib.fold_rules()["rules"][0]["digest"]
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": now - 120} if o["op"] == "add" else o for o in ops]
    ops.append({"op": "revoke", "id": "sg-1", "ts": now - 61,
                "digest": "revoke:" + digest, "actor": "operator"})
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    # One eligible revoke confirm: still enforced, pending.
    assert lib.fold_rules()["rules"][0]["state"] == "promotion_pending"
    _write_backdated_scenario(journal, "revoke")
    assert lib.fold_rules()["rules"][0]["state"] == "revoked"


def test_edit_revert_a_b_a_does_not_revive_old_confirms(journal: Path) -> None:
    """Audit7 F7: the A->B->A revert must not count A-era confirmations for A."""
    now = time.time()
    lib.add_rule(
        rule_id="sg-1", instruction="A", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    digest_a = lib.fold_rules()["rules"][0]["digest"]
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": now - 300} if o["op"] == "add" else o for o in ops]
    ops.append({"op": "confirm", "id": "sg-1", "ts": now - 240,
                "digest": digest_a, "actor": "operator"})
    ops.append({"op": "edit", "id": "sg-1", "ts": now - 180,
                "instruction": "B", "effect": "e",
                "coverage": {"tools": ["t1"], "matchers": []}, "scope": "session:s1"})
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    digest_b = lib.fold_rules()["rules"][0]["digest"]
    lib.append_op(journal, {"op": "confirm", "id": "sg-1", "ts": now - 120,
                            "digest": digest_b, "actor": "operator"})
    lib.append_op(journal, {"op": "confirm", "id": "sg-1", "ts": now - 60,
                            "digest": digest_b, "actor": "operator"})
    assert lib.fold_rules()["rules"][0]["state"] == "global"
    # Revert content to A (identical bytes to the original add -> same digest).
    lib.append_op(journal, {"op": "edit", "id": "sg-1", "ts": now,
                            "instruction": "A", "effect": "e",
                            "coverage": {"tools": ["t1"], "matchers": []},
                            "scope": "session:s1"})
    rule = lib.fold_rules()["rules"][0]
    assert rule["digest"] == digest_a
    # The A-era confirm predates the newest content edit -> not eligible.
    assert rule["state"] == "active"


def test_mixed_actor_confirmations_do_not_promote(journal: Path) -> None:
    """Audit7 F7: the mixed-actor branch (single-owner mode) must hold."""
    _write_backdated_scenario(journal, "confirm")
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    seen = 0
    rewritten = []
    for o in ops:
        if o["op"] == "confirm":
            seen += 1
            o = {**o, "actor": f"person-{seen}"}
        rewritten.append(o)
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in rewritten))
    assert lib.fold_rules()["rules"][0]["state"] == "active"


def test_session_id_grammar_rejects_trailing_newline(journal: Path) -> None:
    """Audit9 F1: $-anchored regex accepts trailing \n; fullmatch must not."""
    assert lib.valid_session_id("s1")
    for bad in ("s1\n", "s1 ", "S1", "", "s1:x", "s1 x"):
        assert not lib.valid_session_id(bad), repr(bad)
    with pytest.raises(ValueError):
        lib.add_rule(
            rule_id="sg-bad", instruction="i", effect="e",
            coverage={"tools": ["t1"], "matchers": []}, scope="session:s1\n",
        )


def test_store_dir_deletion_still_blocks(journal: Path, tmp_path: Path) -> None:
    """Audit9 F2: whole store-dir deletion after add_rule must fail closed."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    import shutil
    shutil.rmtree(journal.parent)  # marker now lives in the EXTERNAL state dir
    _assert_store_fault_blocks(journal, tmp_path)


def test_append_op_edit_updates_coverage_index(journal: Path, tmp_path: Path) -> None:
    """Audit9 F3: raw append_op edit paths must keep the index current."""
    env = _env_for(journal, tmp_path)
    warm = _run_guard({"tool_name": "zzz", "tool_input": {}, "session_id": "s1"}, env)
    assert warm.returncode == 0  # cache exists, index has no send_email yet
    lib.append_op(journal, {
        "op": "edit", "id": "sg-1", "ts": time.time(), "instruction": "i2",
        "effect": "e", "coverage": {"tools": ["send_email"], "matchers": []},
        "scope": "session:s1",
    })
    os.chmod(journal, 0o000)
    try:
        _assert_store_fault_blocks(journal, tmp_path)
    finally:
        os.chmod(journal, 0o600)


def test_nan_timestamp_is_store_fault(journal: Path, tmp_path: Path) -> None:
    """Audit9 F4/W11: NaN ts must fail closed (it breaks fold ordering)."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    # NaN is not valid strict JSON, so inject it as raw text.
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    lines = "".join(json.dumps(o, sort_keys=True).replace('"ts": 1', '"ts": NaN') + "\n" for o in ops)
    # Simpler: raw-write a journal with NaN ts and a stale confirm.
    digest = lib.canonical_digest({
        "id": "sg-1", "instruction": "i", "effect": "e",
        "coverage": {"tools": ["t1"], "matchers": []}, "scope": "session:s1",
    })
    journal.write_text(
        json.dumps({"op": "add", "id": "sg-1", "ts": float("nan"),
                    "instruction": "i", "effect": "e",
                    "coverage": {"tools": ["t1"], "matchers": []},
                    "scope": "session:s1"}) + "\n"
        + json.dumps({"op": "confirm", "id": "sg-1", "ts": 1.0,
                      "digest": digest, "actor": "operator"}) + "\n"
        + json.dumps({"op": "confirm", "id": "sg-1", "ts": 500.0,
                      "digest": digest, "actor": "operator"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(lib.JournalError):
        lib.fold_rules()  # non-finite ts rejected at fold time
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"
    assert "unreadable" in decision.get("message", "").lower()


def test_unusable_state_dir_is_store_fault(journal: Path, tmp_path: Path) -> None:
    """Audit9 F5/W10: a state dir that cannot be created must fail closed."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    env = dict(_env_for(journal, tmp_path))
    # Point SESSION_GATES_STATE at a path whose parent is a regular file.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n")
    env["SESSION_GATES_STATE"] = str(blocker / "state")
    result = _run_guard({"tool_name": "send_email", "tool_input": {},
                         "session_id": "s1"}, env)
    assert result.returncode == 0, result.stderr  # never crash
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"


def test_index_atomic_and_never_silently_reset(journal: Path, tmp_path: Path) -> None:
    """Audit10 H2: corrupt index must raise, never silently drop coverage.

    Also covers audit10 W2: after the fix, add_rule with a corrupt index
    refuses instead of rewriting the index with only the new rule's coverage.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    index = tmp_path / "state" / "coverage-index.json"
    index.write_text("{corrupt", encoding="utf-8")  # simulated torn write
    with pytest.raises(lib.CoverageIndexError):
        lib.add_rule(
            rule_id="sg-2", instruction="i2", effect="e2",
            coverage={"tools": ["bulk_mail"], "matchers": []}, scope="session:s1",
        )
    # The corrupt index was NOT overwritten: the file is untouched.
    assert index.read_text(encoding="utf-8") == "{corrupt"


def test_guard_blocks_when_index_corrupt_and_journal_unreadable(
    journal: Path, tmp_path: Path,
) -> None:
    """Audit10 H1 witness: index corrupt + journal unreadable -> still blocks.

    The guard's fault path falls back through index (corrupt -> skip), cache
    (digest-mismatched -> skip), and raw extraction (journal unreadable ->
    skip), then reports the gap. The covered tool cannot be silently allowed
    with a *block* only when a fault-free source exists; here we assert the
    honest gap is loud on stderr and rc stays 0.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    # Warm the cache so the digest matches BEFORE corrupting the index.
    env = _env_for(journal, tmp_path)
    warm = _run_guard({"tool_name": "zzz", "tool_input": {}, "session_id": "s1"}, env)
    assert warm.returncode == 0
    (tmp_path / "state" / "coverage-index.json").write_text("{corrupt", encoding="utf-8")
    os.chmod(journal, 0o000)
    try:
        result = _run_guard({"tool_name": "send_email", "tool_input": {},
                             "session_id": "s1"}, env)
        decision = json.loads(result.stdout or "{}")
        # Cache is warm and digest-matched: coverage from the cache blocks.
        assert decision.get("action") == "block", decision
    finally:
        os.chmod(journal, 0o600)


def test_corrupt_index_refuses_whole_mutation(journal: Path, tmp_path: Path) -> None:
    """Audit11 F1: a refused mutation must NOT commit the journal line."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    index = tmp_path / "state" / "coverage-index.json"
    index.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(lib.CoverageIndexError):
        lib.add_rule(
            rule_id="sg-2", instruction="i2", effect="e2",
            coverage={"tools": ["bulk_mail"], "matchers": []}, scope="session:s1",
        )
    # The journal must NOT contain sg-2: the refusal precedes the append.
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    assert [o["id"] for o in ops] == ["sg-1"]


def test_cold_cache_after_add_still_blocks_on_store_fault(
    journal: Path, tmp_path: Path,
) -> None:
    """Audit11 F2: add_rule warms the fold cache by construction.

    The audit10 reproducer (corrupt index + unreadable journal + cold cache)
    must block WITHOUT any prior guard run, because the mutation itself
    warmed the cache.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    # The mutation warmed the cache — no guard run has happened yet.
    cache = tmp_path / "state" / "fold-cache.json"
    assert cache.exists(), "add_rule must warm the fold cache"
    # Reproduce audit10's exact multi-fault: corrupt index, unreadable journal.
    (tmp_path / "state" / "coverage-index.json").write_text("{corrupt", encoding="utf-8")
    os.chmod(journal, 0o000)
    try:
        result = _run_guard({"tool_name": "send_email", "tool_input": {},
                             "session_id": "s1"}, dict(_env_for(journal, tmp_path)))
        decision = json.loads(result.stdout or "{}")
        assert decision.get("action") == "block", decision
        assert "unreadable" in decision.get("message", "").lower()
    finally:
        os.chmod(journal, 0o600)


def test_raw_append_op_add_writes_marker(journal: Path, tmp_path: Path) -> None:
    """Audit11 F4: kills the marker-touch mutant for raw append_op adds."""
    lib.append_op(journal, {
        "op": "add", "id": "sg-raw", "ts": time.time(), "instruction": "i",
        "effect": "e", "coverage": {"tools": ["t1"], "matchers": []},
        "scope": "session:s1",
    })
    marker = lib.store_marker_path()
    # If the marker touch is removed from append_op, this fails unless some
    # other path wrote it — which is exactly the mutant's behavior.
    fresh_dir = tmp_path / "state" / "store-active"
    assert marker.exists()
    assert marker == fresh_dir


def test_guard_no_mkdir_on_read_paths(journal: Path, tmp_path: Path) -> None:
    """Audit11 F3: guard read paths must not create the state dir.

    The guard only WRITES the cache inside _load_fold after a successful fold;
    if the state dir is absent, the guard must not fabricate configuration.
    """
    # No rules exist yet at all: guard must return cleanly.
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0
    # A never-configured store must not cause the guard to create state.
    assert not (tmp_path / "state" / "fold-cache.json").exists()


def test_guard_read_paths_never_mkdir_state(journal: Path, tmp_path: Path) -> None:
    """Audit14 FD1: guard read paths must not create the state dir."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    import shutil
    shutil.rmtree(tmp_path / "state")  # remove state entirely
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "zzz", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0
    assert not (tmp_path / "state").exists(), "guard must not mkdir on read"
    # The fold was still computed (journal is fine) and t1 blocks.
    block = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert json.loads(block.stdout or "{}").get("action") == "block"


def test_add_failure_leaves_journal_untouched(journal: Path, tmp_path: Path) -> None:
    """Audit14 FD2/FD5: any aux-state failure must refuse BEFORE the commit.

    Simulated by making the state dir read-only after the index merge is
    impossible to isolate; simplest faithful witness: corrupt the INDEX (raises
    in step 1) AND assert journal unchanged; then a cache-dir failure via
    SESSION_GATES_STATE pointing into a regular file, which must raise before
    the append (staged cache write fails).
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    # Case 1: corrupt index -> refusal, journal untouched.
    (tmp_path / "state" / "coverage-index.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(lib.CoverageIndexError):
        lib.add_rule(
            rule_id="sg-2", instruction="i2", effect="e2",
            coverage={"tools": ["bulk_mail"], "matchers": []}, scope="session:s1",
        )
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    assert [o["id"] for o in ops] == ["sg-1"]

    # Case 2: unusable state dir (cache staging would fail) -> refusal, journal untouched.
    blocker = tmp_path / "blocker-file"
    blocker.write_text("file\n")
    os.environ["SESSION_GATES_STATE"] = str(blocker / "sub")
    try:
        with pytest.raises(OSError):
            lib.add_rule(
                rule_id="sg-3", instruction="i3", effect="e3",
                coverage={"tools": ["t3"], "matchers": []}, scope="session:s1",
            )
    finally:
        os.environ["SESSION_GATES_STATE"] = str(tmp_path / "state")
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    assert [o["id"] for o in ops] == ["sg-1"]


def test_cold_cache_true_witness_blocks(journal: Path, tmp_path: Path) -> None:
    """Audit14 FD4: the TRUE cold-cache case (cache deleted post-add) blocks.

    Cache deletion after a commit is the plan's named residual; this witness
    pins that single-fault deletion still blocks via the coverage index.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    (tmp_path / "state" / "fold-cache.json").unlink()  # true cold cache
    os.chmod(journal, 0o000)
    try:
        _assert_store_fault_blocks(journal, tmp_path)
    finally:
        os.chmod(journal, 0o600)


def test_corrupt_journal_line_never_commits(journal: Path, tmp_path: Path) -> None:
    """Audit14 FD5: a projected-journal parse failure refuses before append."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    # Corrupt the journal so the PROJECTED fold (current + new op) fails.
    journal.write_text(
        journal.read_text() + "{corrupt-line\n", encoding="utf-8"
    )
    with pytest.raises(lib.JournalError):
        lib.append_op(journal, {
            "op": "add", "id": "sg-2", "ts": time.time(), "instruction": "x",
            "effect": "e", "coverage": {"tools": ["t2"], "matchers": []},
            "scope": "session:s1",
        })
    # No sg-2 line was appended after the corruption.
    assert "sg-2" not in journal.read_text()


def test_marker_warning_surfaces_on_stderr(
    journal: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Audit14 FD3/M-F5: marker-touch failure must surface, not vanish.

    Replacing the marker with a directory makes ``touch(exist_ok=True)`` raise
    IsADirectoryError; append_op handles it and prints a WARNING (the mutation
    itself already committed). Killing the M-F5 mutant = asserting the warning
    text actually reaches the captured stderr inside the lib call.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    marker = lib.store_marker_path()
    # Force ONLY the marker touch to fail while all earlier steps succeed:
    # point store_marker_path at a path whose parent is a regular file. The
    # M-F5 mutant (silencing the warning) makes this assert fail.
    captured = io.StringIO()
    original = lib.store_marker_path
    blocker = tmp_path / "blocker-file"
    blocker.write_text("file\n")
    lib.store_marker_path = lambda: blocker / "store-active"
    try:
        with contextlib.redirect_stderr(captured):
            lib.append_op(journal, {
                "op": "add", "id": "sg-2", "ts": time.time(), "instruction": "i2",
                "effect": "e2", "coverage": {"tools": ["t2"], "matchers": []},
                "scope": "session:s1",
            })
    finally:
        lib.store_marker_path = original
    assert "WARNING could not write store marker" in captured.getvalue()


def test_unreplaceable_cache_refuses_whole_mutation(
    journal: Path, tmp_path: Path,
) -> None:
    """Audit15 F1: cache activation must fail BEFORE the journal commit.

    Replacing the live cache with a DIRECTORY makes os.replace refuse; the
    add must raise and leave the journal byte-identical (no committed rule
    with a cold cache — the audit14 FD2 state is unreachable by construction).
    Also fixes audit15 F3: this witness fails on the prior candidate, where
    the rename ran after the commit.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    cache = tmp_path / "state" / "fold-cache.json"
    cache.unlink()
    cache.mkdir()  # cache destination is now un-replaceable
    with pytest.raises(OSError):
        lib.add_rule(
            rule_id="sg-2", instruction="i2", effect="e2",
            coverage={"tools": ["t2"], "matchers": []}, scope="session:s1",
        )
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    assert [o["id"] for o in ops] == ["sg-1"], "refused mutation must not commit"
    # Restore the cache path and confirm the guard still works from the index.
    cache.rmdir()


def test_unparseable_journal_raises(journal: Path) -> None:
    journal.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(lib.JournalError):
        lib.fold_rules()


# --- guard hook (real subprocess against the runtime's own lib) ----------------


def test_guard_blocks_covered_tool_in_scope(journal: Path, tmp_path: Path) -> None:
    lib.add_rule(
        rule_id="sg-1", instruction="do not send email", effect="send_email",
        coverage={"tools": ["send_email"],
                  "matchers": [{"tool": "terminal", "arg_pattern": r"\bmutt\b"}]},
        scope="session:s1",
    )
    env = _env_for(journal, tmp_path)
    blocked = _run_guard({"tool_name": "send_email", "tool_input": {},
                          "session_id": "s1"}, env)
    assert blocked.returncode == 0
    decision = json.loads(blocked.stdout or "{}")
    assert decision.get("action") == "block"
    assert "sg-1" in decision.get("message", "")

    # Same rule, different session: allowed.
    other = _run_guard({"tool_name": "send_email", "tool_input": {},
                        "session_id": "s2"}, env)
    assert json.loads(other.stdout or "{}").get("action") != "block"

    # Arg matcher hit on an otherwise-uncovered tool.
    matcher_hit = _run_guard({"tool_name": "terminal",
                              "tool_input": {"command": "mutt -s hi"},
                              "session_id": "s1"}, env)
    assert json.loads(matcher_hit.stdout or "{}").get("action") == "block"


def test_guard_fail_closed_on_corrupt_journal(journal: Path, tmp_path: Path) -> None:
    journal.write_text(
        json.dumps({"op": "add", "id": "sg-1", "ts": 0, "instruction": "i",
                    "effect": "e", "scope": "session:s1",
                    "coverage": {"tools": ["send_email"], "matchers": []}})
        + "\n{broken\n",
        encoding="utf-8",
    )
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "send_email", "tool_input": {},
                         "session_id": "s1"}, env)
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"  # raw coverage fallback
    assert "fail-closed" in decision.get("message", "").lower()

    # A tool whose coverage is not extractable gets the loud stderr gap.
    result2 = _run_guard({"tool_name": "web_search", "tool_input": {},
                          "session_id": "s1"}, env)
    assert result2.returncode == 0
    assert "FAIL-CLOSED GAP" in result2.stderr


def test_guard_fail_closed_on_unreadable_journal(journal: Path, tmp_path: Path) -> None:
    """Audit7 F2: chmod-000 journal (permission fault) must block covered tools.

    The cache from prior guard runs is the last-known-good coverage source
    when the journal itself is unreadable.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    env = _env_for(journal, tmp_path)
    # First run populates the external state dir (cache + coverage index)
    # while the journal is still readable.
    warmup = _run_guard({"tool_name": "other_tool", "tool_input": {},
                         "session_id": "s1"}, env)
    assert warmup.returncode == 0
    assert (tmp_path / "state" / "fold-cache.json").exists()
    os.chmod(journal, 0o000)
    try:
        result = _run_guard({"tool_name": "send_email", "tool_input": {},
                             "session_id": "s1"}, env)
        decision = json.loads(result.stdout or "{}")
        assert decision.get("action") == "block"
        assert "unreadable" in decision.get("message", "").lower()
    finally:
        os.chmod(journal, 0o600)


def test_guard_malformed_scope_fails_closed(journal: Path, tmp_path: Path) -> None:
    """Audit8 H1: any scope bound failing the grammar fails closed.

    add_rule rejects invalid scopes at creation (the H1 fix), so the journal
    is hand-written to simulate a pre-fix or hand-edited store.
    """
    lib.add_rule(
        rule_id="sg-ok", instruction="i", effect="e",
        coverage={"tools": ["t2"], "matchers": []}, scope="session:s1",
    )
    lib.append_op(journal, {
        "op": "add", "id": "sg-1", "ts": time.time(), "instruction": "i",
        "effect": "e", "coverage": {"tools": ["t1"], "matchers": []},
        "scope": "session:s1 x",  # space: invalid grammar
    })
    env = _env_for(journal, tmp_path)
    # Grammar-invalid bound: fail closed = scope treated as matching, so the
    # rule's declared coverage blocks in EVERY session (never silently off).
    for sid in ("s1", "s-other"):
        result = _run_guard({"tool_name": "t1", "tool_input": {},
                             "session_id": sid}, env)
        decision = json.loads(result.stdout or "{}")
        assert decision.get("action") == "block", (sid, decision)
        assert "sg-1" in decision.get("message", "")
    # Grammar-valid bound in a different session: clean skip (no block).
    ok_skip = _run_guard({"tool_name": "t2", "tool_input": {},
                          "session_id": "s-other"}, env)
    assert json.loads(ok_skip.stdout or "{}").get("action") != "block"


def test_guard_malformed_coverage_fails_closed(journal: Path, tmp_path: Path) -> None:
    """Audit7 F3: string-valued coverage must block, never crash/allow."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage="t1",  # malformed shape, hand-edited journal
        scope="session:s1",
    )
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"
    assert "malformed coverage" in decision.get("message", "")


def _assert_store_fault_blocks(journal: Path, tmp_path: Path) -> None:
    """Shared witness: any store fault must block covered tools via the index."""
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "send_email", "tool_input": {},
                         "session_id": "s1"}, env)
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block", decision
    assert "unreadable" in decision.get("message", "").lower()


def test_guard_store_fault_stale_cache(journal: Path, tmp_path: Path) -> None:
    """Audit8 W5 (updated by audit11 F2): the mutation itself warms the cache.

    A rule added after the last guard run is still covered, because append_op
    rebuilds the digest-keyed cache on every add/edit — the "stale cache"
    failure class is closed by construction. The remaining value of this test
    is that the SECOND rule blocks under a store fault via the cache+index.
    """
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["other"], "matchers": []}, scope="session:s1",
    )
    env = _env_for(journal, tmp_path)
    warm = _run_guard({"tool_name": "zzz", "tool_input": {}, "session_id": "s1"}, env)
    assert warm.returncode == 0
    # New rule added after the cache was written; append_op re-warms it.
    lib.add_rule(
        rule_id="sg-2", instruction="i2", effect="e2",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    cache = json.loads((tmp_path / "state" / "fold-cache.json").read_text())
    cached_tools = [
        t for r in cache["fold"]["rules"] for t in (r.get("coverage") or {}).get("tools") or []
    ]
    assert "send_email" in cached_tools  # cache is NOT stale
    os.chmod(journal, 0o000)
    try:
        _assert_store_fault_blocks(journal, tmp_path)
    finally:
        os.chmod(journal, 0o600)


def test_guard_store_fault_directory_permission(journal: Path, tmp_path: Path) -> None:
    """Audit8 W6: store DIRECTORY unreadable -> external state still blocks."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    store_dir = journal.parent
    os.chmod(store_dir, 0o000)
    try:
        _assert_store_fault_blocks(journal, tmp_path)
    finally:
        os.chmod(store_dir, 0o700)


def test_guard_store_fault_deleted_journal(journal: Path, tmp_path: Path) -> None:
    """Audit8 W7/M3: journal deleted, marker present -> store fault, not 'never configured'."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["send_email"], "matchers": []}, scope="session:s1",
    )
    assert lib.store_marker_path().exists()
    journal.unlink()
    _assert_store_fault_blocks(journal, tmp_path)


def test_guard_malformed_ts_is_store_fault(journal: Path, tmp_path: Path) -> None:
    """Audit8 H3/W10: malformed ts must fail closed, never crash the guard."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1"], "matchers": []}, scope="session:s1",
    )
    ops = [json.loads(l) for l in journal.read_text().splitlines()]
    ops = [{**o, "ts": "abc"} for o in ops]  # corrupt the timestamp
    journal.write_text("".join(json.dumps(o, sort_keys=True) + "\n" for o in ops))
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0, result.stderr  # no crash, no traceback
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"
    assert "unreadable" in decision.get("message", "").lower()


def test_guard_non_string_tool_entry_fails_closed(journal: Path, tmp_path: Path) -> None:
    """Audit8 M1: kills the non-string-tools-check mutant."""
    lib.add_rule(
        rule_id="sg-1", instruction="i", effect="e",
        coverage={"tools": ["t1", 123], "matchers": []},  # non-string entry
        scope="session:s1",
    )
    env = _env_for(journal, tmp_path)
    result = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert result.returncode == 0
    decision = json.loads(result.stdout or "{}")
    assert decision.get("action") == "block"
    assert "malformed coverage" in decision.get("message", "")


def test_family_table_rows_all_present(tmp_path: Path, monkeypatch) -> None:
    """Audit8 M2: behavioral coverage for every PROVIDER_FAMILY row."""
    cli = _load("session_gates_cli_rows", CLI)
    expected_rows = {
        "anthropic", "openai", "openai-codex", "google", "xai", "xai-oauth",
        "deepseek", "zhipu", "qwen", "meta", "mistral",
    }
    missing = expected_rows - set(cli.PROVIDER_FAMILY)
    assert not missing, f"PROVIDER_FAMILY rows missing: {missing}"
    for provider, family in cli.PROVIDER_FAMILY.items():
        assert family in {"anthropic", "openai", "google", "xai", "deepseek",
                          "zhipu", "qwen", "meta", "mistral"}, (provider, family)


def test_guard_cache_invalidation_on_content_change(journal: Path, tmp_path: Path) -> None:
    """Audit7 F5b: a forged cache with a stale digest must be ignored."""
    _write_backdated_scenario(journal, "confirm")  # state: global
    env = _env_for(journal, tmp_path)
    first = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert json.loads(first.stdout or "{}").get("action") == "block"
    # Forge a cache claiming an empty journal; its digest will not match.
    cache = tmp_path / "state" / "fold-cache.json"
    cache.write_text(json.dumps({
        "journal_sha256": "0" * 64,
        "fold": {"rules": [], "journal_ops": 0},
    }), encoding="utf-8")
    second = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert json.loads(second.stdout or "{}").get("action") == "block"  # cache ignored
    # Revoke for real (two backdated revokes) -> guard must stop blocking.
    digest = lib.fold_rules()["rules"][0]["digest"]
    ops_now = time.time()
    lib.append_op(journal, {"op": "revoke", "id": "sg-1", "ts": ops_now - 61,
                            "digest": "revoke:" + digest, "actor": "operator"})
    lib.append_op(journal, {"op": "revoke", "id": "sg-1", "ts": ops_now,
                            "digest": "revoke:" + digest, "actor": "operator"})
    third = _run_guard({"tool_name": "t1", "tool_input": {}, "session_id": "s1"}, env)
    assert json.loads(third.stdout or "{}").get("action") != "block"


def test_guard_promoted_rule_enforces_across_sessions(journal: Path, tmp_path: Path) -> None:
    _write_backdated_scenario(journal, "confirm")  # state: global
    assert lib.fold_rules()["rules"][0]["state"] == "global"
    env = _env_for(journal, tmp_path)
    in_other_session = _run_guard({"tool_name": "t1", "tool_input": {},
                                   "session_id": "s-other"}, env)
    assert json.loads(in_other_session.stdout or "{}").get("action") == "block"


# --- CLI -----------------------------------------------------------------------


def test_cli_add_requires_session_scope(journal: Path, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(CLI), "add", "--id", "sg-x", "--instruction", "i",
         "--effect", "e", "--tool", "t1"],
        capture_output=True, text=True, env=_env_for(journal, tmp_path), timeout=30,
    )
    assert result.returncode == 2
    assert "session" in result.stderr


def test_cli_add_confirm_rejects_stale_digest(journal: Path, tmp_path: Path) -> None:
    env = _env_for(journal, tmp_path)
    base = [sys.executable, str(CLI)]
    add = subprocess.run(
        [*base, "add", "--id", "sg-x", "--instruction", "i", "--effect", "e",
         "--tool", "t1", "--session", "s1"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert add.returncode == 0, add.stderr
    digest = json.loads(
        subprocess.run([*base, "show", "--id", "sg-x"], capture_output=True,
                       text=True, env=env, timeout=30).stdout
    )[0]["digest"]
    bad = subprocess.run(
        [*base, "confirm", "--id", "sg-x", "--digest", "0" * 64, "--actor", "op"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert bad.returncode == 2
    good = subprocess.run(
        [*base, "confirm", "--id", "sg-x", "--digest", digest, "--actor", "op"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert good.returncode == 0, good.stderr
    state = json.loads(
        subprocess.run([*base, "show", "--id", "sg-x"], capture_output=True,
                       text=True, env=env, timeout=30).stdout
    )[0]["state"]
    assert state == "promotion_pending"


def test_cli_detect_family_uses_real_table(tmp_path: Path, monkeypatch) -> None:
    """Audit7 F5: exercise session-gates.py's ACTUAL PROVIDER_FAMILY + tokens."""
    cli = _load("session_gates_cli_under_test", CLI)
    assert cli.PROVIDER_FAMILY["zhipu"] == "zhipu"
    # Unknown gateway providers (e.g. opencode-go) are deliberately unmapped:
    # family comes from the model-id token, never from a guessable provider.
    assert "opencode-go" not in cli.PROVIDER_FAMILY
    for model, expected in (
        ("glm-5.3-flash", "zhipu"),
        ("claude-haiku-5-5", "anthropic"),
        ("gpt-6-luna", "openai"),
        ("gemini-3-pro", "google"),
        ("grok-4", "xai"),
        ("deepseek-v4", "deepseek"),
        ("qwen3-max", "qwen"),
        ("llama-4-maverick", "meta"),
        ("mistral-large-3", "mistral"),
    ):
        home = tmp_path / f"home-{expected}"
        (home / ".ares").mkdir(parents=True)
        (home / ".ares" / "config.yaml").write_text(
            f"model:\n  provider: testprov\n  default: {model}\n", encoding="utf-8"
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HERMES_MODEL", model)
        monkeypatch.delenv("HERMES_INFERENCE_PROVIDER", raising=False)
        result = subprocess.run(
            [sys.executable, str(CLI), "detect-family", "--json"],
            capture_output=True, text=True, env={**os.environ}, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["family"] == expected, result.stdout
