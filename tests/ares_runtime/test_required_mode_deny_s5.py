"""P6/S5: required-mode deny-by-default, unbound-client refusal, census closure.

Fully offline: no provider traffic, no credentials. Required mode is a
set-once process flag, so in-process tests flip ``campaign_egress._STATE`` with
``monkeypatch`` (restored per test; each test file also runs in its own
subprocess under scripts/run_tests.sh) and one test drives the real
``enable_required_mode`` in a child interpreter against the in-process fake
owner daemon, so the real set-once path is exercised without leaking.
"""
from __future__ import annotations

import ast
import asyncio
import functools
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ares_runtime import campaign_egress as ce
from ares_runtime import physical_dispatch as pd
from ares_runtime.physical_dispatch import _AsyncTransport, _SyncTransport
from hermes_cli import middleware
from hermes_cli.middleware import EgressDispatchDenied
from scripts import provider_call_census as census
from tests.ares_runtime.test_campaign_egress_fakes import (
    BASE, ENDPOINT, GENERATION, MODEL, FakeDaemon, fake_resolve, make_basis, message_body, message_reply,
)

REPO = Path(__file__).resolve().parents[2]

# Every literal transport name passed to unsupported_transport_scope /
# legacy_thread_bridge in production source (re-derived by a source scan below,
# so a new kind cannot be added without extending this reviewed list).
UNSUPPORTED_KINDS = [
    "protected_auxiliary_daemon",
    "codex_app_server_native_rpc",
    "ri_pipeline",
    "zai_setup_probe",
    "opencode_setup_urlopen_probe",
    "standalone_aiohttp_provider_proxy",
    "x_search_requests",
]


