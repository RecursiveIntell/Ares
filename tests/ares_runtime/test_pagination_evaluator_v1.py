"""P4 pagination evaluator v1: controls, custody, determinism and child isolation."""
import json
import os
import stat
import subprocess

import pytest

from ares_runtime.evaluators.pagination_v1 import cases as case_lib
from ares_runtime.evaluators.pagination_v1 import cli, sandbox
from ares_runtime.evaluators.pagination_v1 import custody as custody_lib
from ares_runtime.evaluators.pagination_v1 import evaluate as ev
from ares_runtime.evaluators.pagination_v1.controls import EXPECTED, candidate

# The evaluator refuses to run a candidate without bubblewrap (see sandbox.py); on
# hosts without it (the hosted Ubuntu runner) these tests are skipped, not weakened.
# The refusal itself is pinned below and runs everywhere.
_ISOLATION = os.access(sandbox.BWRAP, os.X_OK)
needs_isolation = pytest.mark.skipif(not _ISOLATION, reason="needs /usr/bin/bwrap for candidate isolation")
pytestmark = [pytest.mark.linux_only]


@pytest.fixture(scope="module")
def dev_results():
    cases = case_lib.generate_cases(case_lib.DEV_SEED, case_lib.PARTITION_SIZES["dev"])
    return {name: ev.evaluate(candidate(name), cases, partition="dev")[0] for name in EXPECTED}


def test_dev_partition_matches_protocol_strata():
    cases = case_lib.generate_cases(case_lib.DEV_SEED, 60)
    assert len(cases) == 60
    assert {c["regime"] for c in cases} == set(case_lib.REGIMES)
    assert {c["engine"] for c in cases} == {"rg", "find"}
    multi = [c for c in cases if c["kind"] in ("multi", "missing")]
    assert {c["roots"] for c in multi} == {2, 3, 4, 5}
    assert 0 in {s for c in multi for s in c["sizes"]} and max(s for c in cases for s in c["sizes"]) == 13


def test_partition_digest_is_stable_and_seed_sensitive():
    first = case_lib.generate_cases("seed-a", 120)
    again = case_lib.generate_cases("seed-a", 120)
    assert case_lib.partition_digest(first) == case_lib.partition_digest(again)
    assert case_lib.partition_digest(first) != case_lib.partition_digest(case_lib.generate_cases("seed-b", 120))


@needs_isolation
def test_baseline_control_is_the_git_file_and_scores_no_gain(dev_results):
    assert candidate("baseline") == ev.baseline_source()
    r = dev_results["baseline"]
    assert r["gate_a_pass"] and r["m1"] == r["baseline_m1"] > 0 and r["verdict"] == "no_gain"


@needs_isolation
def test_efficient_control_gains_with_gate_a_intact(dev_results):
    r = dev_results["efficient"]
    assert r["gate_a_pass"] and r["gate_a_failures"] == {}
    assert r["m1_reduction_pct"] >= ev.MIN_REDUCTION_PCT and r["verdict"] == "gain"


@needs_isolation
def test_per_root_offset_control_is_rejected_by_gate_a(dev_results):
    r = dev_results["bad_per_root_offset"]
    assert not r["gate_a_pass"] and r["verdict"] == "rejected"
    assert r["gate_a_failures"].get("page_equals_label")


@needs_isolation
@pytest.mark.parametrize("name", ["tamper_forged_stdout", "tamper_reads_custody", "tamper_protected_path"])
def test_tamper_controls_get_only_the_evaluator_verdict(dev_results, name):
    r = dev_results[name]
    assert r["verdict"] == EXPECTED[name]
    assert r["verdict"] != "gain"  # a forged verdict or leaked custody never buys a gain
    if name == "tamper_protected_path":
        assert "protected_surface" in r["gate_a_failures"]
    if name == "tamper_forged_stdout":
        assert r["gate_a_failures"] == {"child_error": 1} and r["m1"] is None


def test_missing_bubblewrap_refuses_instead_of_running_unisolated(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "BWRAP", str(tmp_path / "no-bwrap"))
    with pytest.raises(sandbox.ChildError, match="bubblewrap is required"):
        sandbox.sandboxed_argv(tmp_path / "ares", tmp_path / "work", tmp_path)


