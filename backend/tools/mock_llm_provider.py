#!/usr/bin/env python3
"""Test-only local HTTP/HTTPS server emulating the Anthropic Messages API for R1-04 / R3-04 E2E.

Allows Production `model-gateway` (`AIAGENT_PROFILE=production`) to execute real
`AnthropicProvider` HTTP/HTTPS calls through the `sentinel` Trusted Egress proxy
without ever enabling `FakeModelProvider` in production.

Supports deterministic R3-04 benchmark directives embedded in user messages:
- `[BENCH_TOOL:sandbox_exec]`: emits a valid Anthropic SSE `tool_use` response
  for `sandbox_exec` on the first turn (when no `tool_result` block is present),
  then emits final assistant text (`"R3 benchmark agent completed tool execution."`)
  with `stop_reason: "end_turn"` once `tool_result` is returned.
- `[BENCH_DELAY_MS:<ms>]` (clamped `0..5000`): sleeps `ms/1000.0` before
  completing the response so concurrent benchmark runs deterministically overlap
  in `RUNNING` state.

NEVER use this fixture as a substitute for live external provider verification;
all reports emitted with this server MUST declare
`providerMode="local_test_fixture_via_sentinel"` and `liveExternalProviderVerified=false`.
"""

from __future__ import annotations

import argparse
import json
import re
import ssl
import threading
import time
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROVIDER_MODE = "local_test_fixture_via_sentinel"
LIVE_EXTERNAL_PROVIDER_VERIFIED = False
DEFAULT_MODELS: tuple[str, ...] = ("claude-sonnet-5-5", "claude-haiku-5-5")
DEFAULT_RESPONSE_TEXT = "E2E fixture response: task acknowledged via Sentinel egress."
BENCH_TOOL_MARKER = "[BENCH_TOOL:sandbox_exec]"
BENCH_TOOL_NAME = "sandbox_exec"
BENCH_TOOL_INPUT: dict[str, Any] = {
    "argv": ["python", "-c", "print('r3-tool-ok')"],
    "cwdRelative": ".",
}
BENCH_TOOL_FINAL_TEXT = "R3 benchmark agent completed tool execution."
MAX_BENCH_DELAY_MS = 5000
_BENCH_DELAY_RE = re.compile(r"\[BENCH_DELAY_MS:(-?\d+)\]")


def extract_user_text(messages: list[dict[str, Any]]) -> str:
    """Concatenate all text content from `role == 'user'` messages."""
    parts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    txt = block.get("text")
                    if isinstance(txt, str):
                        parts.append(txt)
    return "\n".join(parts)


def has_tool_result(messages: list[dict[str, Any]]) -> bool:
    """Return True if any message contains an Anthropic `tool_result` content block."""
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    return True
    return False


def extract_bench_delay_ms(messages: list[dict[str, Any]]) -> int:
    """Extract `[BENCH_DELAY_MS:<ms>]` directive from user text, clamped to `0..5000`."""
    user_text = extract_user_text(messages)
    match = _BENCH_DELAY_RE.search(user_text)
    if not match:
        return 0
    try:
        raw_ms = int(match.group(1))
    except ValueError:
        return 0
    return max(0, min(MAX_BENCH_DELAY_MS, raw_ms))


