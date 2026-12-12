"""Subprocess-isolated artifact rendering worker with wall timeout, max output cap, and cancel kill."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .contracts import (
    MIME_TYPES,
    ArtifactFormat,
    ArtifactGenError,
    ArtifactManifestV1,
    GenerationLimits,
    InspectionReportV1,
    validate_plan,
)
from .inspector import inspect_artifact
from .renderers import render_plan

_MAX_STDOUT_BYTES = 1 * 1024 * 1024
_MAX_STDERR_BYTES = 16 * 1024
_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "SYSTEMROOT",
    "WINDIR",
    "FONTCONFIG_PATH",
    "AIAGENT_ARTIFACT_GEN_CJK_FONT_PATH",
    "AIAGENT_ARTIFACT_GEN_DISABLE_VISUAL_QA",
    "AIAGENT_DECKCRAFT_MCP_BIN",
    "AIAGENT_DECKCRAFT_MCP_SHA256",
    "AIAGENT_DECKCRAFT_ISOLATED",
)


@dataclass(frozen=True, slots=True)
class WorkerResult:
    content: bytes
    manifest: ArtifactManifestV1
    inspection: InspectionReportV1


class ArtifactWorker(Protocol):
    def execute(
        self,
        *,
        fmt: ArtifactFormat,
        plan_dict: dict[str, Any],
        images: dict[str, bytes],
        parent_artifact_id: str | None,
        limits: GenerationLimits,
        timeout_seconds: float,
        cancel_event: threading.Event | None = None,
        allow_defects: bool = False,
    ) -> WorkerResult: ...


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


class SubprocessArtifactWorker:
    """Executes rendering and post-write inspection inside a short-lived scrubbed child process."""

    def __init__(self, *, cmd_override: Sequence[str] | None = None) -> None:
        self._cmd_override = list(cmd_override) if cmd_override is not None else None
        self._lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[bytes]] = {}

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

    @staticmethod
    def _scrubbed_env(workdir: str) -> dict[str, str]:
        mpl_dir = Path(workdir) / "mplconfig"
        mpl_dir.mkdir(parents=True, exist_ok=True)
        env: dict[str, str] = {
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "MPLCONFIGDIR": str(mpl_dir),
            "TMPDIR": workdir,
            "TEMP": workdir,
            "TMP": workdir,
            "HOME": workdir,
        }
        for key in _ENV_ALLOWLIST:
            val = os.environ.get(key)
            if val:
                env[key] = val
        return env

    def execute(
        self,
        *,
        fmt: ArtifactFormat,
        plan_dict: dict[str, Any],
        images: dict[str, bytes],
        parent_artifact_id: str | None,
        limits: GenerationLimits,
        timeout_seconds: float,
        cancel_event: threading.Event | None = None,
        allow_defects: bool = False,
    ) -> WorkerResult:
        eff_timeout = min(max(0.1, float(timeout_seconds)), limits.wall_timeout_seconds)
        deadline = time.monotonic() + eff_timeout
        if cancel_event is not None and cancel_event.is_set():
            raise ArtifactGenError("CANCELLED", "artifact generation cancelled before worker start", http_status=409)

        with tempfile.TemporaryDirectory(prefix="artgen-worker-") as workdir:
            out_path = Path(workdir) / "output.bin"
            payload = {
                "format": fmt,
                "plan": plan_dict,
                "imagesB64": {k: base64.b64encode(v).decode("ascii") for k, v in images.items()},
                "parentArtifactId": parent_artifact_id,
                "maxOutputBytes": limits.max_output_bytes,
                "outputPath": str(out_path),
            }
            raw_in = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            cmd = self._cmd_override or [sys.executable, "-I", "-m", "aiagent_artifact_generation.worker", "--child"]
            proc = subprocess.Popen(  # noqa: S603
                cmd,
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
                    "limit": _MAX_STDOUT_BYTES,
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
                        raise ArtifactGenError("CANCELLED", "artifact generation cancelled", http_status=409)
                    if time.monotonic() >= deadline:
                        self._kill_proc_group(proc)
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            pass
                        raise ArtifactGenError(
                            "GENERATION_TIMEOUT",
                            "artifact generation worker exceeded wall-clock timeout",
                            http_status=504,
                            retryable=True,
                        )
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
                raise ArtifactGenError("CANCELLED", "artifact generation cancelled", http_status=409)
            if stdout_overflow.is_set() or stderr_overflow.is_set():
                raise ArtifactGenError("MAX_INPUT", "worker output exceeded stream limit", http_status=413)
            if proc.returncode != 0:
                raise ArtifactGenError(
                    "WORKER_CRASH",
                    f"isolated artifact worker exited with status {proc.returncode}",
                    http_status=500,
                )
            try:
                resp = json.loads(bytes(stdout_buf).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ArtifactGenError("WORKER_CRASH", "malformed worker response", http_status=500) from exc

            if not isinstance(resp, dict) or not resp.get("ok"):
                code = str(resp.get("code") or "WORKER_CRASH") if isinstance(resp, dict) else "WORKER_CRASH"
                msg = (
                    str(resp.get("message") or "isolated worker failed")
                    if isinstance(resp, dict)
                    else "isolated worker failed"
                )
                status = (
                    422 if code in {"INVALID_PLAN", "POLICY_DENIED", "IMAGE_NOT_FOUND", "UNSUPPORTED_FORMAT"} else 500
                )
                raise ArtifactGenError(code, msg, http_status=status)

            if not out_path.is_file() or out_path.is_symlink():
                raise ArtifactGenError("WORKER_CRASH", "worker did not produce a valid regular output file")
            content = out_path.read_bytes()
            if not content or len(content) > limits.max_output_bytes:
                raise ArtifactGenError("MAX_INPUT", "generated artifact exceeded max_output_bytes", http_status=413)
            manifest = ArtifactManifestV1.from_dict(resp["manifest"])
            inspection = InspectionReportV1.from_dict(resp["inspection"])
            actual_sha = hashlib.sha256(content).hexdigest()
            if actual_sha != manifest.sha256 or len(content) != manifest.byte_size:
                raise ArtifactGenError("VERIFICATION_FAILED", "generated artifact failed parent integrity check")
            if not allow_defects and not inspection.passed:
                raise ArtifactGenError("VERIFICATION_FAILED", "generated artifact failed parent integrity check")
            return WorkerResult(content=content, manifest=manifest, inspection=inspection)


def _apply_posix_rlimits(max_output_bytes: int) -> None:
    if os.name != "posix":
        return
    try:
        import resource

        fsize = max(max_output_bytes * 2, 64 * 1024 * 1024)
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    except Exception:
        pass


def _run_child() -> int:
    try:
        raw_req = sys.stdin.buffer.read(40 * 1024 * 1024)
        req = json.loads(raw_req.decode("utf-8"))
        fmt: ArtifactFormat = req["format"]
        plan_dict: dict[str, Any] = req["plan"]
        parent_artifact_id: str | None = req.get("parentArtifactId")
        max_output_bytes = int(req.get("maxOutputBytes", 25 * 1024 * 1024))
        out_path = Path(req["outputPath"]).resolve()
        cwd = Path.cwd().resolve()
        if not out_path.is_relative_to(cwd):
            raise ArtifactGenError("UNSAFE_PATH", "outputPath escaped worker directory")
        _apply_posix_rlimits(max_output_bytes)

        images: dict[str, bytes] = {}
        for k, v_b64 in dict(req.get("imagesB64") or {}).items():
            images[str(k)] = base64.b64decode(str(v_b64), validate=True)

        plan = validate_plan(fmt, plan_dict)
        outcome = render_plan(fmt, plan, images=images, output_path=out_path)
        content = out_path.read_bytes()
        if len(content) > max_output_bytes:
            out_path.unlink(missing_ok=True)
            raise ArtifactGenError("MAX_INPUT", "generated output exceeded max_output_bytes", http_status=413)

        inspection = inspect_artifact(
            content,
            fmt,
            plan,
            font_status=outcome.font_status,
            warnings=outcome.warnings,
        )
        manifest = ArtifactManifestV1(
            format=fmt,
            mime_type=MIME_TYPES[fmt],
            byte_size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
            renderer=outcome.renderer,
            renderer_version=outcome.renderer_version,
            font_status=outcome.font_status,
            warnings=list(outcome.warnings),
            parent_artifact_id=parent_artifact_id,
            formulas_evaluated=outcome.formulas_evaluated,
        )
        sys.stdout.buffer.write(
            json.dumps(
                {
                    "ok": True,
                    "manifest": manifest.to_dict(),
                    "inspection": inspection.to_dict(),
                },
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        )
        sys.stdout.buffer.flush()
        return 0
    except ArtifactGenError as exc:
        sys.stdout.buffer.write(
            json.dumps(
                {"ok": False, "code": exc.code, "message": exc.message},
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        )
        sys.stdout.buffer.flush()
        return 0
    except Exception as exc:
        sys.stdout.buffer.write(
            json.dumps(
                {"ok": False, "code": "WORKER_CRASH", "message": f"{type(exc).__name__}: {exc}"[:300]},
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        )
        sys.stdout.buffer.flush()
        return 0


def main() -> None:
    if "--child" in sys.argv:
        raise SystemExit(_run_child())
    raise SystemExit(2)


if __name__ == "__main__":
    main()
