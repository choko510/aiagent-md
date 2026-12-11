"""API routes for paired local device management, explicit granular consent, and immediate pause/stop/revocation.

All routes inherit authenticated session/bearer + CSRF enforcement via `auth_scope`,
apply PostgreSQL tenant RLS (`get_db().tx(tenant=s.tenant_id)`), and enforce strict
`owner_user_id` + `workspace_id` ownership predicates. Missing or cross-owner records
always fail closed with 404. Real device driver execution remains default-OFF unless
`AIAGENT_DEVICE_REAL_DRIVERS_ENABLED=1` and verified in non-production or attested.
"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from aiagent_core import config
from aiagent_core.audit import record_audit
from aiagent_core.commands import Scope
from aiagent_domain import uuid7
from aiagent_gateways.device_executor import (
    device_gateway_wired,
    device_real_drivers_enabled,
    evaluate_device_production_gates,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

ALLOWED_CAPABILITY_KINDS = frozenset(
    {
        "desktop_enumerate",
        "desktop_capture_roi",
        "desktop_ocr",
        "desktop_save",
        "desktop_cloud_send",
        "desktop_input",
        "cua_action",
        "chrome_action",
        "build_recipe",
        "android_adb",
        "workspace_read_native",
    }
)


def _check_clean_str(value: str, *, field_name: str, max_len: int) -> str:
    cleaned = value.strip()
    if not cleaned or len(cleaned) > max_len:
        raise ValueError(f"{field_name} length out of bounds")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{field_name} contains control characters")
    return cleaned


def _validate_uuid(value: str, *, field_name: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError(f"invalid {field_name} UUID") from exc
    return str(parsed)


class PairStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deviceId: str | None = None
    displayName: str = Field(min_length=1, max_length=128)
    origin: str = Field(default="https://localhost", min_length=1, max_length=512)

    @field_validator("deviceId")
    @classmethod
    def _val_device_id(cls, v: str | None) -> str | None:
        return None if v is None else _validate_uuid(v, field_name="deviceId")

    @field_validator("displayName")
    @classmethod
    def _val_display_name(cls, v: str) -> str:
        return _check_clean_str(v, field_name="displayName", max_len=128)

    @field_validator("origin")
    @classmethod
    def _val_origin(cls, v: str) -> str:
        return _check_clean_str(v, field_name="origin", max_len=512)


class PairAttachRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairingId: str
    pairingTokenHex: str = Field(min_length=64, max_length=64)
    publicKeyHex: str = Field(min_length=64, max_length=64)
    bindingDigestHex: str = Field(min_length=64, max_length=64)

    @field_validator("pairingId")
    @classmethod
    def _val_pairing_id(cls, v: str) -> str:
        return _validate_uuid(v, field_name="pairingId")

    @field_validator("pairingTokenHex", "publicKeyHex", "bindingDigestHex")
    @classmethod
    def _val_hex32(cls, v: str) -> str:
        raw = bytes.fromhex(v)
        if len(raw) != 32:
            raise ValueError("expected 32-byte hex string")
        return v.lower()


class PairApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairingId: str
    verificationCode: str = Field(min_length=6, max_length=16)

    @field_validator("pairingId")
    @classmethod
    def _val_pairing_id(cls, v: str) -> str:
        return _validate_uuid(v, field_name="pairingId")

    @field_validator("verificationCode")
    @classmethod
    def _val_code(cls, v: str) -> str:
        return _check_clean_str(v, field_name="verificationCode", max_len=16)


class ConsentUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capabilityKind: str
    granted: bool
    targetScope: dict[str, Any] = Field(default_factory=dict)
    ttlSeconds: int | None = Field(default=3600, ge=60, le=86400)

    @field_validator("capabilityKind")
    @classmethod
    def _val_cap(cls, v: str) -> str:
        if v not in ALLOWED_CAPABILITY_KINDS:
            raise ValueError("unsupported capabilityKind")
        return v


def _serialize_device(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "deviceId": str(row["device_id"]),
        "identityId": str(row["id"]),
        "displayName": str(row["display_name"]),
        "origin": str(row["origin"]),
        "deviceClaimEpoch": int(row["device_claim_epoch"]),
        "connectionGeneration": int(row["connection_generation"]),
        "revocationGeneration": int(row["revocation_generation"]),
        "online": bool(row["online"]),
        "paused": bool(row["paused"]),
        "emergencyStopped": bool(row["emergency_stopped"]),
        "revoked": bool(row["revoked"]),
        "lastSeenAt": row["last_seen_at"].isoformat() if row["last_seen_at"] is not None else None,
        "updatedAt": row["updated_at"].isoformat() if row["updated_at"] is not None else None,
    }


def _serialize_consent(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "capabilityKind": str(row["capability_kind"]),
        "granted": bool(row["granted"]),
        "targetScope": dict(row["target_scope_json"] or {}),
        "consentVersion": int(row["consent_version"]),
        "expiresAt": row["expires_at"].isoformat() if row["expires_at"] is not None else None,
        "revokedAt": row["revoked_at"].isoformat() if row["revoked_at"] is not None else None,
        "updatedAt": row["updated_at"].isoformat() if row["updated_at"] is not None else None,
    }


def _serialize_dispatch(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "dispatchId": str(row["id"]),
        "toolIntentId": str(row["tool_intent_id"]),
        "operation": str(row["operation"]),
        "status": str(row["status"]),
        "windowIdentity": row.get("window_identity"),
        "windowGeneration": row.get("window_generation"),
        "receiptRef": row.get("receipt_ref"),
        "expiresAt": row["expires_at"].isoformat() if row["expires_at"] is not None else None,
        "createdAt": row["created_at"].isoformat() if row["created_at"] is not None else None,
        "updatedAt": row["updated_at"].isoformat() if row["updated_at"] is not None else None,
    }


def build_device_router(
    get_db: Callable[[], Any],
    auth_scope: Callable[..., Any],
) -> APIRouter:
    """Construct the `/v1/devices` FastAPI router with tenant and owner fencing."""
    router = APIRouter(prefix="/v1/devices", tags=["devices"])
    S = Annotated[Scope, Depends(auth_scope)]

    def _require_non_production_management() -> None:
        if config.profile() == "production":
            gate_status = evaluate_device_production_gates(profile="production")
            if not gate_status.device_enabled:
                raise HTTPException(
                    503,
                    detail={
                        "error": "DEVICE_MANAGEMENT_DISABLED_IN_PRODUCTION",
                        "remainingGates": list(gate_status.remaining_gates),
                    },
                )
            if not gate_status.allowed:
                raise HTTPException(
                    503,
                    detail={
                        "error": "DEVICE_PRODUCTION_GATES_UNMET",
                        "remainingGates": list(gate_status.remaining_gates),
                    },
                )

    @router.get("/capabilities")
    def device_capabilities(_: S) -> dict[str, Any]:
        prof = config.profile()
        gate_status = evaluate_device_production_gates(profile=prof)
        flag_ok, flag_reason = device_real_drivers_enabled(profile=prof)
        wired = device_gateway_wired()
        if prof == "production":
            enabled = bool(gate_status.allowed and wired)
            management_available = bool(gate_status.allowed)
            production_ready = enabled
            if enabled:
                reason = "ok"
                state = "READY_PRODUCTION"
            elif not gate_status.device_enabled:
                reason = "DEVICE_PRODUCTION_DISABLED"
                state = "DISABLED"
            elif not gate_status.allowed:
                reason = "DEVICE_PRODUCTION_GATES_UNMET"
                state = "GATES_UNMET"
            else:
                reason = "DEVICE_REAL_DRIVERS_UNWIRED"
                state = "UNWIRED"
            real_drivers_wired = enabled
        else:
            enabled = bool(flag_ok and wired)
            management_available = True
            production_ready = False
            reason = "ok" if enabled else (flag_reason if not flag_ok else "DEVICE_REAL_DRIVERS_UNWIRED")
            state = "READY_DEV" if enabled else ("UNWIRED" if flag_ok and not wired else "DISABLED")
            real_drivers_wired = bool(wired)
        return {
            "state": state,
            "enabled": enabled,
            "reason": reason,
            "deviceEnabled": gate_status.device_enabled,
            "realDriversFlagEnabled": flag_ok,
            "managementAvailable": management_available,
            "profile": prof,
            "realDriversDefaultOff": True,
            "realDriversWired": real_drivers_wired,
            "mode": "live_relay" if enabled else "foundation_disabled",
            "productionReady": production_ready,
            "productionGates": gate_status.to_capabilities_dict(),
            "remainingGates": list(gate_status.remaining_gates),
        }

    @router.get("")
    def list_devices(s: S) -> dict[str, Any]:
        _require_non_production_management()
        with get_db().tx(tenant=s.tenant_id) as c:
            rows = c.execute(
                "SELECT id, device_id, display_name, origin, device_claim_epoch, connection_generation,"
                " revocation_generation, online, paused, emergency_stopped, revoked, last_seen_at, updated_at"
                " FROM agent.device_identities"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " ORDER BY created_at DESC LIMIT 50",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
        return {"devices": [_serialize_device(dict(r)) for r in rows]}

    @router.post("/pair/start")
    def start_pairing(body: PairStartRequest, s: S) -> dict[str, Any]:
        _require_non_production_management()
        pairing_id = uuid7()
        identity_id = uuid7()
        device_id = body.deviceId or uuid7()
        token_raw = secrets.token_bytes(32)
        nonce_raw = secrets.token_bytes(32)
        token_digest = hashlib.sha256(token_raw).digest()
        expires_at = datetime.now(tz=UTC) + timedelta(minutes=5)
        with get_db().tx(tenant=s.tenant_id) as c:
            c.execute(
                "INSERT INTO agent.device_pairing_requests"
                " (tenant_id, id, owner_user_id, workspace_id, identity_id, device_id, display_name, origin,"
                "  token_digest, nonce, state, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'WAITING_DEVICE',%s)",
                (
                    s.tenant_id,
                    pairing_id,
                    s.user_id,
                    s.workspace_id,
                    identity_id,
                    device_id,
                    body.displayName,
                    body.origin,
                    token_digest,
                    nonce_raw,
                    expires_at,
                ),
            )
        return {
            "pairingId": pairing_id,
            "identityId": identity_id,
            "deviceId": device_id,
            "pairingTokenHex": token_raw.hex(),
            "expiresAt": expires_at.isoformat(),
        }

    @router.post("/pair/attach")
    def attach_pairing(body: PairAttachRequest, s: S) -> dict[str, Any]:
        _require_non_production_management()
        token_digest = hashlib.sha256(bytes.fromhex(body.pairingTokenHex)).digest()
        pub_bytes = bytes.fromhex(body.publicKeyHex)
        binding_bytes = bytes.fromhex(body.bindingDigestHex)
        code = f"{secrets.randbelow(900_000) + 100_000}"
        code_digest = hashlib.sha256(code.encode("utf-8")).digest()
        with get_db().tx(tenant=s.tenant_id) as c:
            row = c.execute(
                "SELECT id, token_digest, state, expires_at <= clock_timestamp() AS expired"
                " FROM agent.device_pairing_requests"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND id=%s FOR UPDATE",
                (s.tenant_id, s.user_id, s.workspace_id, body.pairingId),
            ).fetchone()
            if row is None:
                raise HTTPException(404, detail={"error": "PAIRING_NOT_FOUND"})
            if row["expired"] or row["state"] != "WAITING_DEVICE":
                raise HTTPException(409, detail={"error": "PAIRING_NOT_ATTACHABLE"})
            if not hmac.compare_digest(bytes(row["token_digest"]), token_digest):
                raise HTTPException(403, detail={"error": "PAIRING_TOKEN_INVALID"})
            c.execute(
                "UPDATE agent.device_pairing_requests"
                " SET public_key=%s, binding_digest=%s, verification_code_digest=%s, state='WAITING_APPROVAL'"
                " WHERE tenant_id=%s AND id=%s",
                (pub_bytes, binding_bytes, code_digest, s.tenant_id, body.pairingId),
            )
        return {"pairingId": body.pairingId, "verificationCode": code, "state": "WAITING_APPROVAL"}

    @router.post("/pair/approve")
    def approve_pairing(body: PairApproveRequest, s: S) -> dict[str, Any]:
        _require_non_production_management()
        candidate_digest = hashlib.sha256(body.verificationCode.encode("utf-8")).digest()
        with get_db().tx(tenant=s.tenant_id) as c:
            row = c.execute(
                "SELECT id, owner_user_id, workspace_id, identity_id, device_id, display_name, origin,"
                " public_key, binding_digest, verification_code_digest, state, failures,"
                " expires_at <= clock_timestamp() AS expired"
                " FROM agent.device_pairing_requests"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND id=%s FOR UPDATE",
                (s.tenant_id, s.user_id, s.workspace_id, body.pairingId),
            ).fetchone()
            if row is None:
                raise HTTPException(404, detail={"error": "PAIRING_NOT_FOUND"})
            if row["expired"] or row["state"] not in ("WAITING_APPROVAL",):
                raise HTTPException(409, detail={"error": "PAIRING_NOT_APPROVABLE"})
            expected_digest = row["verification_code_digest"]
            if expected_digest is None or not hmac.compare_digest(bytes(expected_digest), candidate_digest):
                next_failures = int(row["failures"]) + 1
                next_state = "LOCKED" if next_failures >= 5 else row["state"]
                c.execute(
                    "UPDATE agent.device_pairing_requests SET failures=%s, state=%s WHERE tenant_id=%s AND id=%s",
                    (next_failures, next_state, s.tenant_id, body.pairingId),
                )
                raise HTTPException(403, detail={"error": "VERIFICATION_CODE_MISMATCH"})
            c.execute(
                "UPDATE agent.device_pairing_requests SET state='CONSUMED', consumed_at=now()"
                " WHERE tenant_id=%s AND id=%s",
                (s.tenant_id, body.pairingId),
            )
            c.execute(
                "INSERT INTO agent.device_identities"
                " (tenant_id, id, owner_user_id, workspace_id, device_id, display_name, origin,"
                "  public_key, binding_digest, online, paused, emergency_stopped, revoked)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,false,false,false,false)"
                " ON CONFLICT (tenant_id, owner_user_id, device_id) DO UPDATE"
                " SET display_name=excluded.display_name, origin=excluded.origin,"
                "     public_key=excluded.public_key, binding_digest=excluded.binding_digest,"
                "     device_claim_epoch=agent.device_identities.device_claim_epoch + 1,"
                "     revoked=false, emergency_stopped=false, paused=false, updated_at=now()",
                (
                    s.tenant_id,
                    row["identity_id"],
                    s.user_id,
                    s.workspace_id,
                    row["device_id"],
                    row["display_name"],
                    row["origin"],
                    row["public_key"],
                    row["binding_digest"],
                ),
            )
            dev = c.execute(
                "SELECT id, device_id, display_name, origin, device_claim_epoch, connection_generation,"
                " revocation_generation, online, paused, emergency_stopped, revoked, last_seen_at, updated_at"
                " FROM agent.device_identities"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                (s.tenant_id, s.user_id, row["device_id"]),
            ).fetchone()
        assert dev is not None
        return {"pairingId": body.pairingId, "state": "CONSUMED", "device": _serialize_device(dict(dev))}

    def _require_owned_device(c: Any, s: S, device_id: str, *, for_update: bool = False) -> dict[str, Any]:
        dev_uuid = _validate_uuid(device_id, field_name="device_id")
        lock_sql = " FOR UPDATE" if for_update else ""
        row = c.execute(
            "SELECT id, device_id, display_name, origin, device_claim_epoch, connection_generation,"
            " revocation_generation, online, paused, emergency_stopped, revoked, last_seen_at, updated_at"
            " FROM agent.device_identities"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND device_id=%s" + lock_sql,
            (s.tenant_id, s.user_id, s.workspace_id, dev_uuid),
        ).fetchone()
        if row is None:
            raise HTTPException(404, detail={"error": "DEVICE_NOT_FOUND"})
        return dict(row)

    @router.get("/{device_id}")
    def get_device(device_id: str, s: S) -> dict[str, Any]:
        _require_non_production_management()
        with get_db().tx(tenant=s.tenant_id) as c:
            dev = _require_owned_device(c, s, device_id)
            consents = c.execute(
                "SELECT capability_kind, granted, target_scope_json, consent_version, expires_at, revoked_at, updated_at"
                " FROM agent.device_consents"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s ORDER BY capability_kind",
                (s.tenant_id, s.user_id, dev["device_id"]),
            ).fetchall()
            dispatches = c.execute(
                "SELECT id, tool_intent_id, operation, status, window_identity, window_generation,"
                " receipt_ref, expires_at, created_at, updated_at"
                " FROM agent.device_dispatches"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s"
                " ORDER BY created_at DESC LIMIT 30",
                (s.tenant_id, s.user_id, dev["device_id"]),
            ).fetchall()
        dispatch_items = [_serialize_dispatch(dict(r)) for r in dispatches]
        unknown_count = sum(1 for item in dispatch_items if item["status"] == "UNKNOWN")
        return {
            "device": _serialize_device(dev),
            "consents": [_serialize_consent(dict(r)) for r in consents],
            "dispatches": dispatch_items,
            "unknownCount": unknown_count,
        }

    @router.post("/{device_id}/consents")
    def update_consent(device_id: str, body: ConsentUpdateRequest, s: S) -> dict[str, Any]:
        _require_non_production_management()
        encoded_scope = json.dumps(body.targetScope, separators=(",", ":"))
        if len(encoded_scope.encode("utf-8")) > 16384:
            raise HTTPException(422, detail={"error": "CONSENT_SCOPE_TOO_LARGE"})
        expires_at = datetime.now(tz=UTC) + timedelta(seconds=body.ttlSeconds) if body.ttlSeconds is not None else None
        with get_db().tx(tenant=s.tenant_id) as c:
            dev = _require_owned_device(c, s, device_id, for_update=True)
            if dev["revoked"] or dev["emergency_stopped"]:
                raise HTTPException(409, detail={"error": "DEVICE_STOPPED_OR_REVOKED"})
            revoked_at = None if body.granted else datetime.now(tz=UTC)
            consent_id = uuid7()
            c.execute(
                "INSERT INTO agent.device_consents"
                " (tenant_id, id, owner_user_id, workspace_id, device_id, capability_kind,"
                "  target_scope_json, granted, expires_at, revoked_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)"
                " ON CONFLICT (tenant_id, owner_user_id, device_id, capability_kind) DO UPDATE"
                " SET target_scope_json=excluded.target_scope_json,"
                "     granted=excluded.granted,"
                "     expires_at=excluded.expires_at,"
                "     revoked_at=excluded.revoked_at,"
                "     consent_version=agent.device_consents.consent_version + 1,"
                "     updated_at=now()",
                (
                    s.tenant_id,
                    consent_id,
                    s.user_id,
                    s.workspace_id,
                    dev["device_id"],
                    body.capabilityKind,
                    encoded_scope,
                    body.granted,
                    expires_at,
                    revoked_at,
                ),
            )
            if not body.granted:
                c.execute(
                    "UPDATE agent.device_identities"
                    " SET device_claim_epoch=device_claim_epoch + 1,"
                    "     revocation_generation=revocation_generation + 1, updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                    (s.tenant_id, s.user_id, dev["device_id"]),
                )
            row = c.execute(
                "SELECT capability_kind, granted, target_scope_json, consent_version, expires_at, revoked_at, updated_at"
                " FROM agent.device_consents"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s AND capability_kind=%s",
                (s.tenant_id, s.user_id, dev["device_id"], body.capabilityKind),
            ).fetchone()
        assert row is not None
        return {"consent": _serialize_consent(dict(row))}

    @router.post("/{device_id}/pause")
    def pause_device(device_id: str, s: S) -> dict[str, Any]:
        _require_non_production_management()
        with get_db().tx(tenant=s.tenant_id) as c:
            dev = _require_owned_device(c, s, device_id, for_update=True)
            c.execute(
                "UPDATE agent.device_identities"
                " SET paused=true, device_claim_epoch=device_claim_epoch + 1, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                (s.tenant_id, s.user_id, dev["device_id"]),
            )
            updated = _require_owned_device(c, s, device_id)
        return {"device": _serialize_device(updated)}

    @router.post("/{device_id}/resume")
    def resume_device(device_id: str, s: S) -> dict[str, Any]:
        _require_non_production_management()
        with get_db().tx(tenant=s.tenant_id) as c:
            dev = _require_owned_device(c, s, device_id, for_update=True)
            if dev["revoked"] or dev["emergency_stopped"]:
                raise HTTPException(409, detail={"error": "DEVICE_STOPPED_OR_REVOKED"})
            c.execute(
                "UPDATE agent.device_identities"
                " SET paused=false, device_claim_epoch=device_claim_epoch + 1, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                (s.tenant_id, s.user_id, dev["device_id"]),
            )
            updated = _require_owned_device(c, s, device_id)
        return {"device": _serialize_device(updated)}

    def _stop_or_revoke(c: Any, s: S, device_id: str, *, revoke: bool) -> dict[str, Any]:
        dev = _require_owned_device(c, s, device_id, for_update=True)
        c.execute(
            "UPDATE agent.device_identities"
            " SET emergency_stopped=true, paused=true, online=false,"
            "     revoked=(revoked OR %s),"
            "     revocation_generation=revocation_generation + 1,"
            "     device_claim_epoch=device_claim_epoch + 1,"
            "     updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
            (revoke, s.tenant_id, s.user_id, dev["device_id"]),
        )
        c.execute(
            "UPDATE agent.device_consents SET granted=false, revoked_at=now(), updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s AND granted=true",
            (s.tenant_id, s.user_id, dev["device_id"]),
        )
        c.execute(
            "UPDATE agent.device_connection_sessions SET valid=false, updated_at=now()"
            " WHERE tenant_id=%s AND identity_id=%s AND valid=true",
            (s.tenant_id, dev["id"]),
        )
        c.execute(
            "UPDATE agent.device_connection_challenges SET used=true"
            " WHERE tenant_id=%s AND identity_id=%s AND used=false",
            (s.tenant_id, dev["id"]),
        )
        # Never guess whether an already-DISPATCHED action ran: mark PERMITTED as REVOKED,
        # and move in-flight DISPATCHED actions to UNKNOWN so they cannot be auto-retried.
        c.execute(
            "UPDATE agent.device_dispatches SET status='REVOKED', updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s AND status='PERMITTED'",
            (s.tenant_id, s.user_id, dev["device_id"]),
        )
        c.execute(
            "UPDATE agent.device_dispatches SET status='UNKNOWN', updated_at=now()"
            " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s AND status='DISPATCHED'",
            (s.tenant_id, s.user_id, dev["device_id"]),
        )
        updated = _require_owned_device(c, s, device_id)
        record_audit(
            c,
            tenant_id=s.tenant_id,
            action_code="DEVICE_REVOKED" if revoke else "DEVICE_EMERGENCY_STOPPED",
            target_type="device",
            subject_ref=s.user_id,
            target_ref=str(dev["device_id"]),
            detail={
                "workspaceId": s.workspace_id,
                "revocationGeneration": int(updated["revocation_generation"]),
                "deviceClaimEpoch": int(updated["device_claim_epoch"]),
                "profile": config.profile(),
            },
        )
        return updated

    def _best_effort_disconnect_gateway(
        tenant_id: str, owner_user_id: str, device_id: str, *, reason: str = "DEVICE_STOPPED_OR_REVOKED"
    ) -> None:
        endpoint = os.environ.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT", "").strip()
        if not endpoint:
            return
        rpc_sec = config.secret("AIAGENT_API_DEVICE_RPC_KEY", required=False) or config.secret(
            "AIAGENT_DEVICE_GATEWAY_RPC_KEY", required=False
        )
        if rpc_sec is None:
            return
        try:
            rpc_key = bytes.fromhex(rpc_sec.reveal().strip())
        except ValueError:
            return
        if len(rpc_key) < 32:
            return
        from aiagent_core.rpc import RpcClient

        async def _send() -> None:
            client = RpcClient(endpoint, "api", rpc_key, timeout_s=2.0)
            await client.call(
                "device.disconnect",
                {
                    "tenantId": tenant_id,
                    "ownerUserId": owner_user_id,
                    "deviceId": device_id,
                    "reason": reason,
                },
            )

        try:
            asyncio.get_running_loop()
            return
        except RuntimeError:
            pass
        try:
            asyncio.run(_send())
        except Exception:
            return

    @router.post("/{device_id}/emergency-stop")
    def emergency_stop_device(device_id: str, s: S) -> dict[str, Any]:
        with get_db().tx(tenant=s.tenant_id) as c:
            updated = _stop_or_revoke(c, s, device_id, revoke=False)
        _best_effort_disconnect_gateway(s.tenant_id, s.user_id, str(updated["device_id"]), reason="EMERGENCY_STOP")
        return {"device": _serialize_device(updated)}

    @router.post("/{device_id}/revoke")
    def revoke_device(device_id: str, s: S) -> dict[str, Any]:
        with get_db().tx(tenant=s.tenant_id) as c:
            updated = _stop_or_revoke(c, s, device_id, revoke=True)
        _best_effort_disconnect_gateway(s.tenant_id, s.user_id, str(updated["device_id"]), reason="REVOKED")
        return {"device": _serialize_device(updated)}

    @router.get("/{device_id}/dispatches")
    def list_dispatches(device_id: str, s: S) -> dict[str, Any]:
        _require_non_production_management()
        with get_db().tx(tenant=s.tenant_id) as c:
            dev = _require_owned_device(c, s, device_id)
            rows = c.execute(
                "SELECT id, tool_intent_id, operation, status, window_identity, window_generation,"
                " receipt_ref, expires_at, created_at, updated_at"
                " FROM agent.device_dispatches"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s"
                " ORDER BY created_at DESC LIMIT 50",
                (s.tenant_id, s.user_id, dev["device_id"]),
            ).fetchall()
        items = [_serialize_dispatch(dict(r)) for r in rows]
        return {
            "dispatches": items,
            "unknownCount": sum(1 for item in items if item["status"] == "UNKNOWN"),
        }

    return router
