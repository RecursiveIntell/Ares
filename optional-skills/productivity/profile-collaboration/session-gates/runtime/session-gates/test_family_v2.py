"""Model-family detection must not manufacture an identity from non-model data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import pytest

CLI = Path(__file__).with_name("session-gates.py")


def call(tmp_path: Path, *, model: str | None = None, env_model: str | None = None, provider: str | None = None, make_db: bool = False, cli: Path = CLI):
    home = tmp_path / "home"
    hhome = home / ".ares"
    hhome.mkdir(parents=True)
    (hhome / "config.yaml").write_text("model:\n  default: glm-5.3-flash\n", encoding="utf-8")
    if make_db:
        db = sqlite3.connect(hhome / "state.db")
        db.execute("pragma journal_mode=wal")
        db.execute("create table sessions(id text primary key, model text)")
        db.execute("insert into sessions values (?,?)", ("s", "gpt-6.1-terra"))
        db.commit()
        db.close()
    before = {p.name for p in hhome.iterdir()}
    env = dict(os.environ)
    for key in ("HERMES_MODEL", "HERMES_INFERENCE_PROVIDER", "HERMES_SESSION_ID"):
        env.pop(key, None)
    env.update(HOME=str(home), HERMES_HOME=str(hhome), HERMES_SESSION_ID="s")
    if env_model is not None:
        env["HERMES_MODEL"] = env_model
    if provider is not None:
        env["HERMES_INFERENCE_PROVIDER"] = provider
    cmd = [sys.executable, "-B", str(cli), "detect-family", "--json"]
    if model is not None:
        cmd += ["--model-id", model]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=15)
    return proc, json.loads(proc.stdout) if proc.stdout.strip() else {}, before, {p.name for p in hhome.iterdir()}


@pytest.mark.parametrize(("model", "family"), [("gpt-6.1-terra", "openai"), ("claude-haiku-5-5", "anthropic"), ("glm-5.3-flash", "zhipu"), ("qwen3.5:9b", "qwen"), ("gemini-3-pro", "google"), ("deepseek/deepseek-v4", "deepseek"), ("mistral/mistral-large-3", "mistral"), ("openai/gpt-6.1-terra", "openai")])
def test_explicit_model_id(model: str, family: str, tmp_path: Path):
    proc, data, _, _ = call(tmp_path, model=model)
    assert proc.returncode == 0
    assert data["family"] == family
    assert data["matched"].startswith("arg:model_id=")


def test_explicit_identity_outranks_environment(tmp_path: Path):
    proc, data, _, _ = call(tmp_path, model="gpt-6.1-terra", env_model="claude-haiku-5-5")
    assert proc.returncode == 0 and data["family"] == "openai"


def test_trusted_env_model_works(tmp_path: Path):
    proc, data, _, _ = call(tmp_path, env_model="claude-haiku-5-5")
    assert proc.returncode == 0 and data["family"] == "anthropic"
    assert data["matched"].startswith("env:HERMES_MODEL=")


@pytest.mark.parametrize("name", ["anthropic", "openai", "vendor/not-gpt-compatible-but-actually-unknown", "gpt-mistral-claude-tune", "unknown-architecture", " gpt-6.1-terra ", "Gpt-6.1-Terra"])
def test_ambiguous_or_provider_only_names_fail_closed(name: str, tmp_path: Path):
    proc, data, _, _ = call(tmp_path, model=name)
    assert proc.returncode != 0 and data["family"] is None
    assert data["candidates"] == [["arg:model_id", name]]


def test_no_model_does_not_promote_default_provider_or_create_database(tmp_path: Path):
    proc, data, before, after = call(tmp_path, provider="anthropic")
    assert proc.returncode != 0 and data["family"] is None
    assert after == before


def test_no_model_never_reads_or_changes_wal_database(tmp_path: Path):
    proc, data, before, after = call(tmp_path, make_db=True)
    assert proc.returncode != 0 and data["family"] is None
    assert after == before


@pytest.mark.parametrize("name", [
    "gpt-5-claude-x",
    "openai/claude-haiku-5-5",
    "anthropic/gpt-5",
    "vendor/gpt-6.1-terra",
    "prefix-gpt-6.1-terra",
])
def test_mixed_families_and_wrong_namespaces_fail_closed(name: str, tmp_path: Path):
    proc, data, _, _ = call(tmp_path, model=name)
    assert proc.returncode != 0 and data["family"] is None


def test_explicit_empty_model_does_not_fall_back_to_environment(tmp_path: Path):
    proc, data, _, _ = call(tmp_path, model="", env_model="claude-haiku-5-5")
    assert proc.returncode != 0 and data["family"] is None


def test_overlapping_patterns_do_not_promote_first_match(tmp_path: Path):
    # Controlled synthetic future overlap: exercise the cardinality guard,
    # not an assertion about today's deliberately disjoint model patterns.
    probe_dir = tmp_path / "overlap"
    probe_dir.mkdir()
    original = CLI.read_text(encoding="utf-8")
    pattern = '        ("openai", r"(?:openai/)?gpt-[0-9][a-z0-9._:-]*"),'
    assert original.count(pattern) == 1
    modified = original.replace(pattern, pattern + '\n' + pattern, 1)
    probe_cli = probe_dir / "session-gates.py"
    probe_cli.write_text(modified, encoding="utf-8")
    shutil.copyfile(CLI.with_name("session_gate_lib.py"), probe_dir / "session_gate_lib.py")
    proc, data, _, _ = call(tmp_path, model="gpt-6.1-terra", cli=probe_cli)
    assert proc.returncode != 0 and data["family"] is None
