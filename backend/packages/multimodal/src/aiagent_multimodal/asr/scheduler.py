from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, replace

from aiagent_multimodal.asr.config import AsrConfig
from aiagent_multimodal.asr.contracts import (
    AsrError,
    AsrErrorCode,
    AsrJobPriority,
    AsrJobState,
    AsrProvider,
    CancellationToken,
    TranscriptionProgress,
    TranscriptionRequest,
    TranscriptionResult,
)
from aiagent_multimodal.asr.observability import AsrMetrics

INTERACTIVE_FAIRNESS_BURST = 3


@dataclass(slots=True)
class _QueuedJob:
    request: TranscriptionRequest
    cancel_token: CancellationToken
    future: asyncio.Future[TranscriptionResult]
    enqueued_at: float
    in_flight: bool = False
    timed_out: bool = False
    metric_finalized: bool = False


class AsrInferenceScheduler:
    """Async inference scheduler managing a single shared ASR provider per worker.

    Features:
    - Bounded priority queue (`INTERACTIVE` > `BATCH` with 3:1 starvation fairness).
    - Dynamically adjustable concurrency target (`apply_config`) without corrupting in-flight slots.
    - Lazy model loading on first inference job.
    - Background idle-unload timer (`config.idle_unload_seconds > 0`).
    - Cooperative cancellation with immediate queued-job eviction and prompt in-flight caller
      resolution while holding the concurrency slot until the worker thread actually exits.
    """

    def __init__(
        self,
        provider: AsrProvider,
        config: AsrConfig | None = None,
        metrics: AsrMetrics | None = None,
    ) -> None:
        self._provider = provider
        self._config = config if config is not None else AsrConfig()
        self._config.validate()
        self._metrics = metrics if metrics is not None else AsrMetrics()

        self._interactive_queue: deque[_QueuedJob] = deque()
        self._batch_queue: deque[_QueuedJob] = deque()
        self._consecutive_interactive: int = 0
        self._active_count: int = 0
        self._closed: bool = False

        self._max_concurrency: int = max(1, int(self._config.max_concurrency))
        self._worker_tasks: set[asyncio.Task[None]] = set()
        self._idle_task: asyncio.Task[None] | None = None
        self._load_lock = asyncio.Lock()

    @property
    def metrics(self) -> AsrMetrics:
        return self._metrics

    @property
    def config(self) -> AsrConfig:
        return self._config

    @property
    def queued_count(self) -> int:
        return len(self._interactive_queue) + len(self._batch_queue)

    @property
    def active_count(self) -> int:
        return self._active_count

    def apply_config(self, new_config: AsrConfig) -> None:
        """Dynamically update scheduler limits and idle-unload settings without disrupting in-flight jobs."""
        new_config.validate()
        old_idle = self._config.idle_unload_seconds
        self._config = new_config
        self._max_concurrency = max(1, int(new_config.max_concurrency))

        if new_config.idle_unload_seconds != old_idle:
            self._cancel_idle_timer()
            self._maybe_schedule_idle_unload()

        # If concurrency target increased while work is queued, spawn additional workers.
        self._schedule_dispatch()

    def _cancel_idle_timer(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    def _maybe_schedule_idle_unload(self) -> None:
        if self._closed or self._config.idle_unload_seconds <= 0.0:
            return
        if self._active_count > 0 or self.queued_count > 0:
            return
        if not self._provider.is_loaded():
            return

        self._cancel_idle_timer()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_task = asyncio.create_task(self._idle_unload_worker())

    async def _idle_unload_worker(self) -> None:
        try:
            await asyncio.sleep(self._config.idle_unload_seconds)
            if self._closed or self._active_count > 0 or self.queued_count > 0:
                return
            async with self._load_lock:
                if self._active_count > 0 or self.queued_count > 0:
                    return
                if self._provider.is_loaded():
                    await asyncio.to_thread(self._provider.unload)
                    self._metrics.record_model_unload(idle=True)
        except asyncio.CancelledError:
            return

    def _remove_queued_job(self, job: _QueuedJob) -> bool:
        for queue in (self._interactive_queue, self._batch_queue):
            try:
                queue.remove(job)
                return True
            except ValueError:
                continue
        return False

    def _pop_next_job(self) -> _QueuedJob | None:
        has_interactive = bool(self._interactive_queue)
        has_batch = bool(self._batch_queue)
        if not has_interactive and not has_batch:
            return None
        if has_interactive and has_batch:
            if self._consecutive_interactive >= INTERACTIVE_FAIRNESS_BURST:
                self._consecutive_interactive = 0
                return self._batch_queue.popleft()
            self._consecutive_interactive += 1
            return self._interactive_queue.popleft()
        if has_interactive:
            self._consecutive_interactive += 1
            return self._interactive_queue.popleft()
        self._consecutive_interactive = 0
        return self._batch_queue.popleft()

    def _schedule_dispatch(self) -> None:
        if self._closed:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        while len(self._worker_tasks) < self._max_concurrency and self.queued_count > 0:
            task = asyncio.create_task(self._run_worker_slot())
            self._worker_tasks.add(task)
            task.add_done_callback(self._worker_tasks.discard)

    async def _ensure_provider_loaded(self) -> None:
        if self._provider.is_loaded():
            return
        async with self._load_lock:
            if not self._provider.is_loaded():
                await asyncio.to_thread(self._provider.load)
                self._metrics.record_model_load()

    async def _run_worker_slot(self) -> None:
        while not self._closed:
            # Respect dynamically lowered concurrency target cleanly between jobs.
            if len(self._worker_tasks) > self._max_concurrency:
                break

            job = self._pop_next_job()
            if job is None:
                self._maybe_schedule_idle_unload()
                break
            self._metrics.record_dequeue()

            if job.cancel_token.is_cancelled or job.future.done():
                if not job.timed_out and not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_cancel(from_active=False)
                if not job.future.done():
                    job.future.set_exception(
                        AsrError(
                            AsrErrorCode.CANCELLED,
                            job.cancel_token.reason or "Transcription cancelled while queued",
                        )
                    )
                continue

            self._cancel_idle_timer()
            job.in_flight = True
            self._active_count += 1
            self._metrics.record_start()

            try:
                if job.request.progress_callback is not None:
                    job.request.progress_callback(TranscriptionProgress(state=AsrJobState.RUNNING))

                await self._ensure_provider_loaded()
                job.cancel_token.raise_if_cancelled()

                effective_request = replace(job.request, cancellation_token=job.cancel_token)
                # Hold this worker slot until the underlying ORT thread actually exits.
                result = await asyncio.to_thread(self._provider.transcribe, effective_request)

                if job.timed_out:
                    job.metric_finalized = True
                elif job.cancel_token.is_cancelled or job.future.done():
                    if not job.metric_finalized:
                        job.metric_finalized = True
                        self._metrics.record_cancel(from_active=True)
                    if not job.future.done():
                        job.future.set_exception(
                            AsrError(
                                AsrErrorCode.CANCELLED,
                                job.cancel_token.reason or "Transcription cancelled",
                            )
                        )
                else:
                    job.metric_finalized = True
                    self._metrics.record_complete(
                        duration_seconds=result.duration_seconds,
                        processing_seconds=result.processing_seconds,
                    )
                    job.future.set_result(result)
            except AsrError as exc:
                if job.timed_out:
                    job.metric_finalized = True
                elif exc.code is AsrErrorCode.CANCELLED:
                    if not job.metric_finalized:
                        job.metric_finalized = True
                        self._metrics.record_cancel(from_active=True)
                elif not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_error(exc.code, from_active=True)
                if not job.future.done():
                    job.future.set_exception(exc)
            except Exception as exc:
                # Sanitize error message so raw paths/tracebacks are never exposed.
                err = AsrError(
                    AsrErrorCode.INFERENCE_FAILED,
                    f"Unexpected ASR worker failure ({type(exc).__name__}).",
                    retryable=False,
                )
                if not job.timed_out and not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_error(err.code, from_active=True)
                if not job.future.done():
                    job.future.set_exception(err)
            finally:
                if not job.metric_finalized and not job.timed_out:
                    job.metric_finalized = True
                    self._metrics.record_cancel(from_active=True)
                job.in_flight = False
                self._active_count = max(0, self._active_count - 1)
                self._maybe_schedule_idle_unload()

    async def submit(self, request: TranscriptionRequest) -> TranscriptionResult:
        if self._closed:
            raise AsrError(
                AsrErrorCode.PROVIDER_UNAVAILABLE,
                "ASR scheduler is shut down",
                retryable=False,
            )

        cancel_token = request.cancellation_token if request.cancellation_token is not None else CancellationToken()
        cancel_token.raise_if_cancelled()

        if self.queued_count >= self._config.max_queue_size:
            self._metrics.record_queue_rejected()
            raise AsrError(
                AsrErrorCode.QUEUE_FULL,
                f"ASR inference queue is full (max_queue_size={self._config.max_queue_size})",
                retryable=True,
                details={"max_queue_size": self._config.max_queue_size, "retry_after_seconds": 1.0},
            )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[TranscriptionResult] = loop.create_future()
        job = _QueuedJob(
            request=request,
            cancel_token=cancel_token,
            future=future,
            enqueued_at=time.monotonic(),
        )

        self._cancel_idle_timer()
        if request.priority is AsrJobPriority.BATCH:
            self._batch_queue.append(job)
        else:
            self._interactive_queue.append(job)
        self._metrics.record_submit()

        def _handle_cancel_on_loop() -> None:
            if self._remove_queued_job(job):
                self._metrics.record_dequeue()
                if not job.timed_out and not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_cancel(from_active=False)
                if not job.future.done():
                    job.future.set_exception(
                        AsrError(
                            AsrErrorCode.CANCELLED,
                            job.cancel_token.reason or "Transcription cancelled while queued",
                        )
                    )
                self._maybe_schedule_idle_unload()
                return

            # If already in-flight inside a non-preemptible ORT thread, resolve caller
            # promptly while the worker slot remains held until the thread exits.
            if job.in_flight and not job.timed_out and not job.future.done():
                job.future.set_exception(
                    AsrError(
                        AsrErrorCode.CANCELLED,
                        job.cancel_token.reason or "Transcription cancelled",
                    )
                )

        def _on_cancel() -> None:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_handle_cancel_on_loop)

        cancel_token.register_callback(_on_cancel)

        if request.progress_callback is not None:
            request.progress_callback(TranscriptionProgress(state=AsrJobState.QUEUED))

        self._schedule_dispatch()

        timeout = request.timeout_seconds if request.timeout_seconds is not None else self._config.timeout_seconds
        try:
            return await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
        except TimeoutError as exc:
            job.timed_out = True
            was_queued = self._remove_queued_job(job)
            if was_queued:
                self._metrics.record_dequeue()
                if not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_timeout(from_active=False)
            elif not job.metric_finalized:
                job.metric_finalized = True
                self._metrics.record_timeout(from_active=True)
            cancel_token.cancel(f"Transcription timed out after {timeout:.1f}s")
            timeout_err = AsrError(
                AsrErrorCode.TIMEOUT,
                f"ASR inference timed out after {timeout:.1f}s",
                retryable=True,
                details={"timeout_seconds": timeout},
            )
            if not future.done():
                future.set_exception(timeout_err)
                future.exception()
            if was_queued:
                self._maybe_schedule_idle_unload()
            raise timeout_err from exc
        except asyncio.CancelledError:
            if self._remove_queued_job(job):
                self._metrics.record_dequeue()
                if not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_cancel(from_active=False)
                if not future.done():
                    future.set_exception(AsrError(AsrErrorCode.CANCELLED, "Caller task cancelled"))
                self._maybe_schedule_idle_unload()
            cancel_token.cancel("Caller task cancelled")
            raise

    async def shutdown(self, *, wait: bool = True) -> None:
        self._closed = True
        self._cancel_idle_timer()

        for queue in (self._interactive_queue, self._batch_queue):
            while queue:
                job = queue.popleft()
                self._metrics.record_dequeue()
                job.cancel_token.cancel("ASR scheduler shutting down")
                if not job.timed_out and not job.metric_finalized:
                    job.metric_finalized = True
                    self._metrics.record_cancel(from_active=False)
                if not job.future.done():
                    job.future.set_exception(
                        AsrError(AsrErrorCode.CANCELLED, "ASR scheduler shutting down", retryable=False)
                    )

        if wait and self._worker_tasks:
            await asyncio.gather(*list(self._worker_tasks), return_exceptions=True)

        async with self._load_lock:
            if self._provider.is_loaded():
                await asyncio.to_thread(self._provider.unload)
                self._metrics.record_model_unload(idle=False)
