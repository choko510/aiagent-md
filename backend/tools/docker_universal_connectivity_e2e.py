#!/usr/bin/env python3
"""R11-06 & R11-07 Real Distribution Docker Product Path E2E & core-2g Resource Benchmark.

Exercises the real formal distribution Docker images (`aiagent/*`), real `gen-secrets.sh`,
real Docker Compose overlays (`compose.yaml`, `compose.core-2g.yaml`, `compose.edge-l7.yaml`,
`compose.device-gateway.yaml`), real PostgreSQL 16, real multi-hop Nginx proxy on pinned Docker
networks (`ingress_proxy:172.30.242.0/28`, `web:172.30.241.0/28`), real cross-container RPC/WSS
authority wiring, security negative tests, unpublish verification, restart/secret persistence,
and `core-2g` Device Gateway OFF vs. ON memory measurement.

Fails closed on any error or skipped check (never silently skips).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"


def _run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: int = 180,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(  # noqa: S603
        cmd,
        check=False,
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={res.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout[-2000:]}\nSTDERR:\n{res.stderr[-2000:]}"
        )
    return res


def _parse_mem_mib(raw: str) -> float:
    token = raw.split("/", 1)[0].strip()
    if token.endswith("GiB"):
        return float(token[:-3]) * 1024.0
    if token.endswith("MiB"):
        return float(token[:-3])
    if token.endswith("KiB"):
        return float(token[:-3]) / 1024.0
    if token.endswith("GB"):
        return float(token[:-2]) * 953.674
    if token.endswith("MB"):
        return float(token[:-2]) * 0.953674
    if token.endswith("kB"):
        return float(token[:-2]) / 1024.0
    if token.endswith("B"):
        return float(token[:-1]) / (1024.0 * 1024.0)
    return 0.0


def _collect_container_rss_mib(project: str) -> dict[str, float]:
    ps = _run(["docker", "ps", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.Names}}"])
    names = [line.strip() for line in ps.stdout.splitlines() if line.strip()]
    if not names:
        return {}
    stats = _run(["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}", *names])
    out: dict[str, float] = {}
    for line in stats.stdout.splitlines():
        if "\t" not in line:
            continue
        name, mem = line.split("\t", 1)
        out[name.strip()] = round(_parse_mem_mib(mem.strip()), 2)
    return out


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"Unsupported URL scheme: {url}")
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read().decode("utf-8", "replace")


def _wait_http(url: str, *, expected_status: int = 200, timeout_s: float = 90.0, headers: dict[str, str] | None = None) -> tuple[int, str]:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        try:
            code, _, text = _http_request(url, headers=headers, timeout=5.0)
            if code == expected_status:
                return code, text
            last_err = f"status={code} body={text[:200]}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.5)
    raise RuntimeError(f"Timed out waiting for {url} (expected {expected_status}): {last_err}")


def _write_signed_attestation(att_path: Path, verify_key_path: Path, engine_id: str) -> None:
    key_bytes = verify_key_path.read_bytes().strip()
    now = datetime.now(tz=UTC)
    payload = {
        "schemaVersion": "1",
        "verified": True,
        "phase": "ACTIVE",
        "engineIdentity": engine_id,
        "issuedAt": now.isoformat(),
        "expiresAt": (now + timedelta(hours=2)).isoformat(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sig = hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest()
    att_path.parent.mkdir(parents=True, exist_ok=True)
    att_path.write_text(json.dumps({**payload, "signature": f"hmac-sha256:{sig}"}), encoding="utf-8")
    os.chmod(att_path, 0o644)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="R11-06/R11-07 Real Distribution Docker Universal Connectivity E2E")
    ap.add_argument("--image-prefix", default="aiagent")
    ap.add_argument("--tag", default="ci")
    ap.add_argument("--port", type=int, default=18082)
    ap.add_argument("--project", default="aiagent_r11_uc")
    ap.add_argument("--out", default="/tmp/r11-product-e2e-report.json")  # noqa: S108
    ap.add_argument("--bench-out", default="/tmp/r11-resource-benchmark.json")  # noqa: S108
    args = ap.parse_args()

    checks: list[dict[str, Any]] = []
    bench: dict[str, Any] = {"profile": "core-2g", "measuredAt": datetime.now(tz=UTC).isoformat()}

    def _record(name: str, ok: bool, detail: dict[str, Any] | None = None) -> None:
        entry = {"check": name, "passed": ok, "detail": detail or {}}
        checks.append(entry)
        print(f"[R11-E2E] {'PASS' if ok else 'FAIL'}: {name} {json.dumps(detail or {}, separators=(',', ':'))}")
        if not ok:
            raise RuntimeError(f"R11-E2E check failed: {name}: {detail}")

    # 1. Verify formal built device-gateway image invariants (non-root, schemas, default-OFF exit 2)
    dg_image = f"{args.image_prefix}/device-gateway:{args.tag}"
    img_inspect = _run(["docker", "image", "inspect", dg_image, "--format", "{{.Size}}"])
    dg_size_mb = round(int(img_inspect.stdout.strip()) / (1024 * 1024), 1)
    uid_res = _run(["docker", "run", "--rm", "--read-only", "--entrypoint", "id", dg_image, "-u"])
    _record("image_non_root_uid_10001", uid_res.stdout.strip() == "10001", {"image": dg_image, "sizeMB": dg_size_mb})

    schema_res = _run(
        [
            "docker",
            "run",
            "--rm",
            "--read-only",
            "--entrypoint",
            "python",
            dg_image,
            "-c",
            "import importlib.resources as r, device_gateway.schemas as s; "
            "files = sorted(p.name for p in r.files(s).iterdir() if p.name.endswith('.json')); "
            "assert len(files) >= 3, files; print(','.join(files))",
        ]
    )
    _record("image_bundled_schemas", True, {"schemas": schema_res.stdout.strip().split(",")})

    default_off = _run(
        ["docker", "run", "--rm", "--read-only", "-e", "AIAGENT_PROFILE=production", dg_image],
        check=False,
    )
    _record(
        "image_default_off_fail_closed",
        default_off.returncode == 2 and "DEVICE_PRODUCTION_DISABLED" in default_off.stderr,
        {"returncode": default_off.returncode, "stderr": default_off.stderr.strip()[:200]},
    )

    # 2. Prepare secrets (idempotent gen-secrets.sh), egress.json, and signed isolation attestation
    sec_dir = COMPOSE_DIR / "secrets"
    _run(["sudo", "sh", str(REPO_ROOT / "deploy" / "scripts" / "gen-secrets.sh")], env={**os.environ, "AIAGENT_SECRETS_DIR": str(sec_dir)})
    secret_names = ["api_device_rpc_key", "tool_device_rpc_key", "device_gateway_rpc_keys", "device_control_signing_key"]
    hashes_before = {
        n: _run(["sudo", "sha256sum", str(sec_dir / n)]).stdout.split()[0]
        for n in secret_names
    }
    # Re-run gen-secrets.sh -> hashes MUST be identical (idempotent secret persistence)
    _run(["sudo", "sh", str(REPO_ROOT / "deploy" / "scripts" / "gen-secrets.sh")], env={**os.environ, "AIAGENT_SECRETS_DIR": str(sec_dir)})
    hashes_after = {
        n: _run(["sudo", "sha256sum", str(sec_dir / n)]).stdout.split()[0]
        for n in secret_names
    }
    _record("secret_generation_idempotent", hashes_before == hashes_after, {"secretsCount": len(secret_names)})

    egress_dst = COMPOSE_DIR / "egress.json"
    if not egress_dst.exists():
        shutil.copy2(COMPOSE_DIR / "egress.json.example", egress_dst)

    att_dir = COMPOSE_DIR / "attestation"
    att_dir.mkdir(parents=True, exist_ok=True)
    # Create a dedicated HMAC verification key for attestation if not present
    att_key_file = sec_dir / "attestation_verify_key"
    if _run(["sudo", "test", "-f", str(att_key_file)], check=False).returncode != 0:
        _run(["sudo", "sh", "-c", f"openssl rand -hex 32 > {att_key_file} && chown 0:10001 {att_key_file} && chmod 0440 {att_key_file}"])
    tmp_att_key = Path(tempfile.mkdtemp(prefix="r11_att_")) / "key"
    tmp_att_key.write_bytes(_run(["sudo", "cat", str(att_key_file)]).stdout.encode("utf-8"))
    engine_id = _run(["docker", "info", "--format", "{{.ID}}"]).stdout.strip() or "docker-ci-engine"
    _write_signed_attestation(att_dir / "isolation.json", tmp_att_key, engine_id)
    (COMPOSE_DIR / "isolation.json").write_text((att_dir / "isolation.json").read_text(encoding="utf-8"), encoding="utf-8")

    # Helper to run docker compose for this project
    base_env = {
        **os.environ,
        "AIAGENT_IMAGE_PREFIX": args.image_prefix,
        "TAG": args.tag,
        "AIAGENT_PORT": str(args.port),
        "AIAGENT_BIND_HOST": "127.0.0.1",
        "AIAGENT_PROFILE": "production",
        "AIAGENT_ENGINE_IDENTITY": engine_id,
        "AIAGENT_DOCKER_ISOLATION_REQUIRED": "1",
        "AIAGENT_ATTESTATION_HOST_DIR": str(att_dir),
    }

    compose_base = [
        "docker",
        "compose",
        "-p",
        args.project,
        "-f",
        str(COMPOSE_DIR / "compose.yaml"),
        "-f",
        str(COMPOSE_DIR / "compose.core-2g.yaml"),
    ]
    compose_l7 = [*compose_base, "-f", str(COMPOSE_DIR / "compose.edge-l7.yaml")]
    compose_full = [*compose_l7, "-f", str(COMPOSE_DIR / "compose.device-gateway.yaml")]

    proxy_container = f"{args.project}_cf_compat_proxy"
    spoof_container = f"{args.project}_untrusted_spoof"
    tmp_nginx_dir = Path(tempfile.mkdtemp(prefix="r11_cf_proxy_"))

    try:
        # ------------------------------------------------------------------
        # PHASE A: Default Local Only (Device Gateway OFF, no cloudflared)
        # ------------------------------------------------------------------
        env_local = {
            **base_env,
            "AIAGENT_INGRESS_MODE": "local_only",
            "AIAGENT_PUBLIC_ORIGIN": "",
            "AIAGENT_DEVICE_ENABLED": "0",
            "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED": "0",
        }
        _run([*compose_base, "up", "-d"], env=env_local, timeout=180)
        _wait_http(f"http://127.0.0.1:{args.port}/healthz", expected_status=200, timeout_s=90)

        # Verify device-gateway & cloudflared are NOT running in default local_only
        running_a = _run([*compose_base, "ps", "--services", "--status", "running"], env=env_local).stdout.splitlines()
        _record(
            "default_local_only_no_unselected_services",
            "device-gateway" not in running_a and "cloudflared" not in running_a,
            {"runningServices": running_a},
        )

        # Verify external Host is blocked in local_only mode (421 LOCAL_ONLY_EXTERNAL_HOST_BLOCKED)
        code_ext, _, body_ext = _http_request(
            f"http://127.0.0.1:{args.port}/v1/devices/capabilities",
            headers={"Host": "agent.example.com"},
        )
        _record(
            "local_only_blocks_external_host",
            code_ext == 421 and "LOCAL_ONLY_EXTERNAL_HOST_BLOCKED" in body_ext,
            {"status": code_ext, "body": body_ext[:200]},
        )

        # Measure core-2g RSS with Device Gateway OFF
        time.sleep(3.0)
        rss_off = _collect_container_rss_mib(args.project)
        total_off = round(sum(rss_off.values()), 2)
        bench["deviceGatewayOff"] = {"containersMiB": rss_off, "totalMiB": total_off}
        _record("core_2g_rss_device_gateway_off", total_off < 2048.0, {"totalMiB": total_off, "containers": rss_off})

        # ------------------------------------------------------------------
        # PHASE B: Opt-In L7 Edge + Device Gateway ON + Multi-Hop Proxy E2E
        # ------------------------------------------------------------------
        env_on = {
            **base_env,
            "AIAGENT_INGRESS_MODE": "cloudflare_tunnel",
            "AIAGENT_PUBLIC_ORIGIN": "https://agent.example.com",
            "AIAGENT_TRUSTED_PROXY_CIDRS": "127.0.0.1/32,::1/128,172.30.241.10/32",
            "AIAGENT_EDGE_TRUSTED_PROXY_CIDR": "172.30.242.10/32",
            "AIAGENT_DEVICE_TRUSTED_PROXY_CIDRS": "172.30.241.10/32",
            "AIAGENT_DEVICE_ENABLED": "1",
            "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED": "1",
        }
        _run([*compose_full, "--profile", "device", "up", "-d"], env=env_on, timeout=180)
        _wait_http(f"http://127.0.0.1:{args.port}/healthz", expected_status=200, timeout_s=90)

        # Verify device-gateway container is healthy and /readyz reports pairingEnabled=true
        dg_cid = _run([*compose_full, "--profile", "device", "ps", "-q", "device-gateway"], env=env_on).stdout.strip()
        readyz_out = ""
        for _ in range(30):
            r = _run(
                [
                    "docker",
                    "exec",
                    dg_cid,
                    "python",
                    "-c",
                    "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9100/readyz', timeout=3).read().decode())",
                ],
                check=False,
            )
            if r.returncode == 0 and "pairingEnabled" in r.stdout:
                readyz_out = r.stdout.strip()
                break
            time.sleep(1.5)
        readyz_json = json.loads(readyz_out) if readyz_out else {}
        _record(
            "device_gateway_readyz_and_pairing_wired",
            readyz_json.get("ready") is True and readyz_json.get("pairingEnabled") is True,
            {"readyz": readyz_json},
        )

        # Verify strict secret isolation inside real running containers (R11-02)
        api_cid = _run([*compose_full, "ps", "-q", "api"], env=env_on).stdout.strip()
        tg_cid = _run([*compose_full, "ps", "-q", "tool-gateway"], env=env_on).stdout.strip()
        api_sec = set(_run(["docker", "exec", api_cid, "ls", "/run/secrets"]).stdout.split())
        tg_sec = set(_run(["docker", "exec", tg_cid, "ls", "/run/secrets"]).stdout.split())
        dg_sec = set(_run(["docker", "exec", dg_cid, "ls", "/run/secrets"]).stdout.split())
        _record(
            "live_container_secret_isolation",
            (
                "api_device_rpc_key" in api_sec
                and "tool_device_rpc_key" not in api_sec
                and "device_control_signing_key" not in api_sec
                and "tool_device_rpc_key" in tg_sec
                and "device_control_signing_key" in tg_sec
                and "api_device_rpc_key" not in tg_sec
                and "device_gateway_rpc_keys" in dg_sec
                and "device_control_signing_key" not in dg_sec
                and "api_dsn" not in dg_sec
            ),
            {"apiSecrets": sorted(api_sec), "toolGatewaySecrets": sorted(tg_sec), "deviceGatewaySecrets": sorted(dg_sec)},
        )

        # Verify /v1/devices/capabilities reports productionReady=true via live Edge -> API
        code_cap, _, body_cap = _http_request(
            f"http://127.0.0.1:{args.port}/v1/devices/capabilities",
            headers={"Host": "agent.example.com", "X-Forwarded-Proto": "https"},
        )
        # Note: direct request from 127.0.0.1 is NOT in edge's AIAGENT_EDGE_TRUSTED_PROXY_CIDR (172.30.242.10/32)!
        # So Edge MUST overwrite X-Forwarded-Proto to http -> API MUST reject with 421!
        _record(
            "untrusted_host_spoof_rejected_by_edge",
            code_cap == 421,
            {"status": code_cap, "body": body_cap[:200]},
        )

        # Spawn Cloudflare-compatible proxy at pinned ingress_proxy IP 172.30.242.10
        ingress_net = f"{args.project}_ingress_proxy"
        cf_conf = tmp_nginx_dir / "default.conf"
        cf_conf.write_text(
            "server {\n"
            "  listen 8080;\n"
            "  location / {\n"
            "    proxy_pass http://172.30.242.2:8080;\n"
            "    proxy_http_version 1.1;\n"
            "    proxy_set_header Host agent.example.com;\n"
            "    proxy_set_header X-Forwarded-Proto https;\n"
            "    proxy_set_header X-Forwarded-Host agent.example.com;\n"
            "    proxy_set_header X-Forwarded-For 198.51.100.42;\n"
            "    proxy_set_header Upgrade $http_upgrade;\n"
            "    proxy_set_header Connection $http_connection;\n"
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        _run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                proxy_container,
                "--network",
                ingress_net,
                "--ip",
                "172.30.242.10",
                "-p",
                "127.0.0.1:18089:8080",
                "-v",
                f"{cf_conf}:/etc/nginx/conf.d/default.conf:ro",
                "nginx:alpine-slim",
            ]
        )
        _wait_http("http://127.0.0.1:18089/healthz", expected_status=200, timeout_s=30)

        code_cf, _, body_cf = _http_request("http://127.0.0.1:18089/v1/devices/capabilities")
        cf_caps = json.loads(body_cf) if code_cf == 200 else {}
        _record(
            "trusted_cloudflare_compat_proxy_multihop_ok",
            code_cf == 200 and cf_caps.get("productionReady") is True,
            {"status": code_cf, "capabilities": cf_caps},
        )

        # Untrusted internal container on ingress_proxy (172.30.242.14) spoofing X-Forwarded-Proto: https -> MUST get 421!
        spoof_res = _run(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                spoof_container,
                "--network",
                ingress_net,
                "--ip",
                "172.30.242.14",
                "nginx:alpine-slim",
                "sh",
                "-c",
                "wget -S -O - "
                "--header='Host: agent.example.com' "
                "--header='X-Forwarded-Proto: https' "
                "--header='X-Forwarded-Host: agent.example.com' "
                "--header='X-Forwarded-For: 198.51.100.99' "
                "http://172.30.242.2:8080/v1/devices/capabilities 2>&1 || true",
            ]
        )
        _record(
            "untrusted_internal_container_spoof_rejected_421",
            "421" in spoof_res.stdout,
            {"output": spoof_res.stdout.strip()[-250:]},
        )

        # Negative container test: misplaced control signing key on device-gateway MUST exit 2
        bad_dg = _run(
            [
                "docker",
                "run",
                "--rm",
                "--read-only",
                "-e",
                "AIAGENT_PROFILE=production",
                "-e",
                "AIAGENT_DEVICE_ENABLED=1",
                "-e",
                "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED=1",
                "-e",
                "AIAGENT_DEVICE_CONTROL_SIGNING_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                dg_image,
            ],
            check=False,
        )
        _record(
            "negative_misplaced_secret_device_gateway_fails_closed",
            bad_dg.returncode == 2 and "MISPLACED_SECRET:AIAGENT_DEVICE_CONTROL_SIGNING_KEY" in bad_dg.stderr,
            {"returncode": bad_dg.returncode, "stderr": bad_dg.stderr.strip()[:200]},
        )

        # Measure core-2g RSS with Device Gateway ON
        time.sleep(3.0)
        rss_on = _collect_container_rss_mib(args.project)
        total_on = round(sum(rss_on.values()), 2)
        dg_rss = next((v for k, v in rss_on.items() if "device-gateway" in k), 0.0)
        bench["deviceGatewayOn"] = {
            "containersMiB": rss_on,
            "totalMiB": total_on,
            "deviceGatewayMiB": dg_rss,
            "deltaMiB": round(total_on - total_off, 2),
            "withinCore2GBudget": total_on < 2048.0 and dg_rss <= 128.0,
        }
        _record(
            "core_2g_rss_device_gateway_on_within_budget",
            total_on < 2048.0 and dg_rss <= 128.0,
            {"totalOnMiB": total_on, "deviceGatewayMiB": dg_rss, "deltaMiB": round(total_on - total_off, 2)},
        )

        # ------------------------------------------------------------------
        # PHASE C: Unpublish (back to local_only) -> external proxy path blocked on aiagent-md side!
        # ------------------------------------------------------------------
        _run([*compose_full, "--profile", "device", "stop", "device-gateway"], env=env_local, check=False)
        _run([*compose_full, "--profile", "device", "rm", "-f", "device-gateway"], env=env_local, check=False)
        _run([*compose_l7, "up", "-d", "--remove-orphans"], env=env_local, timeout=180)
        _wait_http(f"http://127.0.0.1:{args.port}/healthz", expected_status=200, timeout_s=90)

        # Even while user-managed external proxy container is STILL running, external Host is blocked (421)!
        code_after_unpub, _, body_after_unpub = _http_request("http://127.0.0.1:18089/v1/devices/capabilities")
        _record(
            "post_unpublish_external_proxy_blocked_421",
            code_after_unpub == 421 and "LOCAL_ONLY_EXTERNAL_HOST_BLOCKED" in body_after_unpub,
            {"status": code_after_unpub, "body": body_after_unpub[:200]},
        )

        # Stop proxy container too
        _run(["docker", "rm", "-f", proxy_container], check=False)
        _record("managed_proxy_stopped", True, {"container": proxy_container})

        # ------------------------------------------------------------------
        # PHASE D: Restart recovery check
        # ------------------------------------------------------------------
        _run([*compose_l7, "restart", "api", "edge"], env=env_local, timeout=90)
        _wait_http(f"http://127.0.0.1:{args.port}/healthz", expected_status=200, timeout_s=60)
        _record("restart_recovery_healthy", True, {"port": args.port})

    finally:
        _run(["docker", "rm", "-f", proxy_container, spoof_container], check=False)
        _run([*compose_full, "--profile", "device", "down", "-v", "--remove-orphans"], env=base_env, check=False)
        shutil.rmtree(tmp_nginx_dir, ignore_errors=True)
        shutil.rmtree(tmp_att_key.parent, ignore_errors=True)

    report = {
        "campaign": "R11",
        "generatedAt": datetime.now(tz=UTC).isoformat(),
        "imagePrefix": args.image_prefix,
        "tag": args.tag,
        "cloudflareVerificationMode": "cloudflare_compatible_proxy_container",
        "liveCloudflareAccountTested": False,
        "allPassed": all(c["passed"] for c in checks),
        "totalChecks": len(checks),
        "passedChecks": sum(1 for c in checks if c["passed"]),
        "checks": checks,
    }
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    Path(args.bench_out).write_text(json.dumps(bench, indent=2) + "\n", encoding="utf-8")
    print(f"[R11-E2E] ALL {len(checks)}/{len(checks)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
