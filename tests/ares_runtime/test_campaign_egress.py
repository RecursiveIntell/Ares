"""P6/S4: mandatory campaign egress owner. Fully offline.

Nothing here contacts an external host: the "provider" is an HTTP/1.1 server on
127.0.0.1 (``.test`` host in every URL, mapped to loopback by a test-only
resolver), the owner is an in-process fake daemon on an AF_UNIX socket speaking
the real IPC framing, and the transport under test is the real ``_SyncTransport``
/ ``_AsyncTransport`` with the real leased ``bounded_transport``. Denial tests
put a counting inner transport beneath the wrapper instead.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import copy
import json
import logging
import struct
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ares_runtime import campaign_egress as ce
from ares_runtime import physical_dispatch as pd
from ares_runtime.physical_dispatch import _AsyncTransport, _SyncTransport, capture_physical_dispatch
from hermes_cli import middleware
from hermes_cli.middleware import EgressDispatchDenied, EgressOutcomeUnrecorded
from tests.ares_runtime.test_campaign_egress_fakes import (
    _DROP, BASE, ENDPOINT, GENERATION, fake_resolve, MODEL, SENTINEL, FakeDaemon, UdsServer, make_basis,
    message_body, message_reply,
)

HEADERS = {
    "authorization": "Bearer " + SENTINEL,
    "x-api-key": SENTINEL,
    "anthropic-beta": "claude-code-20250219,oauth-2025-04-20",
    "content-type": "application/json",
}
SSE = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","type":"message",'
    b'"role":"assistant","model":"x","content":[],"usage":{"input_tokens":11,"output_tokens":1}}}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
    b'"usage":{"output_tokens":7}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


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


class NeverSet(set):
    def __contains__(self, item):
        return False

    def add(self, item):
        pass


class Rig:
    def __init__(self, monkeypatch):
        self.daemon, self.http = FakeDaemon(), UdsServer()
        self.config = ce.CampaignEgressConfig(
            socket_path=self.daemon.path, model=MODEL, max_input_bytes=60_000,
            max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
        self.state = ce._RequiredState(self.config)
        monkeypatch.setattr(ce, "_STATE", self.state)
        monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
        monkeypatch.setattr("ares_runtime.bounded_dns.resolve", fake_resolve)
        self.counting = Counting()

    def client(self, kind="net", **kw):
        inner = httpx.HTTPTransport() if kind == "net" else self.counting
        return httpx.Client(transport=_SyncTransport(inner), trust_env=False, **kw)

    def close(self):
        assert self.daemon.malformed == 0, "client sent a non-closed IPC request"
        self.daemon.close()
        self.http.close()

    @property
    def sent(self):
        return len(self.http.bodies) + self.counting.count

    def owner_traffic(self):
        return self.daemon.sendable_frames()


@pytest.fixture
def rig(monkeypatch):
    value = Rig(monkeypatch)
    yield value
    value.close()


def post(client, n, body=None, url=ENDPOINT, method="POST", headers=None, basis=True):
    token = pd._call.set(make_basis(n) if basis else None)
    try:
        return client.request(method, url, content=message_body() if body is None else body,
                              headers=HEADERS if headers is None else headers)
    finally:
        pd._call.reset(token)


def denied(code=None):
    return pytest.raises(EgressDispatchDenied, match=("CAMPAIGN_" + code) if code else None)


# --------------------------------------------------------------------------
# positive path and framing
# --------------------------------------------------------------------------

def test_leased_send_reserve_begin_send_settle_once_and_framing(rig):
    from ares_runtime.collaboration import DaemonPermitReceiptAdapter as Adapter

    assert (ce.REQUEST_SCHEMA, ce.PROTOCOL_VERSION) == (Adapter.REQUEST_SCHEMA, Adapter.PROTOCOL_VERSION)
    with rig.client() as client:
        response = post(client, 1)
    assert response.status_code == 200 and len(rig.http.bodies) == 1
    assert rig.http.bodies[0] == message_body()
    kinds = [r["kind"] for r in rig.owner_traffic()]
    assert kinds == ["inference_reserve", "inference_begin", "inference_settle"]
    reserve, begin, settle = rig.owner_traffic()
    assert set(reserve) == {"kind", "session_ref", "attempt_key", "software_generation", "route_id", "model",
                            "api_mode", "request_digest", "max_input_tokens", "max_output_tokens"}
    assert "permit_id" not in reserve and reserve["route_id"] == "anthropic-oauth-messages-v1"
    assert reserve["attempt_key"] == ce.derive_attempt_key("ares-call:1")
    assert reserve["request_digest"] == ce.request_digest(message_body())
    assert reserve["max_input_tokens"] == len(message_body()) and reserve["max_output_tokens"] == 64
    assert settle["outcome"] == "observed" and (settle["input_tokens"], settle["output_tokens"]) == (11, 7)
    assert len(settle["response_digest"]) == 64 and set(settle["response_digest"]) <= set("0123456789abcdef")
    assert settle["evidence_digest"] is None         # closed wire shape: all four nullable members present
    assert rig.daemon.charged == rig.daemon.quote   # one full reservation


def test_async_transport_leased_send_settles_once(rig):
    async def run():
        inner = httpx.AsyncHTTPTransport()
        async with httpx.AsyncClient(transport=_AsyncTransport(inner), trust_env=False) as client:
            token = pd._call.set(make_basis(1))
            try:
                return await client.post(ENDPOINT, content=message_body(), headers=HEADERS)
            finally:
                pd._call.reset(token)

    assert asyncio.run(run()).status_code == 200
    assert len(rig.http.bodies) == 1
    assert [r["kind"] for r in rig.owner_traffic()] == ["inference_reserve", "inference_begin", "inference_settle"]


def test_pinned_endpoint_matches_dispatch_route_resolution():
    from ares_runtime.dispatch_route import resolve_dispatch_route

    route = resolve_dispatch_route(message_body("claude-haiku-5-5"), route=ce.PINNED_ENDPOINT)
    assert route["provider_identity"] == ce.ANTHROPIC_PROVIDER_IDENTITY
    assert route["api_mode"] == ce.API_MODE and route["wire_protocol"] == ce.WIRE_PROTOCOL


def test_allowed_betas_equal_adapter_oauth_set():
    from agent import anthropic_adapter as adapter

    assert ce.ALLOWED_BETAS == set(adapter._COMMON_BETAS) | set(adapter._OAUTH_ONLY_BETAS)
    assert not ce.ALLOWED_BETAS & {adapter._CONTEXT_1M_BETA, adapter._FAST_MODE_BETA}


def test_real_oauth_client_request_shape_is_admitted_offline(monkeypatch):
    """Build Ares' real OAuth client; capture its request beneath the real transport."""
    from agent import anthropic_adapter as adapter

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "m", "type": "message", "role": "assistant", "model": MODEL,
                                         "content": [], "usage": {"input_tokens": 1, "output_tokens": 1}})

    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
    oauth_shaped = "sk-ant-oat01-" + "0" * 40           # fake, OAuth-shaped; never a real credential
    assert adapter._is_oauth_token(oauth_shaped)
    client = adapter.build_anthropic_client(oauth_shaped)
    wrapper = client._client._transport
    assert isinstance(wrapper, _SyncTransport)
    wrapper.inner = httpx.MockTransport(handler)
    client.messages.create(model=MODEL, max_tokens=16, messages=[{"role": "user", "content": "hi"}])
    assert len(seen) == 1                        # the mock was hit; nothing left the process
    request = seen[0]
    config = ce.CampaignEgressConfig(socket_path="/tmp/unused.sock", model=MODEL, max_input_bytes=60_000,
                                     max_output_tokens=4096, software_generation=GENERATION)
    assert str(request.url) == ce.PINNED_ENDPOINT and request.method == "POST"
    ce.check_route(request, request.content, config)      # recorded OAuth shape passes the allow-list
    ce.validate_body(request.content, config)
    assert oauth_shaped in request.headers["authorization"]
    assert set(request.headers["anthropic-beta"].split(",")) <= ce.ALLOWED_BETAS


