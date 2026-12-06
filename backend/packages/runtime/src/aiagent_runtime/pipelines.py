"""DAG-based Sandbox Tool Pipelines with per-step Gateway authorization, checkpoint/resume, bounded retry, and cleanup (BE-07)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class PipelineStepState(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PipelineError(RuntimeError):
    """Raised on invalid pipeline topology, authorization denial, or resource rejection."""


@dataclass(frozen=True)
class PipelineStep:
    step_id: str
    tool_name: str
    args: dict[str, Any]
    depends_on: tuple[str, ...] = ()
    max_retries: int = 1
    idempotency_key: str | None = None


@dataclass
class PipelineCheckpoint:
    pipeline_id: str
    completed_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    artifact_refs: dict[str, str] = field(default_factory=dict)
    attempts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineResult:
    pipeline_id: str
    succeeded: bool
    cancelled: bool
    outputs: dict[str, dict[str, Any]]
    artifact_refs: dict[str, str]
    failed_step_id: str | None = None
    error: str | None = None


GatewayAuthorizeFn = Callable[[str, str, dict[str, Any]], Awaitable[bool]]
StepExecuteFn = Callable[[PipelineStep, dict[str, dict[str, Any]], str], Awaitable[dict[str, Any]]]
ResourceAdmitFn = Callable[[str], bool]
CleanupFn = Callable[[str], Awaitable[None]]


class SandboxToolPipeline:
    """Executes multi-step sandbox tool DAGs without ever bypassing Gateway authorization."""

    def __init__(
        self,
        *,
        pipeline_id: str,
        steps: list[PipelineStep],
        authorize: GatewayAuthorizeFn,
        execute: StepExecuteFn,
        admit_resource: ResourceAdmitFn | None = None,
        cleanup: CleanupFn | None = None,
    ) -> None:
        self.pipeline_id = pipeline_id
        self._steps = {s.step_id: s for s in steps}
        self._authorize = authorize
        self._execute = execute
        self._admit_resource = admit_resource
        self._cleanup = cleanup
        self._cancelled = False
        self._order = self._topological_order()

    def _topological_order(self) -> list[str]:
        in_deg: dict[str, int] = {sid: 0 for sid in self._steps}
        adj: dict[str, list[str]] = {sid: [] for sid in self._steps}
        for sid, step in self._steps.items():
            for dep in step.depends_on:
                if dep not in self._steps:
                    raise PipelineError(f"step {sid!r} depends on missing step {dep!r}")
                adj[dep].append(sid)
                in_deg[sid] += 1
        q = deque(sorted(sid for sid, d in in_deg.items() if d == 0))
        order: list[str] = []
        while q:
            cur = q.popleft()
            order.append(cur)
            for nxt in sorted(adj[cur]):
                in_deg[nxt] -= 1
                if in_deg[nxt] == 0:
                    q.append(nxt)
        if len(order) != len(self._steps):
            raise PipelineError("pipeline contains a dependency cycle")
        return order

    def cancel(self) -> None:
        self._cancelled = True

    async def run(self, checkpoint: PipelineCheckpoint | None = None) -> PipelineResult:
        cp = checkpoint or PipelineCheckpoint(pipeline_id=self.pipeline_id)
        try:
            for sid in self._order:
                if sid in cp.completed_outputs:
                    continue
                if self._cancelled:
                    return PipelineResult(
                        pipeline_id=self.pipeline_id,
                        succeeded=False,
                        cancelled=True,
                        outputs=dict(cp.completed_outputs),
                        artifact_refs=dict(cp.artifact_refs),
                        failed_step_id=sid,
                        error="pipeline cancelled",
                    )
                step = self._steps[sid]
                if self._admit_resource is not None and not self._admit_resource(sid):
                    return PipelineResult(
                        pipeline_id=self.pipeline_id,
                        succeeded=False,
                        cancelled=False,
                        outputs=dict(cp.completed_outputs),
                        artifact_refs=dict(cp.artifact_refs),
                        failed_step_id=sid,
                        error="resource governor denied admission",
                    )
                allowed = await self._authorize(sid, step.tool_name, step.args)
                if not allowed:
                    return PipelineResult(
                        pipeline_id=self.pipeline_id,
                        succeeded=False,
                        cancelled=False,
                        outputs=dict(cp.completed_outputs),
                        artifact_refs=dict(cp.artifact_refs),
                        failed_step_id=sid,
                        error=f"gateway denied step {sid!r} ({step.tool_name})",
                    )

                idem_key = step.idempotency_key or f"{self.pipeline_id}:{sid}"
                last_err: str | None = None
                for attempt in range(1, max(1, step.max_retries + 1) + 1):
                    if self._cancelled:
                        return PipelineResult(
                            pipeline_id=self.pipeline_id,
                            succeeded=False,
                            cancelled=True,
                            outputs=dict(cp.completed_outputs),
                            artifact_refs=dict(cp.artifact_refs),
                            failed_step_id=sid,
                            error="pipeline cancelled during retry",
                        )
                    cp.attempts[sid] = attempt
                    try:
                        out = await self._execute(step, dict(cp.completed_outputs), idem_key)
                        cp.completed_outputs[sid] = out
                        art_id = out.get("artifact_id")
                        if isinstance(art_id, str) and art_id:
                            cp.artifact_refs[sid] = art_id
                        last_err = None
                        break
                    except asyncio.CancelledError:
                        self._cancelled = True
                        return PipelineResult(
                            pipeline_id=self.pipeline_id,
                            succeeded=False,
                            cancelled=True,
                            outputs=dict(cp.completed_outputs),
                            artifact_refs=dict(cp.artifact_refs),
                            failed_step_id=sid,
                            error="cancelled",
                        )
                    except Exception as exc:
                        last_err = str(exc)
                if last_err is not None:
                    return PipelineResult(
                        pipeline_id=self.pipeline_id,
                        succeeded=False,
                        cancelled=False,
                        outputs=dict(cp.completed_outputs),
                        artifact_refs=dict(cp.artifact_refs),
                        failed_step_id=sid,
                        error=last_err,
                    )

            return PipelineResult(
                pipeline_id=self.pipeline_id,
                succeeded=True,
                cancelled=False,
                outputs=dict(cp.completed_outputs),
                artifact_refs=dict(cp.artifact_refs),
            )
        finally:
            if self._cleanup is not None:
                await self._cleanup(self.pipeline_id)
