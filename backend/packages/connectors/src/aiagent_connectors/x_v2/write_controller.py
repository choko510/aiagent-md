"""R7: Controlled X Write Operations — default-disabled, preview, hash-bound approval, idempotency, Effect Ledger, UNKNOWN reconciliation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XProviderId,
    is_valid_x_snowflake_id,
)


class XWriteAction(StrEnum):
    """Explicitly enumerated single-target X write actions (bulk/mass automation forbidden)."""

    CREATE_POST = "create_post"
    REPLY = "reply"
    QUOTE = "quote"
    LIKE = "like"
    REPOST = "repost"
    BOOKMARK = "bookmark"
    FOLLOW = "follow"
    UNFOLLOW = "unfollow"
    DELETE_POST = "delete_post"
    SEND_DM = "send_dm"


ACTION_TO_CAPABILITY: dict[XWriteAction, XCapability] = {
    XWriteAction.CREATE_POST: XCapability.WRITE_CREATE_POST,
    XWriteAction.REPLY: XCapability.WRITE_REPLY,
    XWriteAction.QUOTE: XCapability.WRITE_QUOTE,
    XWriteAction.LIKE: XCapability.WRITE_LIKE,
    XWriteAction.REPOST: XCapability.WRITE_REPOST,
    XWriteAction.BOOKMARK: XCapability.WRITE_BOOKMARK,
    XWriteAction.FOLLOW: XCapability.WRITE_FOLLOW,
    XWriteAction.UNFOLLOW: XCapability.WRITE_FOLLOW,
    XWriteAction.DELETE_POST: XCapability.WRITE_DELETE_POST,
    XWriteAction.SEND_DM: XCapability.WRITE_SEND_DM,
}


class XWritePolicyConfig(BaseModel):
    """Fail-closed write policy: writes are strictly disabled by default."""

    model_config = ConfigDict(frozen=True)

    writes_enabled: bool = False
    owner_approved_operations: frozenset[XWriteAction] = Field(default_factory=frozenset)
    max_text_length: int = Field(default=4000, ge=1, le=25_000)
    default_approval_ttl_s: int = Field(default=300, ge=30, le=3600)


class XWriteRequest(BaseModel):
    """Single-target write operation request."""

    model_config = ConfigDict(frozen=True)

    action: XWriteAction
    idempotency_key: str = Field(min_length=8, max_length=128)
    provider_id: XProviderId = "twifork"
    target_post_id: str | None = None
    target_user_id: str | None = None
    text: str | None = None
    attachment_url: str | None = None
    media_ids: tuple[str, ...] = ()
    bulk_targets: tuple[str, ...] = ()  # Non-empty bulk_targets is strictly rejected!


class XWritePreview(BaseModel):
    """User-reviewable preview bound to a deterministic SHA-256 payload hash."""

    model_config = ConfigDict(frozen=True)

    preview_id: str
    tenant_id: str
    owner_id: str
    provider_id: XProviderId
    action: XWriteAction
    target_summary: str
    text_preview: str | None
    payload_hash: str
    created_at: str
    expires_at: str


class XWriteApproval(BaseModel):
    """Explicit user approval cryptographically bound to payload_hash, expiry, and RunFence."""

    model_config = ConfigDict(frozen=True)

    approval_id: str
    tenant_id: str
    owner_id: str
    approved_by: str
    payload_hash: str
    approved_at: str
    expires_at: str
    run_lease_epoch: int | None = None


class XWriteReceipt(BaseModel):
    """Immutable receipt for a committed X write operation."""

    model_config = ConfigDict(frozen=True)

    receipt_id: str
    idempotency_key: str
    approval_id: str
    provider_id: XProviderId
    action: XWriteAction
    payload_hash: str
    remote_post_id: str | None = None
    remote_status: str = "committed"
    committed_at: str
    replayed_idempotent: bool = False
    reconciled_from_unknown: bool = False


XEffectState = Literal["PENDING", "DISPATCHED", "COMMITTED", "FAILED_PRE_SEND", "UNKNOWN"]


class XWriteEffectRecord(BaseModel):
    """Effect Ledger entry tracking exact write execution state and idempotency."""

    model_config = ConfigDict(frozen=True)

    idempotency_key: str
    tenant_id: str
    owner_id: str
    provider_id: XProviderId
    action: XWriteAction
    payload_hash: str
    approval_id: str
    state: XEffectState
    receipt: XWriteReceipt | None = None
    error_code: str | None = None
    updated_at: str


def compute_write_payload_hash(request: XWriteRequest, *, tenant_id: str, owner_id: str) -> str:
    """Compute canonical SHA-256 hash binding approval to exact write parameters."""
    canonical = {
        "tenant_id": tenant_id,
        "owner_id": owner_id,
        "provider_id": request.provider_id,
        "action": request.action.value,
        "target_post_id": request.target_post_id,
        "target_user_id": request.target_user_id,
        "text": request.text,
        "attachment_url": request.attachment_url,
        "media_ids": list(request.media_ids),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_iso(ts: str) -> datetime:
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class XEffectLedger:
    """Tenant-scoped Effect Ledger with JSON snapshot/restore for crash recovery."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], XWriteEffectRecord] = {}
        self._consumed_approvals: set[tuple[str, str]] = set()

    def get(self, tenant_id: str, idempotency_key: str) -> XWriteEffectRecord | None:
        return self._records.get((tenant_id, idempotency_key))

    def put(self, record: XWriteEffectRecord) -> None:
        self._records[(record.tenant_id, record.idempotency_key)] = record

    def is_approval_consumed(self, tenant_id: str, approval_id: str) -> bool:
        return (tenant_id, approval_id) in self._consumed_approvals

    def mark_approval_consumed(self, tenant_id: str, approval_id: str) -> None:
        self._consumed_approvals.add((tenant_id, approval_id))

    def list_tenant_records(self, tenant_id: str) -> tuple[XWriteEffectRecord, ...]:
        return tuple(rec for (tid, _), rec in self._records.items() if tid == tenant_id)

    def snapshot_json(self) -> str:
        payload = {
            "records": [rec.model_dump(mode="json") for rec in self._records.values()],
            "consumed_approvals": [list(item) for item in sorted(self._consumed_approvals)],
        }
        return json.dumps(payload, sort_keys=True)

    @classmethod
    def from_snapshot_json(cls, raw: str) -> XEffectLedger:
        data = json.loads(raw)
        ledger = cls()
        for item in data.get("records", []):
            rec = XWriteEffectRecord.model_validate(item)
            ledger.put(rec)
        for pair in data.get("consumed_approvals", []):
            if isinstance(pair, list) and len(pair) == 2:
                ledger.mark_approval_consumed(str(pair[0]), str(pair[1]))
        return ledger


