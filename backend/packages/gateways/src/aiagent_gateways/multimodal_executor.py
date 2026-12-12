"""Gateway-mediated, owner-scoped read-only Multimodal Artifact ingestion, retrieval, and grounded QA executor."""

from __future__ import annotations

import asyncio
import os
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_core.evidence import CanonicalEvidenceStore
from aiagent_multimodal.blobstore import QuarantineBlobStore, load_key_ring_from_env
from aiagent_multimodal.context import ContextChunk, chunks_for, grounded_answer, retrieve
from aiagent_multimodal.contracts import MmiCandidate, MmiRequestV1, MmiSource
from aiagent_multimodal.errors import MmiError
from aiagent_multimodal.limits import MmiLimits, mmi_availability_decision
from aiagent_multimodal.parser_registry import DEFAULT_REGISTRY, supported_formats
from aiagent_multimodal.parsers.audio_video import AUDIO_VIDEO_FORMATS
from aiagent_multimodal.parsers.base import Document
from aiagent_multimodal.pipeline import InProcessParserExecutor, ParserExecutor, citations_from_outcome
from aiagent_multimodal.service import MultimodalService, project_parse_to_canonical_evidence
from aiagent_multimodal.store import PostgresStore, Principal, Store, _now

from .executors import Destination, ExecutorFailed

_DEFAULT_MAX_CHARS = 4_000
_HARD_MAX_CHARS = 12_000
_MIN_MAX_CHARS = 128
_DEFAULT_CHUNK_LIMIT = 6
_HARD_CHUNK_LIMIT = 20