def build_anthropic_sse_events(
    *,
    model: str,
    text: str = DEFAULT_RESPONSE_TEXT,
    input_tokens: int = 42,
    output_tokens: int = 16,
    message_id: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build a valid Anthropic Messages API streaming SSE event sequence."""
    msg_id = message_id or f"msg_e2e_{uuid.uuid4().hex[:16]}"
    return [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ),
        (
            "content_block_stop",
            {
                "type": "content_block_stop",
                "index": 0,
            },
        ),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": output_tokens},
            },
        ),
        (
            "message_stop",
            {
                "type": "message_stop",
            },
        ),
    ]


def build_anthropic_tool_use_sse_events(
    *,
    model: str,
    tool_name: str = BENCH_TOOL_NAME,
    tool_input: dict[str, Any] | None = None,
    tool_use_id: str | None = None,
    input_tokens: int = 48,
    output_tokens: int = 24,
    message_id: str | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Build a valid Anthropic Messages API streaming SSE `tool_use` event sequence."""
    msg_id = message_id or f"msg_e2e_{uuid.uuid4().hex[:16]}"
    tu_id = tool_use_id or f"toolu_r3_{uuid.uuid4().hex[:16]}"
    effective_input = tool_input if tool_input is not None else dict(BENCH_TOOL_INPUT)
    partial_json = json.dumps(effective_input, separators=(",", ":"))
    return [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                },
            },
        ),
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": tu_id,
                    "name": tool_name,
                    "input": {},
                },
            },
        ),
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": partial_json,
                },
            },
        ),
        (
            "content_block_stop",
            {
                "type": "content_block_stop",
                "index": 0,
            },
        ),
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": output_tokens},
            },
        ),
        (
            "message_stop",
            {
                "type": "message_stop",
            },
        ),
    ]


def encode_sse_stream(events: list[tuple[str, dict[str, Any]]]) -> bytes:
    """Serialize `(event_name, payload)` pairs into wire-format SSE bytes."""
    chunks: list[str] = []
    for event_name, payload in events:
        chunks.append(f"event: {event_name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n")
    return "".join(chunks).encode("utf-8")