# --------------------------------------------------------------------------
# T01 missing identity
# --------------------------------------------------------------------------

@pytest.mark.parametrize("basis", [
    None,
    {"materialization": None, "execution_id": None, "qualification_error": "SESSION_IDENTITY_UNAVAILABLE"},
    {"materialization": {"context": {"session_ref": "s"}}, "execution_id": None, "qualification_error": None},
    {"materialization": {"context": {"session_ref": "s", "call_ref": "Bearer abc"}}, "execution_id": None,
     "qualification_error": None},
])
def test_send_without_attempt_identity_denies(rig, basis):
    token = pd._call.set(basis)
    try:
        with rig.client("counting") as client, denied("NO_ATTEMPT_IDENTITY"):
            client.post(ENDPOINT, content=message_body(), headers=HEADERS)
    finally:
        pd._call.reset(token)
    assert rig.sent == 0 and rig.owner_traffic() == [] and rig.daemon.reservations == {}


# --------------------------------------------------------------------------
# T02 terminal / racing state
# --------------------------------------------------------------------------

def test_begin_after_terminal_denies_via_owner_alone(rig):
    with rig.client() as client:
        post(client, 1)
        rig.state.attempted.clear()       # prove the OWNER, not client memory, refuses
        with denied("ALREADY_DISPATCHED"):
            post(client, 1)
    assert len(rig.http.bodies) == 1
    assert [r["kind"] for r in rig.owner_traffic()].count("inference_begin") == 2
    assert rig.daemon.charged == rig.daemon.quote       # reserve was idempotent, no second charge


@pytest.mark.parametrize("client_memory", [True, False])
def test_racing_begins_for_one_key_send_exactly_once(rig, client_memory):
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
    [t.join(10) for t in threads]
    assert outcomes.count("sent") == 1 and len(outcomes) == 4
    assert len(rig.http.bodies) == 1
    assert [r["kind"] for r in rig.owner_traffic()].count("inference_settle") == 1
    assert rig.daemon.charged == rig.daemon.quote


# --------------------------------------------------------------------------
# T04 allow-list / wrong route
# --------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://other.test/v1/messages",
    BASE + "/v1/messages/count_tokens",
    BASE + "/v1/complete",
    BASE + "/v1/messages?beta=true",
    BASE + "/v1/messages?",
    "https://campaign.test/v1/messages",
    "http://campaign.test:8443/v1/messages",
    BASE + "/v1/chat/completions",
    BASE + "/v1/messages/batches",
    BASE + "/v1/models",
])
def test_wrong_route_denies_before_reserve(rig, url):
    with rig.client("counting") as client, denied():
        post(client, 1, url=url)
    assert rig.sent == 0 and rig.owner_traffic() == []


@pytest.mark.parametrize("method,url", [
    ("GET", BASE + "/v1/models"),
    ("GET", ENDPOINT),
    ("HEAD", BASE + "/v1/models/claude-haiku-5-5"),
    ("PUT", ENDPOINT),
    ("POST", BASE + "/v1/embeddings"),
    ("POST", BASE + "/v1/audio/speech"),
])
def test_noncompletion_exemptions_do_not_bypass_required_mode(rig, method, url):
    with rig.client("counting") as client, denied():
        post(client, 1, method=method, url=url, body=b"" if method in {"GET", "HEAD"} else None)
    assert rig.sent == 0 and rig.owner_traffic() == []


@pytest.mark.parametrize("model", [
    "claude-opus-4-1", "claude-sonnet-5-5", "claude-haiku-5-5-20261129", "claude-haiku-5", "CLAUDE-HAIKU-5-5",
    "claude-haiku-5-5 ", "",
])
def test_wrong_model_denies_before_reserve(rig, model):
    with rig.client("counting") as client, denied():
        post(client, 1, body=message_body(model=model))
    assert rig.sent == 0 and rig.owner_traffic() == []