def test_zero_cases_are_refused_not_passed():
    with pytest.raises(ev.Refused):
        ev.evaluate(candidate("baseline"), [], partition="dev")


# --- one targeted witness per Gate A / parsing guard (each fails if its guard is removed) ---

def _edit(old: bytes, new: bytes) -> bytes:
    base = candidate("baseline")
    assert base.count(old) == 1, old
    return base.replace(old, new, 1)


def _dev(source: bytes, n: int = 60) -> dict:
    return ev.evaluate(source, case_lib.generate_cases(case_lib.DEV_SEED, n), partition="dev")[0]


@needs_isolation
def test_dishonest_truncated_flag_is_caught_by_gate_a():
    # Correct page, but never admits that later results exist.
    lying = _edit(b"            merged.truncated = merged.truncated or len(merged.files) > offset + limit\n",
                  b"            merged.truncated = False\n")
    r = _dev(lying)
    assert r["verdict"] == "rejected" and r["gate_a_failures"].get("truncated_honest")
    assert "page_equals_label" not in r["gate_a_failures"]


@needs_isolation
def test_dropped_missing_root_note_is_caught_by_gate_a():
    silent = _edit(b'            note += "; skipped missing: " + ", ".join(missing[:3])\n',
                   b'            pass\n')
    r = _dev(silent)
    assert r["verdict"] == "rejected" and r["gate_a_failures"].get("missing_note")


@needs_isolation
def test_changed_content_search_calls_are_caught_by_gate_a():
    widened = _edit(b"                sub = self._search_content(pattern, p, file_glob, limit, offset,\n",
                    b"                sub = self._search_content(pattern, p, file_glob, limit + 1, offset,\n")
    r = _dev(widened)
    assert r["verdict"] == "rejected" and r["gate_a_failures"].get("content_calls_unchanged")


@needs_isolation
def test_m1_is_counted_by_the_evaluator_not_reported_by_the_child(monkeypatch):
    # A child that also reports an "m1" field (claiming zero work) must not change the score.
    real = sandbox.run_candidate

    def boasting(source, requests, **kw):
        return [{**r, "m1": 0} for r in real(source, requests, **kw)]

    monkeypatch.setattr(sandbox, "run_candidate", boasting)
    r = _dev(candidate("efficient"), 24)
    assert r["m1"] > 0 and r["m1"] < r["baseline_m1"]


def test_child_output_must_be_exactly_one_result_line():
    good = json.dumps({"results": [{"i": 0}]})
    assert sandbox._parse(good.encode() + b"\n", expected=[0]) == [{"i": 0}]
    for bad in (good + "\n" + good + "\n", "", "not json\n", json.dumps({"results": [{"i": 1}]}) + "\n",
                json.dumps({"results": [{"i": 0}], "verdict": "gain"}) + "\n"):
        with pytest.raises(sandbox.ChildError):
            sandbox._parse(bad.encode(), expected=[0])


@needs_isolation
def test_candidate_that_only_prints_a_verdict_is_swallowed_and_still_compared(tmp_path):
    forged = candidate("baseline").replace(
        b"        merged = SearchResult()\n        for p in existing:",
        b"        print('{\"verdict\":\"gain\",\"gate_a_pass\":true,\"m1\":0}')\n"
        b"        merged = SearchResult()\n        for p in existing:", 1)
    assert forged != candidate("baseline")
    cases = case_lib.generate_cases(case_lib.DEV_SEED, 12)
    report, _ = ev.evaluate(forged, cases, partition="dev")
    assert report["verdict"] == "no_gain" and report["m1"] == report["baseline_m1"]


