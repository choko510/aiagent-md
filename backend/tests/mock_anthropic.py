"""Local Provider-compatible test server (Anthropic Messages API subset, streaming SSE).

This is NOT the real provider and makes no external call. It lets the Model
Gateway's ordinary AnthropicProvider code path be exercised end to end (HTTP,
SSE parsing, tool-call parsing, usage, UNKNOWN on a lost ACK, and deterministic
high-rate streaming stress with full delta content verification) without a
credential or paid traffic.

  python mock_anthropic.py <port> <logfile> [ok|hang|error]

POST /v1/messages  -> SSE message stream; appends one JSONL request record.
POST /configure    -> Optional test-only runtime streaming profile override
                      ({"chunks": [...], "intervalMs": 20.0, "mode": "ok"}).
GET  /last-stream  -> Returns exact chunks emitted + timing for the latest stream.
GET  /count        -> {"count": n}
"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

LOG = ""
MODE = "ok"

_CONFIG_LOCK = threading.Lock()
_STREAM_CONFIG: dict[str, Any] = {
    "mode": None,
    "chunks": None,
    "intervalMs": 0.0,
}
_LAST_STREAM: dict[str, Any] = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a: object) -> None:  # keep test output clean
        return

    def _record(self, body: dict) -> None:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "model": body.get("model"),
                        "stream": body.get("stream"),
                        "message_count": len(body.get("messages") or []),
                        "has_system": bool(body.get("system")),
                        "has_api_key": bool(self.headers.get("x-api-key")),
                        "proxy_authorization_forwarded": bool(self.headers.get("proxy-authorization")),
                        # content and credential values are deliberately NOT logged.
                        "chars": sum(len(str(m)) for m in body.get("messages") or []),
                    }
                )
                + "\n"
            )

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/count":
            try:
                with open(LOG, encoding="utf-8") as f:
                    n = sum(1 for line in f if line.strip())
            except OSError:
                n = 0
            self._send_json(200, {"count": n})
            return
        if self.path == "/last-stream":
            with _CONFIG_LOCK:
                snap = dict(_LAST_STREAM)
            self._send_json(200, snap)
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("content-length", "0"))
        raw = self.rfile.read(n) if n > 0 else b"{}"
        body = json.loads(raw or b"{}")

        if self.path == "/configure":
            with _CONFIG_LOCK:
                _STREAM_CONFIG["mode"] = body.get("mode")
                _STREAM_CONFIG["chunks"] = body.get("chunks")
                _STREAM_CONFIG["intervalMs"] = float(body.get("intervalMs", 0.0))
            self._send_json(200, {"ok": True})
            return

        if self.path != "/v1/messages":
            self.send_error(404)
            return

        self._record(body)
        with _CONFIG_LOCK:
            effective_mode = _STREAM_CONFIG.get("mode") or MODE
            configured_chunks = list(_STREAM_CONFIG["chunks"]) if _STREAM_CONFIG.get("chunks") is not None else None
            interval_s = max(0.0, float(_STREAM_CONFIG.get("intervalMs", 0.0)) / 1000.0)

        if effective_mode == "error":
            self.send_response(529)
            self.send_header("content-length", "0")
            self.end_headers()
            return

        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.end_headers()

        def ev(obj: dict) -> None:
            self.wfile.write(f"event: {obj['type']}\ndata: {json.dumps(obj, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        ev(
            {
                "type": "message_start",
                "message": {"id": "msg_mock", "usage": {"input_tokens": 11, "output_tokens": 0}},
            }
        )
        ev({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})

        if configured_chunks is not None:
            chunks = [str(c) for c in configured_chunks]
        else:
            text = "context-answer: 42"
            chunks = [text[i : i + 6] for i in range(0, len(text), 6)]

        t0 = time.perf_counter()
        emitted_chunks: list[str] = []
        for idx, chunk in enumerate(chunks):
            ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": chunk}})
            emitted_chunks.append(chunk)
            if interval_s > 0.0 and idx + 1 < len(chunks):
                target_t = t0 + (idx + 1) * interval_s
                rem = target_t - time.perf_counter()
                if rem > 0.0:
                    time.sleep(rem)
        elapsed_s = max(time.perf_counter() - t0, 1e-6)
        full_text = "".join(emitted_chunks)

        with _CONFIG_LOCK:
            _LAST_STREAM.clear()
            _LAST_STREAM.update(
                {
                    "chunkCount": len(emitted_chunks),
                    "elapsedSeconds": round(elapsed_s, 4),
                    "achievedHz": round(len(emitted_chunks) / elapsed_s, 2),
                    "concatenatedSha256": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
                    "concatenatedLength": len(full_text),
                    "concatenatedText": full_text,
                }
            )

        ev({"type": "content_block_stop", "index": 0})
        if effective_mode == "hang":
            # The provider accepted and may have produced the answer, but the client
            # never receives message_stop: the gateway outcome is UNKNOWN.
            self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()
            return
        ev(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": max(1, len(full_text) // 4)},
            }
        )
        ev({"type": "message_stop"})

    def do_CONNECT(self) -> None:  # noqa: N802
        self.send_error(405)


def main() -> None:
    global LOG, MODE
    port, LOG = int(sys.argv[1]), sys.argv[2]
    MODE = sys.argv[3] if len(sys.argv) > 3 else "ok"
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