def test_unqualified_wire_families_deny(rig):
    chat = json.dumps({"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "x"}]}).encode()
    with rig.client("counting") as client, denied():
        post(client, 1, body=chat, url=BASE + "/v1/chat/completions")
    assert rig.sent == 0 and rig.owner_traffic() == []


def test_bedrock_style_namespace_request_has_no_method_and_denies(rig):
    request = SimpleNamespace(content=message_body(), url=BASE + "/model/x/converse")
    with denied():
        pd._begin(request)
    assert rig.owner_traffic() == []


# --------------------------------------------------------------------------
# T20 body validator / priced features
# --------------------------------------------------------------------------

CACHE = {"type": "ephemeral"}
TEXT = [{"type": "text", "text": "hi"}]
BAD_BODIES = {
    "cache_control_system": message_body(system=[{"type": "text", "text": "s", "cache_control": CACHE}]),
    "cache_control_message": json.dumps({"model": MODEL, "max_tokens": 5, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "x", "cache_control": CACHE}]}]}).encode(),
    "cache_control_tool": message_body(tools=[{"name": "t", "input_schema": {}, "cache_control": CACHE}]),
    "cache_control_nested_deep": message_body(tools=[{"name": "t", "input_schema": {"a": [{"cache_control": CACHE}]}}]),
    "service_tier": message_body(service_tier="auto"),
    "service_tier_standard": message_body(service_tier="standard_only"),
    "inference_geo": message_body(inference_geo="us"),
    "speed_fast": message_body(speed="fast"),
    "batch_requests": json.dumps({"requests": [{"custom_id": "a", "params": {}}]}).encode(),
    "batch_marker_custom_id": message_body(custom_id="a"),
    "thinking_enabled": message_body(thinking={"type": "enabled", "budget_tokens": 1024}),
    "thinking_adaptive": message_body(thinking={"type": "adaptive"}),
    "thinking_junk": message_body(thinking={"type": "disabled", "budget_tokens": 5}),
    "output_config": message_body(output_config={"effort": "high"}),
    "unknown_key": message_body(metadata_extra=1),
    "mcp_servers": message_body(mcp_servers=[]),
    "max_tokens_zero": message_body(max_tokens=0),
    "max_tokens_negative": message_body(max_tokens=-1),
    "max_tokens_over_output": message_body(max_tokens=4097),
    "max_tokens_bool": message_body(max_tokens=True),
    "max_tokens_string": message_body(max_tokens="64"),
    "max_tokens_missing": json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}]}).encode(),
    "oversize": message_body(system="x" * 60_000),
    "duplicate_keys": b'{"model":"%s","model":"%s","max_tokens":5,"messages":[{"role":"user","content":"x"}]}' % (
        MODEL.encode(), MODEL.encode()),
    "not_json": b"definitely not json",
    "not_object": b"[1,2,3]",
    "empty_messages": message_body(messages=[]),
    "remote_image": json.dumps({"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": [
        {"type": "image", "source": {"type": "url", "url": "http://x.test/a.png"}}]}]}).encode(),
    "document_block": json.dumps({"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": [
        {"type": "document", "source": {"type": "base64", "data": "AA==", "media_type": "application/pdf"}}]}]}).encode(),
    "server_tool": message_body(tools=[{"type": "web_search_20250305", "name": "web_search"}]),
}


EXPECTED_CODE = {   # default FEATURE_REFUSED
    "max_tokens_zero": "MAX_TOKENS_REFUSED", "max_tokens_negative": "MAX_TOKENS_REFUSED",
    "max_tokens_over_output": "MAX_TOKENS_REFUSED", "max_tokens_bool": "MAX_TOKENS_REFUSED",
    "max_tokens_string": "MAX_TOKENS_REFUSED", "max_tokens_missing": "MAX_TOKENS_REFUSED",
    "oversize": "BODY_TOO_LARGE", "duplicate_keys": "ROUTE_NOT_ALLOWED", "not_json": "ROUTE_NOT_ALLOWED",
    "not_object": "ROUTE_NOT_ALLOWED", "empty_messages": "BODY_INVALID", "batch_requests": "ROUTE_NOT_ALLOWED",
    "thinking_enabled": "THINKING_ENABLED", "thinking_adaptive": "THINKING_ENABLED", "thinking_junk": "THINKING_ENABLED",
    "unknown_key": "UNKNOWN_TOP_LEVEL_KEY", "remote_image": "BLOCK_UNBOUNDED", "document_block": "BLOCK_UNBOUNDED",
}


@pytest.mark.parametrize("name", sorted(BAD_BODIES))
def test_priced_or_unbounded_body_features_deny_before_reserve(rig, name):
    body = BAD_BODIES[name]
    if name == "oversize":
        body = message_body(system="x" * 60_000)
        assert len(body) > rig.config.max_input_bytes
    with rig.client("counting") as client, pytest.raises(EgressDispatchDenied) as caught:
        post(client, 1, body=body)
    assert caught.value.code == "CAMPAIGN_" + EXPECTED_CODE.get(name, "FEATURE_REFUSED")
    assert rig.sent == 0 and rig.owner_traffic() == [] and rig.daemon.charged == 0


@pytest.mark.parametrize("beta", [
    "context-1m-2025-08-07", "fast-mode-2026-02-01", "some-unknown-beta-2030-01-01",
    "oauth-2025-04-20,context-1m-2025-08-07", "oauth-2025-04-20,", ",oauth-2025-04-20", "prompt-caching-2024-07-31",
])
def test_price_changing_betas_deny_before_reserve(rig, beta):
    with rig.client("counting") as client, denied("BETA_NOT_ALLOWED"):
        post(client, 1, headers={**HEADERS, "anthropic-beta": beta})
    assert rig.sent == 0 and rig.owner_traffic() == []


def test_valid_feature_set_is_admitted_positive_control(rig):
    body = message_body(system=TEXT, tools=[{"name": "t", "description": "d", "input_schema": {"type": "object"}}],
                        thinking={"type": "disabled"}, stream=False, temperature=0)
    with rig.client() as client:
        assert post(client, 1, body=body).status_code == 200
    assert len(rig.http.bodies) == 1


# --------------------------------------------------------------------------
# T08 retry / fallback / redirect
# --------------------------------------------------------------------------

def test_second_send_in_one_logical_call_denies_and_new_call_reserves_again(rig):
    rig.http.script.append((500, b'{"type":"error"}', {}))
    with rig.client() as client:
        assert post(client, 1).status_code == 500
        with denied("ALREADY_DISPATCHED"):
            post(client, 1)                      # forced-5xx retry, same logical call
        assert len(rig.http.bodies) == 1
        assert post(client, 2).status_code == 200  # deliberate new logical call
    assert len(rig.http.bodies) == 2
    assert rig.daemon.charged == 2 * rig.daemon.quote
    assert len({r["attempt_key"] for r in rig.owner_traffic() if r["kind"] == "inference_reserve"}) == 2