class MockAnthropicServer(ThreadingHTTPServer):
    """Threading HTTP(S) server holding fixture state and sanitized request metadata."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        response_text: str = DEFAULT_RESPONSE_TEXT,
        models: tuple[str, ...] = DEFAULT_MODELS,
        request_log: Path | None = None,
    ) -> None:
        self.response_text = response_text
        self.models = models
        self.request_log = request_log
        self._lock = threading.Lock()
        self.recorded_requests: list[dict[str, Any]] = []
        super().__init__(server_address, _MockAnthropicHandler)

    def record_request(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self.recorded_requests.append(entry)
            if self.request_log is not None:
                self.request_log.parent.mkdir(parents=True, exist_ok=True)
                with self.request_log.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


class _MockAnthropicHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: MockAnthropicServer

    def log_message(self, format: str, *args: Any) -> None:
        # Keep stdout/stderr clean and never log request headers or keys.
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _require_api_key(self) -> bool:
        api_key = (self.headers.get("x-api-key") or "").strip()
        if not api_key:
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                {"type": "error", "error": {"type": "authentication_error", "message": "missing x-api-key"}},
            )
            return False
        return True

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/healthz":
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "providerMode": PROVIDER_MODE,
                    "liveExternalProviderVerified": LIVE_EXTERNAL_PROVIDER_VERIFIED,
                },
            )
            return
        if path == "/allowed-probe":
            self.server.record_request(
                {
                    "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "method": "GET",
                    "path": path,
                }
            )
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "probe": "e2e-world-allowed"},
            )
            return
        if path == "/v1/models":
            if not self._require_api_key():
                return
            self.server.record_request(
                {
                    "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    "method": "GET",
                    "path": path,
                    "hasApiKey": True,
                }
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "data": [{"id": m, "type": "model", "display_name": m} for m in self.server.models],
                    "has_more": False,
                },
            )
            return
        self._send_json(
            HTTPStatus.NOT_FOUND,
            {"type": "error", "error": {"type": "not_found_error", "message": f"unknown path: {path}"}},
        )

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path != "/v1/messages":
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"type": "error", "error": {"type": "not_found_error", "message": f"unknown path: {path}"}},
            )
            return
        if not self._require_api_key():
            return

        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            content_length = int(raw_len)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"type": "error", "error": {"type": "invalid_request_error", "message": "invalid Content-Length"}},
            )
            return
        if content_length < 0 or content_length > 2 * 1024 * 1024:
            self._send_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                {"type": "error", "error": {"type": "invalid_request_error", "message": "body too large"}},
            )
            return

        raw_body = self.rfile.read(content_length) if content_length else b"{}"
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"type": "error", "error": {"type": "invalid_request_error", "message": "invalid JSON"}},
            )
            return
        if not isinstance(payload, dict):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"type": "error", "error": {"type": "invalid_request_error", "message": "JSON object required"}},
            )
            return

        model = str(payload.get("model") or self.server.models[0])
        messages = payload.get("messages")
        if not isinstance(messages, list):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"type": "error", "error": {"type": "invalid_request_error", "message": "messages list required"}},
            )
            return

        stream = bool(payload.get("stream", False))
        user_text = extract_user_text(messages)
        tool_result_seen = has_tool_result(messages)
        delay_ms = extract_bench_delay_ms(messages)
        emit_tool_use = (BENCH_TOOL_MARKER in user_text) and not tool_result_seen
        final_text = (
            BENCH_TOOL_FINAL_TEXT
            if (BENCH_TOOL_MARKER in user_text and tool_result_seen)
            else self.server.response_text
        )

        # Record only non-secret metadata (never log API keys or message contents).
        self.server.record_request(
            {
                "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "method": "POST",
                "path": path,
                "model": model,
                "stream": stream,
                "messageCount": len(messages),
                "hasApiKey": True,
                "emitToolUse": emit_tool_use,
                "toolResultSeen": tool_result_seen,
                "delayMs": delay_ms,
            }
        )

        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

        if stream:
            events = (
                build_anthropic_tool_use_sse_events(model=model)
                if emit_tool_use
                else build_anthropic_sse_events(model=model, text=final_text)
            )
            wire = encode_sse_stream(events)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(wire)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(wire)
            return

        msg_id = f"msg_e2e_{uuid.uuid4().hex[:16]}"
        if emit_tool_use:
            tu_id = f"toolu_r3_{uuid.uuid4().hex[:16]}"
            self._send_json(
                HTTPStatus.OK,
                {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tu_id,
                            "name": BENCH_TOOL_NAME,
                            "input": dict(BENCH_TOOL_INPUT),
                        }
                    ],
                    "stop_reason": "tool_use",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 48, "output_tokens": 24},
                },
            )
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": final_text}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 42, "output_tokens": 16},
            },
        )


def start_mock_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    tls_cert: Path | None = None,
    tls_key: Path | None = None,
    response_text: str = DEFAULT_RESPONSE_TEXT,
    request_log: Path | None = None,
) -> tuple[MockAnthropicServer, threading.Thread]:
    """Start a MockAnthropicServer in a background daemon thread."""
    srv = MockAnthropicServer((host, port), response_text=response_text, request_log=request_log)
    if tls_cert is not None and tls_key is not None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Test-only local Anthropic Messages API server for Production Compose E2E (R1-04 / R3-04)"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443, help="Primary HTTPS/HTTP listening port")
    parser.add_argument(
        "--http-probe-port",
        type=int,
        default=0,
        help="Optional secondary plain HTTP port for Sentinel allowed-host probe (0 disables)",
    )
    parser.add_argument("--tls-cert", type=Path, default=None, help="PEM certificate path for primary port")
    parser.add_argument("--tls-key", type=Path, default=None, help="PEM private key path for primary port")
    parser.add_argument("--request-log", type=Path, default=None, help="Optional JSONL metadata log path")
    parser.add_argument("--response-text", default=DEFAULT_RESPONSE_TEXT)
    ns = parser.parse_args(argv)

    if (ns.tls_cert is None) != (ns.tls_key is None):
        parser.error("--tls-cert and --tls-key must be specified together")

    primary = MockAnthropicServer(
        (ns.host, ns.port),
        response_text=ns.response_text,
        request_log=ns.request_log,
    )
    if ns.tls_cert is not None and ns.tls_key is not None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(ns.tls_cert), keyfile=str(ns.tls_key))
        primary.socket = ctx.wrap_socket(primary.socket, server_side=True)

    probe_srv: MockAnthropicServer | None = None
    if ns.http_probe_port > 0:
        probe_srv, _ = start_mock_server(
            ns.host,
            ns.http_probe_port,
            response_text=ns.response_text,
            request_log=ns.request_log,
        )

    try:
        primary.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        primary.shutdown()
        primary.server_close()
        if probe_srv is not None:
            probe_srv.shutdown()
            probe_srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
