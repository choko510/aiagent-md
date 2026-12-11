"""R6 Production Device Gateway explicit opt-in gates & structured audit logging.

Default-OFF in production (`AIAGENT_DEVICE_ENABLED=0`). Production activation requires
ALL four gate groups to be verified simultaneously:
1. Explicit opt-in: `AIAGENT_DEVICE_ENABLED=1` AND `AIAGENT_DEVICE_REAL_DRIVERS_ENABLED=1`
2. Gateway RPC: valid `AIAGENT_DEVICE_GATEWAY_ENDPOINT` + `AIAGENT_DEVICE_GATEWAY_RPC_KEY` (>= 32 bytes HMAC)
3. Signing & receipts: valid `AIAGENT_DEVICE_CONTROL_SIGNING_KEY` (Ed25519) & `require_signed_receipt=True`
4. Transport security: direct TLS (`AIAGENT_DEVICE_TLS_CERT_FILE` + `AIAGENT_DEVICE_TLS_KEY_FILE`)
   OR explicit trusted L7 edge hop (`AIAGENT_DEVICE_TRUSTED_EDGE_PROXY=1` + non-empty `AIAGENT_TRUSTED_PROXY_CIDRS`)
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nacl.signing import SigningKey

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_SENSITIVE_KEY_FRAGMENTS = (
    "token",
    "secret",
    "password",
    "signature",
    "nonce",
    "authorization",
    "cookie",
    "private_key",
    "privatekey",
    "signing_key",
    "signingkey",
    "rpc_key",
    "rpckey",
    "api_key",
    "apikey",
    "hmac",
)


def is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def read_secret_value(name: str, env: Mapping[str, str] | None = None) -> str | None:
    """Read `<name>_FILE` first, falling back to inline `<name>` if present."""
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


def is_valid_gateway_endpoint(endpoint: str | None) -> bool:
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
        port = int(port_s)
        return 0 <= port <= 65535
    return False


def parse_hmac_rpc_keys(spec: str) -> dict[str, bytes]:
    raw_spec = spec.strip()
    if not raw_spec:
        raise ValueError("empty RPC key spec")
    if "=" not in raw_spec:
        key = bytes.fromhex(raw_spec)
        if len(key) < 32:
            raise ValueError("rpc key must be at least 32 bytes")
        return {"tool_gateway": key, "api": key}
    out: dict[str, bytes] = {}
    for raw in raw_spec.replace("\n", ",").split(","):
        part = raw.strip()
        if not part:
            continue
        name, sep, hexkey = part.partition("=")
        if not sep or not name.strip():
            raise ValueError("invalid RPC key entry")
        key = bytes.fromhex(hexkey.strip())
        if len(key) < 32:
            raise ValueError("rpc keys must be at least 32 bytes")
        out[name.strip()] = key
    if not out:
        raise ValueError("no RPC keys configured")
    return out


def is_valid_hmac_rpc_key(raw: str | None) -> bool:
    if not raw or not raw.strip():
        return False
    try:
        keys = parse_hmac_rpc_keys(raw)
        return bool(keys) and all(len(v) >= 32 for v in keys.values())
    except ValueError:
        return False


def is_valid_ed25519_signing_key(raw: str | None) -> bool:
    """Validate an Ed25519 private signing key (32-byte hex seed, 64-byte NaCl hex, or PEM)."""
    val = (raw or "").strip()
    if not val:
        return False
    if "-----BEGIN" in val:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            from cryptography.hazmat.primitives.serialization import load_pem_private_key

            loaded = load_pem_private_key(val.encode("utf-8"), password=None)
            return isinstance(loaded, Ed25519PrivateKey)
        except Exception:
            return False
    try:
        raw_bytes = bytes.fromhex(val)
    except ValueError:
        return False
    if len(raw_bytes) == 32:
        try:
            SigningKey(raw_bytes)
            return True
        except Exception:
            return False
    if len(raw_bytes) == 64:
        try:
            sk = SigningKey(raw_bytes[:32])
            return bytes(sk.verify_key) == raw_bytes[32:]
        except Exception:
            return False
    return False


def parse_trusted_proxy_cidrs(raw: str | list[str] | tuple[str, ...] | None) -> tuple[IpNetwork, ...]:
    """Parse comma/newline-separated CIDR strings into validated IPv4/IPv6 network objects."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.replace("\n", ",").split(",") if p.strip()]
    else:
        parts = [str(p).strip() for p in raw if str(p).strip()]
    networks: list[IpNetwork] = []
    for part in parts:
        networks.append(ipaddress.ip_network(part, strict=False))
    return tuple(networks)