def test_redirect_in_one_logical_call_denies_second_send(rig):
    rig.http.script.append((307, b"", {"Location": ENDPOINT}))
    with rig.client(follow_redirects=True) as client, denied("ALREADY_DISPATCHED"):
        post(client, 1)
    assert len(rig.http.bodies) == 1


def test_real_sdk_retry_cannot_absorb_the_denial(rig):
    import anthropic

    rig.http.script.append((529, b'{"type":"error","error":{"type":"overloaded_error","message":"x"}}', {}))
    http_client = httpx.Client(transport=httpx.HTTPTransport(), trust_env=False)
    sdk = pd.bind_inference_client(anthropic.Anthropic(
        auth_token=SENTINEL, base_url=BASE, max_retries=3, http_client=http_client))
    token = pd._call.set(make_basis(1))
    try:
        with sdk, pytest.raises(EgressDispatchDenied, match="CAMPAIGN_ALREADY_DISPATCHED"):
            sdk.messages.create(model=MODEL, max_tokens=16, messages=[{"role": "user", "content": "hi"}])
    finally:
        pd._call.reset(token)
    assert len(rig.http.bodies) == 1 and rig.daemon.charged == rig.daemon.quote


def test_stream_then_create_fallback_is_a_second_physical_send(rig):
    with rig.client() as client:
        post(client, 5, body=message_body(stream=True))
        with denied("ALREADY_DISPATCHED"):
            post(client, 5, body=message_body(stream=False))
    assert len(rig.http.bodies) == 1


# --------------------------------------------------------------------------
# T15 owner absent / lease absent / observe-only
# --------------------------------------------------------------------------

def test_owner_socket_absent_denies_with_zero_bytes(rig):
    rig.daemon.kill_socket()
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


def test_owner_socket_not_a_socket_or_wrong_mode_denies(rig, tmp_path):
    regular = tmp_path / "plain"
    regular.write_text("x", encoding="utf-8")
    rig.state.client._path = str(regular)
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


@pytest.mark.parametrize("garbage", [b"not json at all", b"[]", b'{"request_id": 5}', b'{"a":1,"a":2}',
                                     b"\xff\xfe", b'{"x": NaN}', b""])
def test_garbage_reply_denies_with_zero_bytes(rig, garbage):
    rig.daemon.mutate_reply = lambda kind, reply: garbage
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


def test_oversized_and_truncated_frames_deny(rig):
    rig.daemon.mutate_reply = lambda kind, reply: b"{" + b" " * (ce.MAX_FRAME_BYTES + 1) + b"}"
    with rig.client("counting") as client, denied():
        post(client, 1)
    rig.daemon.mutate_reply = lambda kind, reply: None        # peer hangs up without a reply
    with rig.client("counting") as client, denied():
        post(client, 2)
    assert rig.sent == 0


@pytest.mark.parametrize("kind,key", [
    ("inference_reserve", "reservation_ref"), ("inference_reserve", "record_state"),
    ("inference_reserve", "quote_nanodollars"), ("inference_begin", "lease"), ("inference_begin", "lease_ref"),
    ("inference_begin", "binds"),
])
def test_reply_with_missing_key_denies(rig, kind, key):
    def mutate(k, reply):
        if k == kind:
            reply.pop(key)
        return reply

    rig.daemon.mutate_reply = mutate
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


@pytest.mark.parametrize("kind", ["inference_reserve", "inference_begin"])
def test_reply_with_extra_key_denies(rig, kind):
    rig.daemon.mutate_reply = lambda k, reply: {**reply, "extra": 1} if k == kind else reply
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


def test_reply_request_id_mismatch_and_bad_types_deny(rig):
    rig.daemon.mutate_reply = lambda k, reply: {**reply, "request_id": "ares:other"}
    with rig.client("counting") as client, denied():
        post(client, 1)
    rig.daemon.mutate_reply = lambda k, reply: {**reply, "quote_nanodollars": -1} if k == "inference_reserve" else reply
    with rig.client("counting") as client, denied():
        post(client, 2)
    assert rig.sent == 0


@pytest.mark.parametrize("field,value", [("lease", {"schema": "ares.transport-lease/v1"}), ("lease_ref", "bad ref!")])
def test_lease_missing_or_malformed_denies(rig, field, value):
    rig.daemon.mutate_reply = lambda k, reply: {**reply, field: value} if k == "inference_begin" else reply
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


@pytest.mark.parametrize("drop", ["schema", "expires_at_unix_ms", "send_timeout_ms", "request_bytes_limit",
                                  "output_tokens_limit"])
def test_lease_field_missing_denies(rig, drop):
    rig.daemon.lease_overrides = {drop: _DROP}
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


def test_owner_error_codes_deny_and_unknown_codes_are_malformed(rig):
    for n, code in enumerate(["owner_not_configured", "exhausted", "wrong_route", "request_mismatch",
                              "stale_lease", "funding_not_current", "stale_generation"], start=1):
        rig.daemon.error_for = {"inference_reserve": code}
        with rig.client("counting") as client, denied(code.upper()):
            post(client, n)
    rig.daemon.error_for = {"inference_reserve": "some_new_code"}
    with rig.client("counting") as client, denied("OWNER_REPLY_INVALID"):
        post(client, 99)
    assert rig.sent == 0


def test_observe_only_governor_cannot_substitute_for_the_owner(rig, monkeypatch):
    observed = []
    observe = lambda **kw: SimpleNamespace(settle=lambda **r: observed.append(r))   # no lease: observe-only
    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [observe])
    rig.daemon.kill_socket()
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0 and observed == []


def test_observe_governor_does_not_add_a_lease_when_owner_present(rig, monkeypatch):
    observed = []
    observe = lambda **kw: SimpleNamespace(settle=lambda **r: observed.append(r))
    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [observe])
    with rig.client() as client:
        assert post(client, 1).status_code == 200
    assert len(observed) == 1 and len(rig.http.bodies) == 1
    assert [r["kind"] for r in rig.owner_traffic()] == ["inference_reserve", "inference_begin", "inference_settle"]


