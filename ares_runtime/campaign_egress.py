"""Mandatory egress owner for campaign sends (P6 slice S4).

In *required mode* every physical inference send must obtain a lease from the
native recursive-agent campaign owner (reserve -> begin -> lease check) and
settle exactly once from the physical observation finish path. Anything that
cannot prove that - owner absent, socket error, malformed or over-keyed reply,
missing lease, a request outside the closed allow-list - raises
``EgressDispatchDenied`` before any byte reaches the inner transport.

Design (``P6_R08_OWNER_CONTRACT.md`` sections 3.3, 3.5, 4, 5):

* The required-mode flag is process-wide, set once and never cleared. Nothing
  in this module (or plugin configuration, or ``dispatch_governor.mode``) can
  unset it. Outside required mode ``required()`` is False and the physical
  transport is unchanged.
* The owner is told only route id, model id, api mode, digests, token counts
  and opaque refs. The ``Authorization`` / ``x-api-key`` header values are never
  read, hashed, copied or logged here; only the ``anthropic-beta`` header (a
  list of feature names) is inspected.
* Charging follows the owner's law: every send is charged its full reservation.
  Reported usage is evidence only, and is recorded ``observed`` only when it
  parses cleanly, stays within the reservation, and shows no cache / batch /
  geo / server-tool indicator; otherwise the outcome is ``unknown``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import stat
import struct
import threading
import time
import zlib
from typing import Any, Mapping
from urllib.parse import urlsplit

from hermes_cli.middleware import EgressDispatchDenied, EgressOutcomeUnrecorded

logger = logging.getLogger(__name__)

# Same wire framing as the existing recursive-agent IPC client
# (ares_runtime.collaboration.DaemonPermitReceiptAdapter); a test pins equality.
REQUEST_SCHEMA = "recursive-agent.ipc/request/v1"
PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024

ROUTE_ID = "anthropic-oauth-messages-v1"
API_MODE = "anthropic_messages"
WIRE_PROTOCOL = "anthropic.messages"
PINNED_ENDPOINT = "https://api.anthropic.com/v1/messages"
ANTHROPIC_PROVIDER_IDENTITY = "anthropic:" + PINNED_ENDPOINT

# anthropic-beta values this owner admits. These are exactly the betas the
# native Anthropic OAuth client builder always sends for non-Bedrock/Foundry
# endpoints (agent/anthropic_adapter.py _COMMON_BETAS + _OAUTH_ONLY_BETAS); a
# test pins equality so drift is loud. Every other beta (context-1m, fast-mode,
# anything unknown) can change price or limits and is refused.
ALLOWED_BETAS = frozenset(
    {
        "interleaved-thinking-2025-05-14",
        "fine-grained-tool-streaming-2025-05-14",
        "claude-code-20250219",
        "oauth-2025-04-20",
    }
)

ALLOWED_TOP_LEVEL_KEYS = frozenset(
    {
        "model", "messages", "max_tokens", "system", "tools", "tool_choice",
        "stream", "temperature", "top_p", "top_k", "stop_sequences", "thinking",
    }
)
# Named separately only so refusals carry a distinct code.
REFUSED_TOP_LEVEL_KEYS = frozenset(
    {
        "service_tier", "inference_geo", "speed", "batch", "requests",
        "custom_id", "params", "betas", "container", "mcp_servers",
        "output_config", "context_management",
    }
)
ALLOWED_BLOCK_TYPES = frozenset(
    {"text", "tool_use", "tool_result", "image", "thinking", "redacted_thinking"}
)

# Response ``contract`` tags of the daemon's closed wire shapes
# (recursive-agent-daemon/src/campaign_wire.rs). A reply without the exact tag
# for its verb is a denial.
CONTRACTS = {
    "inference_reserve": "recursive-agent.campaign-inference/reserve/v1",
    "inference_begin": "recursive-agent.campaign-inference/begin/v1",
    "inference_settle": "recursive-agent.campaign-inference/settle/v1",
    "inference_readback": "recursive-agent.campaign-inference/readback/v1",
}
# The daemon's typed reply when its single connection slot is still held by the
# previous peer; the request was NOT read, so a fresh connection may retry.
CAPACITY_DENIAL = {
    "schema": REQUEST_SCHEMA, "protocol_version": PROTOCOL_VERSION, "error": "daemon at capacity",
}

WIRE_ERROR_CODES = frozenset(
    {
        "owner_not_configured", "exhausted", "wrong_route", "request_mismatch",
        "already_dispatched", "stale_lease", "funding_not_current",
        "unknown_outcome", "settlement_conflict", "malformed",
        "unsupported_version", "stale_generation", "runtime_error",
        # Daemon denials (campaign_inference_service.rs CampaignInferenceDenialV1)
        # that a conformance run against the real daemon showed were missing.
        "bounds_exceeded", "owner_error",
    }
)

# Same alphabet and bound as the owner (campaign_inference_service.rs screen_ref):
# a ref the daemon would call malformed is refused here, before any frame is sent.
_REF = re.compile(r"[A-Za-z0-9._:/-]{1,128}")
_CREDENTIAL_MARKERS = ("sk-ant", "bearer", "eyj", "authorization", "api-key", "api_key")
_MAX_INT = 2**53 - 1
_MAX_RESPONSE_CAPTURE = 8 * 1024 * 1024
# usage.inference_geo value that means standard (list) price. Absent/null are also standard.
STANDARD_INFERENCE_GEO = "global"


class CampaignEgressError(RuntimeError):
    """Bootstrap / configuration failure (never a per-send denial)."""


@dataclasses.dataclass(frozen=True)
class CampaignEgressConfig:
    socket_path: str
    model: str
    max_input_bytes: int
    max_output_tokens: int
    software_generation: str
    endpoint: str = PINNED_ENDPOINT
    timeout_seconds: float = 5.0

    def __post_init__(self):
        for name in ("socket_path", "model", "software_generation"):
            value = getattr(self, name)
            if type(value) is not str or not value or len(value) > 4096:
                raise CampaignEgressError("CAMPAIGN_CONFIG_INVALID")
        if not _is_ref(self.model) or not _is_ref(self.software_generation):
            raise CampaignEgressError("CAMPAIGN_CONFIG_INVALID")
        for name in ("max_input_bytes", "max_output_tokens"):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value <= _MAX_INT:
                raise CampaignEgressError("CAMPAIGN_CONFIG_INVALID")
        if type(self.timeout_seconds) not in (int, float) or self.timeout_seconds <= 0:
            raise CampaignEgressError("CAMPAIGN_CONFIG_INVALID")
        parts = urlsplit(self.endpoint) if type(self.endpoint) is str else None
        if (
            parts is None
            or parts.scheme not in {"http", "https"}
            or not parts.netloc
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "?" in self.endpoint
            or "#" in self.endpoint
            or not parts.path.endswith("/messages")
        ):
            raise CampaignEgressError("CAMPAIGN_CONFIG_INVALID")

    @property
    def provider_identity(self) -> str:
        return "anthropic:" + self.endpoint


def _is_ref(value: Any) -> bool:
    if type(value) is not str or not _REF.fullmatch(value):
        return False
    lowered = value.lower()
    return not any(marker in lowered for marker in _CREDENTIAL_MARKERS)


def _deny(code: str, message: str = "campaign egress owner denied the send") -> EgressDispatchDenied:
    return EgressDispatchDenied("CAMPAIGN_" + code, message)


# --------------------------------------------------------------------------
# Identity and digests
# --------------------------------------------------------------------------

def request_digest(body: bytes) -> str:
    """Bare lowercase 64-hex blake3 of the exact body (the owner's one spelling)."""
    from blake3 import blake3

    return blake3(body).hexdigest()


def _wire_digest(value: str) -> str:
    """The owner compares digests as bare 64-hex strings; strip a ``sha256:`` tag."""
    return value[7:] if type(value) is str and value.startswith("sha256:") else value


def derive_attempt_key(call_ref: str) -> str:
    """blake3(call_ref || "physical-attempt" || 0), one key per logical call.

    Every physical send under one logical call (SDK retry, stream->create
    fallback, redirect) derives the same key and is therefore refused by the
    once-only begin. A deliberate outer retry opens a new logical call.
    """
    from blake3 import blake3

    return blake3(call_ref.encode("utf-8") + b"\x1f" + b"physical-attempt" + b"\x1f" + b"0").hexdigest()


def _attempt_identity(basis: Any) -> tuple[str, str]:
    """(session_ref, call_ref) from the logical-call basis, or deny."""
    if type(basis) is not dict or basis.get("qualification_error"):
        raise _deny("NO_ATTEMPT_IDENTITY")
    materialization = basis.get("materialization")
    context = materialization.get("context") if type(materialization) is dict else None
    if type(context) is not dict:
        raise _deny("NO_ATTEMPT_IDENTITY")
    session_ref, call_ref = context.get("session_ref"), context.get("call_ref")
    if not _is_ref(session_ref) or not _is_ref(call_ref):
        raise _deny("NO_ATTEMPT_IDENTITY")
    return session_ref, call_ref


# --------------------------------------------------------------------------
# Allow-list and body validator
# --------------------------------------------------------------------------

def check_route(request: Any, body: Any, config: CampaignEgressConfig) -> None:
    """Allow-list, not deny-list. Pure; runs before any owner state changes."""
    method = getattr(request, "method", None)
    url = str(getattr(request, "url", ""))
    if type(method) is not str or method.upper() != "POST":
        raise _deny("ROUTE_NOT_ALLOWED", "only POST is admitted")
    if "?" in url or "#" in url or url != config.endpoint:
        raise _deny("ROUTE_NOT_ALLOWED", "request is not the pinned endpoint")
    headers = getattr(request, "headers", None)
    beta = headers.get("anthropic-beta") if headers is not None else None
    if beta is not None:
        values = [item.strip() for item in str(beta).split(",")]
        if any(not item or item not in ALLOWED_BETAS for item in values):
            raise _deny("BETA_NOT_ALLOWED", "anthropic-beta value is not admitted")
    if type(body) is not bytes or not body:
        raise _deny("ROUTE_NOT_ALLOWED", "buffered request body required")
    from ares_runtime.dispatch_route import resolve_dispatch_route

    try:
        route = resolve_dispatch_route(body, route=url)
    except EgressDispatchDenied as error:
        raise _deny("ROUTE_NOT_ALLOWED", "route identity unavailable") from error
    if (
        route["wire_protocol"] != WIRE_PROTOCOL
        or route["api_mode"] != API_MODE
        or route["provider_identity"] != config.provider_identity
        or route["model_ref"] != config.model
    ):
        raise _deny("ROUTE_NOT_ALLOWED", "route/model/api mode is not in the loaded terms")


def _forbid_key(value: Any, name: str, depth: int = 0) -> bool:
    if depth > 64:
        return True
    if type(value) is dict:
        return name in value or any(_forbid_key(item, name, depth + 1) for item in value.values())
    if type(value) is list:
        return any(_forbid_key(item, name, depth + 1) for item in value)
    return False


def _check_blocks(content: Any) -> None:
    if type(content) is str:
        return
    if type(content) is not list:
        raise _deny("BLOCK_UNBOUNDED", "content must be text or a block list")
    for block in content:
        if type(block) is not dict or block.get("type") not in ALLOWED_BLOCK_TYPES:
            raise _deny("BLOCK_UNBOUNDED", "content block has no byte-bounded token cost")
        if block["type"] == "image" and (
            type(block.get("source")) is not dict or block["source"].get("type") != "base64"
        ):
            raise _deny("BLOCK_UNBOUNDED", "remote image source is not byte-bounded")
        if block["type"] == "tool_result" and "content" in block:
            _check_blocks(block["content"])


def validate_body(body: bytes, config: CampaignEgressConfig) -> int:
    """Refuse anything the owner cannot price; return the request max_tokens.

    ``len(body) <= max_input_bytes`` is the input bound: a token consumes at
    least one serialized byte, so bytes >= tokens (deliberately over-charging).
    """
    if len(body) > config.max_input_bytes:
        raise _deny("BODY_TOO_LARGE", "request exceeds the per-send input bound")
    from ares_runtime.dispatch_route import _json_object

    try:
        payload = _json_object(body)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise _deny("BODY_INVALID", "request body is not a unique-key JSON object") from error
    if _forbid_key(payload, "cache_control"):
        raise _deny("FEATURE_REFUSED", "prompt caching changes price")
    for key in payload:
        if key in REFUSED_TOP_LEVEL_KEYS:
            raise _deny("FEATURE_REFUSED", "priced feature refused: " + key)
        if key not in ALLOWED_TOP_LEVEL_KEYS:
            raise _deny("UNKNOWN_TOP_LEVEL_KEY", "unknown request member refused")
    if payload.get("model") != config.model:
        raise _deny("ROUTE_NOT_ALLOWED", "body model is not in the loaded terms")
    max_tokens = payload.get("max_tokens")
    if type(max_tokens) is not int or not 0 < max_tokens <= config.max_output_tokens:
        raise _deny("MAX_TOKENS_REFUSED", "max_tokens outside (0, max_output]")
    if "thinking" in payload and payload["thinking"] != {"type": "disabled"}:
        raise _deny("THINKING_ENABLED", "reasoning_effort is none; thinking must be disabled")
    messages = payload.get("messages")
    if type(messages) is not list or not messages:
        raise _deny("BODY_INVALID", "messages required")
    for message in messages:
        if type(message) is not dict:
            raise _deny("BODY_INVALID", "message must be an object")
        _check_blocks(message.get("content"))
    system = payload.get("system")
    if system is not None:
        _check_blocks(system)
    tools = payload.get("tools", [])
    if type(tools) is not list or any(
        type(tool) is not dict or tool.get("type") not in (None, "custom") for tool in tools
    ):
        raise _deny("FEATURE_REFUSED", "server-side/priced tools refused")
    stream = payload.get("stream")
    if stream is not None and type(stream) is not bool:
        raise _deny("BODY_INVALID", "stream must be boolean")
    return max_tokens


# --------------------------------------------------------------------------
# IPC client (four verbs, closed response validation)
# --------------------------------------------------------------------------

class CampaignOwnerError(Exception):
    """Internal: owner refusal / IO failure. ``sent`` = request left this process."""

    def __init__(self, code: str, *, sent: bool):
        super().__init__(code)
        self.code, self.sent = code, sent


def _pairs(items):
    value = {}
    for key, item in items:
        if key in value:
            raise ValueError("duplicate member")
        value[key] = item
    return value


def _nonfinite(_):
    raise ValueError("non-finite number")


def _is_count(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_INT


_LEASE_WIRE_FIELDS = frozenset(
    {"schema", "expires_at_unix_ms", "send_timeout_ms", "request_bytes_limit", "output_tokens_limit"}
)
_BIND_FIELDS = frozenset(
    {"reservation_ref", "request_digest", "route_id", "model", "software_generation", "session_ref"}
)


def _valid_reserve(reply: dict) -> bool:
    return (
        _is_ref(reply["reservation_ref"])
        and reply["record_state"] in {"reserved", "reserved_already"}
        and all(_is_count(reply[k]) for k in ("quote_nanodollars", "remaining_nanodollars", "remaining_sends"))
    )


def _valid_begin(reply: dict) -> bool:
    lease, binds = reply["lease"], reply["binds"]
    return (
        _is_ref(reply["lease_ref"])
        and type(lease) is dict and set(lease) == _LEASE_WIRE_FIELDS
        and type(binds) is dict and set(binds) == _BIND_FIELDS
        and all(type(v) is str for v in binds.values())
    )


def _valid_settle(reply: dict) -> bool:
    return reply["settled"] is True and _is_count(reply["charged_nanodollars"])


def _valid_readback(reply: dict) -> bool:
    return (
        reply["state"] in {"absent", "reserved", "dispatched_unsettled", "settled_observed", "settled_unknown"}
        and _is_count(reply["charged_nanodollars"])
    )


_VERBS: Mapping[str, tuple[frozenset, Any]] = {
    "inference_reserve": (
        frozenset({"session_ref", "attempt_key", "software_generation", "route_id", "model",
                   "api_mode", "request_digest", "max_input_tokens", "max_output_tokens"}),
        (frozenset({"reservation_ref", "record_state", "quote_nanodollars",
                    "remaining_nanodollars", "remaining_sends"}), _valid_reserve),
    ),
    "inference_begin": (
        frozenset({"reservation_ref", "request_digest"}),
        (frozenset({"lease", "lease_ref", "binds"}), _valid_begin),
    ),
    "inference_settle": (
        None,  # two closed shapes, checked in settle()
        (frozenset({"settled", "charged_nanodollars"}), _valid_settle),
    ),
    "inference_readback": (
        frozenset({"session_ref", "attempt_key", "request_digest"}),
        (frozenset({"state", "charged_nanodollars"}), _valid_readback),
    ),
}
_SETTLE_OBSERVED = frozenset({"lease_ref", "outcome", "response_digest", "input_tokens", "output_tokens"})
_SETTLE_UNKNOWN = frozenset({"lease_ref", "outcome", "evidence_digest"})


class _OwnerClient:
    def __init__(self, config: CampaignEgressConfig):
        self._path = config.socket_path
        self._timeout = float(config.timeout_seconds)

    def _connect(self) -> socket.socket:
        try:
            node = os.stat(self._path)
            if not stat.S_ISSOCK(node.st_mode) or node.st_uid != os.geteuid() or node.st_mode & 0o022:
                raise CampaignOwnerError("OWNER_UNAVAILABLE", sent=False)
            stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                stream.settimeout(self._timeout)
                stream.connect(self._path)
                if not hasattr(socket, "SO_PEERCRED"):
                    raise CampaignOwnerError("OWNER_UNAVAILABLE", sent=False)
                pid, uid, _gid = struct.unpack(
                    "3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                )
                if pid <= 0 or uid != os.geteuid():
                    raise CampaignOwnerError("OWNER_UNAVAILABLE", sent=False)
            except BaseException:
                stream.close()
                raise
            return stream
        except CampaignOwnerError:
            raise
        except (OSError, ValueError):
            raise CampaignOwnerError("OWNER_UNAVAILABLE", sent=False) from None

    @staticmethod
    def _recv_exact(stream: socket.socket, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            chunk = stream.recv(size - len(result))
            if not chunk:
                raise OSError("owner closed the connection")
            result.extend(chunk)
        return bytes(result)

    def _exchange(self, payload: bytes) -> bytes:
        """One request/reply on a fresh connection; returns the raw reply frame.

        A send failure still tries to read the reply: a daemon whose single slot
        is held answers ``daemon at capacity`` and closes before it reads us.
        """
        stream = self._connect()
        with stream:
            with contextlib.suppress(OSError):
                stream.sendall(struct.pack(">I", len(payload)) + payload)
            try:
                length = struct.unpack(">I", self._recv_exact(stream, 4))[0]
                if not 0 < length <= MAX_FRAME_BYTES:
                    raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True)
                return self._recv_exact(stream, length)
            except OSError:
                raise CampaignOwnerError("OWNER_ACK_UNKNOWN", sent=True) from None

    def call(self, kind: str, fields: dict) -> dict:
        request_id = "ares:" + secrets.token_hex(16)
        frame = {"schema": REQUEST_SCHEMA, "protocol_version": PROTOCOL_VERSION,
                 "request_id": request_id, "request": {"kind": kind, **fields}}
        payload = json.dumps(frame, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("utf-8")
        if len(payload) > MAX_FRAME_BYTES:
            raise CampaignOwnerError("OWNER_REQUEST_TOO_LARGE", sent=False)
        deadline = time.monotonic() + self._timeout
        while True:
            raw = self._exchange(payload)
            try:
                reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_nonfinite)
            except (ValueError, UnicodeError, RecursionError):
                raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True) from None
            # Reconnect-retry ONLY on the exact typed capacity denial: the daemon
            # serves one connection at a time and frees the slot shortly after the
            # previous peer disconnects. It never read this request, so no state
            # changed. Every other reply (including any other denial) is final.
            if reply == CAPACITY_DENIAL and time.monotonic() < deadline:
                time.sleep(0.01)
                continue
            break
        logger.debug("campaign owner verb=%s replied", kind)
        return self._validate(kind, request_id, reply)

    @staticmethod
    def _validate(kind: str, request_id: str, reply: Any) -> dict:
        if type(reply) is not dict or reply.get("request_id") != request_id:
            raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True)
        if "error" in reply:
            error = reply["error"]
            if (
                set(reply) != {"request_id", "error"}
                or type(error) is not dict
                or not {"code"} <= set(error) <= {"code", "message"}
                or error["code"] not in WIRE_ERROR_CODES
                or ("message" in error and type(error["message"]) is not str)
            ):
                raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True)
            logger.debug("campaign owner verb=%s refused code=%s", kind, error["code"])
            raise CampaignOwnerError(error["code"].upper(), sent=True)
        keys, check = _VERBS[kind][1]
        if set(reply) != {"request_id", "contract"} | keys or reply["contract"] != CONTRACTS[kind]:
            raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True)
        body = {key: reply[key] for key in keys}
        if not check(body):
            raise CampaignOwnerError("OWNER_REPLY_INVALID", sent=True)
        return body

    # -- verbs ----------------------------------------------------------
    def reserve(self, **fields) -> dict:
        assert set(fields) == _VERBS["inference_reserve"][0]
        return self.call("inference_reserve", fields)

    def begin(self, **fields) -> dict:
        assert set(fields) == _VERBS["inference_begin"][0]
        return self.call("inference_begin", fields)

    def settle(self, **fields) -> dict:
        assert set(fields) in (_SETTLE_OBSERVED, _SETTLE_UNKNOWN)
        # The daemon's closed request requires all four nullable members.
        wire = {"response_digest": None, "evidence_digest": None, "input_tokens": None,
                "output_tokens": None, **fields}
        for name in ("response_digest", "evidence_digest"):
            if wire[name] is not None:
                wire[name] = _wire_digest(wire[name])
        return self.call("inference_settle", wire)

    def readback(self, **fields) -> dict:
        assert set(fields) == _VERBS["inference_readback"][0]
        return self.call("inference_readback", fields)