class Counting(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """Inner transport that must never be reached on a denial."""

    def __init__(self):
        self.count = 0

    def handle_request(self, request):
        self.count += 1
        return httpx.Response(200, content=message_reply())

    async def handle_async_request(self, request):
        self.count += 1
        return httpx.Response(200, content=message_reply())


class _Required:
    def __init__(self, monkeypatch):
        self.daemon = FakeDaemon()
        self.config = ce.CampaignEgressConfig(
            socket_path=self.daemon.path, model=MODEL, max_input_bytes=60_000,
            max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
        self.state = ce._RequiredState(self.config)
        monkeypatch.setattr(ce, "_STATE", self.state)
        monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
        monkeypatch.setattr("ares_runtime.bounded_dns.resolve", fake_resolve)
        self.counting = Counting()
        self.dispatch_calls = 0
        real = pd.begin_llm_dispatch

        def counted(*args, **kwargs):
            self.dispatch_calls += 1
            return real(*args, **kwargs)

        monkeypatch.setattr(pd, "begin_llm_dispatch", counted)

    def close(self):
        self.daemon.close()


@pytest.fixture
def required(monkeypatch):
    value = _Required(monkeypatch)
    yield value
    value.close()


@pytest.fixture
def not_required(monkeypatch):
    monkeypatch.setattr(ce, "_STATE", None)
    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
    assert ce.required() is False


def _denied(code="UNSUPPORTED_TRANSPORT"):
    return pytest.raises(EgressDispatchDenied, match=code)


# --------------------------------------------------------------------------
# T05 unsupported transport scopes
# --------------------------------------------------------------------------

@pytest.mark.parametrize("kind", UNSUPPORTED_KINDS)
def test_required_mode_denies_unsupported_scope_unconditionally(required, kind):
    ran = []
    with _denied():
        with pd.unsupported_transport_scope(kind):
            ran.append("body")                         # must never execute
    assert ran == []
    assert required.dispatch_calls == 0               # denied before any ticket exists
    assert pd._unsupported_bridge.get() is None       # nothing leaked into the context
    assert required.daemon.sendable_frames() == []


def test_required_mode_denies_legacy_thread_bridge_without_starting_the_worker(required):
    started = []
    with _denied():
        asyncio.run(pd.legacy_thread_bridge(lambda **kw: started.append(kw), {"x": 1}, transport="Bridge"))
    assert started == [] and required.dispatch_calls == 0


def test_unsupported_kind_list_matches_production_source():
    found = set()
    for path in _census_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", None))
                if name == "unsupported_transport_scope" and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant):
                        found.add(arg.value)
                elif name == "legacy_thread_bridge":
                    for kw in node.keywords:
                        if kw.arg == "transport":
                            assert not isinstance(kw.value, ast.Constant), "literal bridge kinds need a reviewed row"
    assert found == set(UNSUPPORTED_KINDS)


def test_not_required_unsupported_scope_is_unchanged(not_required, monkeypatch):
    seen = []

    def fake_begin(observation, *, dispatch_phase):
        seen.append((observation["transport"], dispatch_phase))
        return []

    monkeypatch.setattr(pd, "begin_llm_dispatch", fake_begin)
    with pd.unsupported_transport_scope("x_search_requests"):
        assert pd._unsupported_bridge.get() == "x_search_requests"
    assert pd._unsupported_bridge.get() is None
    assert seen == [("x_search_requests", "unsupported_transport")]


def test_not_required_scope_still_rejects_a_lease_as_before(not_required, monkeypatch):
    leased = SimpleNamespace(transport_lease=object())
    monkeypatch.setattr(pd, "begin_llm_dispatch", lambda *a, **k: [leased])
    monkeypatch.setattr(pd, "settle_llm_dispatch", lambda *a, **k: None)
    with _denied():
        with pd.unsupported_transport_scope("ri_pipeline"):
            raise AssertionError("must not run")


# --------------------------------------------------------------------------
# T05 unbound / ungovernable client constructors
# --------------------------------------------------------------------------

def _fake_sdk(constructed):
    class Bedrock:
        def __init__(self, **kwargs):
            constructed.append(kwargs)

    return SimpleNamespace(AnthropicBedrock=Bedrock)


def test_required_mode_refuses_anthropic_bedrock_at_construction(required, monkeypatch):
    from agent import anthropic_adapter

    constructed = []
    monkeypatch.setattr(anthropic_adapter, "_get_anthropic_sdk", lambda: _fake_sdk(constructed))
    with _denied():
        anthropic_adapter.build_anthropic_bedrock_client("us-east-1")
    assert constructed == []


def test_not_required_anthropic_bedrock_is_constructed_as_before(not_required, monkeypatch):
    from agent import anthropic_adapter

    constructed = []
    monkeypatch.setattr(anthropic_adapter, "_get_anthropic_sdk", lambda: _fake_sdk(constructed))
    client = anthropic_adapter.build_anthropic_bedrock_client("us-east-1")
    assert len(constructed) == 1 and constructed[0]["aws_region"] == "us-east-1"
    assert constructed[0]["max_retries"] == 0 and client is not None


def test_required_mode_refuses_copilot_acp_construction_and_never_spawns(required, monkeypatch):
    from agent import copilot_acp_client as acp

    spawned = []
    monkeypatch.setattr(acp.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    with _denied():
        acp.CopilotACPClient(acp_command="copilot", acp_args=["--acp"])
    assert spawned == []


def test_required_mode_refuses_copilot_acp_use_of_a_preexisting_client(not_required, monkeypatch):
    from agent import copilot_acp_client as acp

    spawned = []
    monkeypatch.setattr(acp.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    monkeypatch.setattr(acp, "_acp_supported", lambda *a, **k: True)
    client = acp.CopilotACPClient(acp_command="copilot", acp_args=["--acp"])     # built outside required mode
    monkeypatch.setattr(ce, "_STATE", ce._RequiredState(
        ce.CampaignEgressConfig(socket_path="/nonexistent", model=MODEL, max_input_bytes=60_000,
                                max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)))
    with _denied():
        client._run_prompt("hello", timeout_seconds=1.0)
    assert spawned == []


def test_not_required_copilot_acp_is_constructed_as_before(not_required):
    from agent import copilot_acp_client as acp

    client = acp.CopilotACPClient(acp_command="copilot", acp_args=["--acp"])
    assert client._acp_command == "copilot" and client.is_closed is False


# --------------------------------------------------------------------------
# T05 non-completion surfaces through the physical transport
# --------------------------------------------------------------------------

SURFACES = [
    ("GET", BASE + "/v1/models"),
    ("GET", "https://api.anthropic.test/v1/models"),
    ("POST", BASE + "/v1/messages/count_tokens"),
    ("POST", BASE + "/v1/embeddings"),
    ("POST", BASE + "/v1/chat/completions"),
]


@pytest.mark.parametrize("basis", [True, False])
@pytest.mark.parametrize("method,url", SURFACES)
def test_required_mode_denies_noncompletion_surfaces_with_zero_inner_calls(required, method, url, basis):
    body = b"" if method == "GET" else message_body()
    with httpx.Client(transport=_SyncTransport(required.counting), trust_env=False) as client:
        token = pd._call.set(make_basis(1) if basis else None)
        try:
            with pytest.raises(EgressDispatchDenied):
                client.request(method, url, content=body)
        finally:
            pd._call.reset(token)
    assert required.counting.count == 0
    assert required.daemon.sendable_frames() == []


def test_required_mode_denies_async_noncompletion_surfaces_with_zero_inner_calls(required):
    async def run():
        async with httpx.AsyncClient(transport=_AsyncTransport(required.counting), trust_env=False) as client:
            token = pd._call.set(make_basis(1))
            try:
                for method, url in SURFACES:
                    with pytest.raises(EgressDispatchDenied):
                        await client.request(method, url, content=b"" if method == "GET" else message_body())
            finally:
                pd._call.reset(token)

    asyncio.run(run())
    assert required.counting.count == 0 and required.daemon.sendable_frames() == []


def test_not_required_noncompletion_bypass_is_unchanged(not_required):
    counting = Counting()
    with httpx.Client(transport=_SyncTransport(counting), trust_env=False) as client:
        assert client.get(BASE + "/v1/models").status_code == 200
    assert counting.count == 1


# --------------------------------------------------------------------------
# real set-once path, in a child interpreter (nothing leaks into this process)
# --------------------------------------------------------------------------

CHILD = r"""
import sys
from ares_runtime import campaign_egress as ce
from ares_runtime import physical_dispatch as pd
from hermes_cli.middleware import EgressDispatchDenied

sock, model, gen, endpoint = sys.argv[1:5]
config = ce.CampaignEgressConfig(socket_path=sock, model=model, max_input_bytes=60000,
                                 max_output_tokens=4096, software_generation=gen, endpoint=endpoint)
assert ce.required() is False
ce.enable_required_mode(config)
assert ce.required() is True
results = []
def check(label, fn):
    try:
        fn()
    except EgressDispatchDenied as error:
        results.append(label + ":denied:" + error.code)
    else:
        results.append(label + ":ALLOWED")
def scope():
    with pd.unsupported_transport_scope("ri_pipeline"):
        pass
check("scope", scope)
def bedrock():
    from agent.anthropic_adapter import build_anthropic_bedrock_client
    build_anthropic_bedrock_client("us-east-1")
check("bedrock", bedrock)
def acp():
    from agent.copilot_acp_client import CopilotACPClient
    CopilotACPClient()
check("acp", acp)
print("|".join(results))
"""


def test_real_enable_required_mode_in_a_child_denies_every_unsupported_surface():
    daemon = FakeDaemon()
    try:
        result = subprocess.run(
            [sys.executable, "-c", CHILD, daemon.path, MODEL, GENERATION, ENDPOINT],
            capture_output=True, text=True, cwd=REPO, timeout=120)
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == [
            "scope:denied:UNSUPPORTED_TRANSPORT|bedrock:denied:UNSUPPORTED_TRANSPORT|acp:denied:UNSUPPORTED_TRANSPORT"]
        assert [r["kind"] for r in daemon.requests] == ["inference_readback"]      # handshake only
    finally:
        daemon.close()
    assert ce.required() is False                                                # parent untouched


# --------------------------------------------------------------------------
# T22 plugin config cannot enable or disable the owner
# --------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["observe", "enforce", "off", "garbage"])
def test_plugin_config_cannot_enable_or_disable_owner(monkeypatch, mode):
    from plugins import dispatch_governor as plugin

    registered = []
    ctx = SimpleNamespace(register_middleware=lambda name, cb: registered.append((name, cb)))
    config = {"dispatch_governor": {"mode": mode, "required": True, "campaign_egress": True},
              "plugins": {"enabled": ["dispatch_governor"], "disabled": []}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: config)

    # no flag: registering/configuring the plugin never turns the owner on
    monkeypatch.setattr(ce, "_STATE", None)
    plugin.register(ctx)
    assert ce.required() is False and registered

    # flag set: neither mode nor plugins.enabled can clear it
    daemon = FakeDaemon()
    try:
        state = ce._RequiredState(ce.CampaignEgressConfig(
            socket_path=daemon.path, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
            software_generation=GENERATION, endpoint=ENDPOINT))
        monkeypatch.setattr(ce, "_STATE", state)
        config["plugins"] = {"enabled": [], "disabled": ["dispatch_governor"]}
        plugin.register(ctx)
        assert ce.required() is True and ce._STATE is state
    finally:
        daemon.close()


def test_no_config_or_plugin_source_can_call_enable_required_mode():
    owners = [*REPO.joinpath("plugins").rglob("*.py"), REPO / "hermes_cli" / "config.py"]
    for path in owners:
        if "/tests/" in path.as_posix():
            continue
        source = path.read_text(encoding="utf-8")
        assert "enable_required_mode" not in source, path
        assert "campaign_egress" not in source, path


def test_default_behaviour_with_no_flag_is_unchanged(not_required):
    assert ce.required() is False
    counting = Counting()
    with httpx.Client(transport=_SyncTransport(counting), trust_env=False) as client:
        assert client.post("http://other.test/anything", content=b"{}").status_code == 200
    assert counting.count == 1


# --------------------------------------------------------------------------
# dispatch_governor fail-open fix
# --------------------------------------------------------------------------

def _physical_payload_without_id():
    return {"dispatch_intent_ref": "ares-dispatch-intent:x", "provider_request_digest": "c" * 64,
            "provider_request_bytes": 10}


def test_governor_enforce_denies_a_physical_send_with_no_execution_id():
    from plugins.dispatch_governor import DispatchGovernor

    class NoStore:
        def __getattr__(self, name):
            raise AssertionError("store must not be consulted")

    governor = DispatchGovernor(store_factory=NoStore, mode="enforce")
    with pytest.raises(EgressDispatchDenied) as error:
        governor(payload=_physical_payload_without_id(), dispatch_phase="physical_send")
    assert error.value.code == "DISPATCH_EXECUTION_ID_MISSING"


def test_governor_enforce_denies_when_materialization_and_context_ids_are_empty():
    from plugins.dispatch_governor import DispatchGovernor

    governor = DispatchGovernor(store_factory=lambda: None, mode="enforce")
    payload = dict(_physical_payload_without_id(), execution_id="", materialization={"execution_id": None})
    with pytest.raises(EgressDispatchDenied):
        governor(payload=payload, dispatch_phase="physical_send", attempt_id="")


def test_governor_observe_still_allows_a_send_with_no_execution_id():
    from plugins.dispatch_governor import DispatchGovernor

    governor = DispatchGovernor(store_factory=lambda: None, mode="observe")
    assert governor(payload=_physical_payload_without_id(), dispatch_phase="physical_send") is None


def test_governor_enforce_still_ignores_other_phases_and_non_mapping_payloads():
    from plugins.dispatch_governor import DispatchGovernor

    governor = DispatchGovernor(store_factory=lambda: None, mode="enforce")
    assert governor(payload=_physical_payload_without_id(), dispatch_phase="sdk_invocation") is None
    assert governor(payload="opaque", dispatch_phase="physical_send") is None


# --------------------------------------------------------------------------
# T21 census required-mode manifest
# --------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _census_files():
    return tuple(sorted({*REPO.glob("*.py"), *(
        p for name in census.SCAN_ROOTS if (REPO / name).is_dir() for p in (REPO / name).rglob("*.py"))}))


@functools.lru_cache(maxsize=1)
def _cached_census_rows():
    rows = []
    for path in _census_files():
        rows.extend(census.census_source(path.relative_to(REPO).as_posix(), path.read_text(encoding="utf-8")))
    return tuple(rows)


def _census_rows():
    return list(_cached_census_rows())


def _manifest():
    return json.loads((REPO / "scripts" / census.MANIFEST_NAME).read_text(encoding="utf-8"))


def test_census_required_mode_manifest_classifies_every_send_site():
    manifest, rows = _manifest(), _census_rows()
    assert census.check_manifest(rows, manifest) == dict(unclassified=[], stale=[], invalid=[])
    assert {r["disposition"] for r in manifest["rows"]} == {"IN", "DENY"}
    for row in manifest["rows"]:
        assert manifest["reasons"][row["reason"]], row


def test_census_scan_roots_cover_plugins_cron_evals_and_optional_skills():
    assert {"plugins", "cron", "evals", "optional-skills"} <= set(census.SCAN_ROOTS)
    files = {r["file"].split("/")[0] for r in _census_rows()}
    assert {"plugins", "evals", "optional-skills"} <= files


def test_in_rows_are_only_anthropic_messages_producers():
    manifest = _manifest()
    ins = [r for r in manifest["rows"] if r["disposition"] == "IN"]
    assert ins and all(r["file"] in {"agent/anthropic_adapter.py", "agent/chat_completion_helpers.py"} for r in ins)
    assert all(r["mechanism"] == "owner_admit" for r in ins)


def test_a_synthetic_unclassified_site_fails_the_manifest_check():
    manifest, rows = _manifest(), _census_rows()
    rows += census.census_source("plugins/synthetic/__init__.py", "def go(c):\n    c.messages.create()\n")
    problems = census.check_manifest(rows, manifest)
    assert problems["unclassified"] == ["plugins/synthetic/__init__.py::go::messages.create"]


@pytest.mark.parametrize("mutate,field", [
    (lambda m: m["rows"].pop(0), "unclassified"),
    (lambda m: m["rows"].append(dict(file="x.py", function="f", pattern="post", disposition="DENY",
                                     mechanism="m", reason=next(iter(m["reasons"])))), "stale"),
    (lambda m: m["rows"][0].update(disposition="ALLOW"), "invalid"),
    (lambda m: m["rows"][0].update(disposition=None), "invalid"),
    (lambda m: m["rows"][0].update(reason="undocumented-reason"), "invalid"),
    (lambda m: m["rows"][0].update(mechanism=""), "invalid"),
    (lambda m: m["rows"].append(dict(m["rows"][0])), "invalid"),
    (lambda m: m.update(schema="other"), "invalid"),
])
def test_manifest_check_rejects_unclassified_stale_and_malformed_rows(mutate, field):
    manifest = _manifest()
    mutate(manifest)
    assert census.check_manifest(_census_rows(), manifest)[field]


def test_cli_check_fails_on_new_site_missing_from_manifest_and_passes_when_classified(tmp_path):
    root = tmp_path / "src"
    (root / "plugins" / "p").mkdir(parents=True)
    source = root / "plugins" / "p" / "__init__.py"
    source.write_text("def one(c):\n    c.responses.create()\n")
    fixture = tmp_path / "fixture.json"
    manifest_path = tmp_path / census.MANIFEST_NAME
    reasons = {"why": "reviewed"}

    def write(sites):
        fixture.write_text(json.dumps([dict(file="plugins/p/__init__.py", function=fn, pattern="responses.create",
                                            occurrences=1, classification="main_physical", evidence="t")
                                       for fn in sites]))
        manifest_path.write_text(json.dumps(dict(schema=census.MANIFEST_SCHEMA, reasons=reasons, rows=[
            dict(file="plugins/p/__init__.py", function=fn, pattern="responses.create", disposition="DENY",
                 mechanism="route_allowlist", reason="why") for fn in sites[: len(manifest_sites)]])))

    def run():
        out = tmp_path / "out.json"
        result = subprocess.run([sys.executable, str(REPO / "scripts" / "provider_call_census.py"), "--root", str(root),
                                 "--fixture", str(fixture), "--output", str(out), "--check"],
                                capture_output=True, text=True, timeout=60)
        return result.returncode, json.loads(out.read_text())

    manifest_sites = ["one"]
    write(["one"])
    code, document = run()
    assert code == 0 and document["required_mode_manifest"] == dict(unclassified=[], stale=[], invalid=[])
    source.write_text(source.read_text() + "def two(c):\n    c.responses.create()\n")
    manifest_sites = ["one"]                        # fixture knows `two`; the required-mode manifest does not
    write(["one", "two"])
    code, document = run()
    assert code == 1 and document["unqualified"] == 0
    assert document["required_mode_manifest"]["unclassified"] == ["plugins/p/__init__.py::two::responses.create"]
    manifest_sites = ["one", "two"]
    write(["one", "two"])
    assert run()[0] == 0


def test_repository_census_check_passes_end_to_end(tmp_path):
    out = tmp_path / "census.json"
    result = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "provider_call_census.py"), "--root", str(REPO), "--fixture",
         str(REPO / "scripts" / "provider_call_census_fixture.json"), "--output", str(out), "--check"],
        capture_output=True, text=True, timeout=300)
    document = json.loads(out.read_text())
    assert result.returncode == 0, result.stderr
    assert document["unqualified"] == 0 and document["stale_fixture"] == []
    assert document["required_mode_manifest"] == dict(unclassified=[], stale=[], invalid=[])
