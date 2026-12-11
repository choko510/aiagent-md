"""Pure-Python HMAC-SHA256 RPC client for communicating with the standalone ASR worker.

ZERO ``numpy`` and ZERO ``onnxruntime`` imports: safe to import inside the standard
API container without the optional ``[asr]`` dependency extra.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import os
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from aiagent_core.rpc import RpcClient
from aiagent_domain.rpcwire import RpcAuthError, RpcError

from aiagent_multimodal.asr.contracts import (
    AsrDecodingMode,
    AsrError,
    AsrErrorCode,
    AsrJobState,
    CancellationToken,
)

DEFAULT_UPLOAD_CHUNK_BYTES: int = 1024 * 1024  # 1 MiB raw -> ~1.33 MiB base64 (< 4 MiB MAX_FRAME)
DEFAULT_RPC_CALLER: str = "api"
DEFAULT_RPC_TIMEOUT_SECONDS: float = 120.0
DEFAULT_POLL_INTERVAL_SECONDS: float = 0.05


def load_rpc_key_from_env(
    env_var: str = "AIAGENT_API_ASR_RPC_KEY",
    *,
    env: dict[str, str] | None = None,
) -> bytes:
    """Load >= 32-byte hex RPC key from ``<env_var>`` or ``<env_var>_FILE``."""
    source = os.environ if env is None else env
    raw = source.get(env_var, "").strip()
    if not raw:
        key_file = source.get(f"{env_var}_FILE", "").strip()
        if key_file:
            raw = Path(key_file).read_text(encoding="utf-8").strip()
    if not raw:
        raise AsrError(
            AsrErrorCode.WORKER_UNAVAILABLE,
            f"ASR worker RPC key is not configured ({env_var} or {env_var}_FILE)",
            retryable=False,
        )
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise AsrError(
            AsrErrorCode.WORKER_UNAVAILABLE,
            "ASR worker RPC key must be valid hex",
            retryable=False,
        ) from exc
    if len(key) < 32:
        raise AsrError(
            AsrErrorCode.WORKER_UNAVAILABLE,
            "ASR worker RPC key must be at least 32 bytes",
            retryable=False,
        )
    return key


def _translate_rpc_error(exc: Exception) -> AsrError:
    if isinstance(exc, AsrError):
        return exc
    if isinstance(exc, RpcAuthError):
        return AsrError(
            AsrErrorCode.WORKER_UNAVAILABLE,
            "ASR worker RPC authentication failed",
            retryable=False,
            details={"rpc_auth_error": str(exc)},
        )
    if isinstance(exc, RpcError):
        # Attempt to reconstruct a structured AsrError returned by the worker.
        try:
            asr_code = AsrErrorCode(exc.code)
        except ValueError:
            return AsrError(
                AsrErrorCode.WORKER_UNAVAILABLE,
                "ASR worker is currently unavailable",
                retryable=True,
                details={"rpc_code": exc.code},
            )
        message = exc.message or asr_code.value
        retryable = asr_code in {
            AsrErrorCode.QUEUE_FULL,
            AsrErrorCode.TIMEOUT,
            AsrErrorCode.OUT_OF_MEMORY,
            AsrErrorCode.WORKER_UNAVAILABLE,
            AsrErrorCode.RATE_LIMITED,
        }
        details: dict[str, Any] = {}
        if exc.message.startswith("{"):
            try:
                parsed = json.loads(exc.message)
                if isinstance(parsed, dict):
                    message = str(parsed.get("message") or message)
                    if isinstance(parsed.get("retryable"), bool):
                        retryable = parsed["retryable"]
                    if "retryAfterSeconds" in parsed:
                        details["retryAfterSeconds"] = parsed["retryAfterSeconds"]
            except json.JSONDecodeError:
                pass
        return AsrError(asr_code, message, retryable=retryable, details=details)

    if isinstance(exc, (OSError, TimeoutError, ConnectionError)):
        return AsrError(
            AsrErrorCode.WORKER_UNAVAILABLE,
            "ASR worker is currently unavailable",
            retryable=True,
            details={"exception_type": type(exc).__name__},
        )
    return AsrError(
        AsrErrorCode.WORKER_UNAVAILABLE,
        "ASR worker request failed",
        retryable=True,
        details={"exception_type": type(exc).__name__},
    )


class RemoteAsrClient:
    """Async HMAC-SHA256 RPC client for delegating ASR operations to ``asr-worker``."""

    def __init__(
        self,
        endpoint: str,
        key: bytes,
        *,
        caller: str = DEFAULT_RPC_CALLER,
        timeout_seconds: float = DEFAULT_RPC_TIMEOUT_SECONDS,
        upload_chunk_bytes: int = DEFAULT_UPLOAD_CHUNK_BYTES,
        max_sync_workers: int = 8,
        rpc_client: Any | None = None,
    ) -> None:
        if len(key) < 32:
            raise ValueError("ASR RPC key must be at least 32 bytes")
        self._endpoint = endpoint
        self._caller = caller
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._upload_chunk_bytes = max(64 * 1024, min(int(upload_chunk_bytes), 2 * 1024 * 1024))
        self._client: Any = (
            rpc_client if rpc_client is not None else RpcClient(endpoint, caller, key, timeout_s=self._timeout_seconds)
        )
        self._executor = ThreadPoolExecutor(max_workers=max(1, int(max_sync_workers)), thread_name_prefix="asr-rpc")
        self._closed = False

    @property
    def endpoint(self) -> str:
        return self._endpoint

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def _call(self, method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        if self._closed:
            raise AsrError(
                AsrErrorCode.WORKER_UNAVAILABLE,
                "ASR RPC client is closed",
                retryable=False,
            )
        payload = {} if body is None else dict(body)
        try:
            call_fn = self._client.call
            if inspect.iscoroutinefunction(call_fn):
                res = await call_fn(method, payload)
            else:
                loop = asyncio.get_running_loop()
                res = await loop.run_in_executor(self._executor, call_fn, method, payload)
                if inspect.isawaitable(res):
                    res = await res
            if not isinstance(res, dict):
                raise AsrError(
                    AsrErrorCode.WORKER_UNAVAILABLE,
                    "ASR worker returned malformed RPC payload",
                    retryable=True,
                )
            return res
        except Exception as exc:
            raise _translate_rpc_error(exc) from exc

    async def health(self) -> dict[str, Any]:
        return await self._call("asr.health", {})

    async def metrics(self) -> dict[str, Any]:
        return await self._call("asr.metrics", {})

    async def capabilities(self) -> dict[str, Any]:
        return await self._call("asr.capabilities", {})

    async def get_config(self) -> dict[str, Any]:
        return await self._call("asr.get_config", {})

    async def update_config(
        self,
        patch: dict[str, Any],
        *,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"patch": dict(patch)}
        if expected_generation is not None:
            body["expected_generation"] = int(expected_generation)
        return await self._call("asr.update_config", body)

    async def list_models(self, *, check_hashes: bool = False) -> dict[str, Any]:
        return await self._call("asr.list_models", {"check_hashes": bool(check_hashes)})

    async def download_model(self, model_id: str) -> dict[str, Any]:
        return await self._call("asr.download_model", {"model_id": model_id})

    async def delete_model(self, model_id: str) -> dict[str, Any]:
        return await self._call("asr.delete_model", {"model_id": model_id})

    async def upload_abort(self, upload_id: str) -> dict[str, Any]:
        return await self._call("asr.upload_abort", {"upload_id": upload_id})

    async def _best_effort_abort(self, upload_id: str) -> None:
        try:
            await asyncio.wait_for(
                self._call("asr.upload_abort", {"upload_id": upload_id}),
                timeout=5.0,
            )
        except Exception:
            pass

    async def upload_stream(
        self,
        chunks: AsyncIterator[bytes],
        filename: str,
        *,
        tenant_id: str,
        user_id: str,
        max_bytes: int,
        chunk_size: int = DEFAULT_UPLOAD_CHUNK_BYTES,
        on_bytes_reserved: Callable[[int], None] | None = None,
    ) -> tuple[str, int]:
        """Stream an async byte iterator directly to worker spool in bounded chunks without full buffering."""
        safe_filename = Path(filename or "upload.wav").name or "upload.wav"
        begin_res = await self._call(
            "asr.upload_begin",
            {
                "filename": safe_filename,
                "total_bytes": 0,
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        )
        upload_id = str(begin_res["upload_id"])
        eff_chunk_size = max(
            64 * 1024,
            min(
                int(chunk_size),
                self._upload_chunk_bytes,
                int(begin_res.get("chunk_size_bytes", self._upload_chunk_bytes)),
            ),
        )
        pending = bytearray()
        seq = 0
        total_sent = 0

        async def _flush_chunk(piece: bytes) -> None:
            nonlocal seq
            digest = hashlib.sha256(piece).hexdigest()
            await self._call(
                "asr.upload_chunk",
                {
                    "upload_id": upload_id,
                    "seq": seq,
                    "chunk_index": seq,
                    "sha256": digest,
                    "data_b64": base64.b64encode(piece).decode("ascii"),
                },
            )
            seq += 1

        try:
            async for raw in chunks:
                if not raw:
                    continue
                if total_sent + len(raw) > max_bytes:
                    raise AsrError(
                        AsrErrorCode.AUDIO_TOO_LONG,
                        f"Uploaded file exceeds max_input_bytes ({max_bytes}).",
                        retryable=False,
                    )
                if on_bytes_reserved is not None:
                    on_bytes_reserved(len(raw))
                total_sent += len(raw)
                pending.extend(raw)
                while len(pending) >= eff_chunk_size:
                    piece = bytes(pending[:eff_chunk_size])
                    del pending[:eff_chunk_size]
                    await _flush_chunk(piece)

            if pending:
                piece = bytes(pending)
                pending.clear()
                await _flush_chunk(piece)

            if total_sent == 0:
                raise AsrError(
                    AsrErrorCode.INVALID_AUDIO,
                    "Uploaded media file is empty.",
                    retryable=False,
                )
            return upload_id, total_sent
        except BaseException:
            await self._best_effort_abort(upload_id)
            raise

    async def submit_job_uploaded(
        self,
        upload_id: str,
        *,
        tenant_id: str,
        user_id: str,
        language: str = "ja",
        decoding_mode: AsrDecodingMode | str | None = None,
        is_video: bool = False,
        audio_track_index: int | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float | None = None,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a transcription job for an already-uploaded ``upload_id``; aborts upload on any error."""
        mode_val = decoding_mode.value if isinstance(decoding_mode, AsrDecodingMode) else decoding_mode
        submit_body: dict[str, Any] = {
            "upload_id": upload_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "language": language,
            "decoding_mode": mode_val,
            "is_video": bool(is_video),
            "audio_track_index": audio_track_index,
            "idempotency_key": idempotency_key,
            "timeout_seconds": timeout_seconds,
            "provider_id": provider_id,
        }
        try:
            return await self._call("asr.submit_job", submit_body)
        except BaseException:
            await self._best_effort_abort(upload_id)
            raise

    async def submit_transcription_job(
        self,
        audio_bytes: bytes,
        filename: str,
        tenant_id: str,
        user_id: str,
        language: str = "ja",
        decoding_mode: AsrDecodingMode | str | None = None,
        is_video: bool = False,
        audio_track_index: int | None = None,
        idempotency_key: str | None = None,
        *,
        timeout_seconds: float | None = None,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        """Stream ``audio_bytes`` in bounded 1 MiB chunks to worker spool and submit a job."""
        safe_filename = Path(filename or "upload.wav").name or "upload.wav"
        begin_res = await self._call(
            "asr.upload_begin",
            {
                "filename": safe_filename,
                "total_bytes": len(audio_bytes),
                "tenant_id": tenant_id,
                "user_id": user_id,
            },
        )
        upload_id = str(begin_res["upload_id"])
        chunk_size = min(
            self._upload_chunk_bytes,
            int(begin_res.get("chunk_size_bytes", self._upload_chunk_bytes)),
        )

        try:
            for seq, offset in enumerate(range(0, len(audio_bytes), chunk_size)):
                chunk = audio_bytes[offset : offset + chunk_size]
                await self._call(
                    "asr.upload_chunk",
                    {
                        "upload_id": upload_id,
                        "seq": seq,
                        "chunk_index": seq,
                        "sha256": hashlib.sha256(chunk).hexdigest(),
                        "data_b64": base64.b64encode(chunk).decode("ascii"),
                    },
                )
        except BaseException:
            await self._best_effort_abort(upload_id)
            raise

        return await self.submit_job_uploaded(
            upload_id,
            tenant_id=tenant_id,
            user_id=user_id,
            language=language,
            decoding_mode=decoding_mode,
            is_video=is_video,
            audio_track_index=audio_track_index,
            idempotency_key=idempotency_key,
            timeout_seconds=timeout_seconds,
            provider_id=provider_id,
        )

    async def get_job(self, job_id: str, tenant_id: str, user_id: str) -> dict[str, Any]:
        return await self._call(
            "asr.get_job",
            {"job_id": job_id, "tenant_id": tenant_id, "user_id": user_id},
        )

    async def cancel_job(self, job_id: str, tenant_id: str, user_id: str) -> dict[str, Any]:
        return await self._call(
            "asr.cancel_job",
            {"job_id": job_id, "tenant_id": tenant_id, "user_id": user_id},
        )

    async def _poll_job_until_terminal(
        self,
        job_id: str,
        *,
        tenant_id: str,
        user_id: str,
        eff_timeout: float,
        cancel_token: CancellationToken | None,
        poll_interval_seconds: float,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.1, float(eff_timeout))
        while True:
            if cancel_token is not None and cancel_token.is_cancelled:
                try:
                    await self.cancel_job(job_id, tenant_id, user_id)
                except Exception:
                    pass
                cancel_token.raise_if_cancelled()

            if time.monotonic() > deadline:
                try:
                    await self.cancel_job(job_id, tenant_id, user_id)
                except Exception:
                    pass
                raise AsrError(
                    AsrErrorCode.TIMEOUT,
                    "ASR transcription timed out waiting for worker",
                    retryable=True,
                )

            job = await self.get_job(job_id, tenant_id, user_id)
            state_raw = str(job.get("state", ""))
            try:
                state = AsrJobState(state_raw)
            except ValueError:
                state = AsrJobState.RUNNING

            if state.is_terminal:
                if state is AsrJobState.COMPLETED:
                    return job
                if state is AsrJobState.CANCELLED:
                    raise AsrError(AsrErrorCode.CANCELLED, "ASR job was cancelled", retryable=False)
                err_obj = job.get("error") or {}
                err_code_raw = str(err_obj.get("code", AsrErrorCode.INFERENCE_FAILED.value))
                try:
                    err_code = AsrErrorCode(err_code_raw)
                except ValueError:
                    err_code = AsrErrorCode.INFERENCE_FAILED
                err_msg = str(err_obj.get("message") or "ASR worker job failed")
                retryable = bool(err_obj.get("retryable", False))
                raise AsrError(err_code, err_msg, retryable=retryable)

            await asyncio.sleep(max(0.01, float(poll_interval_seconds)))

    async def transcribe_uploaded_sync(
        self,
        upload_id: str,
        *,
        tenant_id: str,
        user_id: str,
        language: str = "ja",
        decoding_mode: AsrDecodingMode | str | None = None,
        is_video: bool = False,
        audio_track_index: int | None = None,
        idempotency_key: str | None = None,
        timeout_seconds: float | None = None,
        provider_id: str | None = None,
        cancel_token: CancellationToken | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> dict[str, Any]:
        """Submit an already-uploaded ``upload_id`` and poll until terminal state or timeout/cancel."""
        if cancel_token is not None and cancel_token.is_cancelled:
            await self._best_effort_abort(upload_id)
            cancel_token.raise_if_cancelled()

        eff_timeout = timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        submitted = await self.submit_job_uploaded(
            upload_id,
            tenant_id=tenant_id,
            user_id=user_id,
            language=language,
            decoding_mode=decoding_mode,
            is_video=is_video,
            audio_track_index=audio_track_index,
            idempotency_key=idempotency_key,
            timeout_seconds=eff_timeout,
            provider_id=provider_id,
        )
        job_id = str(submitted["job_id"])
        return await self._poll_job_until_terminal(
            job_id,
            tenant_id=tenant_id,
            user_id=user_id,
            eff_timeout=eff_timeout,
            cancel_token=cancel_token,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def transcribe_sync(
        self,
        audio_bytes: bytes,
        filename: str,
        tenant_id: str,
        user_id: str,
        language: str = "ja",
        decoding_mode: AsrDecodingMode | str | None = None,
        is_video: bool = False,
        audio_track_index: int | None = None,
        idempotency_key: str | None = None,
        *,
        timeout_seconds: float | None = None,
        provider_id: str | None = None,
        cancel_token: CancellationToken | None = None,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ) -> dict[str, Any]:
        """Submit a transcription job to the worker and poll until terminal state or timeout/cancel."""
        if cancel_token is not None:
            cancel_token.raise_if_cancelled()

        eff_timeout = timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        submitted = await self.submit_transcription_job(
            audio_bytes=audio_bytes,
            filename=filename,
            tenant_id=tenant_id,
            user_id=user_id,
            language=language,
            decoding_mode=decoding_mode,
            is_video=is_video,
            audio_track_index=audio_track_index,
            idempotency_key=idempotency_key,
            timeout_seconds=eff_timeout,
            provider_id=provider_id,
        )
        job_id = str(submitted["job_id"])
        return await self._poll_job_until_terminal(
            job_id,
            tenant_id=tenant_id,
            user_id=user_id,
            eff_timeout=eff_timeout,
            cancel_token=cancel_token,
            poll_interval_seconds=poll_interval_seconds,
        )

    async def rt_open(
        self,
        tenant_id: str,
        user_id: str,
        language: str = "ja",
        decoding_mode: AsrDecodingMode | str | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        mode_val = decoding_mode.value if isinstance(decoding_mode, AsrDecodingMode) else decoding_mode
        return await self._call(
            "asr.rt_open",
            {
                "tenant_id": tenant_id,
                "user_id": user_id,
                "language": language,
                "decoding_mode": mode_val,
                "session_id": session_id,
            },
        )

    async def rt_push(
        self,
        session_id: str,
        tenant_id: str,
        pcm_b64: str,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        if not user_id or not user_id.strip():
            raise ValueError("user_id is required for rt_push")
        return await self._call(
            "asr.rt_push",
            {
                "session_id": session_id,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "pcm_b64": pcm_b64,
            },
        )

    async def rt_reset(
        self,
        session_id: str,
        tenant_id: str,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        if not user_id or not user_id.strip():
            raise ValueError("user_id is required for rt_reset")
        return await self._call(
            "asr.rt_reset",
            {"session_id": session_id, "tenant_id": tenant_id, "user_id": user_id},
        )

    async def rt_finish(
        self,
        session_id: str,
        tenant_id: str,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        if not user_id or not user_id.strip():
            raise ValueError("user_id is required for rt_finish")
        return await self._call(
            "asr.rt_finish",
            {"session_id": session_id, "tenant_id": tenant_id, "user_id": user_id},
        )

    async def rt_close(
        self,
        session_id: str,
        tenant_id: str,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        if not user_id or not user_id.strip():
            raise ValueError("user_id is required for rt_close")
        return await self._call(
            "asr.rt_close",
            {"session_id": session_id, "tenant_id": tenant_id, "user_id": user_id},
        )


__all__ = [
    "DEFAULT_POLL_INTERVAL_SECONDS",
    "DEFAULT_RPC_CALLER",
    "DEFAULT_RPC_TIMEOUT_SECONDS",
    "DEFAULT_UPLOAD_CHUNK_BYTES",
    "RemoteAsrClient",
    "load_rpc_key_from_env",
]
