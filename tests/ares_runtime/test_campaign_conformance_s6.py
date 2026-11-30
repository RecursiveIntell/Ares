"""P6/S6: cross-repository offline conformance (real daemon, real Ares client).

Unlike ``test_campaign_egress.py`` (which uses an in-process FAKE daemon), every
test here talks to a REAL ``ra-daemon`` binary built from the recursive-agent
repo, serving a REAL enrolled+rooted+bank-bound campaign, through the REAL
``ares_runtime.campaign_egress`` client and the REAL ``physical_dispatch``
transport. Ground truth is read back from the real bank (through the daemon's
readback verb and through a test-only fixture that reads the bank files).

Offline by construction
-----------------------
* The module is skipped unless ``RA_S6_FIXTURE_BIN`` names the recursive-agent
  conformance fixture executable, so normal Ares CI is unaffected.
* The driver (``tools/p6/s6/run_conformance.sh``) runs this module inside a
  fresh network namespace (``unshare -rn``) whose only interface is loopback,
  and sets ``RA_S6_REQUIRE_NETNS=1``; a test asserts that mechanically. The
  "provider" is an HTTP/1.1 server on 127.0.0.1 reached through a ``.test``
  host and a test-only resolver; ``api.anthropic.com`` is never contacted
  (and could not be). Denial tests put a counting inner transport beneath the
  real ``_SyncTransport`` instead. The only inner transport that can reach
  bytes is therefore the loopback fake; every test counts its bytes.
* The daemon side is enrolled with the real Anthropic terms identity
  (``anthropic:https://api.anthropic.com/v1/messages``); the daemon never sees
  the HTTP endpoint (only route id / model / api mode), so Ares' pinned
  endpoint is given a ``.test`` URL purely through ``CampaignEgressConfig``'s
  existing ``endpoint`` field. No production seam was added.
"""
from __future__ import annotations

import hashlib
import json
import os
import select
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest

if not os.environ.get("RA_S6_FIXTURE_BIN"):
    pytest.skip(
        "P6/S6 conformance needs the real recursive-agent daemon fixture: set RA_S6_FIXTURE_BIN "
        "(tools/p6/s6/run_conformance.sh builds it and runs this module offline)",
        allow_module_level=True,
    )

from ares_runtime import campaign_egress as ce  # noqa: E402
from ares_runtime import physical_dispatch as pd  # noqa: E402
from ares_runtime.physical_dispatch import _SyncTransport  # noqa: E402
from hermes_cli import middleware  # noqa: E402
from hermes_cli.middleware import EgressDispatchDenied, EgressOutcomeUnrecorded  # noqa: E402
from tests.ares_runtime.test_campaign_egress_fakes import (  # noqa: E402
    BASE, ENDPOINT, MODEL, SENTINEL, UdsServer, fake_resolve, make_basis, message_body, message_reply,
)

FIXTURE_BIN = os.environ["RA_S6_FIXTURE_BIN"]
HEADERS = {
    "authorization": "Bearer " + SENTINEL,
    "x-api-key": SENTINEL,
    "anthropic-beta": "claude-code-20250219,oauth-2025-04-20",
    "content-type": "application/json",
}
QUOTE = 8_048_000          # 60_000 * 100 + 4_096 * 500 nanodollars per send (Haiku first grant)


# --------------------------------------------------------------------------
# The recursive-agent fixture (REAL enrollment + REAL daemon processes)
# --------------------------------------------------------------------------