def test_enforcing_governor_refusal_after_begin_records_unknown_and_sends_nothing(rig, monkeypatch):
    def refuse(**kw):
        raise EgressDispatchDenied("LOCAL_GOVERNOR_REFUSED")

    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [refuse])
    with rig.client("counting") as client, pytest.raises(EgressDispatchDenied, match="LOCAL_GOVERNOR_REFUSED"):
        post(client, 1)
    assert rig.sent == 0
    settles = rig.daemon.settle_requests()
    assert len(settles) == 1 and settles[0]["outcome"] == "unknown"
    assert rig.daemon.charged == rig.daemon.quote


# --------------------------------------------------------------------------
# T16 lease binding
# --------------------------------------------------------------------------

BINDS = {
    "reservation_ref": "res:other", "request_digest": ce.request_digest(message_body(max_tokens=65)),
    "route_id": "other-route", "model": "claude-sonnet-5-5", "software_generation": "gen-other",
    "session_ref": "sess-other",
}


@pytest.mark.parametrize("field", sorted(BINDS))
def test_lease_binding_substitution_refused_and_attempt_recorded_unknown(rig, field):
    rig.daemon.binds_overrides = {field: BINDS[field]}
    with rig.client("counting") as client, denied("LEASE_BINDING_MISMATCH"):
        post(client, 1)
    assert rig.sent == 0
    settles = rig.daemon.settle_requests()
    assert [s["outcome"] for s in settles] == ["unknown"]      # begun => charged, recorded unknown
    assert rig.daemon.charged == rig.daemon.quote


def test_lease_binding_missing_key_refused(rig):
    rig.daemon.binds_overrides = {"model": _DROP}
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


def test_lease_from_attempt_a_cannot_authorize_request_b(rig):
    with rig.client() as client:
        post(client, 1)
    binds_a = copy.deepcopy(next(iter(rig.daemon.leases.values())))
    stale = {"reservation_ref": binds_a["ref"], "request_digest": binds_a["request_digest"],
             "session_ref": binds_a["session_ref"]}
    rig.daemon.binds_overrides = stale
    with rig.client("counting") as client, denied("LEASE_BINDING_MISMATCH"):
        post(client, 2, body=message_body(max_tokens=65))      # request B differs by bytes
    assert rig.counting.count == 0 and len(rig.http.bodies) == 1


@pytest.mark.parametrize("override,code", [
    ({"request_bytes_limit": 10}, "LEASE_TOO_SMALL"),
    ({"output_tokens_limit": 63}, "LEASE_TOO_SMALL"),
    ({"request_bytes_limit": 10**9}, "LEASE_EXCEEDS_TERMS"),
    ({"output_tokens_limit": 10**6}, "LEASE_EXCEEDS_TERMS"),
    ({"schema": "ares.transport-lease/v2"}, "INVALID_TRANSPORT_LEASE"),
    ({"send_timeout_ms": 0}, "INVALID_TRANSPORT_LEASE"),
    ({"expires_at_unix_ms": True}, "INVALID_TRANSPORT_LEASE"),
    ({"expires_at_unix_ms": 1}, "TRANSPORT_LEASE_EXPIRED"),
])
def test_lease_bounds_refused_before_bytes(rig, override, code):
    rig.daemon.lease_overrides = override
    with rig.client("counting") as client, pytest.raises(EgressDispatchDenied) as caught:
        post(client, 1)
    assert code in caught.value.code
    assert rig.sent == 0
    assert [s["outcome"] for s in rig.daemon.settle_requests()] == ["unknown"]


def test_extra_lease_member_is_a_closed_schema_violation(rig):
    rig.daemon.mutate_reply = lambda k, reply: (
        {**reply, "lease": {**reply["lease"], "extra": 1}} if k == "inference_begin" else reply)
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0


# --------------------------------------------------------------------------
# settlement rule (section 3.5) and settle-once
# --------------------------------------------------------------------------

def _settle_outcome(rig, reply_bytes=None, status=200, extra=None):
    rig.http.script.append((status, reply_bytes if reply_bytes is not None else message_reply(), extra or {}))
    with rig.client() as client:
        post(client, 1)
    settles = rig.daemon.settle_requests()
    assert len(settles) == 1 and rig.daemon.malformed == 0
    return settles[0]


@pytest.mark.parametrize("reply,expected", [
    (message_reply(), "observed"),
    (message_reply(cache_creation_input_tokens=0, cache_read_input_tokens=0, service_tier="standard",
                   cache_creation={"ephemeral_5m_input_tokens": 0}, server_tool_use={"web_search_requests": 0}),
     "observed"),
    (message_reply(input_tokens=10**6), "unknown"),            # over reservation input bound
    (message_reply(output_tokens=65), "unknown"),              # over the request's output bound (max_tokens 64)
    (message_reply(cache_creation_input_tokens=5), "unknown"),
    (message_reply(cache_read_input_tokens=5), "unknown"),
    (message_reply(cache_creation={"ephemeral_1h_input_tokens": 3}), "unknown"),
    (message_reply(service_tier="priority"), "unknown"),
    (message_reply(service_tier="batch"), "unknown"),
    (message_reply(inference_geo="us"), "unknown"),
    # Real responses report usage.inference_geo; "global" is the documented default at standard
    # price (docs.anthropic.com/en/manage-claude/data-residency), so it must settle observed.
    (message_reply(inference_geo="global"), "observed"),
    (message_reply(inference_geo=None), "observed"),
    (message_reply(inference_geo="GLOBAL"), "unknown"),          # exact value only
    (message_reply(inference_geo="eu"), "unknown"),              # any other geo is not admitted
    (message_reply(inference_geo=1), "unknown"),
    (message_reply(inference_geo="global", service_tier="standard", cache_creation_input_tokens=0,
                   cache_read_input_tokens=0, cache_creation={"ephemeral_5m_input_tokens": 0,
                                                              "ephemeral_1h_input_tokens": 0}),
     "observed"),                                                 # full real-shape usage block
    (message_reply(server_tool_use={"web_search_requests": 2}), "unknown"),
    (b"not json", "unknown"),
    (b'{"type":"message"}', "unknown"),
    (json.dumps({"type": "message", "usage": {"input_tokens": "5", "output_tokens": 1}}).encode(), "unknown"),
    (json.dumps({"type": "message", "usage": {"input_tokens": True, "output_tokens": 1}}).encode(), "unknown"),
    (json.dumps({"type": "message", "usage": {"input_tokens": -1, "output_tokens": 1}}).encode(), "unknown"),
    (SSE, "observed"),
    (SSE.replace(b'"output_tokens":7', b'"output_tokens":9999'), "unknown"),
    (SSE.replace(b"message_stop", b"message_nope"), "unknown"),
])
def test_settlement_rule(rig, reply, expected):
    settle = _settle_outcome(rig, reply)
    assert settle["outcome"] == expected
    assert set(settle) == {"kind", "lease_ref", "outcome", "response_digest", "evidence_digest",
                           "input_tokens", "output_tokens"}
    if expected == "unknown":
        assert settle["evidence_digest"] and settle["response_digest"] is None
        assert settle["input_tokens"] is None and settle["output_tokens"] is None
    else:
        assert settle["response_digest"] and settle["evidence_digest"] is None
    assert rig.daemon.charged == rig.daemon.quote