def _iso_plus(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


class MultimodalToolExecutor:
    """Reads and selectively ingests admitted multimodal artifacts through Tool Gateway with live Run fencing."""

    def __init__(
        self,
        db: Database | None = None,
        *,
        store: Store | None = None,
        blobs: QuarantineBlobStore | None = None,
        parser_executor: ParserExecutor | None = None,
        evidence_store: CanonicalEvidenceStore | None = None,
    ) -> None:
        self.db = db
        if store is not None:
            self.store: Store = store
        elif db is not None:
            self.store = PostgresStore(db)
        else:
            raise ValueError("MultimodalToolExecutor requires either db or store")
        self._blobs = blobs
        self._parser_executor = parser_executor
        self.evidence_store = (
            evidence_store
            if evidence_store is not None
            else (CanonicalEvidenceStore(db=db) if db is not None else CanonicalEvidenceStore())
        )
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    def _build_blobstore(self) -> QuarantineBlobStore:
        if self._blobs is not None:
            return self._blobs
        keyring = load_key_ring_from_env(profile=config.profile())
        blob_root = Path(
            os.environ.get("AIAGENT_MMI_BLOB_ROOT", "").strip() or (Path(tempfile.gettempdir()) / "aiagent-mmi")
        )
        return QuarantineBlobStore(
            blob_root,
            max_file_bytes=MmiLimits().max_file_bytes,
            encryption_keys=keyring[0] if keyring is not None else None,
            active_key_id=keyring[1] if keyring is not None else None,
        )

    def _resolve_principal(self, ctx: dict[str, Any]) -> tuple[Claim | None, Principal]:
        if self.db is None:
            tenant_id = str(ctx.get("tenant_id") or "").strip()
            owner_user_id = str(ctx.get("owner_user_id") or "").strip()
            workspace_id = str(ctx.get("workspace_id") or "").strip()
            if not tenant_id or not owner_user_id or not workspace_id:
                raise ExecutorFailed("SCOPE_REVOKED")
            return None, Principal(tenant_id, owner_user_id, workspace_id)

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
        return claim, Principal(claim.tenant_id, claim.owner_user_id, workspace_id)

    def _refence_live(self, claim: Claim | None, principal: Principal, artifact_id: str, job_id: str) -> None:
        if self.db is None or claim is None:
            return
        with self.db.tx(tenant=claim.tenant_id) as c:
            try:
                control.check_current(c, claim, for_update=True)
            except control.ControlError as exc:
                raise ExecutorFailed(exc.code) from exc
            if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, principal.workspace_id):
                raise ExecutorFailed("SCOPE_REVOKED")
            live = c.execute(
                "SELECT 1 FROM agent.mmi_artifacts a"
                " JOIN agent.mmi_parse_jobs j ON j.tenant_id=a.tenant_id AND j.artifact_id=a.id"
                " WHERE a.tenant_id=%s AND a.id=%s AND a.owner_user_id=%s AND a.workspace_id=%s"
                " AND a.quarantine_state='admitted' AND a.expires_at > clock_timestamp()"
                " AND j.id=%s AND j.status='succeeded' AND j.expires_at > clock_timestamp()",
                (claim.tenant_id, artifact_id, claim.owner_user_id, principal.workspace_id, job_id),
            ).fetchone()
            if live is None:
                raise ExecutorFailed("POLICY_DENIED")

    def _unseal_job_payloads(
        self, principal: Principal, job: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        raw_outcome = job.outcome
        raw_document = job.document
        if (
            job.metadata_encrypted
            or (isinstance(raw_outcome, dict) and "__enc__" in raw_outcome)
            or (isinstance(raw_document, dict) and "__enc__" in raw_document)
        ):
            blobs = self._build_blobstore()
            if isinstance(raw_outcome, dict) and ("__enc__" in raw_outcome or job.metadata_encrypted):
                raw_outcome = blobs.unseal_json(principal.tenant_id, job.id, raw_outcome, purpose="outcome")
            if isinstance(raw_document, dict) and ("__enc__" in raw_document or job.metadata_encrypted):
                raw_document = blobs.unseal_json(principal.tenant_id, job.id, raw_document, purpose="document")
        return raw_outcome, raw_document

    def list_run_artifacts(self, claim: Claim) -> list[dict[str, Any]]:
        if self.db is None:
            return []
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

    def _ingest_file_readonly_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        """Fenced read-only file ingestion with parser selection, canonical evidence projection, and selective slicing."""
        eff_profile = config.profile()
        if self._parser_executor is None:
            allowed, reason = mmi_availability_decision(profile=eff_profile, require_worker_rpc_secret=False)
            if not allowed:
                raise ExecutorFailed(reason)
        else:
            reason = "OK_INJECTED_EXECUTOR"

        claim, principal = self._resolve_principal(ctx)
        artifact_id = str(args.get("artifactId") or args.get("artifact_id") or "").strip()
        if not artifact_id:
            raise ExecutorFailed("POLICY_DENIED")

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

        if artifact.detected_format not in supported_formats():
            raise ExecutorFailed("UNSUPPORTED_FORMAT")
        parser_obj = DEFAULT_REGISTRY._parsers[artifact.detected_format]
        parser_selected = f"{artifact.detected_format}:{type(parser_obj).__name__}"

        job = self.store.latest_job(principal, artifact_id)
        needs_parse = (
            job is None
            or job.status != "succeeded"
            or job.expires_at <= now_iso
            or job.document is None
            or job.outcome is None
        )
        if needs_parse:
            parser_exec = self._parser_executor
            if parser_exec is None:
                if eff_profile == "production":
                    raise ExecutorFailed("MMI_PRODUCTION_DISABLED")
                parser_exec = InProcessParserExecutor(DEFAULT_REGISTRY)
            service = MultimodalService(
                store=self.store,
                blobs=self._build_blobstore(),
                executor=parser_exec,
                evidence_store=self.evidence_store,
                isolation_note="gateway_ingest_file_readonly",
            )
            requested_fields = tuple(str(f) for f in (args.get("requestedFields") or args.get("requested_fields") or ()))
            allow_ocr = bool(args.get("allowLocalOcr", args.get("allow_local_ocr", False)))
            preferred_locale = args.get("preferredLocale") or args.get("preferred_locale")
            req = MmiRequestV1(
                source_artifact_id=artifact.id,
                source=MmiSource(kind="authorized_artifact", acquired_at=now_iso),
                requested_fields=requested_fields,
                preferred_locale=str(preferred_locale) if preferred_locale else None,
                allow_local_ocr=allow_ocr,
                allow_external_vision=False,
                idempotency_key=f"ingest_readonly:{artifact.id}:{artifact.content_sha256[:16]}:{int(allow_ocr)}",
                deadline_at=_iso_plus(60),
            )
            queued = service.start_parse(principal, artifact.id, request=req, idempotency_key=req.idempotency_key)
            job = service.run_job(principal, queued.id)

        assert job is not None
        raw_outcome, raw_document = self._unseal_job_payloads(principal, job)
        prov = raw_outcome.get("provenance") if isinstance(raw_outcome, dict) else None
        if (
            self._parser_executor is None
            and config.profile() == "production"
            and (not isinstance(prov, dict) or prov.get("profile") != "production")
        ):
            raise ExecutorFailed("MMI_PRODUCTION_DISABLED")

        document = Document.from_dict(raw_document)

        # Ensure canonical observations & evidence exist for this artifact without duplicating raw bytes.
        existing_obs = self.evidence_store.list_observations_by_artifact(
            principal.tenant_id, artifact.id, owner_id=principal.owner_user_id
        )
        if not existing_obs:
            project_parse_to_canonical_evidence(
                self.evidence_store,
                principal=principal,
                artifact=artifact,
                job_id=job.id,
                document=document,
                outcome=raw_outcome,
            )
            existing_obs = self.evidence_store.list_observations_by_artifact(
                principal.tenant_id, artifact.id, owner_id=principal.owner_user_id
            )
        existing_evd = self.evidence_store.query_evidence_by_artifact(
            principal.tenant_id, artifact.id, owner_id=principal.owner_user_id
        )

        # Selective reading + strict resource limits (never dump raw large files into LLM context).
        max_chars = max(_MIN_MAX_CHARS, min(_HARD_MAX_CHARS, int(args.get("maxChars") or args.get("max_chars") or _DEFAULT_MAX_CHARS)))
        chunk_offset = max(0, int(args.get("chunkOffset") or args.get("chunk_offset") or 0))
        chunk_limit = max(1, min(_HARD_CHUNK_LIMIT, int(args.get("chunkLimit") or args.get("chunk_limit") or _DEFAULT_CHUNK_LIMIT)))
        query = str(args.get("query") or "").strip()

        page_start = args.get("pageStart") or args.get("page_start")
        page_end = args.get("pageEnd") or args.get("page_end")
        page_range = args.get("pageRange") or args.get("page_range")
        if isinstance(page_range, (list, tuple)) and len(page_range) == 2:
            page_start = page_range[0]
            page_end = page_range[1]
        page_start_int = int(page_start) if page_start is not None else None
        page_end_int = int(page_end) if page_end is not None else None

        section_index = args.get("sectionIndex") or args.get("section_index")
        section_index_int = int(section_index) if section_index is not None else None
        section_label = args.get("sectionLabel") or args.get("section_label")

        filtered_doc = _filter_document_sections(
            document,
            page_start=page_start_int,
            page_end=page_end_int,
            section_index=section_index_int,
            section_label=str(section_label) if section_label is not None else None,
        )

        all_chunks: list[ContextChunk] = (
            retrieve(filtered_doc, query, limit=chunk_offset + chunk_limit, max_chars=_HARD_MAX_CHARS)
            if query
            else chunks_for(filtered_doc)
        )
        total_chunks = len(all_chunks)
        sliced = all_chunks[chunk_offset : chunk_offset + chunk_limit]

        excerpts: list[dict[str, Any]] = []
        used_chars = 0
        truncated = (chunk_offset + len(sliced)) < total_chunks or len(filtered_doc.sections) < len(document.sections)
        for ch in sliced:
            remaining = max_chars - used_chars
            if remaining <= 0:
                truncated = True
                break
            text = ch.text
            if len(text) > remaining:
                text = text[:remaining]
                truncated = True
            excerpts.append(
                {
                    "chunkId": ch.chunk_id,
                    "kind": ch.kind,
                    "text": text,
                    "locator": ch.locator.to_dict(),
                    "valueState": ch.value_state,
                    "flags": list(ch.flags),
                    "untrusted": True,
                }
            )
            used_chars += len(text)

        citations = citations_from_outcome(
            raw_outcome,
            fmt=artifact.detected_format,
            artifact_id=artifact.id,
            sha=artifact.content_sha256,
        )[:chunk_limit]

        self._refence_live(claim, principal, artifact.id, job.id)

        return {
            "action": "ingest_file_readonly",
            "untrustedData": True,
            "artifactId": artifact.id,
            "jobId": job.id,
            "format": artifact.detected_format,
            "parserSelected": parser_selected,
            "observationIds": [o.observation_id for o in existing_obs][:50],
            "evidenceIds": [e.evidence_id for e in existing_evd][:50],
            "totalObservations": len(existing_obs),
            "totalEvidence": len(existing_evd),
            "totalSections": len(document.sections),
            "selectedSections": len(filtered_doc.sections),
            "totalChunks": total_chunks,
            "returnedChunks": len(excerpts),
            "totalChars": used_chars,
            "maxChars": max_chars,
            "truncated": truncated,
            "excerpts": excerpts,
            "citations": citations,
        }

    def _query_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        selective_keys = {
            "pageRange", "pageStart", "pageEnd", "sectionIndex", "sectionLabel",
            "chunkOffset", "chunkLimit", "maxChars", "allowLocalOcr",
        }
        has_selective = any(k in args and args[k] is not None for k in selective_keys)
        if action == "ingest_file_readonly" or (
            action not in {"retrieve", "grounded_answer"}
            and (has_selective or ("question" not in args and "query" not in args))
        ):
            return self._ingest_file_readonly_sync(ctx, args)

        eff_profile = config.profile()
        allowed, reason = mmi_availability_decision(profile=eff_profile, require_worker_rpc_secret=False)
        if not allowed:
            raise ExecutorFailed(reason)
        claim, principal = self._resolve_principal(ctx)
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
        raw_outcome, raw_document = self._unseal_job_payloads(principal, job)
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
        self._refence_live(claim, principal, artifact.id, job.id)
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


def _filter_document_sections(
    document: Document,
    *,
    page_start: int | None = None,
    page_end: int | None = None,
    section_index: int | None = None,
    section_label: str | None = None,
) -> Document:
    """Return a shallow Document view containing only sections matching selective-reading filters."""
    if page_start is None and page_end is None and section_index is None and section_label is None:
        return document
    selected = []
    for sec in document.sections:
        if section_index is not None and sec.ordinal1 != section_index:
            continue
        if section_label is not None and sec.label.lower() != section_label.lower():
            continue
        page_num = (
            sec.locator.page1
            if sec.locator and sec.locator.page1 is not None
            else (sec.locator.slide1 if sec.locator and sec.locator.slide1 is not None else sec.ordinal1)
        )
        if page_start is not None and page_num < page_start:
            continue
        if page_end is not None and page_num > page_end:
            continue
        selected.append(sec)
    return Document(
        source_artifact_id=document.source_artifact_id,
        source_sha256=document.source_sha256,
        format=document.format,
        sections=selected,
        metadata=document.metadata,
        warnings=document.warnings,
        unknown_fields=document.unknown_fields,
        parser_revision=document.parser_revision,
        build_digest=document.build_digest,
        processed_at=document.processed_at,
        partial=document.partial,
        coverage=document.coverage,
    )