class Fixture:
    """Line-oriented control channel to the Rust fixture (one JSON op per line)."""

    def __init__(self, exe: str):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": "/tmp",
               "HOME": os.environ.get("HOME", "/tmp"), "RA_CAMPAIGN_CONFORMANCE_FIXTURE": "1"}
        self.log = tempfile.TemporaryFile()
        self.proc = subprocess.Popen(
            [exe, "--exact", "conformance_fixture_server_is_inert_without_the_harness_env",
             "--nocapture", "--test-threads=1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, env=env, bufsize=0)
        self._buffer = b""
        self.lock = threading.Lock()
        ready = self._read_reply(30)
        assert ready.get("ready") is True, ready

    def _read_reply(self, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            while b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                text = line.decode("utf-8", "replace")
                if "FIXTURE " in text:
                    return json.loads(text[text.index("FIXTURE ") + 8:])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("fixture did not reply in time")
            if self.proc.poll() is not None and not select.select([self.proc.stdout], [], [], 0)[0]:
                raise AssertionError("fixture exited: rc=%s" % self.proc.returncode)
            if select.select([self.proc.stdout], [], [], min(remaining, 0.5))[0]:
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if chunk:
                    self._buffer += chunk

    def call(self, op: str, timeout: float = 60, **fields) -> dict:
        with self.lock:
            self.proc.stdin.write((json.dumps({"op": op, **fields}) + "\n").encode())
            self.proc.stdin.flush()
            reply = self._read_reply(timeout)
        assert reply.get("ok") is True, (op, fields, reply)
        return reply

    def close(self):
        try:
            self.proc.stdin.write(b'{"op":"quit"}\n')
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


@pytest.fixture(scope="module")
def fixture():
    value = Fixture(FIXTURE_BIN)
    value.hello = value.call("hello")
    yield value
    value.close()


def test_environment_is_offline_and_fixture_is_the_real_stack(fixture):
    """Mechanical zero-egress proof + the fixture really is the real daemon/terms."""
    interfaces = {name for _, name in socket.if_nameindex()}      # the CURRENT netns (sysfs is the host's)
    if os.environ.get("RA_S6_REQUIRE_NETNS") == "1":
        assert interfaces <= {"lo"}, "driver must run the module in a loopback-only network namespace: %s" % interfaces
    hello = fixture.hello
    assert hello["provider_identity"] == ce.ANTHROPIC_PROVIDER_IDENTITY       # real terms identity
    assert hello["model"] == MODEL and hello["api_mode"] == ce.API_MODE
    assert hello["quote_nanodollars"] == QUOTE
    assert hello["daemon_bin"].endswith("/ra-daemon") and os.access(hello["daemon_bin"], os.X_OK)
    assert len(hello["generation"]) == 64
    # the pinned production endpoint is untouched; tests only pass their own config
    assert ce.PINNED_ENDPOINT == "https://api.anthropic.com/v1/messages"
    assert ENDPOINT.startswith("http://campaign.test:") and ENDPOINT != ce.PINNED_ENDPOINT


# --------------------------------------------------------------------------
# Rig: one real campaign + real daemon + loopback fake provider
# --------------------------------------------------------------------------

class Counting(httpx.BaseTransport):
    """Inner transport that must never be reached on a denial."""

    def __init__(self):
        self.count = 0

    def handle_request(self, request):
        self.count += 1
        return httpx.Response(200, content=message_reply())


class NeverSet(set):
    def __contains__(self, item):
        return False

    def add(self, item):
        pass


class Rig:
    def __init__(self, fixture, monkeypatch, *, max_sends=8, context=True, send_timeout_ms=60_000,
                 enable=True):
        self.fx = fixture
        generation = fixture.hello["generation"]
        self.generation = generation
        created = fixture.call("new_campaign", max_sends=max_sends, send_timeout_ms=send_timeout_ms)
        self.campaign = created["campaign"]
        self.max_sends = max_sends
        self.socket = fixture.call("start", campaign=self.campaign, context=context)["socket"]
        self.config = ce.CampaignEgressConfig(
            socket_path=self.socket, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
            software_generation=generation, endpoint=ENDPOINT)
        self.http = UdsServer()
        self.counting = Counting()
        self.frames: list[tuple[bytes, bytes | None]] = []
        monkeypatch.setattr(ce, "_STATE", None)
        monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
        monkeypatch.setattr("ares_runtime.bounded_dns.resolve", fake_resolve)
        spy_target = ce._OwnerClient._exchange
        frames = self.frames

        def spy(owner, payload):               # captures every IPC frame at the client
            frames.append((payload, None))
            raw = spy_target(owner, payload)
            frames[-1] = (payload, raw)
            return raw

        monkeypatch.setattr(ce._OwnerClient, "_exchange", spy)
        self.monkeypatch = monkeypatch
        self.state = None
        if enable:
            self.enable()
        self.owner = ce._OwnerClient(self.config)

    # -- required mode (the real handshake against the real daemon) --------
    def enable(self):
        ce.enable_required_mode(self.config)
        self.state = ce._STATE
        assert self.state is not None and ce.required()

    def adopt(self, config=None):
        """Install required mode WITHOUT the handshake (for owner-absent cases)."""
        self.state = ce._RequiredState(config or self.config)
        self.monkeypatch.setattr(ce, "_STATE", self.state)
        return self.state

    # -- traffic -----------------------------------------------------------
    def client(self, kind="net", **kw):
        inner = httpx.HTTPTransport() if kind == "net" else self.counting
        return httpx.Client(transport=_SyncTransport(inner), trust_env=False, **kw)

    @property
    def sent(self) -> int:
        """Bytes-carrying inner sends observed: loopback provider bodies + counting transport."""
        return len(self.http.bodies) + self.counting.count

    def kinds(self) -> list[str]:
        return [json.loads(p)["request"]["kind"] for p, _ in self.frames]

    def sendable_kinds(self) -> list[str]:
        return [k for k in self.kinds() if k != "inference_readback"]

    # -- ground truth ------------------------------------------------------
    def status(self) -> dict:
        reply = self.fx.call("status", campaign=self.campaign)
        return {k: v for k, v in reply.items() if k != "ok"}

    def fingerprint(self) -> tuple:
        reply = self.fx.call("bank_fingerprint", campaign=self.campaign)
        return reply["len"], reply["fnv64"]

    def readback(self, call_ref: str, body: bytes, session="sess-1") -> dict:
        return self.owner.readback(session_ref=session, attempt_key=ce.derive_attempt_key(call_ref),
                                   request_digest=ce.request_digest(body))

    def restart(self, context=True):
        self.fx.call("kill", campaign=self.campaign)
        return self.fx.call("start", campaign=self.campaign, context=context)

    def close(self):
        try:
            self.fx.call("kill", campaign=self.campaign)
        except AssertionError:
            pass
        self.http.close()


@pytest.fixture
def make_rig(fixture, monkeypatch):
    rigs = []

    def build(**kw):
        rig = Rig(fixture, monkeypatch, **kw)
        rigs.append(rig)
        return rig

    yield build
    for rig in rigs:
        rig.close()


def post(client, n, body=None, url=ENDPOINT, headers=None, basis=True):
    token = pd._call.set(make_basis(n) if basis else None)
    try:
        return client.request("POST", url, content=message_body() if body is None else body,
                              headers=HEADERS if headers is None else headers)
    finally:
        pd._call.reset(token)


def denied(code=None):
    return pytest.raises(EgressDispatchDenied, match=("CAMPAIGN_" + code) if code else None)


# --------------------------------------------------------------------------
# Positive path
# --------------------------------------------------------------------------

def test_positive_reserve_begin_one_send_settle_readback(make_rig):
    rig = make_rig()
    body = message_body()
    with rig.client() as client:
        response = post(client, 1)
    assert response.status_code == 200 and rig.http.bodies == [body]            # exactly one inner send
    assert rig.sendable_kinds() == ["inference_reserve", "inference_begin", "inference_settle"]
    reserve = json.loads(rig.frames[1][0])["request"]                              # [0] is the handshake readback
    assert "permit_id" not in reserve and reserve["route_id"] == ce.ROUTE_ID
    settle = [json.loads(p)["request"] for p, _ in rig.frames if b"inference_settle" in p][0]
    assert settle["outcome"] == "observed" and (settle["input_tokens"], settle["output_tokens"]) == (11, 7)
    readback = rig.readback("ares-call:1", body)
    assert readback == {"state": "settled_observed", "charged_nanodollars": QUOTE}
    assert rig.status() == {
        "reserved_sends": 1, "reserved_input_tokens": 60_000, "reserved_output_tokens": 4_096,   # uniform per-send quote
        "reserved_nanodollars": QUOTE, "settled_sends": 1, "unknown_sends": 0, "unsettled_dispatches": 0}


# --------------------------------------------------------------------------
# T01 missing identity
# --------------------------------------------------------------------------

@pytest.mark.parametrize("basis", [
    None,
    {"materialization": None, "execution_id": None, "qualification_error": "SESSION_IDENTITY_UNAVAILABLE"},
    {"materialization": {"context": {"session_ref": "s"}}, "execution_id": None, "qualification_error": None},
])
def test_t01_missing_identity_sends_zero_bytes_and_reserves_nothing(make_rig, basis):
    rig = make_rig()
    before = rig.fingerprint()
    token = pd._call.set(basis)
    try:
        with rig.client("counting") as client, denied("NO_ATTEMPT_IDENTITY"):
            client.post(ENDPOINT, content=message_body(), headers=HEADERS)
    finally:
        pd._call.reset(token)
    assert rig.sent == 0 and rig.sendable_kinds() == []
    assert rig.status()["reserved_sends"] == 0 and rig.fingerprint() == before


# --------------------------------------------------------------------------
# T02 begin after terminal / racing begins
# --------------------------------------------------------------------------

def test_t02_begin_after_terminal_is_refused_by_the_real_owner(make_rig):
    rig = make_rig()
    with rig.client() as client:
        post(client, 1)
        rig.state.attempted.clear()          # prove the REAL OWNER, not client memory, refuses
        with denied("ALREADY_DISPATCHED"):
            post(client, 1)
    assert len(rig.http.bodies) == 1
    assert rig.sendable_kinds().count("inference_begin") == 2
    status = rig.status()
    assert status["reserved_nanodollars"] == QUOTE and status["reserved_sends"] == 1


@pytest.mark.parametrize("client_memory", [True, False])
def test_t02_racing_begins_for_one_key_send_at_most_once(make_rig, client_memory):
    rig = make_rig()
    if not client_memory:
        rig.state.attempted = NeverSet()
    outcomes, barrier = [], threading.Barrier(4)

    def worker():
        with rig.client() as client:
            barrier.wait()
            try:
                post(client, 7)
                outcomes.append("sent")
            except EgressDispatchDenied as error:
                outcomes.append(error.code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert outcomes.count("sent") == 1 and len(outcomes) == 4, outcomes
    assert len(rig.http.bodies) == 1
    assert rig.status()["reserved_nanodollars"] == QUOTE and rig.status()["settled_sends"] == 1


# --------------------------------------------------------------------------
# T03 stale lease (real restart / replay / expiry)
# --------------------------------------------------------------------------

def _reserve_begin(rig, call_ref, body=b"x"):
    digest = ce.request_digest(body)
    key = ce.derive_attempt_key(call_ref)
    reserved = rig.owner.reserve(
        session_ref="sess-1", attempt_key=key, software_generation=rig.generation, route_id=ce.ROUTE_ID,
        model=MODEL, api_mode=ce.API_MODE, request_digest=digest, max_input_tokens=len(body), max_output_tokens=64)
    begun = rig.owner.begin(reservation_ref=reserved["reservation_ref"], request_digest=digest)
    return reserved, begun, digest


def _settle_unknown(rig, lease_ref, mark="e"):
    return rig.owner.settle(lease_ref=lease_ref, outcome="unknown",
                            evidence_digest=hashlib.sha256(mark.encode()).hexdigest())


def test_t03_stale_leases_after_real_restart_replay_and_expiry(make_rig):
    rig = make_rig(send_timeout_ms=1500, enable=False)
    # replay: a consumed lease is stale and changes nothing
    _, begun_a, _ = _reserve_begin(rig, "call:a")
    assert _settle_unknown(rig, begun_a["lease_ref"])["settled"] is True
    after_settle = rig.fingerprint()
    with pytest.raises(ce.CampaignOwnerError) as caught:
        _settle_unknown(rig, begun_a["lease_ref"])
    assert caught.value.code == "STALE_LEASE" and rig.fingerprint() == after_settle
    # expired: `observed` after the lease window is stale; `unknown` is still recordable
    _, begun_b, _ = _reserve_begin(rig, "call:b")
    time.sleep(1.8)
    with pytest.raises(ce.CampaignOwnerError) as caught:
        rig.owner.settle(lease_ref=begun_b["lease_ref"], outcome="observed",
                         response_digest=hashlib.sha256(b"x").hexdigest(), input_tokens=1, output_tokens=1)
    assert caught.value.code == "STALE_LEASE"
    assert _settle_unknown(rig, begun_b["lease_ref"], "late")["settled"] is True
    # real daemon restart: the lease table was process-local
    _, begun_c, digest_c = _reserve_begin(rig, "call:c")
    charged = rig.status()["reserved_nanodollars"]
    assert charged == 3 * QUOTE
    rig.restart()
    for outcome in (
        dict(outcome="unknown", evidence_digest=hashlib.sha256(b"e").hexdigest()),
        dict(outcome="observed", response_digest=hashlib.sha256(b"x").hexdigest(), input_tokens=1, output_tokens=1),
    ):
        with pytest.raises(ce.CampaignOwnerError) as caught:
            rig.owner.settle(lease_ref=begun_c["lease_ref"], **outcome)
        assert caught.value.code == "STALE_LEASE"
    status = rig.status()
    assert status["reserved_nanodollars"] == charged, "stale settle never refunds or double-charges"
    assert status["unsettled_dispatches"] == 0 and status["unknown_sends"] == 3   # orphan quarantined by the restart
    assert rig.sent == 0


# --------------------------------------------------------------------------
# T04 wrong route (cheap cross-check against the real daemon)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("url,model", [
    ("http://other.test/v1/messages", MODEL),
    (BASE + "/v1/messages?beta=true", MODEL),
    (BASE + "/v1/messages/count_tokens", MODEL),
    (ENDPOINT, "claude-sonnet-5-5"),
    (ENDPOINT, "claude-haiku-5-5-20261129"),
])
def test_t04_wrong_route_or_model_denies_before_reserve(make_rig, url, model):
    rig = make_rig()
    before = rig.fingerprint()
    with rig.client("counting") as client, denied():
        post(client, 1, url=url, body=message_body(model=model))
    assert rig.sent == 0 and rig.sendable_kinds() == [] and rig.fingerprint() == before


def test_t04_daemon_rejects_wrong_route_generation_and_bounds_with_distinct_codes(make_rig):
    rig = make_rig(enable=False)
    before = rig.fingerprint()
    base = dict(session_ref="sess-1", attempt_key=ce.derive_attempt_key("call:r"),
                software_generation=rig.generation, route_id=ce.ROUTE_ID, model=MODEL, api_mode=ce.API_MODE,
                request_digest=ce.request_digest(b"x"), max_input_tokens=100, max_output_tokens=64)
    cases = {
        "WRONG_ROUTE": dict(model="claude-sonnet-5-5"),
        "STALE_GENERATION": dict(software_generation=rig.fx.hello["other_generation"]),
        "BOUNDS_EXCEEDED": dict(max_input_tokens=60_001),
    }
    for code, override in cases.items():
        with pytest.raises(ce.CampaignOwnerError) as caught:
            rig.owner.reserve(**{**base, **override})
        assert caught.value.code == code, (code, caught.value.code)
    with pytest.raises(ce.CampaignOwnerError) as caught:
        rig.owner.reserve(**{**base, "route_id": "other-route-v1"})
    assert caught.value.code == "WRONG_ROUTE"
    assert rig.fingerprint() == before and rig.status()["reserved_sends"] == 0


# --------------------------------------------------------------------------
# T06 no context / no funding
# --------------------------------------------------------------------------

def test_t06_daemon_started_without_context_is_owner_not_configured_zero_bytes(make_rig):
    rig = make_rig(context=False, enable=False)
    with pytest.raises(ce.CampaignEgressError, match="CAMPAIGN_OWNER_HANDSHAKE_FAILED:OWNER_NOT_CONFIGURED"):
        ce.enable_required_mode(rig.config)
    assert not ce.required(), "a failed handshake must leave the required flag unset"
    rig.adopt()
    with rig.client("counting") as client, denied("OWNER_NOT_CONFIGURED"):
        post(client, 1)
    assert rig.sent == 0
    assert rig.status()["reserved_sends"] == 0       # the (unserved) campaign bank is untouched


# --------------------------------------------------------------------------
# T07 exhaustion
# --------------------------------------------------------------------------

def test_t07_exhaustion_denies_the_next_send_and_leaves_the_bank_untouched(make_rig):
    rig = make_rig(max_sends=2)
    with rig.client() as client:
        assert post(client, 1).status_code == 200
        assert post(client, 2).status_code == 200
        before, status_before = rig.fingerprint(), rig.status()
        assert status_before["reserved_sends"] == 2 and status_before["reserved_nanodollars"] == 2 * QUOTE
        with denied("EXHAUSTED"):
            post(client, 3)
    assert len(rig.http.bodies) == 2, "the N+1th send must not reach the inner transport"
    assert rig.fingerprint() == before and rig.status() == status_before


# --------------------------------------------------------------------------
# T08 SDK retry / redirect: second physical send in one logical call
# --------------------------------------------------------------------------

def test_t08_retry_after_5xx_in_one_logical_call_is_denied_and_new_call_reserves_again(make_rig):
    rig = make_rig()
    rig.http.script.append((500, b'{"type":"error"}', {}))
    with rig.client() as client:
        assert post(client, 1).status_code == 500
        with denied("ALREADY_DISPATCHED"):
            post(client, 1)                            # SDK-style retry of the same logical call
        assert len(rig.http.bodies) == 1
        assert post(client, 2).status_code == 200       # a deliberate new logical call
    assert len(rig.http.bodies) == 2
    status = rig.status()
    assert status["reserved_sends"] == 2 and status["reserved_nanodollars"] == 2 * QUOTE
    assert rig.readback("ares-call:1", message_body())["state"] == "settled_unknown"     # 500 -> unknown, still charged


def test_t08_redirect_second_physical_send_is_denied(make_rig):
    rig = make_rig()
    rig.http.script.append((307, b"", {"Location": ENDPOINT}))
    with rig.client(follow_redirects=True) as client, denied("ALREADY_DISPATCHED"):
        post(client, 1)
    assert len(rig.http.bodies) == 1 and rig.status()["reserved_sends"] == 1


def test_t08_stream_then_create_fallback_is_a_second_send_and_denied(make_rig):
    rig = make_rig()
    with rig.client() as client:
        post(client, 5, body=message_body(stream=True))
        with denied("ALREADY_DISPATCHED"):
            post(client, 5, body=message_body(stream=False))
    assert len(rig.http.bodies) == 1


# --------------------------------------------------------------------------
# T09 one reserve per attempt, idempotent
# --------------------------------------------------------------------------

def test_t09_duplicate_reserve_is_idempotent_and_digest_mismatch_is_typed(make_rig):
    rig = make_rig(enable=False)
    key = ce.derive_attempt_key("call:dup")
    fields = dict(session_ref="sess-1", attempt_key=key, software_generation=rig.generation,
                  route_id=ce.ROUTE_ID, model=MODEL, api_mode=ce.API_MODE,
                  request_digest=ce.request_digest(b"one"), max_input_tokens=3, max_output_tokens=64)
    first = rig.owner.reserve(**fields)
    again = rig.owner.reserve(**fields)                        # lost-ack retry
    assert (first["record_state"], again["record_state"]) == ("reserved", "reserved_already")
    assert first["reservation_ref"] == again["reservation_ref"]
    assert rig.status()["reserved_sends"] == 1 and rig.status()["reserved_nanodollars"] == QUOTE
    with pytest.raises(ce.CampaignOwnerError) as caught:
        rig.owner.reserve(**{**fields, "request_digest": ce.request_digest(b"two")})
    assert caught.value.code == "REQUEST_MISMATCH"
    for n in range(3):                                          # N attempts -> N records
        rig.owner.reserve(**{**fields, "attempt_key": ce.derive_attempt_key("call:n%d" % n)})
    assert rig.status()["reserved_sends"] == 4


# --------------------------------------------------------------------------
# T10 single immutable settlement
# --------------------------------------------------------------------------

def test_t10_settlement_is_single_and_immutable_and_overbound_usage_is_typed(make_rig):
    rig = make_rig(enable=False)
    _, begun, digest = _reserve_begin(rig, "call:s")
    lease = begun["lease_ref"]
    with pytest.raises(ce.CampaignOwnerError) as caught:          # over-bound observed usage cannot settle
        rig.owner.settle(lease_ref=lease, outcome="observed",
                         response_digest=hashlib.sha256(b"x").hexdigest(), input_tokens=60_001, output_tokens=1)
    assert caught.value.code == "BOUNDS_EXCEEDED"
    assert rig.owner.readback(session_ref="sess-1", attempt_key=ce.derive_attempt_key("call:s"),
                              request_digest=digest)["state"] == "dispatched_unsettled"
    assert _settle_unknown(rig, lease)["charged_nanodollars"] == QUOTE
    for retry in (
        lambda: _settle_unknown(rig, lease),                       # identical re-settle
        lambda: _settle_unknown(rig, lease, "different"),          # different evidence
        lambda: rig.owner.settle(lease_ref=lease, outcome="observed",
                                 response_digest=hashlib.sha256(b"x").hexdigest(), input_tokens=1, output_tokens=1),
    ):
        before = rig.fingerprint()
        with pytest.raises(ce.CampaignOwnerError) as caught:
            retry()
        assert caught.value.code in {"STALE_LEASE", "SETTLEMENT_CONFLICT"}
        assert rig.fingerprint() == before
    assert rig.owner.readback(session_ref="sess-1", attempt_key=ce.derive_attempt_key("call:s"),
                              request_digest=digest)["state"] == "settled_unknown"
    status = rig.status()
    assert (status["unknown_sends"], status["settled_sends"], status["reserved_nanodollars"]) == (1, 0, QUOTE)


def test_t10_overbound_usage_in_a_provider_reply_is_recorded_unknown_and_fully_charged(make_rig):
    rig = make_rig()
    rig.http.script.append((200, message_reply(input_tokens=10**6), {}))
    with rig.client() as client:
        assert post(client, 1).status_code == 200
    assert rig.readback("ares-call:1", message_body()) == {"state": "settled_unknown", "charged_nanodollars": QUOTE}
    assert rig.status()["reserved_nanodollars"] == QUOTE


# --------------------------------------------------------------------------
# T11 crash between begin and settle
# --------------------------------------------------------------------------

def test_t11_kill_between_begin_and_settle_quarantines_one_unknown_and_stays_charged(make_rig):
    rig = make_rig()
    body = message_body()
    request = httpx.Request("POST", ENDPOINT, content=body, headers=HEADERS)
    basis = make_basis(11)
    ticket = rig.state.admit(request, body, None, basis)           # reserve + begin on the REAL daemon, no send yet
    assert rig.readback("ares-call:11", body)["state"] == "dispatched_unsettled"
    assert rig.status()["unsettled_dispatches"] == 1
    rig.restart()                                                   # SIGKILL, then a fresh process
    assert rig.readback("ares-call:11", body) == {"state": "settled_unknown", "charged_nanodollars": QUOTE}
    status = rig.status()
    assert (status["unknown_sends"], status["unsettled_dispatches"]) == (1, 0)
    assert status["reserved_nanodollars"] == QUOTE and status["reserved_sends"] == 1
    # the pre-crash ticket cannot settle (process-local lease table is gone) ...
    with pytest.raises(EgressOutcomeUnrecorded):
        ticket.settle(outcome="ok", response={"response_complete": True, "http_status": 200,
                                              "response_digest": "sha256:" + "a" * 64})
    assert rig.status()["reserved_nanodollars"] == QUOTE
    # ... and the attempt can never be begun again, even from a fresh client with no memory
    fresh = ce._RequiredState(rig.config)
    with denied("ALREADY_DISPATCHED"):
        fresh.admit(request, body, None, basis)
    assert rig.sent == 0 and rig.status()["reserved_nanodollars"] == QUOTE


# --------------------------------------------------------------------------
# T15 owner absent / garbage
# --------------------------------------------------------------------------

class Rogue:
    """A hostile/foreign owner on a UDS: replies with whatever the case dictates."""

    def __init__(self, reply):
        self.dir = tempfile.mkdtemp(prefix="s6rogue-", dir="/tmp")
        self.path = os.path.join(self.dir, "o.sock")
        self.reply = reply
        self.connections = 0
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        os.chmod(self.path, 0o600)
        self.listener.listen(16)
        self.listener.settimeout(0.1)
        self.stop = False
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stop:
            try:
                conn, _ = self.listener.accept()
            except (TimeoutError, OSError):
                continue
            self.connections += 1
            try:
                conn.settimeout(2)
                size = struct.unpack(">I", conn.recv(4))[0]
                raw = b""
                while len(raw) < size:
                    raw += conn.recv(size - len(raw))
                out = self.reply(json.loads(raw))
                if out is not None:
                    conn.sendall(struct.pack(">I", len(out)) + out)
            except (OSError, ValueError, struct.error):
                pass
            finally:
                conn.close()

    def close(self):
        self.stop = True
        self.thread.join(2)
        self.listener.close()


def _frame(value) -> bytes:
    return json.dumps(value).encode()


ROGUE_CASES = {
    "garbage": lambda req: b"definitely not json",
    "wrong_shape": lambda req: _frame({"request_id": req["request_id"], "ok": True}),
    "old_daemon_runtime_error": lambda req: _frame(
        {"request_id": req["request_id"], "error": {"code": "runtime_error", "message": "unknown request kind"}}),
    "missing_contract": lambda req: _frame(
        {"request_id": req["request_id"], "state": "absent", "charged_nanodollars": 0}),
    "closes_immediately": lambda req: None,
    # right key set, wrong `contract` tag (a different verb's reply replayed)
    "wrong_contract": lambda req: _frame(
        {"request_id": req["request_id"], "contract": ce.CONTRACTS["inference_reserve"],
         "state": "absent", "charged_nanodollars": 0}),
}


@pytest.mark.parametrize("case", sorted(ROGUE_CASES))
def test_t15_garbage_or_foreign_owner_denies_with_zero_bytes(make_rig, case):
    rig = make_rig(enable=False)
    rogue = Rogue(ROGUE_CASES[case])
    try:
        config = ce.CampaignEgressConfig(
            socket_path=rogue.path, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
            software_generation=rig.generation, endpoint=ENDPOINT, timeout_seconds=3)
        with pytest.raises(ce.CampaignEgressError):                 # the handshake refuses it ...
            ce.enable_required_mode(config)
        rig.adopt(config)                                           # ... and even if required mode were forced
        with rig.client("counting") as client, pytest.raises(EgressDispatchDenied):
            post(client, 1)
        assert rig.sent == 0
    finally:
        rogue.close()


def test_t15_owner_socket_absent_or_not_a_socket_or_daemon_killed_denies_with_zero_bytes(make_rig, tmp_path):
    rig = make_rig()
    rig.fx.call("kill", campaign=rig.campaign)                    # real daemon dies; its stale socket path remains
    with rig.client("counting") as client, denied("OWNER_UNAVAILABLE"):
        post(client, 1)
    plain = tmp_path / "plain-file"
    plain.write_text("x")
    for path in (str(tmp_path / "absent.sock"), str(plain)):
        config = ce.CampaignEgressConfig(
            socket_path=path, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
            software_generation=rig.generation, endpoint=ENDPOINT)
        rig.adopt(config)
        with rig.client("counting") as client, denied("OWNER_UNAVAILABLE"):
            post(client, 2)
    assert rig.sent == 0


def test_t15_retries_only_on_the_exact_typed_capacity_denial(make_rig):
    rig = make_rig(enable=False)
    capacity = Rogue(lambda req: _frame(ce.CAPACITY_DENIAL))
    other = Rogue(lambda req: _frame({**ce.CAPACITY_DENIAL, "error": "daemon is on fire"}))
    try:
        for rogue, retried in ((capacity, True), (other, False)):
            client = ce._OwnerClient(ce.CampaignEgressConfig(
                socket_path=rogue.path, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
                software_generation=rig.generation, endpoint=ENDPOINT, timeout_seconds=0.4))
            with pytest.raises(ce.CampaignOwnerError):
                client.readback(session_ref="s", attempt_key="0" * 64, request_digest="0" * 64)
            assert (rogue.connections > 1) is retried, (retried, rogue.connections)
    finally:
        capacity.close()
        other.close()
    # a real single-slot daemon is reached reliably with back-to-back calls
    for n in range(60):
        assert rig.owner.readback(session_ref="s", attempt_key="%064x" % n, request_digest="0" * 64)["state"] == "absent"


# --------------------------------------------------------------------------
# T16 lease binding / substitution
# --------------------------------------------------------------------------

def test_t16_lease_from_attempt_a_cannot_authorize_request_b(make_rig):
    rig = make_rig()
    body_a, body_b = message_body(), message_body(max_tokens=65)
    request_a = httpx.Request("POST", ENDPOINT, content=body_a, headers=HEADERS)
    ticket_a = rig.state.admit(request_a, body_a, None, make_basis(1))        # real lease for A
    # A's genuine begin reply, captured from the real IPC frames
    stale = json.loads(next(raw for payload, raw in rig.frames if b"inference_begin" in payload))
    stale.pop("request_id")
    stale.pop("contract")
    real_begin = ce._OwnerClient.begin

    def substituting_begin(owner, **fields):
        real_begin(owner, **fields)          # B is begun for real (charged) ...
        return stale                          # ... but A's lease is handed back

    rig.monkeypatch.setattr(ce._OwnerClient, "begin", substituting_begin)
    with rig.client("counting") as client, denied("LEASE_BINDING_MISMATCH"):
        post(client, 2, body=body_b)
    assert rig.sent == 0 and ticket_a is not None
    # B was begun for real and is charged; the client had no valid lease for B so it could not settle B's own
    # lease (it settled the lease it was handed). B therefore stays an orphan until the owner's startup recovery
    # quarantines it - never a second send, never a refund.
    assert rig.readback("ares-call:2", body_b) == {"state": "dispatched_unsettled", "charged_nanodollars": QUOTE}
    status = rig.status()
    assert status["reserved_sends"] == 2 and status["reserved_nanodollars"] == 2 * QUOTE
    rig.restart()
    assert rig.readback("ares-call:2", body_b) == {"state": "settled_unknown", "charged_nanodollars": QUOTE}
    assert rig.status()["reserved_nanodollars"] == 2 * QUOTE and rig.sent == 0


def test_t16_begin_binds_the_request_digest_and_session_generation_are_checked(make_rig):
    rig = make_rig(enable=False)
    body = b"abc"
    digest = ce.request_digest(body)
    key = ce.derive_attempt_key("call:bind")
    reserved = rig.owner.reserve(
        session_ref="sess-1", attempt_key=key, software_generation=rig.generation, route_id=ce.ROUTE_ID,
        model=MODEL, api_mode=ce.API_MODE, request_digest=digest, max_input_tokens=3, max_output_tokens=64)
    before = rig.fingerprint()
    with pytest.raises(ce.CampaignOwnerError) as caught:           # body mutated by one byte
        rig.owner.begin(reservation_ref=reserved["reservation_ref"], request_digest=ce.request_digest(b"abd"))
    assert caught.value.code == "REQUEST_MISMATCH" and rig.fingerprint() == before
    with pytest.raises(ce.CampaignOwnerError) as caught:           # lease table does not know this ref
        rig.owner.begin(reservation_ref="res:" + "0" * 64, request_digest=digest)
    assert caught.value.code == "STALE_LEASE"
    begun = rig.owner.begin(reservation_ref=reserved["reservation_ref"], request_digest=digest)
    assert begun["binds"] == {"reservation_ref": reserved["reservation_ref"], "request_digest": digest,
                              "route_id": ce.ROUTE_ID, "model": MODEL, "software_generation": rig.generation,
                              "session_ref": "sess-1"}
    lease = begun["lease"]
    assert lease["request_bytes_limit"] == 60_000 and lease["output_tokens_limit"] == 4096
    assert lease["expires_at_unix_ms"] > int(time.time() * 1000) - 1000


# --------------------------------------------------------------------------
# T17 caller-minted identity
# --------------------------------------------------------------------------

def test_t17_a_caller_supplied_permit_id_or_extra_member_is_malformed(make_rig):
    rig = make_rig(enable=False)
    before = rig.fingerprint()
    fields = dict(session_ref="sess-1", attempt_key=ce.derive_attempt_key("call:p"),
                  software_generation=rig.generation, route_id=ce.ROUTE_ID, model=MODEL, api_mode=ce.API_MODE,
                  request_digest=ce.request_digest(b"x"), max_input_tokens=1, max_output_tokens=1)
    for extra in ({"permit_id": "permit:1"}, {"free_form": "x"}):
        # The closed decoder refuses the whole frame: the daemon closes without any reply (no oracle).
        with pytest.raises(ce.CampaignOwnerError) as caught:
            rig.owner.call("inference_reserve", {**fields, **extra})
        assert caught.value.code == "OWNER_ACK_UNKNOWN"
    assert rig.fingerprint() == before and rig.status()["reserved_sends"] == 0
    # a value the daemon decodes but screens (credential-shaped ref) is a typed `malformed`, never echoed
    with pytest.raises(ce.CampaignOwnerError) as caught:
        rig.owner.call("inference_reserve", {**fields, "session_ref": "Bearer-abcdef-TOKEN"})
    assert caught.value.code == "MALFORMED"
    assert rig.fingerprint() == before


# --------------------------------------------------------------------------
# T18 credential non-leak
# --------------------------------------------------------------------------

def test_t18_sentinel_authorization_never_reaches_ipc_stderr_or_bank_files(make_rig):
    rig = make_rig()
    with rig.client() as client:
        assert post(client, 1).status_code == 200
        with rig.client("counting") as refused, denied():            # a denied send too
            post(refused, 2, body=message_body(service_tier="auto"))
    sent_headers = rig.http.headers[0]
    assert SENTINEL in sent_headers["authorization"] and SENTINEL in sent_headers["x-api-key"]   # non-vacuous
    assert rig.frames and all(raw is not None for _, raw in rig.frames)
    for payload, raw in rig.frames:                                    # every IPC frame, request and reply
        for blob in (payload, raw):
            assert SENTINEL.encode() not in blob and b"Bearer" not in blob and b"authorization" not in blob.lower()
    stderr = rig.fx.call("stderr", campaign=rig.campaign)["stderr"]
    assert SENTINEL not in stderr and "Bearer" not in stderr
    scan = rig.fx.call("bank_contains", campaign=rig.campaign, needle=SENTINEL)
    assert scan["scanned"] > 3 and scan["hits"] == []
    assert rig.fx.call("bank_contains", campaign=rig.campaign, needle="Bearer")["hits"] == []
    # the fixture's scan is not vacuous: a string that IS in the bank is found
    assert rig.fx.call("bank_contains", campaign=rig.campaign, needle="anthropic_messages")["hits"] != []


# --------------------------------------------------------------------------
# T20 refused body features deny before reserve
# --------------------------------------------------------------------------

CACHE = {"type": "ephemeral"}
BAD_BODIES = {
    "cache_control_system": message_body(system=[{"type": "text", "text": "s", "cache_control": CACHE}]),
    "cache_control_tool": message_body(tools=[{"name": "t", "input_schema": {}, "cache_control": CACHE}]),
    "service_tier": message_body(service_tier="auto"),
    "inference_geo": message_body(inference_geo="us"),
    "speed_fast": message_body(speed="fast"),
    "batch_requests": json.dumps({"requests": [{"custom_id": "a", "params": {}}]}).encode(),
    "thinking_enabled": message_body(thinking={"type": "enabled", "budget_tokens": 1024}),
    "unknown_key": message_body(metadata_extra=1),
    "mcp_servers": message_body(mcp_servers=[]),
    "max_tokens_over_output": message_body(max_tokens=4097),
    "oversize": message_body(system="x" * 60_000),
    "server_tool": message_body(tools=[{"type": "web_search_20250305", "name": "web_search"}]),
    "remote_image": json.dumps({"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "url", "url": "http://x.test/a.png"}}]}]}).encode(),
}


@pytest.mark.parametrize("name", sorted(BAD_BODIES))
def test_t20_refused_body_feature_denies_before_reserve_and_bank_is_unchanged(make_rig, name):
    rig = make_rig()
    before, status = rig.fingerprint(), rig.status()
    with rig.client("counting") as client, pytest.raises(EgressDispatchDenied):
        post(client, 1, body=BAD_BODIES[name])
    assert rig.sent == 0 and rig.sendable_kinds() == []
    assert rig.fingerprint() == before and rig.status() == status


def test_t20_price_changing_beta_denies_before_reserve(make_rig):
    rig = make_rig()
    before = rig.fingerprint()
    with rig.client("counting") as client, denied("BETA_NOT_ALLOWED"):
        post(client, 1, headers={**HEADERS, "anthropic-beta": "context-1m-2025-08-07"})
    assert rig.sent == 0 and rig.sendable_kinds() == [] and rig.fingerprint() == before


# --------------------------------------------------------------------------
# Static wire facts that bind the two repositories together
# --------------------------------------------------------------------------

def test_wire_contract_tags_and_closed_shapes_match_the_real_daemon(make_rig):
    rig = make_rig(enable=False)
    reply = json.loads(rig.frames[-1][1]) if rig.frames else None
    assert reply is None                                           # nothing sent yet
    rig.owner.readback(session_ref="s", attempt_key="0" * 64, request_digest="0" * 64)
    raw = json.loads(rig.frames[-1][1])
    assert set(raw) == {"request_id", "contract", "state", "charged_nanodollars"}
    assert raw["contract"] == ce.CONTRACTS["inference_readback"]
    assert stat.S_ISSOCK(os.stat(rig.socket).st_mode)


@pytest.mark.parametrize("code", ["owner_error", "bounds_exceeded", "stale_generation", "owner_not_configured"])
def test_t15_every_closed_daemon_denial_code_is_a_typed_denial(make_rig, code):
    """Each denial code the real daemon can emit is known to the client (not 'reply invalid')."""
    rig = make_rig(enable=False)
    rogue = Rogue(lambda req: _frame({"request_id": req["request_id"], "error": {"code": code, "message": "x"}}))
    try:
        config = ce.CampaignEgressConfig(
            socket_path=rogue.path, model=MODEL, max_input_bytes=60_000, max_output_tokens=4096,
            software_generation=rig.generation, endpoint=ENDPOINT, timeout_seconds=3)
        with pytest.raises(ce.CampaignEgressError, match="HANDSHAKE_FAILED:" + code.upper() + "$"):
            ce.enable_required_mode(config)
    finally:
        rogue.close()


def test_daemon_denial_codes_in_the_rust_source_are_all_known_to_the_client():
    """The client's closed code list must cover the daemon's closed denial enum (cross-repo drift guard)."""
    ra = os.environ.get("RA_S6_RA_REPO")
    if not ra:
        pytest.skip("RA_S6_RA_REPO not set")
    text = (Path(ra) / "crates/recursive-agent-runner/src/campaign_inference_service.rs").read_text()
    codes = set(__import__("re").findall(r'Self::\w+ => "([a-z_]+)",', text.split("pub fn code(self)")[1].split("}")[0]))
    assert codes and codes <= ce.WIRE_ERROR_CODES, codes - ce.WIRE_ERROR_CODES


@pytest.mark.parametrize("ref", ["call@x", "call+x", "call=x", "a" * 129])
def test_t01_a_ref_the_owner_would_call_malformed_is_refused_before_any_frame(make_rig, ref):
    """The client's ref alphabet/bound equals the owner's, so a ref cannot reach the daemon only to be malformed."""
    rig = make_rig()
    frames_before = len(rig.frames)
    token = pd._call.set({"materialization": {"context": {"session_ref": "s", "call_ref": ref}},
                          "execution_id": None, "qualification_error": None})
    try:
        with rig.client("counting") as client, denied("NO_ATTEMPT_IDENTITY"):
            client.post(ENDPOINT, content=message_body(), headers=HEADERS)
    finally:
        pd._call.reset(token)
    assert rig.sent == 0 and len(rig.frames) == frames_before


def test_t15_a_failed_send_still_reads_a_typed_capacity_denial_and_retries(make_rig):
    """Daemon at capacity closes before it reads us: our write may break, its typed reply must still be read."""
    rig = make_rig(enable=False)
    reply = json.dumps(ce.CAPACITY_DENIAL).encode()
    good = json.dumps({"request_id": "x"}).encode()

    class Broken:
        def __init__(self, frame):
            self.data = struct.pack(">I", len(frame)) + frame

        def sendall(self, _):
            raise BrokenPipeError("peer closed before reading")

        def recv(self, n):
            chunk, self.data = self.data[:n], self.data[n:]
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    streams = [Broken(reply), Broken(good)]
    owner = ce._OwnerClient(rig.config)
    rig.monkeypatch.setattr(owner, "_connect", lambda: streams.pop(0))
    assert owner._exchange(b"{}") == reply          # capacity reply is readable although the write broke
    assert owner._exchange(b"{}") == good