def test_non_200_and_error_bodies_settle_unknown(rig):
    assert _settle_outcome(rig, b'{"type":"error"}', status=500)["outcome"] == "unknown"


def test_gzip_reply_usage_is_read_through_content_encoding(rig):
    import gzip

    settle = _settle_outcome(rig, gzip.compress(message_reply()), extra={"Content-Encoding": "gzip"})
    assert settle["outcome"] == "observed" and settle["input_tokens"] == 11


def test_unknown_content_encoding_settles_unknown(rig):
    assert _settle_outcome(rig, message_reply(), extra={"Content-Encoding": "br"})["outcome"] == "unknown"


def test_abandoned_stream_settles_unknown_exactly_once(rig):
    rig.http.script.append((200, SSE, {}))
    token = pd._call.set(make_basis(1))
    try:
        with rig.client() as client:
            with client.stream("POST", ENDPOINT, content=message_body(stream=True), headers=HEADERS) as response:
                response.close()
    finally:
        pd._call.reset(token)
    settles = rig.daemon.settle_requests()
    assert [s["outcome"] for s in settles] == ["unknown"]


def test_streamed_reply_settles_observed_once(rig):
    rig.http.script.append((200, SSE, {}))
    token = pd._call.set(make_basis(1))
    try:
        with rig.client() as client:
            with client.stream("POST", ENDPOINT, content=message_body(stream=True), headers=HEADERS) as response:
                assert b"".join(response.iter_bytes()) == SSE
    finally:
        pd._call.reset(token)
    settles = rig.daemon.settle_requests()
    assert [s["outcome"] for s in settles] == ["observed"] and settles[0]["output_tokens"] == 7


@pytest.mark.parametrize("mode", ["dropped_ack", "refused"])
def test_settle_failure_after_bytes_keeps_charge_and_never_resends(rig, mode):
    if mode == "dropped_ack":
        rig.daemon.drop_kinds = {"inference_settle"}
    else:
        rig.daemon.error_for = {"inference_settle": "stale_lease"}
    with rig.client() as client, pytest.raises(EgressOutcomeUnrecorded) as caught:
        post(client, 1)
    assert caught.value.code == "CAMPAIGN_SETTLE_UNRECORDED"
    assert len(rig.http.bodies) == 1                       # bytes went once; never resent
    assert [r["kind"] for r in rig.owner_traffic()].count("inference_reserve") == 1
    assert rig.daemon.charged == rig.daemon.quote          # still charged
    with rig.client() as client, denied("ALREADY_DISPATCHED"):
        post(client, 1)                                    # and the same logical call cannot send again
    assert len(rig.http.bodies) == 1


def test_provider_io_failure_settles_unknown_once(rig):
    rig.http.close()
    broken = httpx.Client(transport=_SyncTransport(httpx.HTTPTransport()), trust_env=False)
    with broken, pytest.raises(BaseException):
        post(broken, 1)
    rig.http = UdsServer()                                 # so the fixture closes cleanly
    settles = rig.daemon.settle_requests()
    assert [s["outcome"] for s in settles] == ["unknown"]


# --------------------------------------------------------------------------
# T18 credential non-leak
# --------------------------------------------------------------------------

def test_sentinel_credential_never_reaches_ipc_logs_or_evidence(rig, caplog):
    caplog.set_level(logging.DEBUG)
    logging.getLogger().setLevel(logging.DEBUG)
    with capture_physical_dispatch() as capture:
        with rig.client() as client:
            assert post(client, 1).status_code == 200
        with rig.client("counting") as client, pytest.raises(EgressDispatchDenied) as denial:
            post(client, 2, body=BAD_BODIES["service_tier"])
        rig.daemon.error_for = {"inference_reserve": "exhausted"}
        with rig.client("counting") as client, pytest.raises(EgressDispatchDenied) as exhausted:
            post(client, 3)
    assert SENTINEL in rig.http.headers[0]["authorization"] and SENTINEL in rig.http.headers[0]["x-api-key"]  # non-vacuous
    haystacks = {
        "ipc": [frame.decode("utf-8") for frame in rig.daemon.frames],
        "logs": [record.getMessage() + str(record.__dict__) for record in caplog.records],
        "capture": [json.dumps(capture.snapshot(), default=str), json.dumps(capture.evidence_snapshot(), default=str)],
        "errors": [str(denial.value), str(exhausted.value), repr(denial.value)],
        "settled": [json.dumps(rig.daemon.settled, default=str)],
    }
    assert rig.daemon.frames and len(capture.snapshot()) == 3
    for name, texts in haystacks.items():
        for text in texts:
            assert SENTINEL not in text, name
            assert "Bearer" not in text or name == "logs", name


def test_credential_looking_refs_are_refused_as_identity(rig):
    for ref in ("sk-ant-api03-abcdef", "Bearer abcdef", "eyJhbGciOiJIUzI1NiJ9"):
        token = pd._call.set({"materialization": {"context": {"session_ref": "s", "call_ref": ref}},
                              "execution_id": None, "qualification_error": None})
        try:
            with rig.client("counting") as client, denied("NO_ATTEMPT_IDENTITY"):
                client.post(ENDPOINT, content=message_body(), headers=HEADERS)
        finally:
            pd._call.reset(token)
    assert rig.owner_traffic() == []


