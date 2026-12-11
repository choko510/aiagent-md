"""Tool Gateway executor for paired local devices (`device_inspect_readonly` & `device_action`).

Default-OFF (`AIAGENT_DEVICE_REAL_DRIVERS_ENABLED=0`) and fail-closed in production
unless isolation + device gateway attestations are verified. Enforces tenant/owner/
workspace/claim/consent/window fencing, single-use permit nonces, emergency stop
checks, and preserves UNKNOWN effect semantics on lost ACK / timeout.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_domain import is_uuid7, sha256_hex, uuid7

from .device_dispatch import (
    ActiveDeviceRegistry,
    DeviceAuthoritySigner,
    DeviceDispatcher,
    DeviceDispatchError,
    DeviceOutcomeUnknown,
    RpcDeviceDispatcher,
    build_signed_grant_and_permit,
    verify_device_signed_receipt,
)
from .executors import Destination, ExecutorFailed, ExecutorUnknown, valid_receipt

_CAPABILITY_BY_OP: dict[str, str] = {
    "desktop_enumerate_windows": "desktop_enumerate",
    "desktop_capture_roi": "desktop_capture_roi",
    "cua_get_window_state": "cua_action",
    "chrome_tab_inspect": "chrome_action",
    "project_discover": "build_recipe",
    "android_list_devices": "android_adb",
    "android_logcat_readonly": "android_adb",
    "desktop_input": "desktop_input",
    "cua_action": "cua_action",
    "chrome_action": "chrome_action",
    "build_recipe": "build_recipe",
    "android_install": "android_adb",
    "android_launch": "android_adb",
    "native_read_file": "workspace_read_native",
    "native_read_file_range": "workspace_read_native",
    "native_search_text": "workspace_read_native",
    "native_find_files": "workspace_read_native",
    "native_list_directory": "workspace_read_native",
    "native_file_metadata": "workspace_read_native",
    "native_count_lines": "workspace_read_native",
    "native_disk_usage": "workspace_read_native",
    "native_sort_lines": "workspace_read_native",
    "native_unique_lines": "workspace_read_native",
    "native_compare_files": "workspace_read_native",
    "native_batch_readonly": "workspace_read_native",
}

_NATIVE_WORKSPACE_READONLY_OPS = frozenset(
    {
        "native_read_file",
        "native_read_file_range",
        "native_search_text",
        "native_find_files",
        "native_list_directory",
        "native_file_metadata",
        "native_count_lines",
        "native_disk_usage",
        "native_sort_lines",
        "native_unique_lines",
        "native_compare_files",
        "native_batch_readonly",
    }
)

_WINDOW_BOUND_OPS = frozenset(
    {
        "desktop_capture_roi",
        "cua_get_window_state",
        "desktop_input",
        "cua_action",
    }
)


def _is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def _read_device_secret(name: str, env: Mapping[str, str] | None = None) -> str | None:
    e = env if env is not None else os.environ
    file_path = e.get(f"{name}_FILE", "").strip()
    if file_path:
        try:
            raw = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return raw or None
    raw = e.get(name, "").strip()
    return raw or None


def _is_valid_gateway_endpoint(endpoint: str | None) -> bool:
    ep = (endpoint or "").strip()
    if not ep:
        return False
    if ep.startswith("unix:"):
        return len(ep[5:].strip()) > 0
    if ep.startswith("tcp:"):
        rest = ep[4:].strip()
        if ":" not in rest:
            return False
        host, port_s = rest.rsplit(":", 1)
        if not host.strip() or not port_s.isdigit():
            return False
        return 0 <= int(port_s) <= 65535
    return False


def _is_valid_hmac_rpc_key(raw: str | None) -> bool:
    spec = (raw or "").strip()
    if not spec:
        return False
    try:
        if "=" not in spec:
            return len(bytes.fromhex(spec)) >= 32
        found = False
        for part in spec.replace("\n", ",").split(","):
            entry = part.strip()
            if not entry:
                continue
            name, sep, hexkey = entry.partition("=")
            if not sep or not name.strip() or len(bytes.fromhex(hexkey.strip())) < 32:
                return False
            found = True
        return found
    except ValueError:
        return False


def _load_ed25519_private_key(raw: str | None) -> Ed25519PrivateKey | None:
    val = (raw or "").strip()
    if not val:
        return None
    if "-----BEGIN" in val:
        try:
            loaded = load_pem_private_key(val.encode("utf-8"), password=None)
            return loaded if isinstance(loaded, Ed25519PrivateKey) else None
        except Exception:
            return None
    try:
        raw_bytes = bytes.fromhex(val)
    except ValueError:
        return None
    if len(raw_bytes) == 32:
        try:
            return Ed25519PrivateKey.from_private_bytes(raw_bytes)
        except Exception:
            return None
    if len(raw_bytes) == 64:
        try:
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

            sk = Ed25519PrivateKey.from_private_bytes(raw_bytes[:32])
            pub = sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            return sk if pub == raw_bytes[32:] else None
        except Exception:
            return None
    return None


def _valid_trusted_proxy_cidrs(raw: str | None) -> bool:
    parts = [p.strip() for p in (raw or "").replace("\n", ",").split(",") if p.strip()]
    if not parts:
        return False
    try:
        for p_item in parts:
            ipaddress.ip_network(p_item, strict=False)
        return True
    except ValueError:
        return False


def _file_exists(path: str | None) -> bool:
    p_str = (path or "").strip()
    if not p_str:
        return False
    try:
        return Path(p_str).is_file()
    except OSError:
        return False


@dataclass(frozen=True, slots=True)
class DeviceProductionGateStatus:
    allowed: bool
    reason: str
    profile: str
    device_enabled: bool
    real_drivers_enabled: bool
    gateway_endpoint_valid: bool
    gateway_rpc_key_valid: bool
    control_signing_key_valid: bool
    require_signed_receipt: bool
    transport_security_valid: bool
    transport_mode: str
    remaining_gates: tuple[str, ...]

    def to_capabilities_dict(self) -> dict[str, Any]:
        return {
            "deviceEnabled": self.device_enabled,
            "realDriversEnabled": self.real_drivers_enabled,
            "gatewayEndpoint": self.gateway_endpoint_valid,
            "gatewayRpcKey": self.gateway_rpc_key_valid,
            "controlSigningKey": self.control_signing_key_valid,
            "requireSignedReceipt": self.require_signed_receipt,
            "transportSecurity": self.transport_security_valid,
            "transportMode": self.transport_mode,
        }


def evaluate_device_production_gates(
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
    require_signed_receipt: bool | None = None,
) -> DeviceProductionGateStatus:
    """Evaluate all R6 production activation gates fail-closed."""
    e = env if env is not None else os.environ
    eff_profile = (profile if profile is not None else config.profile(e)).strip().lower()

    device_enabled = _is_truthy(e.get("AIAGENT_DEVICE_ENABLED", "0"))
    real_drivers_enabled = _is_truthy(e.get("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "0"))
    gateway_endpoint_valid = _is_valid_gateway_endpoint(e.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT"))
    rpc_raw = _read_device_secret("AIAGENT_DEVICE_GATEWAY_RPC_KEYS", e) or _read_device_secret(
        "AIAGENT_DEVICE_GATEWAY_RPC_KEY", e
    )
    gateway_rpc_key_valid = _is_valid_hmac_rpc_key(rpc_raw)
    control_signing_key_valid = (
        _load_ed25519_private_key(_read_device_secret("AIAGENT_DEVICE_CONTROL_SIGNING_KEY", e)) is not None
    )

    if require_signed_receipt is not None:
        signed_receipt_ok = bool(require_signed_receipt)
    else:
        raw_req = e.get("AIAGENT_DEVICE_REQUIRE_SIGNED_RECEIPT")
        signed_receipt_ok = True if raw_req is None else _is_truthy(raw_req)

    direct_tls_ok = _file_exists(e.get("AIAGENT_DEVICE_TLS_CERT_FILE")) and _file_exists(
        e.get("AIAGENT_DEVICE_TLS_KEY_FILE")
    )
    edge_ok = _is_truthy(e.get("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "0")) and _valid_trusted_proxy_cidrs(
        e.get("AIAGENT_TRUSTED_PROXY_CIDRS")
    )
    if direct_tls_ok:
        transport_security_valid = True
        transport_mode = "direct_tls"
    elif edge_ok:
        transport_security_valid = True
        transport_mode = "trusted_edge_proxy"
    else:
        transport_security_valid = False
        transport_mode = "none"

    remaining: list[str] = []
    if not device_enabled:
        remaining.append("AIAGENT_DEVICE_ENABLED")
    if not real_drivers_enabled:
        remaining.append("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED")
    if not gateway_endpoint_valid:
        remaining.append("AIAGENT_DEVICE_GATEWAY_ENDPOINT")
    if not gateway_rpc_key_valid:
        remaining.append("AIAGENT_DEVICE_GATEWAY_RPC_KEY")
    if not control_signing_key_valid:
        remaining.append("AIAGENT_DEVICE_CONTROL_SIGNING_KEY")
    if not signed_receipt_ok:
        remaining.append("REQUIRE_SIGNED_RECEIPT")
    if not transport_security_valid:
        remaining.append("DEVICE_TRANSPORT_TLS_OR_TRUSTED_EDGE_PROXY")

    if eff_profile != "production":
        return DeviceProductionGateStatus(
            allowed=real_drivers_enabled,
            reason="ok" if real_drivers_enabled else "DEVICE_REAL_DRIVERS_DISABLED",
            profile=eff_profile,
            device_enabled=device_enabled,
            real_drivers_enabled=real_drivers_enabled,
            gateway_endpoint_valid=gateway_endpoint_valid,
            gateway_rpc_key_valid=gateway_rpc_key_valid,
            control_signing_key_valid=control_signing_key_valid,
            require_signed_receipt=signed_receipt_ok,
            transport_security_valid=transport_security_valid,
            transport_mode=transport_mode,
            remaining_gates=tuple(remaining),
        )

    if not device_enabled:
        reason = "DEVICE_PRODUCTION_DISABLED"
        allowed = False
    elif remaining:
        reason = "DEVICE_PRODUCTION_GATES_UNMET"
        allowed = False
    else:
        reason = "ok"
        allowed = True

    return DeviceProductionGateStatus(
        allowed=allowed,
        reason=reason,
        profile=eff_profile,
        device_enabled=device_enabled,
        real_drivers_enabled=real_drivers_enabled,
        gateway_endpoint_valid=gateway_endpoint_valid,
        gateway_rpc_key_valid=gateway_rpc_key_valid,
        control_signing_key_valid=control_signing_key_valid,
        require_signed_receipt=signed_receipt_ok,
        transport_security_valid=transport_security_valid,
        transport_mode=transport_mode,
        remaining_gates=tuple(remaining),
    )


def device_real_drivers_enabled(*, profile: str | None = None) -> tuple[bool, str]:
    """Return `(allowed, reason)`. Default-OFF everywhere; production requires explicit opt-in and all R6 gates."""
    status = evaluate_device_production_gates(profile=profile)
    if not status.real_drivers_enabled:
        return False, "DEVICE_REAL_DRIVERS_DISABLED"
    if status.profile != "production":
        return True, "ok"
    if not status.device_enabled:
        return False, "DEVICE_PRODUCTION_DISABLED"
    if not status.allowed:
        return False, f"DEVICE_PRODUCTION_GATES_UNMET:{','.join(status.remaining_gates)}"
    return True, "ok"


def device_gateway_wired() -> bool:
    """True only when cross-process Device Gateway relay endpoint + >=32-byte RPC key are both configured."""
    if not _is_valid_gateway_endpoint(os.environ.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT")):
        return False
    rpc_raw = _read_device_secret("AIAGENT_DEVICE_GATEWAY_RPC_KEYS") or _read_device_secret(
        "AIAGENT_DEVICE_GATEWAY_RPC_KEY"
    )
    return _is_valid_hmac_rpc_key(rpc_raw)


def device_tool_surface_allowed(
    *,
    profile: str | None = None,
    wired: bool | None = None,
) -> tuple[bool, str]:
    """Shared fail-closed admission check for `device_inspect_readonly` and `device_action`."""
    allowed, reason = device_real_drivers_enabled(profile=profile)
    if not allowed:
        return False, reason
    is_wired = wired if wired is not None else device_gateway_wired()
    if not is_wired:
        return False, "DEVICE_GATEWAY_UNWIRED"
    return True, "ok"


class DeviceExecutor:
    """Executes admitted `device_inspect_readonly` and `device_action` intents via `DeviceDispatcher`."""

    def __init__(
        self,
        db: Database,
        *,
        dispatcher: DeviceDispatcher | None = None,
        signer: DeviceAuthoritySigner | None = None,
    ) -> None:
        self.db = db
        self.dispatcher_wired: bool = dispatcher is not None
        self.dispatcher: DeviceDispatcher = dispatcher or ActiveDeviceRegistry()
        if signer is not None:
            self.signer = signer
        else:
            loaded_key = _load_ed25519_private_key(_read_device_secret("AIAGENT_DEVICE_CONTROL_SIGNING_KEY"))
            if loaded_key is not None:
                self.signer = DeviceAuthoritySigner(loaded_key)
            elif config.profile() == "production":
                raise RuntimeError("DEVICE_CONTROL_SIGNING_KEY_REQUIRED")
            else:
                self.signer = DeviceAuthoritySigner()
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None  # Device actions flow over the authenticated device WSS channel, not HTTP proxy egress.

    def bind_request(self, tool: str, args: dict[str, Any], *, claim: Claim) -> dict[str, Any]:
        """Bind target device, operation, and window/workspace/APK identity into request hash before approval."""
        if not self.dispatcher_wired:
            raise ExecutorFailed("DEVICE_REAL_DRIVERS_UNWIRED")
        device_id = str(args.get("deviceId") or "")
        operation = str(args.get("operation") or "")
        if not is_uuid7(device_id) or operation not in _CAPABILITY_BY_OP:
            raise ExecutorFailed("INVALID_DEVICE_OPERATION")
        if operation in _WINDOW_BOUND_OPS and (not args.get("windowIdentity") or not args.get("windowGeneration")):
            raise ExecutorFailed("WINDOW_BINDING_REQUIRED")
        if operation == "android_install" and (
            not args.get("serial") or not args.get("packageId") or not args.get("apkSha256")
        ):
            raise ExecutorFailed("ANDROID_INSTALL_SCOPE_REQUIRED")
        if operation == "build_recipe" and (not args.get("workspaceId") or not args.get("recipe")):
            raise ExecutorFailed("BUILD_RECIPE_SCOPE_REQUIRED")
        if operation in _NATIVE_WORKSPACE_READONLY_OPS and (
            not args.get("workspaceId") or not isinstance(args.get("nativePayload"), dict)
        ):
            raise ExecutorFailed("NATIVE_WORKSPACE_SCOPE_REQUIRED")
        if operation in ("chrome_tab_inspect", "chrome_action") and (
            not args.get("origin") or not args.get("tabId") or not args.get("documentGeneration")
        ):
            raise ExecutorFailed("CHROME_TAB_BINDING_REQUIRED")
        with self.db.tx(tenant=claim.tenant_id) as c:
            row = c.execute(
                "SELECT device_claim_epoch, paused, emergency_stopped, revoked"
                " FROM agent.device_identities"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                (claim.tenant_id, claim.owner_user_id, device_id),
            ).fetchone()
            if row is None:
                raise ExecutorFailed("DEVICE_NOT_FOUND")
            if row["revoked"] or row["emergency_stopped"] or row["paused"]:
                raise ExecutorFailed("DEVICE_STOPPED_OR_PAUSED")
            claim_epoch = int(row["device_claim_epoch"])
        return {
            "tool": tool,
            "deviceId": device_id,
            "operation": operation,
            "deviceClaimEpoch": claim_epoch,
            "windowIdentity": str(args.get("windowIdentity") or ""),
            "windowGeneration": str(args.get("windowGeneration") or ""),
            "workspaceId": str(args.get("workspaceId") or ""),
            "serial": str(args.get("serial") or ""),
            "packageId": str(args.get("packageId") or ""),
            "apkSha256": str(args.get("apkSha256") or ""),
            **(
                {"nativePayloadSha256": sha256_hex(args["nativePayload"])}
                if operation in _NATIVE_WORKSPACE_READONLY_OPS and isinstance(args.get("nativePayload"), dict)
                else {}
            ),
        }

    def _validate_consent_scope(
        self,
        operation: str,
        args: dict[str, Any],
        scope_json: dict[str, Any],
    ) -> None:
        win_id = str(args.get("windowIdentity") or "")
        win_gen = str(args.get("windowGeneration") or "")
        if operation in _WINDOW_BOUND_OPS:
            allowed_gens = scope_json.get("allowedWindowGenerations")
            allowed_ids = scope_json.get("allowedWindowIdentities")
            if isinstance(allowed_gens, list) and win_gen not in allowed_gens:
                raise ExecutorFailed("WINDOW_IDENTITY_MISMATCH")
            if isinstance(allowed_ids, list) and win_id not in allowed_ids:
                raise ExecutorFailed("WINDOW_IDENTITY_MISMATCH")
            if not isinstance(allowed_gens, list) and not isinstance(allowed_ids, list):
                raise ExecutorFailed("WINDOW_CONSENT_SCOPE_MISSING")

        if operation in ("project_discover", "build_recipe") or operation in _NATIVE_WORKSPACE_READONLY_OPS:
            ws_id = str(args.get("workspaceId") or "")
            allowed_ws = scope_json.get("allowedWorkspaceIds")
            if not ws_id or not isinstance(allowed_ws, list) or ws_id not in allowed_ws:
                raise ExecutorFailed("WORKSPACE_NOT_PERMITTED")

        if operation in ("android_list_devices", "android_logcat_readonly", "android_install", "android_launch"):
            serial = str(args.get("serial") or "")
            pkg = str(args.get("packageId") or "")
            if operation != "android_list_devices":
                allowed_serials = scope_json.get("allowedSerials")
                allowed_pkgs = scope_json.get("allowedPackages")
                if not isinstance(allowed_serials, list) or serial not in allowed_serials:
                    raise ExecutorFailed("ADB_SERIAL_NOT_PERMITTED")
                if not isinstance(allowed_pkgs, list) or pkg not in allowed_pkgs:
                    raise ExecutorFailed("ADB_PACKAGE_NOT_PERMITTED")
            if operation == "android_install":
                approved_digests = scope_json.get("approvedApkDigests")
                apk_sha = str(args.get("apkSha256") or "")
                if not isinstance(approved_digests, dict) or approved_digests.get(pkg) != apk_sha:
                    raise ExecutorFailed("APK_DIGEST_NOT_APPROVED")

        if operation in ("chrome_tab_inspect", "chrome_action"):
            origin = str(args.get("origin") or "")
            tab_id = str(args.get("tabId") or "")
            allowed_origins = scope_json.get("allowedOrigins")
            allowed_tabs = scope_json.get("allowedTabs")
            if not isinstance(allowed_origins, list) or origin not in allowed_origins:
                raise ExecutorFailed("CHROME_ORIGIN_NOT_PERMITTED")
            if isinstance(allowed_tabs, list) and tab_id not in allowed_tabs:
                raise ExecutorFailed("CHROME_TAB_NOT_PERMITTED")

    def _admit_and_mint_tx(
        self,
        ctx: dict[str, Any],
        args: dict[str, Any],
    ) -> tuple[str, str, str, dict[str, Any], bytes | None]:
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
        intent_id = str(ctx["intent_id"])
        attempt_id = str(ctx["attempt_id"])
        device_id = str(args["deviceId"])
        operation = str(args["operation"])
        cap_kind = _CAPABILITY_BY_OP.get(operation)
        if cap_kind is None:
            raise ExecutorFailed("UNKNOWN_DEVICE_OPERATION")

        now_ms = int(time.time() * 1000)
        raw_exp = args.get("expiresAtMs")
        if raw_exp is not None:
            exp_ms = int(str(raw_exp))
            if exp_ms <= now_ms:
                raise ExecutorFailed("EXPIRED_PERMIT")

        target_fp = sha256_hex(
            {
                "deviceId": device_id,
                "operation": operation,
                "windowIdentity": str(args.get("windowIdentity") or ""),
                "windowGeneration": str(args.get("windowGeneration") or ""),
                "workspaceId": str(args.get("workspaceId") or ""),
                "serial": str(args.get("serial") or ""),
                "packageId": str(args.get("packageId") or ""),
                "origin": str(args.get("origin") or ""),
                "tabId": str(args.get("tabId") or ""),
            }
        )
        args_sha = sha256_hex(args)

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

            dev = c.execute(
                "SELECT * FROM agent.device_identities"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND device_id=%s FOR SHARE",
                (claim.tenant_id, claim.owner_user_id, workspace_id, device_id),
            ).fetchone()
            if dev is None:
                raise ExecutorFailed("DEVICE_NOT_FOUND")
            if dev["revoked"]:
                raise ExecutorFailed("DEVICE_REVOKED")
            if dev["emergency_stopped"]:
                raise ExecutorFailed("DEVICE_EMERGENCY_STOPPED")
            if dev["paused"]:
                raise ExecutorFailed("DEVICE_PAUSED")
            if not dev["online"]:
                raise ExecutorFailed("DEVICE_OFFLINE")

            bound_form = ctx.get("bound_form")
            if isinstance(bound_form, dict) and int(bound_form.get("deviceClaimEpoch", 0)) != int(
                dev["device_claim_epoch"]
            ):
                raise ExecutorFailed("DEVICE_CLAIM_EPOCH_STALE")

            consent = c.execute(
                "SELECT granted, target_scope_json, revoked_at, expires_at,"
                " coalesce(expires_at <= clock_timestamp(), false) AS expired"
                " FROM agent.device_consents"
                " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s AND capability_kind=%s FOR SHARE",
                (claim.tenant_id, claim.owner_user_id, device_id, cap_kind),
            ).fetchone()
            if consent is None or not consent["granted"] or consent["revoked_at"] is not None or consent["expired"]:
                raise ExecutorFailed("DEVICE_CONSENT_REQUIRED")
            self._validate_consent_scope(operation, args, dict(consent["target_scope_json"] or {}))

            existing = c.execute(
                "SELECT status, receipt_ref FROM agent.device_dispatches"
                " WHERE tenant_id=%s AND tool_intent_id=%s AND attempt_id=%s",
                (claim.tenant_id, intent_id, attempt_id),
            ).fetchone()
            if existing is not None:
                raise ExecutorFailed("DISPATCH_REPLAY_REJECTED")

            grant_env, permit_env, permit_nonce = build_signed_grant_and_permit(
                self.signer,
                device_id=device_id,
                user_id=claim.owner_user_id,
                tenant_id=claim.tenant_id,
                workspace_id=workspace_id,
                run_id=claim.run_id,
                attempt_id=attempt_id,
                tool_intent_id=intent_id,
                operation=operation,
                window_identity=str(args.get("windowIdentity") or ""),
                window_generation=str(args.get("windowGeneration") or ""),
                args_digest=args_sha,
                device_claim_epoch=int(dev["device_claim_epoch"]),
                lease_epoch=claim.lease_epoch,
                goal_revision=claim.goal_revision,
                restore_incarnation=claim.restore_incarnation,
                connection_generation=int(dev["connection_generation"]),
                revocation_generation=int(dev["revocation_generation"]),
                now_ms=now_ms,
            )

            dispatch_id = uuid7()
            expires_at = datetime.now(tz=UTC) + timedelta(seconds=15)
            c.execute(
                "INSERT INTO agent.device_dispatches"
                " (tenant_id, id, owner_user_id, workspace_id, device_id, tool_intent_id, run_id, attempt_id,"
                "  device_claim_epoch, lease_epoch, operation, target_fingerprint, args_sha256, permit_nonce,"
                "  window_identity, window_generation, status, expires_at)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'PERMITTED',%s)",
                (
                    claim.tenant_id,
                    dispatch_id,
                    claim.owner_user_id,
                    workspace_id,
                    device_id,
                    intent_id,
                    claim.run_id,
                    attempt_id,
                    int(dev["device_claim_epoch"]),
                    claim.lease_epoch,
                    operation,
                    target_fp,
                    args_sha,
                    permit_nonce,
                    args.get("windowIdentity"),
                    args.get("windowGeneration"),
                    expires_at,
                ),
            )

            raw_pubkey = dev.get("public_key")
            device_pubkey = bytes(raw_pubkey) if isinstance(raw_pubkey, (bytes, bytearray, memoryview)) else None

        envelope = {
            "schemaVersion": "device-action/1",
            "dispatchId": dispatch_id,
            "deviceId": device_id,
            "toolIntentId": intent_id,
            "attemptId": attempt_id,
            "operation": operation,
            "argsSha256": args_sha,
            "arguments": args,
            "grant": grant_env,
            "startPermit": permit_env,
        }
        return claim.tenant_id, claim.owner_user_id, dispatch_id, envelope, device_pubkey

    def _mark_dispatch_status(
        self,
        tenant_id: str,
        dispatch_id: str,
        status: str,
        *,
        receipt_ref: str | None = None,
        result_json: dict[str, Any] | None = None,
    ) -> None:
        with self.db.tx(tenant=tenant_id) as c:
            c.execute(
                "UPDATE agent.device_dispatches SET status=%s, receipt_ref=%s, result_json=%s, updated_at=now()"
                " WHERE tenant_id=%s AND id=%s",
                (
                    status,
                    receipt_ref,
                    json.dumps(result_json) if result_json is not None else None,
                    tenant_id,
                    dispatch_id,
                ),
            )

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        del permit
        if not self.dispatcher_wired:
            raise ExecutorFailed("DEVICE_REAL_DRIVERS_UNWIRED")
        allowed, reason = device_real_drivers_enabled()
        if not allowed:
            raise ExecutorFailed(reason)
        ctx = self.context.get(effect_key)
        if ctx is None:
            raise ExecutorFailed("NO_ADMISSION_CONTEXT")

        tenant_id, owner_user_id, dispatch_id, envelope, device_pubkey = await asyncio.to_thread(
            self._admit_and_mint_tx, ctx, args
        )
        device_id = str(envelope["deviceId"])
        require_sig = isinstance(self.dispatcher, RpcDeviceDispatcher) or config.profile() == "production"
        if require_sig and (device_pubkey is None or len(device_pubkey) != 32):
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                dispatch_id,
                "FAILED",
                result_json={"error": "DEVICE_RECEIPT_KEY_MISSING"},
            )
            raise ExecutorFailed("DEVICE_RECEIPT_KEY_MISSING")

        await asyncio.to_thread(self._mark_dispatch_status, tenant_id, dispatch_id, "DISPATCHED")
        sig_verified = False
        try:
            res = await self.dispatcher.dispatch_to_device(
                tenant_id=tenant_id,
                owner_user_id=owner_user_id,
                device_id=device_id,
                envelope=envelope,
            )
            has_sig = "receiptSignatureHex" in res or "receiptPayload" in res
            if has_sig or require_sig:
                if device_pubkey is None or len(device_pubkey) != 32:
                    raise DeviceOutcomeUnknown("DEVICE_RECEIPT_KEY_MISSING")
                verify_device_signed_receipt(
                    device_pubkey,
                    res,
                    expected_tenant_id=tenant_id,
                    expected_owner_user_id=owner_user_id,
                    expected_device_id=device_id,
                    expected_tool_intent_id=str(envelope["toolIntentId"]),
                    expected_dispatch_id=dispatch_id,
                    expected_operation=str(envelope["operation"]),
                    expected_args_sha256=str(envelope["argsSha256"]),
                )
                sig_verified = True
        except DeviceDispatchError as exc:
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                dispatch_id,
                "FAILED",
                result_json={"error": str(exc)[:100]},
            )
            raise ExecutorFailed(str(exc)[:100]) from exc
        except DeviceOutcomeUnknown as exc:
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                dispatch_id,
                "UNKNOWN",
                result_json={"note": str(exc)[:100]},
            )
            raise ExecutorUnknown(str(exc)[:100]) from exc
        except ConnectionRefusedError as exc:
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                dispatch_id,
                "FAILED",
                result_json={"error": "DEVICE_GATEWAY_UNAVAILABLE"},
            )
            raise ExecutorFailed("DEVICE_GATEWAY_UNAVAILABLE") from exc
        except (OSError, TimeoutError) as exc:
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                dispatch_id,
                "UNKNOWN",
                result_json={"note": f"DEVICE_GATEWAY_UNREACHABLE:{type(exc).__name__}"[:100]},
            )
            raise ExecutorUnknown("DEVICE_GATEWAY_UNREACHABLE") from exc

        receipt = str(res["receipt"])[:120]
        output: dict[str, Any] = {
            "receipt": receipt,
            "deviceId": device_id,
            "operation": str(args["operation"]),
            "untrustedDeviceData": True,
            "result": res.get("result") if isinstance(res.get("result"), dict) else {},
        }
        persisted_result = dict(output)
        persisted_result["dispatchId"] = dispatch_id
        persisted_result["signatureVerified"] = sig_verified
        if sig_verified:
            persisted_result["receiptPayload"] = res.get("receiptPayload")
            persisted_result["receiptSignatureHex"] = res.get("receiptSignatureHex")
        await asyncio.to_thread(
            self._mark_dispatch_status,
            tenant_id,
            dispatch_id,
            "COMPLETED",
            receipt_ref=receipt,
            result_json=persisted_result,
        )
        return output

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del permit
        if not self.dispatcher_wired:
            return None
        allowed, _ = device_real_drivers_enabled()
        if not allowed:
            return None
        tenant_id, _, intent_id = effect_key.partition(":")
        if not tenant_id or not intent_id:
            return None

        def _load() -> dict[str, Any] | None:
            with self.db.tx(tenant=tenant_id) as c:
                row = c.execute(
                    "SELECT id, owner_user_id, device_id, operation, args_sha256, status, receipt_ref, result_json"
                    " FROM agent.device_dispatches"
                    " WHERE tenant_id=%s AND tool_intent_id=%s ORDER BY created_at DESC LIMIT 1",
                    (tenant_id, intent_id),
                ).fetchone()
                if row is None:
                    return None
                dev = c.execute(
                    "SELECT public_key FROM agent.device_identities"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND device_id=%s",
                    (tenant_id, str(row["owner_user_id"]), str(row["device_id"])),
                ).fetchone()
                out = dict(row)
                out["public_key"] = dev.get("public_key") if dev is not None else None
                return out

        row = await asyncio.to_thread(_load)
        if row is None:
            return None
        require_sig = isinstance(self.dispatcher, RpcDeviceDispatcher) or config.profile() == "production"
        expected_op = str(row.get("operation") or "")
        expected_digest = str(row.get("args_sha256") or "")
        raw_pubkey = row.get("public_key")
        device_pubkey = bytes(raw_pubkey) if isinstance(raw_pubkey, (bytes, bytearray, memoryview)) else None
        rj = row.get("result_json")
        if row["status"] == "COMPLETED" and valid_receipt(row.get("receipt_ref")):
            if not require_sig:
                return {"sent": True, "receipt": str(row["receipt_ref"])}
            if (
                device_pubkey is None
                or len(device_pubkey) != 32
                or not expected_op
                or not expected_digest
                or not isinstance(rj, dict)
                or rj.get("signatureVerified") is not True
                or str(rj.get("dispatchId") or "") != str(row["id"])
            ):
                return None
            try:
                verify_device_signed_receipt(
                    device_pubkey,
                    {**rj, "receipt": str(row["receipt_ref"])},
                    expected_tenant_id=tenant_id,
                    expected_owner_user_id=str(row["owner_user_id"]),
                    expected_device_id=str(row["device_id"]),
                    expected_tool_intent_id=intent_id,
                    expected_dispatch_id=str(row["id"]),
                    expected_operation=expected_op,
                    expected_args_sha256=expected_digest,
                )
            except DeviceOutcomeUnknown:
                return None
            return {"sent": True, "receipt": str(row["receipt_ref"])}
        if row["status"] in ("FAILED", "REJECTED"):
            return None
        rec = await self.dispatcher.lookup_receipt(
            tenant_id, str(row["owner_user_id"]), str(row["device_id"]), intent_id
        )
        if not isinstance(rec, dict) or not valid_receipt(rec.get("receipt")):
            return None
        if require_sig:
            if device_pubkey is None or len(device_pubkey) != 32 or not expected_op or not expected_digest:
                return None
            try:
                verify_device_signed_receipt(
                    device_pubkey,
                    rec,
                    expected_tenant_id=tenant_id,
                    expected_owner_user_id=str(row["owner_user_id"]),
                    expected_device_id=str(row["device_id"]),
                    expected_tool_intent_id=intent_id,
                    expected_dispatch_id=str(row["id"]),
                    expected_operation=expected_op,
                    expected_args_sha256=expected_digest,
                )
            except DeviceOutcomeUnknown:
                return None
            receipt = str(rec["receipt"])[:120]
            await asyncio.to_thread(
                self._mark_dispatch_status,
                tenant_id,
                str(row["id"]),
                "COMPLETED",
                receipt_ref=receipt,
                result_json={
                    "receipt": receipt,
                    "dispatchId": str(row["id"]),
                    "signatureVerified": True,
                    "receiptPayload": rec.get("receiptPayload"),
                    "receiptSignatureHex": rec.get("receiptSignatureHex"),
                },
            )
            return {"sent": True, "receipt": receipt}
        if rec.get("sent") is True:
            if rec.get("dispatchId") is not None and str(rec.get("dispatchId")) != str(row["id"]):
                return None
            return {"sent": True, "receipt": str(rec["receipt"])}
        return None
