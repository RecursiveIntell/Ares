"""Offline fakes for the campaign egress owner tests (no tests live here).

* ``FakeDaemon``: an in-process AF_UNIX server speaking the same JSON framing as
  the recursive-agent IPC client (u32 big-endian length + JSON) and the four
  inference verbs of contract section 3.3, with closed request validation.
* ``UdsServer`` (name kept; it is loopback TCP): a real HTTP/1.1 server on
  127.0.0.1. The request URL keeps a ``.test`` host that a test-only resolver
  maps to loopback (``fake_resolve``), so the real leased ``bounded_transport``
  runs (it cannot carry a unix socket) and no external network is involved.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import socketserver
import struct
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler

_DROP = object()
CONTRACTS = {
    "inference_reserve": "recursive-agent.campaign-inference/reserve/v1",
    "inference_begin": "recursive-agent.campaign-inference/begin/v1",
    "inference_settle": "recursive-agent.campaign-inference/settle/v1",
    "inference_readback": "recursive-agent.campaign-inference/readback/v1",
}
def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


PORT = _free_port()
HOST = "campaign.test"
BASE = f"http://{HOST}:{PORT}"
MODEL = "claude-haiku-5-5"
ENDPOINT = BASE + "/v1/messages"


async def fake_resolve(host, port):
    if host != HOST:
        raise OSError("offline test resolver: unexpected host " + host)
    return ["127.0.0.1"]

GENERATION = "1" * 64   # the owner accepts only a bare 64-hex generation digest
SENTINEL = "sentinel-credential-7f3a91c2d4e85b60"

REQUEST_FIELDS = {
    "inference_reserve": {"session_ref", "attempt_key", "software_generation", "route_id", "model",
                          "api_mode", "request_digest", "max_input_tokens", "max_output_tokens"},
    "inference_begin": {"reservation_ref", "request_digest"},
    # The real daemon's settle request is closed over all four nullable members.
    "inference_settle_observed": {"lease_ref", "outcome", "response_digest", "evidence_digest",
                                  "input_tokens", "output_tokens"},
    "inference_settle_unknown": {"lease_ref", "outcome", "response_digest", "evidence_digest",
                                 "input_tokens", "output_tokens"},
    "inference_readback": {"session_ref", "attempt_key", "request_digest"},
}


def message_body(model=MODEL, max_tokens=64, **extra) -> bytes:
    body = {"model": model, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": "hello"}], **extra}
    return json.dumps(body, separators=(",", ":")).encode()


def make_basis(n, session="sess-1"):
    return {"materialization": {"schema": "ares.dispatch-materialization/v1",
                                "context": {"session_ref": session, "call_ref": f"ares-call:{n}"}},
            "execution_id": None, "qualification_error": None}


def message_reply(input_tokens=11, output_tokens=7, **usage_extra) -> bytes:
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens, **usage_extra}
    return json.dumps({"id": "msg_test", "type": "message", "role": "assistant", "model": MODEL,
                       "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                       "usage": usage}).encode()


class FakeDaemon:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="cegr-", dir="/tmp")
        self.path = os.path.join(self.dir, "d.sock")
        self.frames: list[bytes] = []          # raw JSON payloads received
        self.requests: list[dict] = []         # parsed request bodies (kind + fields)
        self.malformed = 0
        self.reservations: dict = {}
        self.begun: dict = {}
        self.leases: dict = {}
        self.settled: dict = {}
        self.charged = 0
        self.quote = 8_048_000
        self.enforce_once = True
        self.lease_overrides: dict = {}
        self.binds_overrides: dict = {}
        self.error_for: dict = {}
        self.mutate_reply = None   # callable(kind, reply) -> dict | bytes | None(drop connection)
        self.drop_kinds: set = set()
        self.lock = threading.Lock()
        self._stop = False
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        os.chmod(self.path, 0o600)
        self.listener.listen(16)
        self.listener.settimeout(0.1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        self._stop = True
        self.thread.join(timeout=2)
        self.listener.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def kill_socket(self):
        """Owner goes away: further connects fail."""
        self._stop = True
        self.thread.join(timeout=2)
        self.listener.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    # -- serving -----------------------------------------------------------
    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.listener.accept()
            except (TimeoutError, OSError):
                continue
            conn.settimeout(2)
            try:
                self._handle(conn)
            except (OSError, ValueError):
                pass
            finally:
                conn.close()

    @staticmethod
    def _read(conn, size):
        data = bytearray()
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise OSError("eof")
            data.extend(chunk)
        return bytes(data)

    def _handle(self, conn):
        length = struct.unpack(">I", self._read(conn, 4))[0]
        raw = self._read(conn, length)
        with self.lock:
            self.frames.append(raw)
        frame = json.loads(raw)
        request_id = frame["request_id"]
        assert frame["schema"] == "recursive-agent.ipc/request/v1" and frame["protocol_version"] == 1
        request = frame["request"]
        kind = request["kind"]
        fields = {k: v for k, v in request.items() if k != "kind"}
        with self.lock:
            self.requests.append(request)
        key = kind
        if kind == "inference_settle":
            key = "inference_settle_" + str(fields.get("outcome"))
        if key not in REQUEST_FIELDS or set(fields) != REQUEST_FIELDS[key]:
            with self.lock:
                self.malformed += 1
            return self._send(conn, {"request_id": request_id, "error": {"code": "malformed", "message": "closed schema"}})
        if kind in self.drop_kinds:
            return
        if kind in self.error_for:
            return self._send(conn, {"request_id": request_id, "error": {"code": self.error_for[kind], "message": "x"}})
        with self.lock:
            reply = getattr(self, "_" + kind)(fields)
        if isinstance(reply, str):
            return self._send(conn, {"request_id": request_id, "error": {"code": reply, "message": "refused"}})
        if self.mutate_reply is not None:
            mutated = self.mutate_reply(kind, {"request_id": request_id, "contract": CONTRACTS[kind], **reply})
            if mutated is None:
                return
            if isinstance(mutated, bytes):
                conn.sendall(struct.pack(">I", len(mutated)) + mutated)
                return
            return self._send(conn, mutated)
        self._send(conn, {"request_id": request_id, "contract": CONTRACTS[kind], **reply})

    @staticmethod
    def _send(conn, value):
        payload = json.dumps(value).encode()
        conn.sendall(struct.pack(">I", len(payload)) + payload)

    # -- verbs -------------------------------------------------------------
    def _inference_reserve(self, f):
        if f["software_generation"] != GENERATION:
            return "stale_generation"
        if f["model"] != MODEL or f["api_mode"] != "anthropic_messages" or f["route_id"] != "anthropic-oauth-messages-v1":
            return "wrong_route"
        key = (f["session_ref"], f["attempt_key"])
        existing = self.reservations.get(key)
        if existing is not None:
            if existing["request_digest"] != f["request_digest"]:
                return "request_mismatch"
            return {"reservation_ref": existing["ref"], "record_state": "reserved_already",
                    "quote_nanodollars": self.quote, "remaining_nanodollars": 10**10,
                    "remaining_sends": 1000}
        ref = "res:" + hashlib.sha256(repr(key).encode()).hexdigest()[:32]
        self.reservations[key] = {"ref": ref, "request_digest": f["request_digest"], "session_ref": f["session_ref"],
                                  "key": key}
        self.charged += self.quote
        return {"reservation_ref": ref, "record_state": "reserved", "quote_nanodollars": self.quote,
                "remaining_nanodollars": 10**10, "remaining_sends": 1000}

    def _find(self, ref):
        return next((r for r in self.reservations.values() if r["ref"] == ref), None)

    def _inference_begin(self, f):
        res = self._find(f["reservation_ref"])
        if res is None:
            return "stale_lease"
        if res["request_digest"] != f["request_digest"]:
            return "request_mismatch"
        if self.enforce_once and f["reservation_ref"] in self.begun:
            return "already_dispatched"
        lease_ref = "lease:" + hashlib.sha256((res["ref"] + str(len(self.begun))).encode()).hexdigest()[:32]
        self.begun[f["reservation_ref"]] = lease_ref
        self.leases[lease_ref] = res
        lease = {"schema": "ares.transport-lease/v1",
                 "expires_at_unix_ms": int(time.time() * 1000) + 30_000, "send_timeout_ms": 20_000,
                 "request_bytes_limit": 60_000, "output_tokens_limit": 4096, **self.lease_overrides}
        binds = {"reservation_ref": res["ref"], "request_digest": res["request_digest"],
                 "route_id": "anthropic-oauth-messages-v1", "model": MODEL,
                 "software_generation": GENERATION, "session_ref": res["session_ref"], **self.binds_overrides}
        reply = {"lease": lease, "lease_ref": lease_ref, "binds": binds}
        for name in [k for k, v in self.lease_overrides.items() if v is _DROP]:
            del reply["lease"][name]
        for name in [k for k, v in self.binds_overrides.items() if v is _DROP]:
            del reply["binds"][name]
        return reply

    def _inference_settle(self, f):
        if f["lease_ref"] not in self.leases:
            return "stale_lease"
        previous = self.settled.get(f["lease_ref"])
        if previous is not None:
            if previous != f:
                return "settlement_conflict"
        else:
            self.settled[f["lease_ref"]] = f
        return {"settled": True, "charged_nanodollars": self.quote}

    def _inference_readback(self, f):
        res = self.reservations.get((f["session_ref"], f["attempt_key"]))
        if res is None:
            return {"state": "absent", "charged_nanodollars": 0}
        lease_ref = self.begun.get(res["ref"])
        state = "reserved" if lease_ref is None else (
            "dispatched_unsettled" if lease_ref not in self.settled else
            "settled_" + self.settled[lease_ref]["outcome"])
        return {"state": state, "charged_nanodollars": self.quote}

    # -- inspection ---------------------------------------------------------
    def kinds(self):
        with self.lock:
            return [r["kind"] for r in self.requests]

    def settle_requests(self):
        with self.lock:
            return [r for r in self.requests if r["kind"] == "inference_settle"]

    def sendable_frames(self):
        with self.lock:
            return [r for r in self.requests if r["kind"] != "inference_readback"]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        body = self.rfile.read(int(self.headers["content-length"]))
        with server.lock:
            server.bodies.append(body)
            server.headers.append(dict(self.headers.items()))
            status, data, extra = server.script.pop(0) if server.script else (200, message_reply(), {})
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for name, value in extra.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST


class UdsServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        self.lock = threading.Lock()
        self.bodies: list[bytes] = []
        self.headers: list[dict] = []
        self.script: list[tuple] = []
        super().__init__(("127.0.0.1", PORT), _Handler)
        self.path = None
        self.thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self):
        self.shutdown()
        self.server_close()