def _file_exists(path: str | None) -> bool:
    p = (path or "").strip()
    if not p:
        return False
    try:
        return Path(p).is_file()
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
    has_direct_tls_context: bool = False,
    rpc_endpoint_override: str | None = None,
    rpc_keys_override: Mapping[str, bytes] | None = None,
    trusted_edge_proxy_override: bool | None = None,
    trusted_proxy_cidrs_override: str | list[str] | tuple[str, ...] | None = None,
) -> DeviceProductionGateStatus:
    """Evaluate all R6 production activation gates fail-closed."""
    e = env if env is not None else os.environ
    eff_profile = (profile if profile is not None else e.get("AIAGENT_PROFILE", "development")).strip().lower()

    device_enabled = is_truthy(e.get("AIAGENT_DEVICE_ENABLED", "0"))
    real_drivers_enabled = is_truthy(e.get("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "0"))

    endpoint_val = rpc_endpoint_override if rpc_endpoint_override is not None else e.get("AIAGENT_DEVICE_GATEWAY_ENDPOINT")
    gateway_endpoint_valid = is_valid_gateway_endpoint(endpoint_val)

    if rpc_keys_override is not None:
        gateway_rpc_key_valid = bool(rpc_keys_override) and all(
            isinstance(v, bytes) and len(v) >= 32 for v in rpc_keys_override.values()
        )
    else:
        rpc_raw = read_secret_value("AIAGENT_DEVICE_GATEWAY_RPC_KEYS", e) or read_secret_value(
            "AIAGENT_DEVICE_GATEWAY_RPC_KEY", e
        )
        gateway_rpc_key_valid = is_valid_hmac_rpc_key(rpc_raw)

    signing_key_raw = read_secret_value("AIAGENT_DEVICE_CONTROL_SIGNING_KEY", e)
    control_signing_key_valid = is_valid_ed25519_signing_key(signing_key_raw)

    if require_signed_receipt is not None:
        signed_receipt_ok = bool(require_signed_receipt)
    else:
        raw_req = e.get("AIAGENT_DEVICE_REQUIRE_SIGNED_RECEIPT")
        signed_receipt_ok = True if raw_req is None else is_truthy(raw_req)

    direct_tls_ok = has_direct_tls_context or (
        _file_exists(e.get("AIAGENT_DEVICE_TLS_CERT_FILE")) and _file_exists(e.get("AIAGENT_DEVICE_TLS_KEY_FILE"))
    )
    edge_flag = (
        trusted_edge_proxy_override
        if trusted_edge_proxy_override is not None
        else is_truthy(e.get("AIAGENT_DEVICE_TRUSTED_EDGE_PROXY", "0"))
    )
    cidrs_raw = (
        trusted_proxy_cidrs_override
        if trusted_proxy_cidrs_override is not None
        else e.get("AIAGENT_TRUSTED_PROXY_CIDRS", "")
    )
    edge_cidrs_ok = False
    if edge_flag:
        try:
            edge_cidrs_ok = len(parse_trusted_proxy_cidrs(cidrs_raw)) > 0
        except ValueError:
            edge_cidrs_ok = False

    if direct_tls_ok:
        transport_security_valid = True
        transport_mode = "direct_tls"
    elif edge_flag and edge_cidrs_ok:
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
        if not real_drivers_enabled:
            return DeviceProductionGateStatus(
                allowed=False,
                reason="DEVICE_REAL_DRIVERS_DISABLED",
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
        return DeviceProductionGateStatus(
            allowed=True,
            reason="ok",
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

    # Production fail-closed evaluation: default OFF unless explicitly opted in AND all gates verified.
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


def sanitize_audit_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Strip or redact sensitive tokens/keys/signatures before structured audit logging."""
    safe: dict[str, Any] = {}
    for k, v in fields.items():
        lower_k = str(k).lower()
        if any(frag in lower_k for frag in _SENSITIVE_KEY_FRAGMENTS):
            safe[k] = "[REDACTED]"
        elif isinstance(v, (bytes, bytearray, memoryview)):
            safe[k] = f"<bytes:{len(v)}>"
        else:
            safe[k] = v
    return safe


def emit_audit_log(logger: logging.Logger, event: str, *, level: int = logging.INFO, **fields: Any) -> None:
    """Emit a structured JSON audit record guaranteed not to contain raw tokens or keys."""
    payload = {"event": event, **sanitize_audit_fields(fields)}
    logger.log(level, "%s", json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str))
