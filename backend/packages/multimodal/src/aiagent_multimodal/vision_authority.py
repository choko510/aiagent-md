"""Durable PostgreSQL-backed Vision Consent Authority & Cost Ledger (R17-02, R17-03).

Reuses the existing CAMP-K PostgreSQL tables:
- ``agent.vision_consents`` & ``agent.mmi_job_vision_bindings`` (Migration 0072, FORCE RLS)
- ``agent.background_cost_reservations`` (extended in Migration 0072 with purpose='vision_fallback')
  and ``agent.cost_usage_records`` for parent-run budget accounting (NO second billing ledger).
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Protocol, runtime_checkable

from aiagent_core.db import Database

HARD_MAX_VISION_COST_MICRO_USD: Final[int] = 200_000  # $0.20 hard cap


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def compute_crop_scope_hash(
    crops: Sequence[Any] | None = None,
    redaction_boxes: Sequence[Sequence[float]] | None = None,
) -> str:
    """Compute a deterministic SHA-256 digest over authorized crop bboxes and redaction boxes."""
    norm_crops: list[dict[str, Any]] = []
    for c in crops or ():
        if isinstance(c, Mapping):
            bbox = [round(float(v), 6) for v in (c.get("normalizedBbox") or c.get("normalized_bbox") or (0, 0, 1, 1))]
            reds = [
                [round(float(v), 6) for v in r] for r in (c.get("redactedRegions") or c.get("redacted_regions") or ())
            ]
            page1 = c.get("page1")
            cid = str(c.get("cropId") or c.get("crop_id") or "")
        else:
            bbox = [round(float(v), 6) for v in getattr(c, "normalized_bbox", (0.0, 0.0, 1.0, 1.0))]
            reds = [[round(float(v), 6) for v in r] for r in getattr(c, "redacted_regions", ())]
            page1 = getattr(c, "page1", None)
            cid = str(getattr(c, "crop_id", ""))
        norm_crops.append({"crop_id": cid, "bbox": bbox, "redacted_regions": sorted(reds), "page1": page1})
    norm_reds = sorted([[round(float(v), 6) for v in r] for r in (redaction_boxes or ())])
    canonical = json.dumps(
        {"crops": norm_crops, "redaction_boxes": norm_reds},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def usd_to_micro_usd(amount: Decimal) -> int:
    return int((amount * Decimal("1000000")).to_integral_value())


def micro_usd_to_usd(micro: int) -> Decimal:
    return (Decimal(int(micro)) / Decimal("1000000")).quantize(Decimal("0.000001"))


@dataclass(frozen=True, slots=True)
class DurableVisionConsentRecord:
    consent_id: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    artifact_id: str
    content_hash: str
    provider_id: str
    scope: str
    crop_scope_hash: str
    retention_policies: tuple[str, ...]
    policy_revision: str
    issuer_id: str
    approver_id: str
    consent_revision: int
    token_sha256: str
    expires_at: str
    revoked_at: str | None = None
    revocation_reason: str | None = None


@dataclass(frozen=True, slots=True)
class DurableJobVisionBinding:
    tenant_id: str
    job_id: str
    owner_user_id: str
    workspace_id: str
    artifact_id: str
    content_hash: str
    consent_id: str | None
    provider_id: str | None
    crop_specs: tuple[dict[str, Any], ...]
    redaction_boxes: tuple[tuple[float, float, float, float], ...]
    crop_scope_hash: str


@runtime_checkable
class DurableVisionConsentStore(Protocol):
    def save_consent(self, rec: DurableVisionConsentRecord) -> None: ...
    def get_consent(self, tenant_id: str, consent_id: str) -> DurableVisionConsentRecord | None: ...
    def revoke_consent(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
        reason: str = "user_revoked",
    ) -> bool: ...
    def is_revoked(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
    ) -> bool: ...
    def save_job_binding(self, binding: DurableJobVisionBinding) -> None: ...
    def get_job_binding(self, tenant_id: str, job_id: str) -> DurableJobVisionBinding | None: ...


class InMemoryVisionConsentStore:
    """Thread-safe in-memory consent store for non-production unit tests ONLY."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._consents: dict[tuple[str, str], DurableVisionConsentRecord] = {}
        self._by_token_sha: dict[str, tuple[str, str]] = {}
        self._revoked_cids: dict[str, str] = {}
        self._revoked_token_shas: dict[str, str] = {}
        self._job_bindings: dict[tuple[str, str], DurableJobVisionBinding] = {}

    def save_consent(self, rec: DurableVisionConsentRecord) -> None:
        with self._lock:
            self._consents[(rec.tenant_id, rec.consent_id)] = rec
            self._by_token_sha[rec.token_sha256] = (rec.tenant_id, rec.consent_id)

    def get_consent(self, tenant_id: str, consent_id: str) -> DurableVisionConsentRecord | None:
        with self._lock:
            return self._consents.get((tenant_id, consent_id))

    def revoke_consent(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
        reason: str = "user_revoked",
    ) -> bool:
        now_iso = _iso_utc(_utc_now())
        changed = False
        with self._lock:
            if consent_id:
                self._revoked_cids[consent_id] = reason
                changed = True
                for (t_id, c_id), rec in list(self._consents.items()):
                    if c_id == consent_id and (tenant_id is None or t_id == tenant_id):
                        self._consents[(t_id, c_id)] = DurableVisionConsentRecord(
                            **{
                                **{f: getattr(rec, f) for f in rec.__dataclass_fields__},
                                "revoked_at": now_iso,
                                "revocation_reason": reason,
                            }
                        )
            if token_sha256:
                self._revoked_token_shas[token_sha256] = reason
                changed = True
                key = self._by_token_sha.get(token_sha256)
                if key is not None and key in self._consents:
                    rec = self._consents[key]
                    self._revoked_cids[rec.consent_id] = reason
                    self._consents[key] = DurableVisionConsentRecord(
                        **{
                            **{f: getattr(rec, f) for f in rec.__dataclass_fields__},
                            "revoked_at": now_iso,
                            "revocation_reason": reason,
                        }
                    )
        return changed

    def is_revoked(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
    ) -> bool:
        with self._lock:
            if consent_id and consent_id in self._revoked_cids:
                return True
            if token_sha256 and token_sha256 in self._revoked_token_shas:
                return True
            if tenant_id and consent_id:
                rec = self._consents.get((tenant_id, consent_id))
                if rec is not None and rec.revoked_at is not None:
                    return True
        return False

    def save_job_binding(self, binding: DurableJobVisionBinding) -> None:
        with self._lock:
            self._job_bindings[(binding.tenant_id, binding.job_id)] = binding

    def get_job_binding(self, tenant_id: str, job_id: str) -> DurableJobVisionBinding | None:
        with self._lock:
            return self._job_bindings.get((tenant_id, job_id))