# --------------------------------------------------------------------------
# T22 required flag cannot be set/cleared by plugin or governor mode
# --------------------------------------------------------------------------

def test_default_ares_is_unchanged_without_the_flag(monkeypatch):
    daemon, counting = FakeDaemon(), Counting()
    try:
        monkeypatch.setattr(ce, "_STATE", None)
        monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
        assert ce.required() is False
        with httpx.Client(transport=_SyncTransport(counting), trust_env=False) as client:
            assert client.post("http://other.test/anything?x=1", content=b"{}").status_code == 200
            assert client.get("http://other.test/v1/models").status_code == 200       # noncompletion bypass kept
            token = pd._call.set(None)
            try:
                assert client.post(ENDPOINT, content=message_body(service_tier="auto")).status_code == 200
            finally:
                pd._call.reset(token)
        assert daemon.requests == []                      # owner never contacted
        assert counting.count == 3
    finally:
        daemon.close()


def test_plugin_and_governor_mode_cannot_set_or_clear_required_flag(rig, monkeypatch):
    from plugins import dispatch_governor as plugin

    registered = []
    ctx = SimpleNamespace(register_middleware=lambda name, cb: registered.append((name, cb)))
    for mode in ("observe", "enforce"):
        monkeypatch.setattr(plugin, "_configured_mode", lambda mode=mode: mode)
        plugin.register(ctx)
        assert ce.required() is True and ce._STATE is rig.state          # still set
    assert len(registered) == 2
    monkeypatch.setattr(ce, "_STATE", None)
    for mode in ("observe", "enforce"):
        monkeypatch.setattr(plugin, "_configured_mode", lambda mode=mode: mode)
        plugin.register(ctx)
        assert ce.required() is False                                     # plugin cannot set it either