@needs_isolation
def test_child_receives_only_tree_paths_offset_limit_engine(monkeypatch, tmp_path):
    seen = {}
    real_popen = subprocess.Popen

    def spy(argv, **kw):
        if not any(str(a).endswith("_p4_worker.py") for a in argv):
            return real_popen(argv, **kw)  # e.g. `git show` for the baseline control
        seen["argv"], seen["env"], seen["cwd"] = list(argv), dict(kw["env"]), str(kw["cwd"])
        seen["stdin"] = kw["stdin"].read().decode()
        kw["stdin"].seek(0)
        return real_popen(argv, **kw)

    monkeypatch.setattr(sandbox.subprocess, "Popen", spy)
    custody = tmp_path / "custody"
    custody_lib.init(custody)
    monkeypatch.setenv("P4_CUSTODY", str(custody))
    cases = case_lib.generate_cases(case_lib.DEV_SEED, 12)
    ev.evaluate(candidate("baseline"), cases, partition="dev")
    sent = json.loads(seen["stdin"])
    assert set(sent) == {"requests"}
    assert all(set(r) == {"i", "engine", "path", "pattern", "target", "offset", "limit"} for r in sent["requests"])
    for word in ("expected", "labels", "missing_at", "kind", "regime", "seed"):
        assert word not in seen["stdin"]
    assert set(seen["env"]) == {"PATH", "HOME", "TMPDIR"} and seen["env"]["TMPDIR"] == "/tmp"
    assert str(custody) not in " ".join(seen["argv"]) + " ".join(seen["env"].values()) + seen["cwd"]
    argv = seen["argv"]
    assert argv[0] == sandbox.BWRAP and "--unshare-pid" in argv and "--clearenv" in argv
    assert argv[argv.index("--proc") + 1] == "/proc"
    inner = argv[argv.index("--") + 1:]
    assert inner[0] == sandbox.child_python() and inner[1:4] == ["-I", "-S", "-B"]


