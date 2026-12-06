"""Runtime Worker process: QueuePort consumer -> pointer re-validation -> fenced Run claim -> heartbeat -> segment ->
state commit -> ACK. `python -m aiagent_runtime.worker`.

The queue job is only a pointer. Before any work the worker reloads tenant/run/goal/restore generation from the DB;
stale pointers (terminal run, older goal than a later steer, expired, other restore incarnation) are ACKed without
work. The worker never executes generated code and never holds provider or receiver credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from datetime import UTC, datetime
from typing import Any

from aiagent_core import config, control, resources
from aiagent_core.db import Database
from aiagent_core.logging import log, setup
from aiagent_core.migrate import check_compatible
from aiagent_core.queue import Job, QueuePort
from aiagent_core.recovery_observability import ObservabilityCostTracer, RestoreIncarnationFence
from aiagent_core.resources import ResourceExhaustedError, ResourceGovernor
from aiagent_core.rpc import RpcClient
from aiagent_core.service import Lifecycle
from pydantic import ValidationError

from .adapter import DeepAgentsRuntime, SegmentOutcome
from .agent import Gateways, fault
from .middleware import BudgetGuardMiddleware, MiddlewareChain
from .outcome_check import ResultVerifier
from .pipelines import PipelineCheckpoint, PipelineStep, SandboxToolPipeline
from .planner import ExecutionPlan, ExplorationLoopGuard, GoalSpec, PlanStep
from .subagent import SubagentCoordinator, SubagentLimits

logger = logging.getLogger("aiagent.worker")
MAX_REBUILDS = 2


class RuntimeWorker:
    def __init__(
        self,
        db: Database,
        runtime: DeepAgentsRuntime,
        *,
        worker_id: str,
        concurrency: int = 2,
        lease_s: float = 30.0,
        poll_s: float = 0.5,
        governor: ResourceGovernor | None = None,
    ) -> None:
        self.db, self.runtime, self.worker_id = db, runtime, worker_id
        self.queue = QueuePort(db)
        self.sem = asyncio.Semaphore(concurrency)
        self.lease_s, self.poll_s = lease_s, poll_s
        self.governor = governor or ResourceGovernor()
        self.inflight: set[asyncio.Task[Any]] = set()
        self.recycle_reason: str | None = None
        self.cost_tracer = ObservabilityCostTracer()
        self.incarnation_fence = RestoreIncarnationFence()
        self.result_verifier = ResultVerifier()
        self.middleware_chain = MiddlewareChain([BudgetGuardMiddleware()])
        self.loop_guard = ExplorationLoopGuard()
        self.subagent_coordinator = SubagentCoordinator(parent_allowed_tools=frozenset(), limits=SubagentLimits())
        self._plan_cls = (GoalSpec, PlanStep, ExecutionPlan)
        self._pipeline_cls = (PipelineStep, PipelineCheckpoint, SandboxToolPipeline)

    # ------------------------------------------------------------------ main loop
    async def run(self, stopping: asyncio.Event, *, max_jobs: int | None = None, idle_exit: bool = False) -> int:
        done = 0
        while not stopping.is_set():
            recycle, reason = self.governor.should_recycle()
            if recycle:
                self.recycle_reason = reason
                self.governor.mark_recycle()
                log(logger, logging.WARNING, "worker safe recycle initiated", worker=self.worker_id, reason=reason)
                break
            can_claim, claim_reason = self.governor.can_claim()
            if not can_claim:
                if idle_exit and not self.inflight:
                    break
                log(logger, logging.WARNING, "worker claim paused", worker=self.worker_id, reason=claim_reason)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stopping.wait(), timeout=self.poll_s)
                continue
            await self.sem.acquire()
            job = await asyncio.to_thread(self.queue.dequeue, "run", self.worker_id)
            if job is None:
                self.sem.release()
                if idle_exit and not self.inflight:
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stopping.wait(), timeout=self.poll_s)
                continue
            t = asyncio.create_task(self._guarded(job))
            self.inflight.add(t)
            t.add_done_callback(self.inflight.discard)
            done += 1
            if max_jobs is not None and done >= max_jobs:
                break
        if self.inflight:
            await asyncio.wait(self.inflight)
        return done

    async def drain(self, deadline_s: float) -> None:
        """Graceful shutdown: in-flight segments get `deadline_s`; then they are cancelled. A cancelled segment's
        claim simply expires (gateways refuse its stale fence) and the job is redelivered."""
        if not self.inflight:
            return
        _, pending = await asyncio.wait(self.inflight, timeout=deadline_s)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.wait(pending, timeout=5)

    async def _guarded(self, job: Job) -> None:
        try:
            await self.handle(job)
        except Exception as e:
            log(logger, logging.ERROR, "job failed", job=job.id, exc=type(e).__name__)
            await asyncio.to_thread(self.queue.nack, job, "WORKER_ERROR")
        finally:
            self.sem.release()
            remaining = max(0, len(self.inflight) - 1)
            self.governor.record_job_completed(inflight_jobs=remaining)

    # ------------------------------------------------------------------ one job
    async def handle(self, job: Job) -> str:
        try:
            p = job.pointer()
        except ValidationError:
            await asyncio.to_thread(self.queue.nack, job, "POISON_PAYLOAD", retryable=False)
            return "POISON"
        if p.tenant_id != job.tenant_id:
            await asyncio.to_thread(self.queue.nack, job, "POINTER_TENANT_MISMATCH", retryable=False)
            return "POISON"
        stale = await asyncio.to_thread(self._stale_reason, p)
        if stale is not None:
            await asyncio.to_thread(self.queue.ack, job, stale)
            return stale
        try:
            claim = await asyncio.to_thread(
                control.claim_run,
                self.db,
                p.tenant_id,
                p.run_id,
                self.worker_id,
                lease_s=self.lease_s,
                expected_incarnation=p.restore_incarnation,
            )
        except (control.RunTerminal, control.TenantMismatch, control.RestoreFenced) as e:
            await asyncio.to_thread(self.queue.ack, job, f"STALE_{e.code}")
            return f"STALE_{e.code}"
        except control.ScopeRevoked:
            state = await asyncio.to_thread(control.settle_stopped, self.db, p.tenant_id, p.run_id, revoked=True)
            if state == "SCOPE_RESTORED":
                await asyncio.to_thread(self.queue.nack, job, "SCOPE_RESTORED")
            else:
                await asyncio.to_thread(self.queue.ack, job, "SCOPE_REVOKED")
            return state
        except control.NotClaimable as e:
            if str(e) in ("paused", "cancelling"):
                state = await asyncio.to_thread(control.settle_stopped, self.db, p.tenant_id, p.run_id, revoked=False)
                if state == "PAUSE_CLEARED":
                    await asyncio.to_thread(self.queue.nack, job, "PAUSE_CLEARED")
                else:
                    await asyncio.to_thread(self.queue.ack, job, state)
                return state
            if str(e) in ("PAUSED", "WAITING_RECONCILIATION"):
                # This delivery has no runnable segment. Resume/reconciliation
                # is owned by a future command; retrying would only fill the DLQ.
                await asyncio.to_thread(self.queue.ack, job, str(e))
                return str(e)
            await asyncio.to_thread(self.queue.nack, job, e.code)
            return e.code
        except control.FencedOut as e:
            await asyncio.to_thread(self.queue.nack, job, e.code)
            return e.code
        fault("worker_after_claim")
        try:
            run_lease = self.governor.admit(
                "run",
                owner_key=claim.owner_user_id,
                task_id=claim.task_id,
                run_id=claim.run_id,
                lease_epoch=claim.lease_epoch,
            )
        except ResourceExhaustedError as exc:
            await asyncio.to_thread(control.release, self.db, claim)
            await asyncio.to_thread(self.queue.nack, job, "RESOURCE_EXHAUSTED", min_delay_s=float(exc.retry_after_s))
            return "RESOURCE_EXHAUSTED"
        try:
            profile = await asyncio.to_thread(self._profile, claim)
            hb = asyncio.create_task(self._heartbeat(claim, job))
            try:
                try:
                    await asyncio.to_thread(control.mark_running, self.db, claim)
                except control.Cancelled:
                    outcome = SegmentOutcome("CANCELLED")
                except control.Paused:
                    outcome = SegmentOutcome("PAUSED")
                except control.ScopeRevoked:
                    outcome = SegmentOutcome("REVOKED", detail="SCOPE_REVOKED")
                else:
                    outcome = SegmentOutcome("CANCELLED")
                    for _ in range(MAX_REBUILDS + 1):
                        outcome = await self.runtime.run_segment(claim, profile)
                        if outcome.status != "REBUILD":
                            break
                        log(logger, logging.WARNING, "rebuild from HEAD", run=claim.run_id, detail=outcome.detail)
            finally:
                hb.cancel()
                with contextlib.suppress(BaseException):
                    await hb
            if outcome.status == "FINAL":
                await self._run_post_task_memory_extraction(claim, final_text=outcome.text or "")
        finally:
            self.governor.release(run_lease, run_id=claim.run_id, lease_epoch=claim.lease_epoch)
        last_attempt = job.attempts >= job.max_attempts
        result = await asyncio.to_thread(self._finish, claim, outcome, last_attempt)
        fault("worker_before_ack")
        if result == "RETRY":
            code = "".join(ch if ch.isalnum() else "_" for ch in (outcome.detail or "SEGMENT_ERROR").upper())[:60]
            await asyncio.to_thread(
                self.queue.nack, job, code, min_delay_s=5.0 if outcome.detail == "GATEWAY_UNAVAILABLE" else 0.0
            )
        else:
            await asyncio.to_thread(self.queue.ack, job, result)
        log(
            logger,
            logging.INFO,
            "segment done",
            run=claim.run_id,
            outcome=outcome.status,
            result=result,
            detail=outcome.detail,
        )
        return result

    async def _run_post_task_memory_extraction(self, claim: control.Claim, *, final_text: str) -> int:
        """Autonomous post-task Mem0 extraction via ModelGateway -> ManagedMem0Extractor -> PG (R5-2).

        Fail-closed & default-OFF:
        - Requires config.memory_extraction_availability_decision() == (True, ...).
        - Requires server-verified canonical consent in agent.memory_consents ('managed_mem0').
        - Uses pinned mem0ai==2.2.1 USER_MEMORY_EXTRACTION_PROMPT via ModelGateway stream='subagent:memory_extract'.
        - Never breaks or fails the user's completed Task if extraction fails or is unavailable.
        """
        allowed, _reason = config.memory_extraction_availability_decision()
        if not allowed or self.runtime is None or getattr(self.runtime, "gw", None) is None:
            return 0
        try:
            from aiagent_memory.feedback_learning import FeedbackScope, PostgresFeedbackLearningStore
            from aiagent_memory.managed_mem0 import (
                ManagedMem0Extractor,
                MemoryPolicyMode,
                load_pinned_mem0_prompts,
            )
        except ImportError:
            return 0

        import json as _json

        def _load_context() -> tuple[bool, str, str, dict[str, Any]]:
            with self.db.conn() as c:
                consent_row = c.execute(
                    "SELECT agent.memory_consent_granted(%s::uuid, %s::uuid, %s) AS ok",
                    (claim.tenant_id, claim.owner_user_id, "managed_mem0"),
                ).fetchone()
                if consent_row is None or not bool(consent_row["ok"]):
                    return False, "", "", {}
                t_row = c.execute(
                    "SELECT workspace_id::text FROM agent.tasks WHERE tenant_id = %s::uuid AND id = %s::uuid",
                    (claim.tenant_id, claim.task_id),
                ).fetchone()
                if t_row is None:
                    return False, "", "", {}
                ws_id = str(t_row["workspace_id"])
                transcript_rows = control.transcript(c, claim.tenant_id, claim.run_id, "main")
                lines: list[str] = []
                for entry in transcript_rows[-12:]:
                    kind = str(entry.get("kind", ""))
                    content = str(entry.get("content") or "").strip()
                    if kind in ("user", "assistant") and content:
                        lines.append(f"{kind}: {content}")
                if final_text.strip():
                    lines.append(f"assistant: {final_text.strip()}")
                existing = PostgresFeedbackLearningStore(c).resolve_deterministic(
                    tenant_id=claim.tenant_id,
                    owner_user_id=claim.owner_user_id,
                    workspace_id=ws_id,
                    scopes={FeedbackScope.USER: claim.owner_user_id, FeedbackScope.WORKSPACE: ws_id},
                )
                return True, ws_id, "\n".join(lines)[:8000], existing

        try:
            ok_consent, ws_id, conversation_text, existing = await asyncio.to_thread(_load_context)
            if not ok_consent or not conversation_text.strip():
                return 0
            prompts = load_pinned_mem0_prompts(enabled=True)
            system_prompt = prompts.get("user_extraction", "")
            if not system_prompt:
                return 0
            body = {
                "claim": claim.to_wire(),
                "stream": "subagent:memory_extract",
                "system": system_prompt,
                "messages": [{"role": "user", "content": conversation_text}],
                "tools": [],
                "model": getattr(self.runtime, "model", "fake-gateway"),
                "streamDeltas": False,
            }
            result_data: dict[str, Any] | None = None
            async for kind, data in self.runtime.gw.model.stream("model.complete", body):
                if kind == "result" and isinstance(data, dict):
                    result_data = data
            if not result_data:
                return 0
            msg = result_data.get("message")
            raw_content = str(msg.get("content", "")) if isinstance(msg, dict) else ""
            parsed = _json.loads(raw_content)
            raw_facts = parsed.get("facts", []) if isinstance(parsed, dict) else []
            if not isinstance(raw_facts, list) or not raw_facts:
                return 0

            autosave_ok, _ = config.semantic_autosave_availability_decision()
            mode = MemoryPolicyMode.CONSENTED_AUTOSAVE if autosave_ok else MemoryPolicyMode.EXTRACT_CANDIDATES
            extractor = ManagedMem0Extractor(mode=mode)
            candidates = extractor.extract_candidates(
                tenant_id=claim.tenant_id,
                owner_user_id=claim.owner_user_id,
                workspace_id=ws_id,
                scope=FeedbackScope.USER,
                scope_id=claim.owner_user_id,
                source_ref=claim.task_id,
                source_revision=max(1, claim.goal_revision),
                consent_granted=True,
                trusted_source=True,
                raw_facts=[f for f in raw_facts if isinstance(f, dict)],
                existing_entries=existing,
            )
            if not candidates:
                return 0

            def _persist() -> int:
                with self.db.tx() as c:
                    saved = extractor.apply_consented_candidates_to_pg(conn=c, candidates=candidates)
                    return len(saved)

            return await asyncio.to_thread(_persist)
        except Exception as exc:
            log(
                logger,
                logging.WARNING,
                "post-task memory extraction skipped",
                run=claim.run_id,
                exc=type(exc).__name__,
            )
            return 0

    def _stale_reason(self, p: Any) -> str | None:
        if datetime.fromisoformat(p.expires_at.replace("Z", "+00:00")) < datetime.now(UTC):
            return "STALE_EXPIRED"
        row = self.db.one(
            "SELECT r.status_code, t.goal_revision, s.restore_incarnation FROM agent.runs r JOIN agent.tasks t"
            " ON t.tenant_id=r.tenant_id AND t.id=r.task_id CROSS JOIN agent.schema_control s"
            " WHERE r.tenant_id=%s AND r.id=%s AND r.task_id=%s",
            (p.tenant_id, p.run_id, p.task_id),
        )
        if row is None:
            return "STALE_NOT_FOUND"
        if row["status_code"] in control.TERMINAL:
            return "STALE_TERMINAL"
        if p.restore_incarnation != row["restore_incarnation"]:
            return "STALE_RESTORE"
        if p.expected_goal_revision < row["goal_revision"]:
            return "STALE_GOAL_POINTER"  # a steer committed later and enqueued its own resume job
        return None

    def _profile(self, claim: control.Claim) -> str:
        row = self.db.one(
            "SELECT profile_code FROM agent.tasks WHERE tenant_id=%s AND id=%s", (claim.tenant_id, claim.task_id)
        )
        assert row is not None
        return str(row["profile_code"])

    def _settle_bound_persistent_goal(self, claim: control.Claim, terminal_status: str) -> None:
        """Settles a persistent_goal bound to claim.task_id using verified Cost Ledger spend & goal_kind (R4-6)."""
        try:
            with self.db.tx() as c:
                g = c.execute(
                    """
                    SELECT id::text, state, goal_kind, target_cycles, completed_cycles, lease_token, reserved_micro_usd
                      FROM agent.persistent_goals
                     WHERE tenant_id = %s::uuid AND active_task_id = %s
                     FOR UPDATE
                    """,
                    (claim.tenant_id, claim.task_id),
                ).fetchone()
                if g is None:
                    return
                # R5-4: NEVER finalize UNKNOWN cost usage as 0 spend; defer to pending_settlements for reconciliation!
                unk_row = c.execute(
                    "SELECT agent.run_has_unknown_usage(%s::uuid, %s::uuid) AS has_unknown",
                    (claim.tenant_id, claim.run_id),
                ).fetchone()
                if unk_row is not None and bool(unk_row["has_unknown"]):
                    c.execute(
                        """
                        INSERT INTO agent.persistent_goal_pending_settlements (
                          tenant_id, goal_id, run_id, task_id, terminal_status, error_reason
                        ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, 'UNKNOWN_COST_USAGE_PENDING_RECONCILIATION')
                        ON CONFLICT (tenant_id, goal_id, run_id) DO NOTHING
                        """,
                        (claim.tenant_id, str(g["id"]), claim.run_id, claim.task_id, terminal_status),
                    )
                    return
                # Read REAL verified spend from canonical agent.cost_usage_records via narrow SECURITY DEFINER function
                spend_row = c.execute(
                    "SELECT agent.verified_run_spend_micro_usd(%s::uuid, %s::uuid) AS spent",
                    (claim.tenant_id, claim.run_id),
                ).fetchone()
                actual_spend = int(spend_row["spent"]) if spend_row is not None else 0
                settlement_key = f"run:{claim.run_id}:{terminal_status}"
                ins = c.execute(
                    """
                    INSERT INTO agent.persistent_goal_settlements (
                      tenant_id, goal_id, settlement_key, task_id, lease_token,
                      released_reservation_micro_usd, actual_spend_micro_usd
                    ) VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, goal_id, settlement_key) DO NOTHING
                    RETURNING settlement_key
                    """,
                    (
                        claim.tenant_id,
                        str(g["id"]),
                        settlement_key,
                        claim.task_id,
                        max(1, int(g["lease_token"])),
                        max(0, int(g["reserved_micro_usd"])),
                        max(0, actual_spend),
                    ),
                ).fetchone()
                if ins is None:
                    return
                was_cancelled = str(g["state"]) == "cancelled"
                kind = str(g["goal_kind"])
                # R5-4: Only SUCCEEDED runs increment completed_cycles (never FAILED/CANCELLED/BUDGET_EXHAUSTED)!
                next_cycles = int(g["completed_cycles"]) + (
                    1 if (terminal_status == "SUCCEEDED" and not was_cancelled) else 0
                )
                target_cycles = int(g["target_cycles"]) if g["target_cycles"] is not None else None
                # Completion depends strictly on goal_kind — NEVER auto-complete continuous/until_stopped goals after 4 runs!
                achieved = False
                if (
                    terminal_status == "SUCCEEDED"
                    and not was_cancelled
                    and (
                        kind == "one_shot"
                        or (kind == "periodic" and target_cycles is not None and next_cycles >= target_cycles)
                    )
                ):
                    achieved = True
                next_state = "cancelled" if was_cancelled else ("completed" if achieved else str(g["state"]))
                next_progress = (
                    1.0
                    if achieved
                    else (
                        min(1.0, next_cycles / float(target_cycles)) if (target_cycles and not was_cancelled) else 0.0
                    )
                )
                c.execute(
                    """
                    UPDATE agent.persistent_goals
                       SET active_task_id = NULL,
                           lease_expires_at = NULL,
                           reserved_micro_usd = 0,
                           spent_micro_usd = spent_micro_usd + %s,
                           progress = CASE WHEN %s THEN progress ELSE GREATEST(progress, %s) END,
                           completed_cycles = %s,
                           state = %s,
                           updated_at = now()
                     WHERE tenant_id = %s::uuid AND id = %s::uuid
                    """,
                    (
                        max(0, actual_spend),
                        was_cancelled,
                        next_progress,
                        next_cycles,
                        next_state,
                        claim.tenant_id,
                        str(g["id"]),
                    ),
                )
                c.execute(
                    """
                    UPDATE agent.persistent_goal_pending_settlements
                       SET settled_at = now()
                     WHERE tenant_id = %s::uuid AND goal_id = %s::uuid AND run_id = %s::uuid AND settled_at IS NULL
                    """,
                    (claim.tenant_id, str(g["id"]), claim.run_id),
                )
        except Exception as exc:
            # Persist durable pending settlement for crash/restart reconciliation instead of silently dropping!
            try:
                with self.db.tx() as c:
                    g = c.execute(
                        "SELECT id::text FROM agent.persistent_goals WHERE tenant_id = %s::uuid AND active_task_id = %s",
                        (claim.tenant_id, claim.task_id),
                    ).fetchone()
                    if g is not None:
                        c.execute(
                            """
                            INSERT INTO agent.persistent_goal_pending_settlements (
                              tenant_id, goal_id, run_id, task_id, terminal_status, error_reason
                            ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, %s)
                            ON CONFLICT (tenant_id, goal_id, run_id) DO NOTHING
                            """,
                            (
                                claim.tenant_id,
                                str(g["id"]),
                                claim.run_id,
                                claim.task_id,
                                terminal_status,
                                str(exc)[:256],
                            ),
                        )
            except Exception:
                pass
            log(
                logger,
                logging.WARNING,
                "bound persistent goal settlement deferred to pending queue",
                task_id=claim.task_id,
            )

    def reconcile_pending_goal_settlements(self) -> int:
        """Reconciles durable pending & SIGKILL-orphaned terminal goal settlements after worker crash/restart (R5-4)."""
        reconciled = 0
        with self.db.conn() as c:
            pending = c.execute(
                """
                SELECT tenant_id::text, goal_id::text, run_id::text, task_id, terminal_status
                  FROM agent.persistent_goal_pending_settlements
                 WHERE settled_at IS NULL
                 ORDER BY created_at ASC
                 LIMIT 50
                """
            ).fetchall()
            orphaned = c.execute(
                """
                SELECT g.tenant_id::text AS tenant_id,
                       g.id::text AS goal_id,
                       r.id::text AS run_id,
                       g.active_task_id AS task_id,
                       r.status_code AS terminal_status
                  FROM agent.persistent_goals g
                  JOIN agent.runs r
                    ON r.tenant_id = g.tenant_id
                   AND r.task_id::text = g.active_task_id
                 WHERE g.active_task_id IS NOT NULL
                   AND r.status_code IN ('SUCCEEDED', 'FAILED', 'CANCELLED', 'BUDGET_EXHAUSTED')
                 ORDER BY r.created_at ASC
                 LIMIT 50
                """
            ).fetchall()
        seen: set[tuple[str, str, str]] = set()
        for row in (*pending, *orphaned):
            key = (str(row["tenant_id"]), str(row["goal_id"]), str(row["run_id"]))
            if key in seen:
                continue
            seen.add(key)
            fake_claim = control.Claim(
                tenant_id=str(row["tenant_id"]),
                owner_user_id="",
                task_id=str(row["task_id"]),
                run_id=str(row["run_id"]),
                lease_epoch=1,
                goal_revision=1,
                worker_ref=self.worker_id,
                restore_incarnation=1,
            )
            self._settle_bound_persistent_goal(fake_claim, str(row["terminal_status"]))
            reconciled += 1
        return reconciled

    def _finish(self, claim: control.Claim, o: SegmentOutcome, last_attempt: bool = False) -> str:
        fault("worker_before_finish")
        try:
            if o.status == "FINAL":
                res = control.finish_segment(self.db, claim, "SUCCEEDED", result_text=o.text)
                self._settle_bound_persistent_goal(claim, "SUCCEEDED")
                return res
            if o.status == "AWAITING_APPROVAL":
                return control.finish_segment(self.db, claim, "WAITING_APPROVAL")
            if o.status == "UNKNOWN_EFFECT":
                return control.finish_segment(self.db, claim, "WAITING_RECONCILIATION", error_code="UNKNOWN_EFFECT")
            if o.status == "CANCELLED":
                res = control.finish_segment(self.db, claim, "CANCELLED")
                self._settle_bound_persistent_goal(claim, "CANCELLED")
                return res
            if o.status == "PAUSED":
                return control.finish_segment(self.db, claim, "PAUSED")
            if o.status == "REVOKED":
                state = control.settle_stopped(self.db, claim.tenant_id, claim.run_id, revoked=True)
                return "RETRY" if state == "SCOPE_RESTORED" else state
            if o.status == "BUDGET":
                res = control.finish_segment(self.db, claim, "BUDGET_EXHAUSTED", error_code="BUDGET_EXHAUSTED")
                self._settle_bound_persistent_goal(claim, "BUDGET_EXHAUSTED")
                return res
            if o.status == "STALEGOAL":
                control.release(self.db, claim)
                return "STALE_GOAL"
            if o.status == "FENCEDOUT":
                return "FENCED"
            if last_attempt:  # retries exhausted: the run must not stay RUNNING behind a dead-lettered job
                return control.finish_segment(self.db, claim, "FAILED", error_code=(o.detail or "ERROR")[:60])
            control.release(self.db, claim)
            return "RETRY"  # ERROR / REBUILD exhausted: queue retry with backoff
        except control.Cancelled:
            return "CANCELLED"
        except control.Paused:
            return control.finish_segment(self.db, claim, "PAUSED")
        except control.ScopeRevoked:
            return control.settle_stopped(self.db, claim.tenant_id, claim.run_id, revoked=True)
        except (control.FencedOut, control.RunTerminal):
            return "FENCED"
        except control.StaleGoal:
            control.release(self.db, claim)
            return "STALE_GOAL"

    async def _heartbeat(self, claim: control.Claim, job: Job) -> None:
        while True:
            await asyncio.sleep(self.lease_s / 3)
            ok_run = await asyncio.to_thread(control.heartbeat, self.db, claim, lease_s=self.lease_s)
            ok_job = await asyncio.to_thread(self.queue.heartbeat, job, self.lease_s)
            if not ok_run:
                log(logger, logging.WARNING, "lease lost", run=claim.run_id, job_alive=ok_job)
                return  # gateways refuse the stale fence at the next admission


def _build_dev_runner(
    db: Database,
    gws: Gateways,
    *,
    model: str,
    governor: ResourceGovernor,
    boundary_factory: Any = None,
) -> Any:
    if config.profile() == "production":
        return None
    try:
        from aiagent_development.model_driver import build_development_runner_from_env
    except ImportError:
        return None
    return build_development_runner_from_env(
        db,
        gws,
        model=model,
        governor=governor,
        boundary_factory=boundary_factory,
    )


def build_from_env(*, dev_boundary_factory: Any = None) -> tuple[RuntimeWorker, Database, DeepAgentsRuntime]:
    gov = ResourceGovernor()
    keys = {k: bytes.fromhex(config.require_secret(f"AIAGENT_RUNTIME_{k.upper()}_RPC_KEY")) for k in ("model", "tool")}
    gws = Gateways(
        RpcClient(config.env("AIAGENT_MODEL_GATEWAY_ENDPOINT"), "runtime", keys["model"]),
        RpcClient(config.env("AIAGENT_TOOL_GATEWAY_ENDPOINT"), "runtime", keys["tool"]),
    )
    db = Database(
        config.require_secret("AIAGENT_RUNTIME_DSN"),
        max_size=resources.db_pool_max_size("runtime", default=16),
        name="runtime",
    )
    default_model = os.environ.get("AIAGENT_MODEL", "fake-gateway")
    dev_runner = _build_dev_runner(
        db,
        gws,
        model=default_model,
        governor=gov,
        boundary_factory=dev_boundary_factory,
    )
    rt = DeepAgentsRuntime(
        db,
        config.require_secret("AIAGENT_CHECKPOINTER_DSN"),
        gws,
        model=default_model,
        max_input_tokens=config.env_int("AIAGENT_MAX_INPUT_TOKENS", 100_000),
        checkpointer_max_size=resources.db_pool_max_size("checkpointer", default=8),
        dev_runner=dev_runner,
    )
    w = RuntimeWorker(
        db,
        rt,
        worker_id=os.environ.get("AIAGENT_WORKER_ID", f"{socket.gethostname()}:{os.getpid()}"),
        concurrency=resources.worker_concurrency_limit(default=2),
        lease_s=float(config.env_int("AIAGENT_LEASE_S", 30)),
        governor=gov,
    )
    return w, db, rt


async def main_async() -> None:
    setup("runtime_worker")
    config.require_isolation("runtime_worker")
    resources.enforce_startup_feasibility("runtime_worker")
    w, db, rt = build_from_env()
    with db.conn() as c:
        check_compatible(c)
    life = Lifecycle(
        "runtime_worker",
        health_port=config.env_int("AIAGENT_HEALTH_PORT", 0) or None,
        health_host=os.environ.get("AIAGENT_HEALTH_HOST", "127.0.0.1"),
        governor=w.governor,
    )
    life.install_signals()
    await rt.launch()
    await life.start_health()
    once = os.environ.get("AIAGENT_WORKER_ONCE") == "1"
    loop_task = asyncio.create_task(w.run(life.stopping, idle_exit=once))
    stop_task = asyncio.create_task(life.stopping.wait())
    await asyncio.wait({loop_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    if not loop_task.done():
        await w.drain(float(os.environ.get("AIAGENT_DRAIN_S", "25")))
        loop_task.cancel()
        with contextlib.suppress(BaseException):
            await loop_task
    stop_task.cancel()
    await rt.close()
    await life.close()
    db.close()


def main() -> None:
    import sys

    if sys.platform == "win32":  # psycopg async needs a selector loop on Windows (development only)
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
