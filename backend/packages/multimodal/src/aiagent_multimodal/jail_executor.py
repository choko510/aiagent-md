"""Subprocess-isolated ParserExecutor with scrubbed environment and hard kill on timeout."""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .errors import MmiError
from .parsers.base import Document, ParseInput

_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
_MAX_STDERR_BYTES = 8 * 1024
_ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR", "TESSDATA_PREFIX")


def _drain_bounded(
    pipe: Any,
    *,
    limit: int,
    out: bytearray,
    overflow: threading.Event,
    on_overflow: Any,
) -> None:
    try:
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                break
            if len(out) + len(chunk) > limit:
                overflow.set()
                on_overflow()
                break
            out.extend(chunk)
    except OSError:
        pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


class SubprocessJailParserExecutor:
    """Runs parsing in a short-lived, scrubbed child process that is killed as a group on timeout/cancel."""

    def __init__(self, *, strict_linux: bool = False) -> None:
        self.strict_linux = strict_linux
        self._lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[bytes]] = {}

    @property
    def isolation_label(self) -> str:
        if self.strict_linux and sys.platform.startswith("linux"):
            return "linux_jail"
        return "subprocess_rlimit"

    def _scrubbed_env(self, tmpdir: str) -> dict[str, str]:
        env: dict[str, str] = {
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": tmpdir,
            "TEMP": tmpdir,
            "TMP": tmpdir,
        }
        for key in _ENV_ALLOWLIST:
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env

    @staticmethod
    def _kill_proc_group(proc: subprocess.Popen[bytes]) -> None:
        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                proc.kill()
        else:
            proc.kill()

    def kill_all(self) -> int:
        with self._lock:
            procs = list(self._active.values())
        killed = 0
        for proc in procs:
            if proc.poll() is None:
                self._kill_proc_group(proc)
                killed += 1
        return killed

    def execute(
        self,
        inp: ParseInput,
        deadline_monotonic: float,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Document:
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0.0:
            raise MmiError("PARSE_TIMEOUT", "parse deadline expired before start", retryable=True)
        if cancel_event is not None and cancel_event.is_set():
            raise MmiError("CANCELLED", "parse cancelled before start")

        with tempfile.TemporaryDirectory(prefix="mmi-jail-") as workdir:
            payload: dict[str, Any] = {
                "sourceArtifactId": inp.source_artifact_id,
                "sourceSha256": inp.source_sha256,
                "format": inp.format,
                "dataB64": base64.b64encode(inp.data).decode("ascii"),
                "parserRevision": inp.parser_revision,
                "buildDigest": inp.build_digest,
                "policyRevision": inp.policy_revision,
                "limits": dataclasses.asdict(inp.limits),
                "options": dict(inp.options),
                "encoding": inp.encoding,
                "delimiter": inp.delimiter,
                "remainingSeconds": remaining,
                "workdir": str(Path(workdir)),
                "strictLinux": self.strict_linux,
            }
            raw_in = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            proc = subprocess.Popen(
                [sys.executable, "-I", "-m", "aiagent_multimodal._worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=workdir,
                env=self._scrubbed_env(workdir),
                start_new_session=(os.name == "posix"),
            )
            with self._lock:
                self._active[proc.pid] = proc
            stdout_buf = bytearray()
            stderr_buf = bytearray()
            stdout_overflow = threading.Event()
            stderr_overflow = threading.Event()

            def _kill_now() -> None:
                self._kill_proc_group(proc)

            out_reader = threading.Thread(
                target=_drain_bounded,
                kwargs={
                    "pipe": proc.stdout,
                    "limit": _MAX_OUTPUT_BYTES,
                    "out": stdout_buf,
                    "overflow": stdout_overflow,
                    "on_overflow": _kill_now,
                },
                daemon=True,
            )
            err_reader = threading.Thread(
                target=_drain_bounded,
                kwargs={
                    "pipe": proc.stderr,
                    "limit": _MAX_STDERR_BYTES,
                    "out": stderr_buf,
                    "overflow": stderr_overflow,
                    "on_overflow": _kill_now,
                },
                daemon=True,
            )

            def _write_stdin() -> None:
                assert proc.stdin is not None
                try:
                    proc.stdin.write(raw_in)
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except (OSError, ValueError):
                        pass

            stdin_writer = threading.Thread(target=_write_stdin, daemon=True)
            out_reader.start()
            err_reader.start()
            stdin_writer.start()
            try:
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        break
                    if cancel_event is not None and cancel_event.is_set():
                        self._kill_proc_group(proc)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
                        raise MmiError("CANCELLED", "parse cancelled during execution")
                    if time.monotonic() >= deadline_monotonic:
                        self._kill_proc_group(proc)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
                        raise MmiError("PARSE_TIMEOUT", "subprocess parser exceeded wall-clock budget", retryable=True)
                    time.sleep(0.02)
            finally:
                if proc.poll() is None:
                    self._kill_proc_group(proc)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                stdin_writer.join(timeout=1.0)
                out_reader.join(timeout=1.0)
                err_reader.join(timeout=1.0)
                with self._lock:
                    self._active.pop(proc.pid, None)

        if cancel_event is not None and cancel_event.is_set():
            raise MmiError("CANCELLED", "parse cancelled during execution")
        if stdout_overflow.is_set() or stderr_overflow.is_set():
            raise MmiError("EXPANSION_LIMIT", "isolated parser output exceeded byte budget")
        if proc.returncode != 0:
            raise MmiError("PARSER_CRASH", f"isolated parser exited with status {proc.returncode}")
        try:
            resp = json.loads(bytes(stdout_buf).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise MmiError("PARSER_CRASH", "invalid worker output (redacted)") from exc
        if not isinstance(resp, dict) or not resp.get("ok"):
            code = str(resp.get("code") or "PARSER_CRASH") if isinstance(resp, dict) else "PARSER_CRASH"
            msg = (
                str(resp.get("message") or "isolated parser failed")
                if isinstance(resp, dict)
                else "isolated parser failed"
            )
            retryable = bool(resp.get("retryable", False)) if isinstance(resp, dict) else False
            raise MmiError(code, msg, retryable=retryable)
        try:
            return Document.from_dict(resp["document"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MmiError("PARSER_CRASH", "malformed worker document payload") from exc