# --------------------------------------------------------------------------
# Settlement rule (contract 3.5)
# --------------------------------------------------------------------------

def _loads(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_pairs, parse_constant=_nonfinite)


def _usage_blocks(raw: bytes) -> list[dict] | None:
    try:
        text = raw.decode("utf-8")
        stripped = text.lstrip()
        if stripped.startswith("{"):
            message = _loads(stripped)
            if type(message) is not dict or message.get("type") != "message":
                return None
            return [message["usage"]] if type(message.get("usage")) is dict else None
        usages, started, stopped = [], False, False
        for block in re.split(r"\r?\n\r?\n", text):
            data = [line[5:].lstrip(" ") for line in block.splitlines() if line.startswith("data:")]
            if not data:
                continue
            event = _loads("\n".join(data))
            kind = event.get("type")
            if kind == "message_start":
                started = True
                usages.append(event["message"]["usage"])
            elif kind == "message_delta":
                usages.append(event["usage"])
            elif kind == "message_stop":
                stopped = True
            elif kind == "error":
                return None
        if not (started and stopped) or any(type(u) is not dict for u in usages):
            return None
        return usages
    except (ValueError, UnicodeError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def parse_observed_usage(raw: bytes | None, max_input: int, max_output: int) -> tuple[int, int] | None:
    """(input_tokens, output_tokens) only if it may be recorded ``observed``."""
    if not raw:
        return None
    usages = _usage_blocks(raw)
    if not usages:
        return None
    input_tokens = output_tokens = None
    for usage in usages:
        for name in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            value = usage.get(name)
            if value is not None and (type(value) is not int or value != 0):
                return None
        for name in ("cache_creation", "server_tool_use"):
            nested = usage.get(name)
            if nested is not None and (
                type(nested) is not dict
                or any(type(v) is not int or v != 0 for v in nested.values())
            ):
                return None
        tier = usage.get("service_tier")
        if tier is not None and tier != "standard":
            return None
        # Anthropic reports where inference ran on every response. "global" is the
        # documented default at standard price; any other geo (e.g. "us", 1.1x) is a
        # price the campaign terms do not admit, so the outcome stays `unknown`.
        geo = usage.get("inference_geo")
        if geo is not None and geo != STANDARD_INFERENCE_GEO:
            return None
        if "input_tokens" in usage:
            input_tokens = usage["input_tokens"]
        if "output_tokens" in usage:
            output_tokens = usage["output_tokens"]
    if not _is_count(input_tokens) or not _is_count(output_tokens):
        return None
    if input_tokens > max_input or output_tokens > max_output:
        return None
    return input_tokens, output_tokens


def _evidence_digest(**facts: Any) -> str:
    material = {"schema": "ares.campaign-egress-evidence/v1", **facts}
    encoded = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class CampaignSendTicket:
    """Dispatch ticket for one owner-leased physical send.

    ``transport_lease`` is the owner-issued lease (validated, closed). ``settle``
    runs exactly once from the physical observation finish path.
    """

    def __init__(self, client: _OwnerClient, lease_ref: str, lease: dict,
                 max_input: int, max_output: int):
        self._client, self._lease_ref = client, lease_ref
        self.transport_lease = lease
        self._max_input, self._max_output = max_input, max_output
        self._lock = threading.Lock()
        self._settled = False
        self._buffer = bytearray()
        self._overflow = self._broken = False
        self._decoder = None
        self._decodable = True

    # response capture (bounded; never raises into the transport)
    def note_response_headers(self, headers: Any) -> None:
        try:
            encoding = str(headers.get("content-encoding", "identity")).strip().lower()
            if encoding in {"", "identity"}:
                self._decoder = None
            elif encoding == "gzip":
                self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            else:
                self._decodable = False
        except Exception:  # noqa: BLE001 - observation must not break the send
            self._broken = True

    def observe_response_chunk(self, data: bytes) -> None:
        try:
            if self._overflow or self._broken or not self._decodable:
                return
            if self._decoder is not None:
                data = self._decoder.decompress(data, _MAX_RESPONSE_CAPTURE + 1 - len(self._buffer))
                if self._decoder.unconsumed_tail:
                    self._overflow = True
                    self._buffer.clear()
                    return
            if len(self._buffer) + len(data) > _MAX_RESPONSE_CAPTURE:
                self._overflow = True
                self._buffer.clear()
                return
            self._buffer.extend(data)
        except Exception:  # noqa: BLE001
            self._broken = True

    def settle(self, *, outcome, response=None, error=None):
        with self._lock:
            if self._settled:
                return
            self._settled = True
        response = response if isinstance(response, dict) else {}
        payload = None
        if (
            outcome == "ok"
            and response.get("response_complete") is True
            and response.get("http_status") == 200
            and type(response.get("response_digest")) is str
            and not (self._overflow or self._broken or not self._decodable)
        ):
            usage = parse_observed_usage(bytes(self._buffer), self._max_input, self._max_output)
            if usage is not None:
                payload = {"lease_ref": self._lease_ref, "outcome": "observed",
                           "response_digest": response["response_digest"],
                           "input_tokens": usage[0], "output_tokens": usage[1]}
        if payload is None:
            payload = {
                "lease_ref": self._lease_ref, "outcome": "unknown",
                "evidence_digest": _evidence_digest(
                    outcome=outcome, http_status=response.get("http_status"),
                    response_digest=response.get("response_digest"),
                    response_complete=response.get("response_complete"),
                    error_type=type(error).__name__ if error is not None else None),
            }
        try:
            self._client.settle(**payload)
        except CampaignOwnerError as failure:
            if outcome == "denied_by_peer":
                # No byte was sent; the denial itself is the outcome. The charged
                # reservation stays recorded and orphan recovery owns the rest.
                logger.debug("campaign settle after denial failed code=%s", failure.code)
                return
            raise EgressOutcomeUnrecorded(
                "CAMPAIGN_SETTLE_UNRECORDED",
                "owner settlement failed after bytes; reservation stays charged, never resend",
            ) from None


# --------------------------------------------------------------------------
# Required mode
# --------------------------------------------------------------------------

class _RequiredState:
    def __init__(self, config: CampaignEgressConfig):
        self.config = config
        self.client = _OwnerClient(config)
        self.attempted: set[str] = set()
        self.lock = threading.Lock()

    def admit(self, request: Any, body: Any, body_error: Any, basis: Any) -> CampaignSendTicket:
        config = self.config
        if body_error is not None:
            raise _deny("ROUTE_NOT_ALLOWED", "buffered request body required")
        check_route(request, body, config)
        max_tokens = validate_body(body, config)
        session_ref, call_ref = _attempt_identity(basis)
        digest = request_digest(body)
        attempt_key = derive_attempt_key(call_ref)
        with self.lock:
            if attempt_key in self.attempted:
                raise _deny("ALREADY_DISPATCHED", "one physical send per logical call")
            self.attempted.add(attempt_key)
        try:
            reserved = self.client.reserve(
                session_ref=session_ref, attempt_key=attempt_key,
                software_generation=config.software_generation, route_id=ROUTE_ID,
                model=config.model, api_mode=API_MODE, request_digest=digest,
                max_input_tokens=len(body), max_output_tokens=max_tokens)
            begun = self.client.begin(reservation_ref=reserved["reservation_ref"], request_digest=digest)
        except CampaignOwnerError as failure:
            raise _deny(failure.code) from None
        try:
            lease = self._lease(begun, reserved["reservation_ref"], digest, session_ref, len(body), max_tokens)
        except BaseException:
            # Begin succeeded: the attempt is charged, so record it unknown.
            with contextlib.suppress(CampaignOwnerError):
                self.client.settle(lease_ref=begun["lease_ref"], outcome="unknown",
                                   evidence_digest=_evidence_digest(reason="lease_rejected"))
            raise
        return CampaignSendTicket(self.client, begun["lease_ref"], lease, len(body), max_tokens)

    def _lease(self, begun: dict, reservation_ref: str, digest: str, session_ref: str,
               body_len: int, max_tokens: int) -> dict:
        from ares_runtime.transport_lease import TransportLease

        config, binds = self.config, begun["binds"]
        expected = {"reservation_ref": reservation_ref, "request_digest": digest,
                    "route_id": ROUTE_ID, "model": config.model,
                    "software_generation": config.software_generation, "session_ref": session_ref}
        if binds != expected:
            raise _deny("LEASE_BINDING_MISMATCH", "lease is not bound to this reservation/request/route")
        wire = dict(begun["lease"])
        wire["schema_version"] = wire.pop("schema")
        lease = TransportLease.parse(wire)
        if lease.request_bytes_limit > config.max_input_bytes or lease.output_tokens_limit > config.max_output_tokens:
            raise _deny("LEASE_EXCEEDS_TERMS", "lease bounds exceed the loaded terms")
        if body_len > lease.request_bytes_limit or max_tokens > lease.output_tokens_limit:
            raise _deny("LEASE_TOO_SMALL", "lease bounds do not cover this request")
        return lease.to_dict()


_STATE: _RequiredState | None = None
_STATE_LOCK = threading.Lock()


def required() -> bool:
    """True once campaign egress required mode has been set in this process."""
    return _STATE is not None


def enable_required_mode(config: CampaignEgressConfig) -> None:
    """Set the process-wide required-mode flag (campaign-worker bootstrap only).

    Probes the owner first; a daemon that is absent or not configured leaves the
    flag unset and raises. Set-once: the identical config is a no-op, a different
    one is refused, and nothing clears the flag.
    """
    global _STATE
    with _STATE_LOCK:
        if _STATE is not None:
            if _STATE.config == config:
                return
            raise CampaignEgressError("CAMPAIGN_REQUIRED_MODE_ALREADY_SET")
        state = _RequiredState(config)
        try:
            reply = state.client.readback(
                session_ref="campaign-probe", attempt_key="0" * 64,
                request_digest="0" * 64)
        except CampaignOwnerError as failure:
            raise CampaignEgressError("CAMPAIGN_OWNER_HANDSHAKE_FAILED:" + failure.code) from None
        if reply["state"] != "absent":
            raise CampaignEgressError("CAMPAIGN_OWNER_HANDSHAKE_FAILED:PROBE_NOT_ABSENT")
        _STATE = state


def admit_send(request: Any, body: Any, body_error: Any, basis: Any) -> CampaignSendTicket:
    """Mandatory per-send admission; returns a leased ticket or raises."""
    state = _STATE
    if state is None:
        raise _deny("REQUIRED_MODE_INACTIVE")
    try:
        return state.admit(request, body, body_error, basis)
    except (EgressDispatchDenied, EgressOutcomeUnrecorded):
        raise
    except Exception as error:  # noqa: BLE001 - fail closed on any owner bug
        raise _deny("OWNER_ERROR") from error


__all__ = [
    "ALLOWED_BETAS", "ANTHROPIC_PROVIDER_IDENTITY", "CampaignEgressConfig", "CampaignEgressError",
    "CampaignSendTicket", "PINNED_ENDPOINT", "ROUTE_ID", "admit_send", "derive_attempt_key",
    "enable_required_mode", "parse_observed_usage", "request_digest", "required",
]