WriteExecutorFn = Callable[[XCapability, dict[str, Any], XExecutionContext], Awaitable[dict[str, Any]]]
ReconcileLookupFn = Callable[[XWriteEffectRecord], Awaitable[dict[str, Any] | None]]


class XControlledWriteController:
    """Enforces default-disabled policy, preview, hash-bound approval, idempotency, and UNKNOWN reconciliation."""

    def __init__(
        self,
        *,
        policy: XWritePolicyConfig | None = None,
        ledger: XEffectLedger | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._policy = policy or XWritePolicyConfig()
        self._ledger = ledger or XEffectLedger()
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def ledger(self) -> XEffectLedger:
        return self._ledger

    @property
    def policy(self) -> XWritePolicyConfig:
        return self._policy

    def _validate_policy_and_request(self, request: XWriteRequest, ctx: XExecutionContext) -> XCapability:
        cap = ACTION_TO_CAPABILITY[request.action]
        ctx.check_run_fence()
        if ctx.is_cancelled():
            raise XProviderError(
                XErrorCode.CANCELLED,
                "Write operation cancelled",
                provider_id=request.provider_id,
                capability=cap,
            )
        if request.bulk_targets:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Bulk automated posting, following, or mass DM is strictly forbidden",
                provider_id=request.provider_id,
                capability=cap,
            )
        if request.provider_id != "twifork":
            raise XProviderError(
                XErrorCode.UNSUPPORTED_CAPABILITY,
                f"Write operations are not supported on provider {request.provider_id!r}",
                provider_id=request.provider_id,
                capability=cap,
            )
        if not self._policy.writes_enabled or request.action not in self._policy.owner_approved_operations:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Write action {request.action.value!r} is disabled by default policy",
                provider_id=request.provider_id,
                capability=cap,
            )
        if not ctx.written_permission_attested or not ctx.user_consent_attested:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Write operations require verified X written permission and explicit user consent",
                provider_id=request.provider_id,
                capability=cap,
            )
        if not ctx.write_scope_granted:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Read scope never grants write authority; explicit write_scope_granted is required",
                provider_id=request.provider_id,
                capability=cap,
            )

        # Target & payload sanity checks
        if request.action in {XWriteAction.CREATE_POST, XWriteAction.REPLY, XWriteAction.QUOTE, XWriteAction.SEND_DM}:
            if not request.text or not request.text.strip():
                raise XProviderError(
                    XErrorCode.PARSE_ERROR, f"{request.action.value} requires non-empty text", capability=cap
                )
            if len(request.text) > self._policy.max_text_length:
                raise XProviderError(XErrorCode.BUDGET_EXCEEDED, "Write text exceeds max_text_length", capability=cap)
        if request.action in {
            XWriteAction.REPLY,
            XWriteAction.LIKE,
            XWriteAction.REPOST,
            XWriteAction.BOOKMARK,
            XWriteAction.DELETE_POST,
        } and not is_valid_x_snowflake_id(request.target_post_id):
            raise XProviderError(
                XErrorCode.PARSE_ERROR,
                f"{request.action.value} requires valid decimal target_post_id",
                capability=cap,
            )
        if request.action in {
            XWriteAction.FOLLOW,
            XWriteAction.UNFOLLOW,
            XWriteAction.SEND_DM,
        } and not is_valid_x_snowflake_id(request.target_user_id):
            raise XProviderError(
                XErrorCode.PARSE_ERROR,
                f"{request.action.value} requires valid decimal target_user_id",
                capability=cap,
            )
        if request.action == XWriteAction.QUOTE and not request.attachment_url:
            raise XProviderError(
                XErrorCode.PARSE_ERROR,
                "quote requires attachment_url pointing to the quoted post",
                capability=cap,
            )
        return cap

    def prepare_preview(self, request: XWriteRequest, ctx: XExecutionContext) -> XWritePreview:
        """Validate write gates and generate a hash-bound preview for explicit user approval."""
        self._validate_policy_and_request(request, ctx)
        now = self._clock()
        payload_hash = compute_write_payload_hash(request, tenant_id=ctx.tenant_id, owner_id=ctx.owner_id)
        target_parts: list[str] = []
        if request.target_post_id:
            target_parts.append(f"post:{request.target_post_id}")
        if request.target_user_id:
            target_parts.append(f"user:{request.target_user_id}")
        if request.attachment_url:
            target_parts.append(f"quote:{request.attachment_url}")
        target_summary = ", ".join(target_parts) if target_parts else "own_timeline"
        return XWritePreview(
            preview_id=f"prev_{payload_hash[:16]}",
            tenant_id=ctx.tenant_id,
            owner_id=ctx.owner_id,
            provider_id=request.provider_id,
            action=request.action,
            target_summary=target_summary,
            text_preview=request.text,
            payload_hash=payload_hash,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=self._policy.default_approval_ttl_s)).isoformat(),
        )

    async def execute_approved_write(
        self,
        request: XWriteRequest,
        approval: XWriteApproval,
        ctx: XExecutionContext,
        *,
        executor: WriteExecutorFn,
    ) -> XWriteReceipt:
        """Execute an explicitly approved write with idempotency, Effect Ledger, and UNKNOWN protection."""
        cap = self._validate_policy_and_request(request, ctx)
        now = self._clock()
        payload_hash = compute_write_payload_hash(request, tenant_id=ctx.tenant_id, owner_id=ctx.owner_id)

        # 1. Check existing Effect Ledger entry for idempotency / UNKNOWN guard FIRST
        existing = self._ledger.get(ctx.tenant_id, request.idempotency_key)
        if existing is not None:
            if existing.owner_id != ctx.owner_id:
                raise XProviderError(
                    XErrorCode.TENANT_ISOLATION_VIOLATION,
                    "Idempotency key belongs to a different owner",
                    provider_id=request.provider_id,
                    capability=cap,
                )
            if existing.payload_hash != payload_hash:
                raise XProviderError(
                    XErrorCode.BLOCKED_POLICY,
                    "Idempotency key reused with a different write payload",
                    provider_id=request.provider_id,
                    capability=cap,
                )
            if existing.state == "COMMITTED" and existing.receipt is not None:
                return existing.receipt.model_copy(update={"replayed_idempotent": True})
            if existing.state in {"DISPATCHED", "UNKNOWN"}:
                raise XProviderError(
                    XErrorCode.UNKNOWN_EFFECT,
                    f"Write effect {request.idempotency_key!r} is in {existing.state} state; automatic resend is forbidden until reconciled",
                    provider_id=request.provider_id,
                    capability=cap,
                )

        # 2. Verify approval ownership, hash binding, expiry, RunFence, and single-use consumption
        if approval.tenant_id != ctx.tenant_id or approval.owner_id != ctx.owner_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION,
                "Approval tenant/owner does not match execution context",
                provider_id=request.provider_id,
                capability=cap,
            )
        if approval.payload_hash != payload_hash:
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Approval payload_hash mismatch (write content modified after approval)",
                provider_id=request.provider_id,
                capability=cap,
            )
        if now >= _parse_iso(approval.expires_at):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                "Approval has expired",
                provider_id=request.provider_id,
                capability=cap,
            )
        if (
            approval.run_lease_epoch is not None
            and ctx.run_lease_epoch is not None
            and approval.run_lease_epoch != ctx.run_lease_epoch
        ):
            raise XProviderError(
                XErrorCode.STALE_RUN_FENCE,
                f"Stale approval run_lease_epoch={approval.run_lease_epoch} != current={ctx.run_lease_epoch}",
                provider_id=request.provider_id,
                capability=cap,
            )
        if self._ledger.is_approval_consumed(ctx.tenant_id, approval.approval_id):
            raise XProviderError(
                XErrorCode.BLOCKED_POLICY,
                f"Approval {approval.approval_id!r} has already been consumed",
                provider_id=request.provider_id,
                capability=cap,
            )

        # 3. Park DISPATCHED in Effect Ledger & consume approval before network call
        self._ledger.mark_approval_consumed(ctx.tenant_id, approval.approval_id)
        dispatched_rec = XWriteEffectRecord(
            idempotency_key=request.idempotency_key,
            tenant_id=ctx.tenant_id,
            owner_id=ctx.owner_id,
            provider_id=request.provider_id,
            action=request.action,
            payload_hash=payload_hash,
            approval_id=approval.approval_id,
            state="DISPATCHED",
            updated_at=now.isoformat(),
        )
        self._ledger.put(dispatched_rec)

        payload: dict[str, Any] = {
            "action": request.action.value,
            "text": request.text,
            "target_post_id": request.target_post_id,
            "target_user_id": request.target_user_id,
            "attachment_url": request.attachment_url,
            "media_ids": list(request.media_ids),
            "unfollow": request.action == XWriteAction.UNFOLLOW,
        }

        try:
            raw_res = await executor(cap, payload, ctx)
        except XProviderError as exc:
            # Ambiguous post-send outcomes park in UNKNOWN; definite pre-send blocks park in FAILED_PRE_SEND
            if exc.code in {
                XErrorCode.TIMEOUT,
                XErrorCode.UNKNOWN_EFFECT,
                XErrorCode.UPSTREAM_ERROR,
            }:
                self._ledger.put(
                    dispatched_rec.model_copy(
                        update={
                            "state": "UNKNOWN",
                            "error_code": exc.code.value,
                            "updated_at": self._clock().isoformat(),
                        }
                    )
                )
                raise XProviderError(
                    XErrorCode.UNKNOWN_EFFECT,
                    f"Write outcome is UNKNOWN ({exc.code.value}); automatic resend forbidden, reconciliation required",
                    provider_id=request.provider_id,
                    capability=cap,
                ) from exc
            self._ledger.put(
                dispatched_rec.model_copy(
                    update={
                        "state": "FAILED_PRE_SEND",
                        "error_code": exc.code.value,
                        "updated_at": self._clock().isoformat(),
                    }
                )
            )
            raise
        except Exception as exc:
            self._ledger.put(
                dispatched_rec.model_copy(
                    update={
                        "state": "UNKNOWN",
                        "error_code": type(exc).__name__,
                        "updated_at": self._clock().isoformat(),
                    }
                )
            )
            raise XProviderError(
                XErrorCode.UNKNOWN_EFFECT,
                f"Ambiguous write exception ({type(exc).__name__}); parked as UNKNOWN",
                provider_id=request.provider_id,
                capability=cap,
            ) from exc

        committed_at = self._clock().isoformat()
        remote_post_id_raw = raw_res.get("post_id") or raw_res.get("id")
        receipt = XWriteReceipt(
            receipt_id=f"rcpt_{payload_hash[:12]}_{request.idempotency_key[:8]}",
            idempotency_key=request.idempotency_key,
            approval_id=approval.approval_id,
            provider_id=request.provider_id,
            action=request.action,
            payload_hash=payload_hash,
            remote_post_id=str(remote_post_id_raw) if remote_post_id_raw is not None else None,
            remote_status=str(raw_res.get("status", "committed")),
            committed_at=committed_at,
        )
        self._ledger.put(
            dispatched_rec.model_copy(
                update={
                    "state": "COMMITTED",
                    "receipt": receipt,
                    "updated_at": committed_at,
                }
            )
        )
        return receipt

    async def reconcile_unknown(
        self,
        *,
        tenant_id: str,
        owner_id: str,
        idempotency_key: str,
        lookup_fn: ReconcileLookupFn,
    ) -> XWriteEffectRecord:
        """Reconcile an UNKNOWN Effect Ledger entry using a read-only verification lookup."""
        rec = self._ledger.get(tenant_id, idempotency_key)
        if rec is None:
            raise XProviderError(XErrorCode.NOT_FOUND, f"Effect record {idempotency_key!r} not found")
        if rec.owner_id != owner_id:
            raise XProviderError(
                XErrorCode.TENANT_ISOLATION_VIOLATION, "Cannot reconcile another owner's effect record"
            )
        if rec.state != "UNKNOWN":
            return rec

        observed = await lookup_fn(rec)
        now_iso = self._clock().isoformat()
        if observed is not None:
            remote_id = observed.get("post_id") or observed.get("id")
            receipt = XWriteReceipt(
                receipt_id=f"rcpt_rec_{rec.payload_hash[:12]}",
                idempotency_key=rec.idempotency_key,
                approval_id=rec.approval_id,
                provider_id=rec.provider_id,
                action=rec.action,
                payload_hash=rec.payload_hash,
                remote_post_id=str(remote_id) if remote_id is not None else None,
                remote_status="reconciled_committed",
                committed_at=now_iso,
                reconciled_from_unknown=True,
            )
            updated = rec.model_copy(update={"state": "COMMITTED", "receipt": receipt, "updated_at": now_iso})
        else:
            updated = rec.model_copy(
                update={"state": "FAILED_PRE_SEND", "error_code": "reconciled_absent", "updated_at": now_iso}
            )
        self._ledger.put(updated)
        return updated