class PostgresVisionConsentStore:
    """PostgreSQL-backed durable vision consent, revocation, and job binding store (FORCE RLS)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def save_consent(self, rec: DurableVisionConsentRecord) -> None:
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (rec.tenant_id,))
            c.execute(
                """
                INSERT INTO agent.vision_consents (
                    consent_id, tenant_id, owner_user_id, workspace_id,
                    artifact_id, content_hash, provider_id, scope, crop_scope_hash,
                    retention_policies_json, policy_revision, issuer_id, approver_id,
                    consent_revision, token_sha256, expires_at, revoked_at, revocation_reason
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s::jsonb, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
                ON CONFLICT (tenant_id, consent_id) DO NOTHING
                """,
                (
                    rec.consent_id,
                    rec.tenant_id,
                    rec.owner_user_id,
                    rec.workspace_id,
                    rec.artifact_id,
                    rec.content_hash,
                    rec.provider_id,
                    rec.scope,
                    rec.crop_scope_hash,
                    json.dumps(list(rec.retention_policies)),
                    rec.policy_revision,
                    rec.issuer_id,
                    rec.approver_id,
                    rec.consent_revision,
                    rec.token_sha256,
                    rec.expires_at,
                    rec.revoked_at,
                    rec.revocation_reason,
                ),
            )

    def get_consent(self, tenant_id: str, consent_id: str) -> DurableVisionConsentRecord | None:
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            row = c.execute(
                "SELECT * FROM agent.vision_consents WHERE tenant_id=%s AND consent_id=%s",
                (tenant_id, consent_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_consent(row)

    @staticmethod
    def _row_to_consent(row: Mapping[str, Any]) -> DurableVisionConsentRecord:
        pols = row.get("retention_policies_json") or []
        if isinstance(pols, str):
            pols = json.loads(pols)
        exp = row["expires_at"]
        rev = row.get("revoked_at")
        return DurableVisionConsentRecord(
            consent_id=str(row["consent_id"]),
            tenant_id=str(row["tenant_id"]),
            owner_user_id=str(row["owner_user_id"]),
            workspace_id=str(row["workspace_id"]),
            artifact_id=str(row["artifact_id"]),
            content_hash=str(row["content_hash"]),
            provider_id=str(row["provider_id"]),
            scope=str(row["scope"]),
            crop_scope_hash=str(row["crop_scope_hash"]),
            retention_policies=tuple(str(x) for x in pols),
            policy_revision=str(row["policy_revision"]),
            issuer_id=str(row["issuer_id"]),
            approver_id=str(row["approver_id"]),
            consent_revision=int(row["consent_revision"]),
            token_sha256=str(row["token_sha256"]),
            expires_at=exp.isoformat().replace("+00:00", "Z") if isinstance(exp, datetime) else str(exp),
            revoked_at=(rev.isoformat().replace("+00:00", "Z") if isinstance(rev, datetime) else str(rev))
            if rev is not None
            else None,
            revocation_reason=str(row["revocation_reason"]) if row.get("revocation_reason") is not None else None,
        )

    def revoke_consent(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
        reason: str = "user_revoked",
    ) -> bool:
        if not tenant_id:
            raise ValueError("PostgresVisionConsentStore.revoke_consent requires tenant_id")
        if not consent_id and not token_sha256:
            raise ValueError("revoke_consent requires consent_id or token_sha256")
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            if consent_id and token_sha256:
                cur = c.execute(
                    """
                    UPDATE agent.vision_consents
                       SET revoked_at = COALESCE(revoked_at, now()),
                           revocation_reason = COALESCE(revocation_reason, %s)
                     WHERE tenant_id=%s AND (consent_id=%s OR token_sha256=%s)
                    """,
                    (reason, tenant_id, consent_id, token_sha256),
                )
            elif consent_id:
                cur = c.execute(
                    """
                    UPDATE agent.vision_consents
                       SET revoked_at = COALESCE(revoked_at, now()),
                           revocation_reason = COALESCE(revocation_reason, %s)
                     WHERE tenant_id=%s AND consent_id=%s
                    """,
                    (reason, tenant_id, consent_id),
                )
            else:
                cur = c.execute(
                    """
                    UPDATE agent.vision_consents
                       SET revoked_at = COALESCE(revoked_at, now()),
                           revocation_reason = COALESCE(revocation_reason, %s)
                     WHERE tenant_id=%s AND token_sha256=%s
                    """,
                    (reason, tenant_id, token_sha256),
                )
            return int(cur.rowcount or 0) > 0

    def is_revoked(
        self,
        *,
        tenant_id: str | None = None,
        consent_id: str | None = None,
        token_sha256: str | None = None,
    ) -> bool:
        if not tenant_id:
            return False
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            if consent_id:
                row = c.execute(
                    "SELECT revoked_at FROM agent.vision_consents WHERE tenant_id=%s AND consent_id=%s",
                    (tenant_id, consent_id),
                ).fetchone()
                if row is not None and row.get("revoked_at") is not None:
                    return True
            if token_sha256:
                row = c.execute(
                    "SELECT revoked_at FROM agent.vision_consents WHERE tenant_id=%s AND token_sha256=%s",
                    (tenant_id, token_sha256),
                ).fetchone()
                if row is not None and row.get("revoked_at") is not None:
                    return True
        return False

    def save_job_binding(self, binding: DurableJobVisionBinding) -> None:
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (binding.tenant_id,))
            c.execute(
                """
                INSERT INTO agent.mmi_job_vision_bindings (
                    tenant_id, job_id, owner_user_id, workspace_id, artifact_id,
                    content_hash, consent_id, provider_id, crop_specs_json,
                    redaction_boxes_json, crop_scope_hash
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s::jsonb,
                    %s::jsonb, %s
                )
                ON CONFLICT (tenant_id, job_id) DO UPDATE SET
                    consent_id = EXCLUDED.consent_id,
                    provider_id = EXCLUDED.provider_id,
                    crop_specs_json = EXCLUDED.crop_specs_json,
                    redaction_boxes_json = EXCLUDED.redaction_boxes_json,
                    crop_scope_hash = EXCLUDED.crop_scope_hash
                """,
                (
                    binding.tenant_id,
                    binding.job_id,
                    binding.owner_user_id,
                    binding.workspace_id,
                    binding.artifact_id,
                    binding.content_hash,
                    binding.consent_id,
                    binding.provider_id,
                    json.dumps(list(binding.crop_specs)),
                    json.dumps([list(r) for r in binding.redaction_boxes]),
                    binding.crop_scope_hash,
                ),
            )

    def get_job_binding(self, tenant_id: str, job_id: str) -> DurableJobVisionBinding | None:
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            row = c.execute(
                "SELECT * FROM agent.mmi_job_vision_bindings WHERE tenant_id=%s AND job_id=%s",
                (tenant_id, job_id),
            ).fetchone()
            if row is None:
                return None
            crops_raw = row.get("crop_specs_json") or []
            if isinstance(crops_raw, str):
                crops_raw = json.loads(crops_raw)
            reds_raw = row.get("redaction_boxes_json") or []
            if isinstance(reds_raw, str):
                reds_raw = json.loads(reds_raw)
            return DurableJobVisionBinding(
                tenant_id=str(row["tenant_id"]),
                job_id=str(row["job_id"]),
                owner_user_id=str(row["owner_user_id"]),
                workspace_id=str(row["workspace_id"]),
                artifact_id=str(row["artifact_id"]),
                content_hash=str(row["content_hash"]),
                consent_id=str(row["consent_id"]) if row.get("consent_id") is not None else None,
                provider_id=str(row["provider_id"]) if row.get("provider_id") is not None else None,
                crop_specs=tuple(dict(x) for x in crops_raw if isinstance(x, Mapping)),
                redaction_boxes=tuple(
                    (float(r[0]), float(r[1]), float(r[2]), float(r[3])) for r in reds_raw if len(r) == 4
                ),
                crop_scope_hash=str(row["crop_scope_hash"]),
            )


class PostgresVisionBudgetLedger:
    """Durable multi-process Vision Cost Guard backed by PostgreSQL ``agent.background_cost_reservations``
    and ``agent.cost_usage_records`` (R17-03).

    Enforces:
    - Atomic reservation via ``pg_advisory_xact_lock`` across concurrent workers/processes
    - Cumulative ``$0.20`` hard cap per (tenant_id, artifact_id) / job scope
    - Parent run budget ceiling check when ``run_id`` and ``parent_run_budget_micro_usd`` are bound
    - Idempotent effect_id settlement (rejects double settlement of the same effect)
    - Crash-safe accounting: RESERVED/UNKNOWN rows stay charged across Gateway restarts
    """

    def __init__(self, db: Database, *, hard_cap_micro_usd: int = HARD_MAX_VISION_COST_MICRO_USD) -> None:
        self._db = db
        self._hard_cap = min(int(hard_cap_micro_usd), HARD_MAX_VISION_COST_MICRO_USD)

    def reserve(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        artifact_id: str,
        job_id: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        effect_id: str | None = None,
        provider_id: str,
        model_id: str,
        reserved_micro_usd: int,
        max_cap_micro_usd: int | None = None,
        parent_run_budget_micro_usd: int | None = None,
    ) -> tuple[bool, str, str | None]:
        if reserved_micro_usd < 0:
            return False, "unknown or negative vision cost (fail closed)", None
        eff_cap = min(
            self._hard_cap,
            int(max_cap_micro_usd) if max_cap_micro_usd is not None else self._hard_cap,
            HARD_MAX_VISION_COST_MICRO_USD,
        )
        if reserved_micro_usd > eff_cap:
            return (
                False,
                f"estimated vision cost ${micro_usd_to_usd(reserved_micro_usd):.4f} exceeds hard cap ${micro_usd_to_usd(eff_cap):.2f}",
                None,
            )

        res_uuid = str(uuid.uuid4())
        lock_key = f"vision_budget:{tenant_id}:{artifact_id}"
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))

            if effect_id:
                dup = c.execute(
                    "SELECT id, status FROM agent.background_cost_reservations WHERE tenant_id=%s AND effect_id=%s",
                    (tenant_id, effect_id),
                ).fetchone()
                if dup is not None:
                    return False, f"duplicate vision effect_id {effect_id!r} already reserved/settled", None

            row = c.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN status = 'SETTLED' THEN COALESCE(settled_micro_usd, reserved_micro_usd)
                        WHEN status IN ('RESERVED', 'UNKNOWN') THEN reserved_micro_usd
                        ELSE 0
                    END
                ), 0) AS total_spent
                FROM agent.background_cost_reservations
                WHERE tenant_id = %s
                  AND purpose = 'vision_fallback'
                  AND artifact_id = %s
                """,
                (tenant_id, artifact_id),
            ).fetchone()
            current_total = int(row["total_spent"]) if row is not None else 0
            if current_total + reserved_micro_usd > eff_cap:
                return (
                    False,
                    (
                        f"cumulative vision budget ${micro_usd_to_usd(current_total + reserved_micro_usd):.4f} "
                        f"would exceed hard cap ${micro_usd_to_usd(eff_cap):.2f}"
                    ),
                    None,
                )

            # Check parent run budget ceiling when bound to a run_id
            if run_id is not None and parent_run_budget_micro_usd is not None:
                c.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"vision_run_budget:{tenant_id}:{run_id}",),
                )
                run_row = c.execute(
                    """
                    SELECT
                        COALESCE((
                            SELECT SUM(COALESCE(estimated_cost_micro_usd, 0))
                            FROM agent.cost_usage_records
                            WHERE tenant_id = %s AND run_id = %s::uuid
                        ), 0)
                        +
                        COALESCE((
                            SELECT SUM(
                                CASE
                                    WHEN status = 'SETTLED' THEN COALESCE(settled_micro_usd, reserved_micro_usd)
                                    WHEN status IN ('RESERVED', 'UNKNOWN') THEN reserved_micro_usd
                                    ELSE 0
                                END
                            )
                            FROM agent.background_cost_reservations
                            WHERE tenant_id = %s AND run_id = %s::uuid
                              AND (
                                  status = 'RESERVED'
                                  OR (status IN ('SETTLED', 'UNKNOWN') AND task_id IS NULL)
                              )
                        ), 0) AS run_total
                    """,
                    (tenant_id, run_id, tenant_id, run_id),
                ).fetchone()
                run_total = int(run_row["run_total"]) if run_row is not None else 0
                if run_total + reserved_micro_usd > int(parent_run_budget_micro_usd):
                    return (
                        False,
                        (
                            f"parent run budget exceeded: {run_total + reserved_micro_usd} > "
                            f"{int(parent_run_budget_micro_usd)} micro-USD"
                        ),
                        None,
                    )

            c.execute(
                """
                INSERT INTO agent.background_cost_reservations (
                    tenant_id, id, owner_user_id, workspace_id, task_id, run_id,
                    purpose, reserved_micro_usd, status,
                    artifact_id, job_id, effect_id, provider_id, model_id
                ) VALUES (
                    %s, %s::uuid, %s, %s, %s, %s,
                    'vision_fallback', %s, 'RESERVED',
                    %s, %s, %s, %s, %s
                )
                """,
                (
                    tenant_id,
                    res_uuid,
                    owner_user_id,
                    workspace_id,
                    task_id,
                    run_id,
                    int(reserved_micro_usd),
                    artifact_id,
                    job_id,
                    effect_id,
                    provider_id,
                    model_id,
                ),
            )
        return True, "vision budget reserved in PostgreSQL ledger", res_uuid

    def settle(
        self,
        *,
        tenant_id: str,
        reservation_id: str,
        actual_micro_usd: int | None,
        status: str = "SETTLED",
        task_id: str | None = None,
        run_id: str | None = None,
        provider_key: str | None = None,
        input_units: int = 0,
        output_units: int = 0,
    ) -> bool:
        """Atomically settle a RESERVED vision budget row; rejects double settlement."""
        if status not in ("SETTLED", "RELEASED", "UNKNOWN"):
            raise ValueError(f"invalid settlement status: {status!r}")
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            row = c.execute(
                """
                SELECT status, reserved_micro_usd, task_id, run_id, provider_id, effect_id
                FROM agent.background_cost_reservations
                WHERE tenant_id = %s AND id = %s::uuid
                FOR UPDATE
                """,
                (tenant_id, reservation_id),
            ).fetchone()
            if row is None or str(row["status"]) != "RESERVED":
                return False
            reserved_val = int(row["reserved_micro_usd"])
            settled_val = (
                max(0, int(actual_micro_usd))
                if (status == "SETTLED" and actual_micro_usd is not None)
                else (reserved_val if status == "SETTLED" else None)
            )
            c.execute(
                """
                UPDATE agent.background_cost_reservations
                   SET status = %s,
                       settled_micro_usd = %s,
                       updated_at = now()
                 WHERE tenant_id = %s AND id = %s::uuid AND status = 'RESERVED'
                """,
                (status, settled_val, tenant_id, reservation_id),
            )
            eff_task = task_id or (str(row["task_id"]) if row.get("task_id") is not None else None)
            eff_run = run_id or (str(row["run_id"]) if row.get("run_id") is not None else None)
            if status in ("SETTLED", "UNKNOWN") and eff_task is not None:
                usage_kind = "MEASURED" if (status == "SETTLED" and actual_micro_usd is not None) else "UNKNOWN"
                usage_key = f"vision_fallback:{reservation_id}"
                c.execute(
                    """
                    INSERT INTO agent.cost_usage_records (
                        tenant_id, id, task_id, run_id, usage_key,
                        metering_kind_code, usage_kind, provider_key,
                        logical_call_id, input_units, output_units, estimated_cost_micro_usd
                    ) VALUES (
                        %s, %s::uuid, %s::uuid, %s, %s,
                        'vision_fallback', %s, %s,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (tenant_id, usage_key) DO NOTHING
                    """,
                    (
                        tenant_id,
                        str(uuid.uuid4()),
                        eff_task,
                        eff_run,
                        usage_key,
                        usage_kind,
                        provider_key or str(row.get("provider_id") or "vision"),
                        str(row.get("effect_id") or reservation_id),
                        max(0, int(input_units)),
                        max(0, int(output_units)),
                        settled_val if settled_val is not None else reserved_val,
                    ),
                )
        return True

    def total_spent_micro_usd(self, *, tenant_id: str, artifact_id: str) -> int:
        with self._db.tx() as c:
            c.execute("SELECT set_config('aiagent.tenant_id', %s, true)", (tenant_id,))
            row = c.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN status = 'SETTLED' THEN COALESCE(settled_micro_usd, reserved_micro_usd)
                        WHEN status IN ('RESERVED', 'UNKNOWN') THEN reserved_micro_usd
                        ELSE 0
                    END
                ), 0) AS total_spent
                FROM agent.background_cost_reservations
                WHERE tenant_id = %s AND purpose = 'vision_fallback' AND artifact_id = %s
                """,
                (tenant_id, artifact_id),
            ).fetchone()
            return int(row["total_spent"]) if row is not None else 0


__all__ = [
    "HARD_MAX_VISION_COST_MICRO_USD",
    "DurableJobVisionBinding",
    "DurableVisionConsentRecord",
    "DurableVisionConsentStore",
    "InMemoryVisionConsentStore",
    "PostgresVisionBudgetLedger",
    "PostgresVisionConsentStore",
    "compute_crop_scope_hash",
    "micro_usd_to_usd",
    "usd_to_micro_usd",
]
