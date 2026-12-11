"""R3: Provider-neutral installer & operator connectivity setup, diagnostics, and rollback."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import ssl
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VALID_INGRESS_MODES = (
    "local_only",
    "cloudflare_tunnel",
    "tailscale",
    "reverse_proxy",
    "custom",
)

CONNECTIVITY_STATE_FILENAME = ".aiagent-connectivity.json"
CONNECTIVITY_BACKUP_FILENAME = ".aiagent-connectivity.json.bak"
_DEFAULT_TRUSTED_PROXY_CIDRS = (
    "127.0.0.1/32",
    "::1/128",
    "172.16.0.0/12",
    "10.0.0.0/8",
    "192.168.0.0/16",
)


class ConnectivityConfigError(ValueError):
    """Raised when connectivity setup or configuration validation fails."""


@dataclass
class ConnectivityConfig:
    schemaVersion: str = "1.0"
    ingressMode: str = "local_only"
    externalExposureEnabled: bool = False
    bindHost: str = "127.0.0.1"
    publicOrigin: str | None = None
    trustedProxyCidrs: list[str] = field(default_factory=lambda: list(_DEFAULT_TRUSTED_PROXY_CIDRS))
    l7EdgeEnabled: bool = True
    deviceGatewayEnabled: bool = False
    updatedAt: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConnectivityConfig:
        if not isinstance(data, dict):
            raise ConnectivityConfigError("connectivity config must be a JSON object")
        return cls(
            schemaVersion=str(data.get("schemaVersion", "1.0")),
            ingressMode=str(data.get("ingressMode", "local_only")),
            externalExposureEnabled=bool(data.get("externalExposureEnabled", False)),
            bindHost=str(data.get("bindHost", "127.0.0.1")),
            publicOrigin=data.get("publicOrigin"),
            trustedProxyCidrs=list(data.get("trustedProxyCidrs", list(_DEFAULT_TRUSTED_PROXY_CIDRS))),
            l7EdgeEnabled=bool(data.get("l7EdgeEnabled", True)),
            deviceGatewayEnabled=bool(data.get("deviceGatewayEnabled", False)),
            updatedAt=str(data.get("updatedAt") or datetime.now(UTC).isoformat()),
        )


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower().strip("[]")
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def normalize_public_origin(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    if "://" not in s:
        s = f"https://{s}"
    parsed = urlsplit(s)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or scheme not in ("http", "https"):
        raise ConnectivityConfigError(f"invalid publicOrigin URL: {raw!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment or (parsed.path and parsed.path != "/"):
        raise ConnectivityConfigError(
            "publicOrigin must only contain scheme, host, and optional port (no path, query, or userinfo)"
        )
    if host.endswith(".trycloudflare.com") or host == "trycloudflare.com":
        raise ConnectivityConfigError(
            "Cloudflare Quick Tunnels (trycloudflare.com) do not support SSE and are not supported; "
            "use a Cloudflare Named Tunnel with your own domain"
        )
    if scheme == "http" and not _is_loopback_host(host):
        raise ConnectivityConfigError(
            "non-loopback publicOrigin must use https:// (plaintext http:// is restricted to loopback)"
        )
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port and port != default_port:
        netloc = f"{netloc}:{port}"
    return f"{scheme}://{netloc}"


def validate_connectivity_config(cfg: ConnectivityConfig) -> ConnectivityConfig:
    if cfg.ingressMode not in VALID_INGRESS_MODES:
        raise ConnectivityConfigError(f"invalid ingressMode {cfg.ingressMode!r}; expected one of {VALID_INGRESS_MODES}")
    cfg.publicOrigin = normalize_public_origin(cfg.publicOrigin)
    if cfg.ingressMode == "local_only":
        cfg.externalExposureEnabled = False
        if not cfg.bindHost:
            cfg.bindHost = "127.0.0.1"
    else:
        cfg.externalExposureEnabled = True
        if cfg.ingressMode in ("cloudflare_tunnel", "reverse_proxy") and not cfg.publicOrigin:
            raise ConnectivityConfigError(f"ingressMode={cfg.ingressMode!r} requires --public-origin")

    cleaned_cidrs: list[str] = []
    for raw_cidr in cfg.trustedProxyCidrs:
        c = str(raw_cidr).strip()
        if not c:
            continue
        if c == "*":
            raise ConnectivityConfigError("wildcard '*' is forbidden in trustedProxyCidrs")
        try:
            net = ipaddress.ip_network(c, strict=False)
        except ValueError as exc:
            raise ConnectivityConfigError(f"invalid CIDR in trustedProxyCidrs: {c!r}") from exc
        if net.prefixlen == 0:
            raise ConnectivityConfigError(f"unrestricted '/0' CIDR is forbidden in trustedProxyCidrs: {c!r}")
        cleaned_cidrs.append(str(net))
    cfg.trustedProxyCidrs = cleaned_cidrs
    cfg.updatedAt = datetime.now(UTC).isoformat()
    return cfg


def connectivity_state_path(compose_dir: Path) -> Path:
    return compose_dir / CONNECTIVITY_STATE_FILENAME


def load_connectivity_config(compose_dir: Path) -> ConnectivityConfig | None:
    path = connectivity_state_path(compose_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConnectivityConfigError(f"failed to parse {path}: {exc}") from exc
    return ConnectivityConfig.from_dict(data)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_connectivity_config_with_rollback(
    compose_dir: Path,
    new_cfg: ConnectivityConfig,
    *,
    apply_fn: Any | None = None,
) -> dict[str, Any]:
    path = connectivity_state_path(compose_dir)
    bak_path = compose_dir / CONNECTIVITY_BACKUP_FILENAME
    had_existing = path.is_file()
    prior_raw = path.read_bytes() if had_existing else None

    if prior_raw is not None:
        bak_path.write_bytes(prior_raw)

    try:
        validated = validate_connectivity_config(new_cfg)
        _atomic_write_json(path, validated.to_dict())
        apply_result = apply_fn(validated) if apply_fn is not None else None
        if bak_path.is_file():
            bak_path.unlink(missing_ok=True)
        return {
            "ok": True,
            "rolledBack": False,
            "configPath": str(path),
            "config": validated.to_dict(),
            "applyResult": apply_result,
        }
    except Exception as exc:
        if prior_raw is not None:
            tmp = path.with_name(f"{path.name}.rollback.{os.getpid()}")
            tmp.write_bytes(prior_raw)
            os.replace(tmp, path)
        elif path.is_file():
            path.unlink(missing_ok=True)
        bak_path.unlink(missing_ok=True)
        raise ConnectivityConfigError(f"connectivity configuration failed and was rolled back: {exc}") from exc


def unpublish_connectivity(compose_dir: Path) -> dict[str, Any]:
    existing = load_connectivity_config(compose_dir) or ConnectivityConfig()
    reverted = ConnectivityConfig(
        ingressMode="local_only",
        externalExposureEnabled=False,
        bindHost="127.0.0.1",
        publicOrigin=None,
        trustedProxyCidrs=existing.trustedProxyCidrs,
        l7EdgeEnabled=existing.l7EdgeEnabled,
        deviceGatewayEnabled=existing.deviceGatewayEnabled,
    )
    return save_connectivity_config_with_rollback(compose_dir, reverted)


def interactive_connectivity_prompt(existing: ConnectivityConfig | None = None) -> ConnectivityConfig:
    choices = {
        "1": "local_only",
        "2": "cloudflare_tunnel",
        "3": "tailscale",
        "4": "reverse_proxy",
        "5": "custom",
    }
    print("Select server exposure mode (external exposure is OFF by default):")
    print("  1. Local / Private Only (default, bind 127.0.0.1)")
    print("  2. Cloudflare Tunnel (recommended remote exposure)")
    print("  3. Tailscale / VPN")
    print("  4. Existing Reverse Proxy (Caddy / Nginx / Traefik)")
    print("  5. Custom Ingress (frp / Pangolin / other)")
    sel = input("Choice [1]: ").strip() or "1"
    mode = choices.get(sel, "local_only")
    origin = existing.publicOrigin if existing else None
    if mode != "local_only":
        default_prompt = f" [{origin}]" if origin else ""
        entered = input(f"Public server URL (e.g. https://ai.example.com){default_prompt}: ").strip()
        if entered:
            origin = entered
    return ConnectivityConfig(
        ingressMode=mode,
        externalExposureEnabled=(mode != "local_only"),
        bindHost="127.0.0.1",
        publicOrigin=origin,
    )


def run_connectivity_diagnostics(
    public_origin: str | None,
    *,
    local_port: int = 8080,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    target = normalize_public_origin(public_origin) if public_origin else f"http://127.0.0.1:{local_port}"
    assert target is not None
    parsed = urlsplit(target)
    host = parsed.hostname or "127.0.0.1"
    scheme = parsed.scheme
    port = parsed.port or (443 if scheme == "https" else 80)

    report: dict[str, Any] = {
        "targetOrigin": target,
        "dns": {"ok": False},
        "tls": {"ok": scheme == "http", "skipped": scheme == "http"},
        "http": {"ok": False},
        "sse": {"ok": False},
        "wss": {"ok": False},
    }

    # 1. DNS check
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addrs = sorted({info[4][0] for info in infos})
        report["dns"] = {"ok": bool(addrs), "addresses": addrs[:8]}
    except OSError as exc:
        report["dns"] = {"ok": False, "error": str(exc)}
        report["overallOk"] = False
        return report

    # 2. TLS check
    if scheme == "https":
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((host, port), timeout=timeout_s) as sock:
                with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                    cert = ssock.getpeercert()
                    cipher_info = ssock.cipher()
                    report["tls"] = {
                        "ok": True,
                        "cipher": cipher_info[0] if cipher_info is not None else None,
                        "version": ssock.version(),
                        "notAfter": cert.get("notAfter") if cert else None,
                    }
        except (OSError, ssl.SSLError) as exc:
            report["tls"] = {"ok": False, "error": str(exc)}

    # 3. HTTP Discovery + Healthz
    discovery_url = f"{target}/.well-known/aiagent-md"
    try:
        req = urllib.request.Request(discovery_url, method="GET")  # noqa: S310
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
            body = json.loads(resp.read(65536).decode("utf-8"))
            report["http"] = {
                "ok": resp.status == 200 and "protocolVersion" in body,
                "status": resp.status,
                "protocolVersion": body.get("protocolVersion"),
                "canonicalOrigin": body.get("canonicalOrigin"),
                "sseCapabilities": body.get("sseCapabilities"),
                "deviceGatewayCapabilities": body.get("deviceGatewayCapabilities"),
            }
            sse_caps = body.get("sseCapabilities") or {}
            report["sse"] = {
                "ok": bool(sse_caps.get("supported")),
                "heartbeatSeconds": sse_caps.get("heartbeatSeconds"),
                "lastEventIdSupported": sse_caps.get("lastEventIdSupported"),
            }
            dg_caps = body.get("deviceGatewayCapabilities") or {}
            report["wss"] = {
                "ok": True,
                "deviceGatewayEnabled": bool(dg_caps.get("enabled")),
                "wssConnectPath": dg_caps.get("wssConnectPath"),
                "subprotocol": dg_caps.get("subprotocol"),
            }
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        report["http"] = {"ok": False, "error": str(exc)}

    report["overallOk"] = bool(report["dns"].get("ok") and report["tls"].get("ok") and report["http"].get("ok"))
    return report
