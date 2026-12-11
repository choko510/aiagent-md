"""Gateway-mediated, owner-scoped read-only Multimodal Artifact retrieval and grounded QA executor."""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_multimodal.blobstore import QuarantineBlobStore, load_key_ring_from_env
from aiagent_multimodal.context import grounded_answer, retrieve
from aiagent_multimodal.contracts import MmiCandidate
from aiagent_multimodal.errors import MmiError
from aiagent_multimodal.limits import MmiLimits, mmi_availability_decision
from aiagent_multimodal.parsers.audio_video import AUDIO_VIDEO_FORMATS
from aiagent_multimodal.parsers.base import Document
from aiagent_multimodal.pipeline import citations_from_outcome
from aiagent_multimodal.store import PostgresStore, Principal, _now

from .executors import Destination, ExecutorFailed


class MultimodalToolExecutor:
    """Reads admitted, verified multimodal artifacts through Tool Gateway with live Run fencing."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.store = PostgresStore(db)
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    def list_run_artifacts(self, claim: Claim) -> list[dict[str, Any]]:
        eff_profile = config.profile()
        allowed, reason = mmi_availability_decision(profile=eff_profile, require_worker_rpc_secret=False)
        if not allowed:
            return []
        asr_only = eff_profile == "production" and reason == "OK_ASR_WORKER_ONLY"
        try:
            with self.db.tx(tenant=claim.tenant_id) as c:
                control.check_current(c, claim)
                task = c.execute(
                    "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                    (claim.tenant_id, claim.task_id, claim.owner_user_id),
                ).fetchone()
                if task is None:
                    return []
                workspace_id = str(task["workspace_id"])
                if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, workspace_id):
                    return []
                msg_rows = c.execute(
                    "SELECT artifact_ids_json FROM agent.ui_messages"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND task_id=%s"
                    " ORDER BY created_at DESC LIMIT 10",
                    (claim.tenant_id, claim.owner_user_id, workspace_id, claim.task_id),
                ).fetchall()
                attached_ids: list[str] = []
                seen_attached: set[str] = set()
                for mr in msg_rows:
                    for aid in mr.get("artifact_ids_json") or []:
                        if isinstance(aid, str):
                            try:
                                norm = str(uuid.UUID(aid)).lower()
                            except ValueError:
                                continue
                            if norm not in seen_attached:
                                seen_attached.add(norm)
                                attached_ids.append(norm)

                attached_rows: list[dict[str, Any]] = []
                if attached_ids:
                    raw_attached = c.execute(
                        "SELECT a.id, a.original_filename, a.detected_format, a.expires_at"
                        " FROM agent.mmi_artifacts a"
                        " WHERE a.tenant_id=%s AND a.owner_user_id=%s AND a.workspace_id=%s"
                        " AND a.id = ANY(%s::uuid[])"
                        " AND a.quarantine_state='admitted' AND a.expires_at > clock_timestamp()"
                        " AND EXISTS ("
                        "   SELECT 1 FROM agent.mmi_parse_jobs j"
                        "   WHERE j.tenant_id=a.tenant_id AND j.artifact_id=a.id"
                        "   AND j.status='succeeded' AND j.expires_at > clock_timestamp() AND j.outcome_json IS NOT NULL"
                        " )",
                        (claim.tenant_id, claim.owner_user_id, workspace_id, attached_ids),
                    ).fetchall()
                    by_id = {str(r["id"]): r for r in raw_attached}
                    attached_rows = [by_id[aid] for aid in attached_ids if aid in by_id]

                ws_rows = c.execute(
                    "SELECT a.id, a.original_filename, a.detected_format, a.expires_at"
                    " FROM agent.mmi_artifacts a"
                    " WHERE a.tenant_id=%s AND a.owner_user_id=%s AND a.workspace_id=%s"
                    " AND a.quarantine_state='admitted' AND a.expires_at > clock_timestamp()"
                    " AND EXISTS ("
                    "   SELECT 1 FROM agent.mmi_parse_jobs j"
                    "   WHERE j.tenant_id=a.tenant_id AND j.artifact_id=a.id"
                    "   AND j.status='succeeded' AND j.expires_at > clock_timestamp() AND j.outcome_json IS NOT NULL"
                    " )"
                    " ORDER BY a.created_at DESC LIMIT 20",
                    (claim.tenant_id, claim.owner_user_id, workspace_id),
                ).fetchall()
                rows: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                for r in [*attached_rows, *ws_rows]:
                    if asr_only and str(r["detected_format"]) not in AUDIO_VIDEO_FORMATS:
                        continue
                    rid = str(r["id"])
                    if rid not in seen_ids:
                        seen_ids.add(rid)
                        rows.append(r)
                    if len(rows) >= 20:
                        break
        except control.ControlError:
            return []
        return [
            {
                "artifactId": str(r["id"]),
                "displayName": str(r["original_filename"])[:128],
                "format": str(r["detected_format"]),
            }
            for r in rows
        ]

    def _query_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        eff_profile = config.profile()
        allowed, reason = mmi_availability_decision(profile=eff_profile, require_worker_rpc_secret=False)
        if not allowed:
            raise ExecutorFailed(reason)
        claim = Claim(
            tenant_id=str(ctx["tenant_id"]),
            owner_user_id=str(ctx["owner_user_id"]),
            task_id=str(ctx["task_id"]),
            run_id=str(ctx["run_id"]),
            lease_epoch=int(ctx["lease_epoch"]),
            goal_revision=int(ctx["goal_revision"]),
            worker_ref=str(ctx["worker_ref"]),
            restore_incarnation=int(ctx["restore_incarnation"]),
        )
        with self.db.tx(tenant=claim.tenant_id) as c:
            try:
                control.check_current(c, claim)
            except control.ControlError as exc:
                raise ExecutorFailed(exc.code) from exc
            task = c.execute(
                "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                (claim.tenant_id, claim.task_id, claim.owner_user_id),
            ).fetchone()
            if task is None:
                raise ExecutorFailed("SCOPE_REVOKED")
            workspace_id = str(task["workspace_id"])
            if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, workspace_id):
                raise ExecutorFailed("SCOPE_REVOKED")
        principal = Principal(claim.tenant_id, claim.owner_user_id, workspace_id)
        artifact_id = str(args["artifactId"])
        artifact = self.store.get_artifact(principal, artifact_id)
        now_iso = _now()
        if artifact is None or artifact.quarantine_state != "admitted" or artifact.expires_at <= now_iso:
            raise ExecutorFailed("POLICY_DENIED")
        if (
            eff_profile == "production"
            and reason == "OK_ASR_WORKER_ONLY"
            and artifact.detected_format not in AUDIO_VIDEO_FORMATS
        ):
            raise ExecutorFailed("MMI_PRODUCTION_NON_ASR_DISABLED")
        job = self.store.latest_job(principal, artifact_id)
        if (
            job is None
            or job.status != "succeeded"
            or job.expires_at <= now_iso
            or job.document is None
            or job.outcome is None
        ):
            raise ExecutorFailed("POLICY_DENIED")
        raw_outcome = job.outcome
        raw_document = job.document
        if (
            job.metadata_encrypted
            or (isinstance(raw_outcome, dict) and "__enc__" in raw_outcome)
            or (isinstance(raw_document, dict) and "__enc__" in raw_document)
        ):
            keyring = load_key_ring_from_env(profile=config.profile())
            blob_root = Path(
                os.environ.get("AIAGENT_MMI_BLOB_ROOT", "").strip() or (Path(tempfile.gettempdir()) / "aiagent-mmi")
            )
            blobs = QuarantineBlobStore(
                blob_root,
                max_file_bytes=MmiLimits().max_file_bytes,
                encryption_keys=keyring[0] if keyring is not None else None,
                active_key_id=keyring[1] if keyring is not None else None,
            )
            if isinstance(raw_outcome, dict) and ("__enc__" in raw_outcome or job.metadata_encrypted):
                raw_outcome = blobs.unseal_json(principal.tenant_id, job.id, raw_outcome, purpose="outcome")
            if isinstance(raw_document, dict) and ("__enc__" in raw_document or job.metadata_encrypted):
                raw_document = blobs.unseal_json(principal.tenant_id, job.id, raw_document, purpose="document")
        prov = raw_outcome.get("provenance") if isinstance(raw_outcome, dict) else None
        if config.profile() == "production" and (not isinstance(prov, dict) or prov.get("profile") != "production"):
            raise ExecutorFailed("MMI_PRODUCTION_DISABLED")
        document = Document.from_dict(raw_document)
        question = args.get("question")
        query = str(args.get("query") or question or "")
        limit = int(args.get("limit", 6))
        out: dict[str, Any] = {
            "untrustedData": True,
            "artifactId": artifact.id,
            "jobId": job.id,
            "format": artifact.detected_format,
            "chunks": [chunk.to_dict() for chunk in retrieve(document, query, limit=limit)],
        }
        if isinstance(question, str) and question.strip():
            candidates = [MmiCandidate.from_dict(c) for c in raw_outcome.get("candidates", [])]
            out["grounded"] = grounded_answer(question, candidates, document=document)
        else:
            out["citations"] = citations_from_outcome(
                raw_outcome,
                fmt=artifact.detected_format,
                artifact_id=artifact.id,
                sha=artifact.content_sha256,
            )[:limit]
        # MMI-J06: Re-fence Run, scope, artifact admission, and succeeded job state after building answer.
        with self.db.tx(tenant=claim.tenant_id) as c:
            try:
                control.check_current(c, claim, for_update=True)
            except control.ControlError as exc:
                raise ExecutorFailed(exc.code) from exc
            if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, workspace_id):
                raise ExecutorFailed("SCOPE_REVOKED")
            live = c.execute(
                "SELECT 1 FROM agent.mmi_artifacts a"
                " JOIN agent.mmi_parse_jobs j ON j.tenant_id=a.tenant_id AND j.artifact_id=a.id"
                " WHERE a.tenant_id=%s AND a.id=%s AND a.owner_user_id=%s AND a.workspace_id=%s"
                " AND a.quarantine_state='admitted' AND a.expires_at > clock_timestamp()"
                " AND j.id=%s AND j.status='succeeded' AND j.expires_at > clock_timestamp()",
                (claim.tenant_id, artifact.id, claim.owner_user_id, workspace_id, job.id),
            ).fetchone()
            if live is None:
                raise ExecutorFailed("POLICY_DENIED")
        return out

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        del permit
        ctx = self.context.pop(effect_key, None)
        if ctx is None:
            raise ExecutorFailed("missing multimodal execution context")
        try:
            return await asyncio.to_thread(self._query_sync, ctx, args)
        except ExecutorFailed:
            raise
        except MmiError as exc:
            raise ExecutorFailed(exc.code) from exc

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del effect_key, permit
        return None
