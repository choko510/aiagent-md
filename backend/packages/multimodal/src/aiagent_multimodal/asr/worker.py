"""Standalone ASR worker HTTP entrypoint (``python -m aiagent_multimodal.asr.worker``).

Starts a lightweight stdlib ``ThreadingHTTPServer`` exposing ``/healthz``,
``/readyz``, and ``/metrics`` without eagerly downloading or loading ONNX models
on startup.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import FrameType
from typing import Any

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import AsrError, AsrProviderRegistry
from aiagent_multimodal.asr.kanaria import KanariaAsrProvider
from aiagent_multimodal.asr.model_manager import AsrModelManager
from aiagent_multimodal.asr.observability import AsrMetrics
from aiagent_multimodal.asr.scheduler import AsrInferenceScheduler

DEFAULT_WORKER_HOST: str = "127.0.0.1"
DEFAULT_WORKER_PORT: int = 9110


def _env_enabled() -> bool:
    raw = os.environ.get("AIAGENT_ASR_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class AsrWorkerRuntime:
    """Lifecycle container for the standalone native ASR worker process."""

    def __init__(
        self,
        config: AsrConfig | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self._config = config if config is not None else AsrConfig.from_env()
        self._enabled = (
            bool(enabled) if enabled is not None else (bool(getattr(self._config, "enabled", True)) and _env_enabled())
        )
        if host is not None:
            self._host = host
        else:
            env_host = os.environ.get("AIAGENT_ASR_WORKER_HOST") or os.environ.get("AIAGENT_ASR_HOST") or ""
            self._host = env_host.strip() or DEFAULT_WORKER_HOST

        if port is not None:
            self._port = int(port)
        else:
            raw_port = (os.environ.get("AIAGENT_ASR_WORKER_PORT") or os.environ.get("AIAGENT_ASR_PORT") or "").strip()
            self._port = int(raw_port) if raw_port else DEFAULT_WORKER_PORT

        self._metrics = AsrMetrics()
        self._model_manager = AsrModelManager(
            self._config.model_cache_dir,
            offline_mode=self._config.offline_mode,
        )
        self._kanaria = KanariaAsrProvider(self._config, self._model_manager)
        self._registry = AsrProviderRegistry()
        self._registry.register(self._kanaria)
        self._scheduler = AsrInferenceScheduler(self._kanaria, self._config, self._metrics)

        self._server: ThreadingHTTPServer | None = None
        self._stop_lock = threading.Lock()
        self._stopped: bool = False

    @property
    def config(self) -> AsrConfig:
        """Return active worker ASR configuration."""
        return self._config

    @property
    def metrics(self) -> AsrMetrics:
        """Return worker operational metrics."""
        return self._metrics

    @property
    def scheduler(self) -> AsrInferenceScheduler:
        """Return worker inference scheduler."""
        return self._scheduler

    @property
    def server_address(self) -> tuple[str, int]:
        """Return bound ``(host, port)`` tuple."""
        if self._server is not None:
            addr = self._server.server_address
            return (str(addr[0]), int(addr[1]))
        return (self._host, self._port)

    def healthz_payload(self) -> dict[str, Any]:
        """Return liveness probe payload."""
        return {"status": "ok"}

    def readyz_payload(self) -> dict[str, Any]:
        """Return readiness probe payload without triggering model download or load."""
        if not self._enabled:
            return {
                "status": "disabled",
                "asr_enabled": False,
                "model_loaded": False,
                "model_installed": False,
            }

        model_loaded = self._kanaria.is_loaded()
        try:
            verification = self._model_manager.verify_model(self._config.model_id, check_hashes=False)
            model_installed = verification.is_valid
        except AsrError:
            model_installed = False

        status = "ready" if model_installed else "model_not_downloaded"
        return {
            "status": status,
            "asr_enabled": True,
            "model_loaded": model_loaded,
            "model_installed": model_installed,
        }

    def metrics_payload(self) -> dict[str, Any]:
        """Return zero-PII operational metrics snapshot."""
        return self._metrics.snapshot()

    def build_server(self) -> ThreadingHTTPServer:
        """Create and bind the ``ThreadingHTTPServer`` without blocking."""
        runtime = self

        class _AsrWorkerRequestHandler(BaseHTTPRequestHandler):
            def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                route = self.path.split("?", 1)[0]
                if route == "/healthz":
                    self._send_json(200, runtime.healthz_payload())
                elif route == "/readyz":
                    self._send_json(200, runtime.readyz_payload())
                elif route == "/metrics":
                    self._send_json(200, runtime.metrics_payload())
                else:
                    self._send_json(404, {"error": "not_found"})

            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

        server = ThreadingHTTPServer((self._host, self._port), _AsrWorkerRequestHandler)
        self._server = server
        return server

    def request_server_shutdown(self) -> None:
        """Signal the HTTP server loop to exit without tearing down the scheduler from a foreign thread."""
        server = self._server
        if server is not None:
            server.shutdown()

    def serve_forever(self) -> None:
        """Start the HTTP server and block until shutdown, then run synchronous cleanup."""
        server = self._server if self._server is not None else self.build_server()
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            self.stop()

    def stop(self) -> None:
        """Stop HTTP server and shut down the ASR scheduler cleanly on the caller's thread."""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            server = self._server
            self._server = None

        if server is not None:
            server.shutdown()
            server.server_close()

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._scheduler.shutdown())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def main() -> int:
    """CLI entrypoint for ``python -m aiagent_multimodal.asr.worker``."""
    runtime = AsrWorkerRuntime()
    runtime.build_server()

    def _handle_signal(_signum: int, _frame: FrameType | None) -> None:
        threading.Thread(
            target=runtime.request_server_shutdown,
            name="asr-worker-http-shutdown",
            daemon=True,
        ).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        runtime.serve_forever()
    except KeyboardInterrupt:
        runtime.stop()
    return 0


__all__ = [
    "DEFAULT_WORKER_HOST",
    "DEFAULT_WORKER_PORT",
    "AsrWorkerRuntime",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