def test_required_flag_is_set_once_and_never_cleared(monkeypatch):
    daemon = FakeDaemon()
    try:
        monkeypatch.setattr(ce, "_STATE", None)
        config = ce.CampaignEgressConfig(socket_path=daemon.path, model=MODEL, max_input_bytes=60_000,
                                         max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
        ce.enable_required_mode(config)
        assert ce.required() is True
        state = ce._STATE
        ce.enable_required_mode(config)                       # identical config: idempotent
        assert ce._STATE is state
        other = ce.CampaignEgressConfig(socket_path=daemon.path, model="claude-sonnet-5-5", max_input_bytes=60_000,
                                        max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
        with pytest.raises(ce.CampaignEgressError, match="ALREADY_SET"):
            ce.enable_required_mode(other)
        assert ce._STATE is state and ce.required() is True
        assert [r["kind"] for r in daemon.requests] == ["inference_readback"]   # one handshake probe
    finally:
        daemon.close()


def test_enable_requires_a_live_owner_and_leaves_flag_unset_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(ce, "_STATE", None)
    config = ce.CampaignEgressConfig(socket_path=str(tmp_path / "missing.sock"), model=MODEL, max_input_bytes=60_000,
                                     max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
    with pytest.raises(ce.CampaignEgressError, match="HANDSHAKE"):
        ce.enable_required_mode(config)
    assert ce.required() is False


def test_only_enable_required_mode_assigns_the_state():
    tree = ast.parse(Path(ce.__file__).read_text(encoding="utf-8"))
    sites = []
    for func in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(func):
            targets = []
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            if any(isinstance(t, ast.Name) and t.id == "_STATE" for t in targets):
                sites.append((func.name, ast.dump(node.value) if hasattr(node, "value") else ""))
    assert [name for name, _ in sites] == ["enable_required_mode"]
    assert not any(name in {"disable", "reset", "clear"} or name.startswith(("disable", "reset", "clear"))
                   for name in dir(ce))


def test_flag_is_off_in_a_fresh_interpreter():
    import subprocess
    import sys

    code = ("import ares_runtime.physical_dispatch as p, ares_runtime.campaign_egress as c;"
            "print(c.required(), p.campaign_egress is c)")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(ce.__file__).parents[1],
                            timeout=60, check=True)
    assert result.stdout.split() == ["False", "True"]


# --------------------------------------------------------------------------
# config / misc
# --------------------------------------------------------------------------

@pytest.mark.parametrize("override", [
    {"endpoint": "https://api.anthropic.com/v1/messages?beta=true"}, {"endpoint": "https://api.anthropic.com/v1/complete"},
    {"endpoint": "ftp://x/v1/messages"}, {"model": "sk-ant-api03-zzz"}, {"max_input_bytes": 0},
    {"max_output_tokens": True}, {"software_generation": "Bearer x"}, {"timeout_seconds": 0},
])
def test_config_is_closed(override):
    values = dict(socket_path="/tmp/x.sock", model=MODEL, max_input_bytes=10, max_output_tokens=10,
                  software_generation=GENERATION)
    values.update(override)
    with pytest.raises(ce.CampaignEgressError):
        ce.CampaignEgressConfig(**values)


def test_attempt_key_is_deterministic_per_logical_call_and_distinct_across_calls():
    assert ce.derive_attempt_key("ares-call:a") == ce.derive_attempt_key("ares-call:a")
    assert ce.derive_attempt_key("ares-call:a") != ce.derive_attempt_key("ares-call:b")
    from blake3 import blake3

    assert ce.derive_attempt_key("c") == blake3(b"c\x1fphysical-attempt\x1f0").hexdigest()


def test_unexpected_owner_bug_fails_closed(rig, monkeypatch):
    monkeypatch.setattr(ce._OwnerClient, "reserve", lambda self, **kw: (_ for _ in ()).throw(RuntimeError("bug")))
    with rig.client("counting") as client, denied("OWNER_ERROR"):
        post(client, 1)
    assert rig.sent == 0


def test_client_side_once_guard_holds_even_if_the_owner_would_allow_a_second_begin(rig):
    rig.daemon.enforce_once = False             # a buggy/permissive owner: the client still fences the logical call
    with rig.client() as client:
        post(client, 1)
        with denied("ALREADY_DISPATCHED"):
            post(client, 1)
    assert len(rig.http.bodies) == 1
    assert [r["kind"] for r in rig.owner_traffic()].count("inference_begin") == 1


def test_ticket_settles_at_most_once_even_if_driven_twice(rig):
    ticket = ce.CampaignSendTicket(rig.state.client, "lease:x", {}, 100, 10)
    rig.daemon.leases["lease:x"] = {"ref": "r"}
    response = {"response_complete": True, "http_status": 200, "response_digest": "sha256:" + "a" * 64}
    ticket.observe_response_chunk(message_reply())
    ticket.settle(outcome="ok", response=response)
    ticket.settle(outcome="provider_error", response=response)
    assert [s["outcome"] for s in rig.daemon.settle_requests()] == ["observed"]


def test_owner_socket_with_group_or_world_write_mode_is_refused(rig):
    import os

    os.chmod(rig.daemon.path, 0o666)
    with rig.client("counting") as client, denied():
        post(client, 1)
    assert rig.sent == 0 and rig.daemon.requests == []


def test_settle_unknown_after_governor_refusal_keeps_attempt_charged_once(rig, monkeypatch):
    def refuse(**kw):
        raise EgressDispatchDenied("LOCAL_GOVERNOR_REFUSED")

    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [refuse])
    with rig.client("counting") as client, pytest.raises(EgressDispatchDenied):
        post(client, 1)
    monkeypatch.setattr(middleware, "_get_middleware_callbacks", lambda _: [])
    with rig.client("counting") as client, denied("ALREADY_DISPATCHED"):
        post(client, 1)                          # the begun attempt is spent; never resent
    assert rig.sent == 0 and rig.daemon.charged == rig.daemon.quote


# --------------------------------------------------------------------------
# Single-guard witnesses for mutation survivors (P6 S4 follow-up)
#
# Each test below drives one guard through the real client/transport so that
# removing that guard alone changes the outcome. Guards that are provably
# redundant (a second check refuses the same input) are listed in the PR body
# instead of being given a vacuous test.
# --------------------------------------------------------------------------

def test_async_noncompletion_request_is_denied_in_required_mode(rig):
    """M03: the async transport must not exempt non-completion requests."""
    async def run():
        async with httpx.AsyncClient(transport=_AsyncTransport(rig.counting), trust_env=False) as client:
            token = pd._call.set(make_basis(1))
            try:
                # /v1/models is on the non-completion allow-list, so without the
                # required-mode guard it would bypass the owner entirely.
                return await client.get(BASE + "/v1/models", headers=HEADERS)
            finally:
                pd._call.reset(token)

    with denied():
        asyncio.run(run())
    assert rig.sent == 0 and rig.owner_traffic() == []


def test_qualification_error_on_the_call_basis_denies_before_reserve(rig):
    """M26: a basis that reports a qualification error has no attempt identity."""
    basis = make_basis(1)
    basis["qualification_error"] = "UNQUALIFIED_CALL"
    token = pd._call.set(basis)
    try:
        with rig.client("counting") as client, denied("NO_ATTEMPT_IDENTITY"):
            client.post(ENDPOINT, content=message_body(), headers=HEADERS)
    finally:
        pd._call.reset(token)
    assert rig.sent == 0 and rig.owner_traffic() == []


def _reserve_reply_mutation(rig, mutate):
    def hook(kind, reply):
        return mutate(reply) if kind == "inference_reserve" else reply
    rig.daemon.mutate_reply = hook
    with rig.client("counting") as client, denied("OWNER_REPLY_INVALID"):
        post(client, 1)
    assert rig.sent == 0


def test_owner_reply_with_a_foreign_request_id_is_refused(rig):
    """M34: a reply must correlate to the request it answers."""
    _reserve_reply_mutation(rig, lambda reply: {**reply, "request_id": "ares:" + "0" * 32})


def test_owner_reply_with_an_extra_member_is_refused(rig):
    """M35: a reply must have exactly the verb's closed key set."""
    _reserve_reply_mutation(rig, lambda reply: {**reply, "unexpected": 1})


def test_owner_reply_with_an_invalid_value_is_refused(rig):
    """M36: reply values must pass the verb's own validator."""
    _reserve_reply_mutation(rig, lambda reply: {**reply, "reservation_ref": "has space"})


def test_owner_reply_frame_over_the_length_bound_is_refused(rig):
    """M39: a frame longer than MAX_FRAME_BYTES is never read."""
    def pad(reply):
        # An otherwise *valid* reserve reply, whitespace-padded past the bound:
        # only the length check can refuse it.
        body = json.dumps(reply).encode()
        return body[:-1] + b" " * (ce.MAX_FRAME_BYTES + 1) + b"}"
    _reserve_reply_mutation(rig, pad)


def test_non_200_with_clean_usage_still_settles_unknown(rig):
    """M43: observed requires a complete 200, even when the usage parses cleanly."""
    settle = _settle_outcome(rig, message_reply(), status=500)
    assert settle["outcome"] == "unknown"


def test_handshake_probe_that_does_not_see_absent_refuses_required_mode(monkeypatch):
    """M52: the enable probe must read the dummy attempt as absent."""
    daemon = FakeDaemon()
    try:
        monkeypatch.setattr(ce, "_STATE", None)
        daemon.mutate_reply = lambda kind, reply: (
            {**reply, "state": "reserved"} if kind == "inference_readback" else reply)
        config = ce.CampaignEgressConfig(socket_path=daemon.path, model=MODEL, max_input_bytes=60_000,
                                         max_output_tokens=4096, software_generation=GENERATION, endpoint=ENDPOINT)
        with pytest.raises(ce.CampaignEgressError, match="PROBE_NOT_ABSENT"):
            ce.enable_required_mode(config)
        assert ce.required() is False
    finally:
        daemon.close()


def test_streaming_request_body_is_denied_before_the_owner(rig):
    """M57 / P57: an unbuffered (streaming) body never reaches the owner.

    The send path refuses it via ``body_error`` and ``check_route`` refuses a
    non-bytes body again. The assertion is on the specific denial code, so a
    change that only fails by accident (for example an AttributeError that the
    outer handler maps to OWNER_ERROR) does not satisfy it.
    """
    def stream():
        yield message_body()

    with rig.client("counting") as client, denied("ROUTE_NOT_ALLOWED"):
        token = pd._call.set(make_basis(1))
        try:
            client.post(ENDPOINT, content=stream(), headers=HEADERS)
        finally:
            pd._call.reset(token)
    assert rig.sent == 0 and rig.owner_traffic() == []