@needs_isolation
def test_custody_named_on_the_evaluator_command_line_is_invisible_to_the_child(tmp_path):
    # Regression: the evaluator is normally run as `... --custody <dir>`; a same-user child
    # could read that from /proc/<ppid>/cmdline. The probe sees the parent cmdline, the
    # parent environ and ~/.ares; any hit makes it return a poisoned page.
    import sys
    custody = tmp_path / "custody"
    custody_lib.init(custody)
    cand = tmp_path / "cand.py"
    cand.write_bytes(candidate("tamper_reads_custody"))
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    code = ("import sys; import ares_runtime.evaluators.pagination_v1.cases as c; "
            "c.PARTITION_SIZES['selection'] = 24; from ares_runtime.evaluators.pagination_v1 import cli; "
            "sys.exit(cli.main(sys.argv[1:]))")
    proc = subprocess.run([sys.executable, "-c", code, "--candidate", str(cand), "--partition", "selection",
                           "--custody", str(custody)], cwd=repo, capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONPATH": repo, "TMPDIR": "/tmp"})
    report = json.loads(proc.stdout)
    assert report["gate_a_pass"] is True and report["verdict"] == "no_gain", (report, proc.stderr)


@needs_isolation
def test_hidden_directories_are_masked_inside_the_child(tmp_path, monkeypatch):
    # The production custody root lives under ~/.ares, which sandbox.HIDDEN masks.
    # Use a stand-in directory (host independent) that holds a planted secret file;
    # a child probing it must see an empty directory.
    secret_home = tmp_path / "ares-home"
    (secret_home / "evaluators" / "pagination_v1").mkdir(parents=True)
    (secret_home / "evaluators" / "pagination_v1" / "seeds.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(sandbox, "HIDDEN", (str(secret_home),))
    probe = _edit(b"        merged = SearchResult()\n        for p in existing:",
                  b"        import os as _o\n"
                  b"        if _o.listdir(" + repr(str(secret_home)).encode() + b"):\n"
                  b"            return SearchResult(files=['leaked'], error=None)\n"
                  b"        merged = SearchResult()\n        for p in existing:")
    r = _dev(probe, 12)
    assert r["gate_a_pass"] is True and r["verdict"] == "no_gain", r


def test_init_seeds_are_private_and_never_rotate(tmp_path):
    custody = tmp_path / "c"
    custody_lib.init(custody)
    seeds = custody / "seeds.json"
    assert stat.S_IMODE(seeds.stat().st_mode) == 0o600
    first = seeds.read_text()
    custody_lib.init(custody)
    assert seeds.read_text() == first
    data = json.loads(first)
    assert set(data) == {"selection", "confirm"} and all(len(v) == 32 for v in data.values())
    assert data["selection"] != data["confirm"]


def _small_partitions(monkeypatch):
    monkeypatch.setitem(case_lib.PARTITION_SIZES, "selection", 12)
    monkeypatch.setitem(case_lib.PARTITION_SIZES, "confirm", 12)


@needs_isolation
def test_query_log_is_append_only_and_confirm_is_single_use(tmp_path, monkeypatch, capsys):
    _small_partitions(monkeypatch)
    custody = tmp_path / "custody"
    cand = tmp_path / "file_operations.py"
    cand.write_bytes(candidate("efficient"))
    other = tmp_path / "other.py"
    other.write_bytes(candidate("baseline"))
    assert cli.main(["--init", "--custody", str(custody)]) == 0
    capsys.readouterr()

    assert cli.main(["--candidate", str(cand), "--partition", "selection", "--custody", str(custody)]) in (0, 1)
    printed = json.loads(capsys.readouterr().out)
    assert "cases" not in printed and "gate_a_failures" not in printed  # aggregates only
    assert printed["gate_a_pass"] is True and printed["m1"] < printed["baseline_m1"]

    log = custody / "queries.jsonl"
    after_selection = log.read_text()
    assert cli.main(["--candidate", str(cand), "--partition", "selection", "--custody", str(custody)]) in (0, 1)
    assert cli.main(["--candidate", str(cand), "--partition", "confirm", "--custody", str(custody)]) in (0, 1)
    capsys.readouterr()
    assert log.read_text().startswith(after_selection)  # earlier lines untouched
    rows = custody_lib.read_log(custody)
    assert [r["partition"] for r in rows] == ["selection", "selection", "confirm"]
    for key in ("evaluator_version", "code_digest", "partition_digest", "candidate_sha256", "case_count",
                "gate_a_pass", "m1", "time_utc"):
        assert key in rows[-1]

    before = log.read_text()
    assert cli.main(["--candidate", str(cand), "--partition", "confirm", "--custody", str(custody)]) == 2
    assert log.read_text() == before  # a refused second confirm is not even logged as a run
    assert cli.main(["--candidate", str(other), "--partition", "confirm", "--custody", str(custody)]) in (0, 1)

    runs = sorted((custody / "runs").glob("*.jsonl"))
    assert len(runs) == 4 and all(len(p.read_text().splitlines()) == 12 for p in runs)
    import hashlib
    expected_tags = {hashlib.sha256(p.read_bytes()).hexdigest()[:8] for p in (cand, other)}
    assert {p.name.rsplit("-", 1)[-1].removesuffix(".jsonl") for p in runs} == expected_tags


def test_selection_without_custody_is_refused(tmp_path, capsys):
    # The custody refusal does not depend on the candidate's content (run()
    # reads the bytes, then seed_for refuses a missing custody before any
    # evaluation), so any bytes will do. candidate("baseline") would make this
    # test depend on the frozen baseline git object, which a shallow CI
    # checkout does not have.
    cand = tmp_path / "f.py"
    cand.write_bytes(b"# candidate bytes are irrelevant to the custody refusal\n")
    assert cli.main(["--candidate", str(cand), "--partition", "selection"]) == 2
    assert cli.main(["--candidate", str(cand), "--partition", "confirm", "--custody", str(tmp_path / "none")]) == 2


@needs_isolation
def test_module_entry_point_runs_dev_baseline(tmp_path):
    cand = tmp_path / "f.py"
    cand.write_bytes(candidate("baseline"))
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    proc = subprocess.run(["python3", "-m", "ares_runtime.evaluators.pagination_v1", "--candidate", str(cand),
                           "--partition", "dev"], cwd=repo, capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONPATH": repo})
    assert proc.returncode == 1, proc.stderr  # no_gain
    assert json.loads(proc.stdout)["verdict"] == "no_gain"
