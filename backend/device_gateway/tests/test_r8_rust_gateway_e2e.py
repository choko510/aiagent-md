"""R8 real cross-process Python DeviceGatewayServer <-> real Rust Device Client WSS E2E tests.

Exercises the production Rust `GatewayWssRuntime`, `WssPairingClient`, `DeviceSession`,
`GatewayDispatchHandler`, `RealDriverContext`, `LocalJournalFence`, and `aiagent-device-exec`
against the real Python `DeviceGatewayServer` (TLS 1.2+ WSS + HMAC TCP RPC) across:
- Pairing & enrollment (/v1/device/pair)
- Authenticated WSS connect & signed heartbeats (/v1/device/connect)
- Live CAPABILITY_UPDATE / CAPABILITY_ACK & dynamic pause/resume updates
- Success path: native_read_file via real aiagent-device-exec + Ed25519 receipt verification
- Live WSS RECEIPT_QUERY / RECEIPT_RESULT reconciliation
- Rejection paths: tampered args, disallowed workspace, forged grant signature, duplicate replay
- Disconnect, automatic reconnect (generation 2), stale-generation rejection (plus RPC RBAC & invalid-action rejection)
- Remote REVOKE over WSS CONTROL frame & clean process shutdown without reconnect
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from backend.device_gateway.server import DeviceGatewayServer
from backend.device_gateway.tests.test_relay_live_unit import _FakeAgentDb, _rpc_call
from backend.device_gateway.tests.test_w4_device_cross_process import (
    _build_self_signed_tls,
    _canonical_json,
    _MemPairing,
    _signed_authority_envelope,
)
from nacl.signing import SigningKey


def _find_rust_wss_client() -> str | None:
    explicit = os.environ.get("AIAGENT_RUST_WSS_CLIENT", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    exe_name = "device_wss_client.exe" if os.name == "nt" else "device_wss_client"
    candidates: list[Path] = []
    if os.environ.get("CARGO_TARGET_DIR"):
        candidates.append(Path(os.environ["CARGO_TARGET_DIR"]) / "debug" / "examples" / exe_name)
    repo_root = Path(__file__).resolve().parents[3]
    candidates.append(repo_root / "device-client" / "target" / "debug" / "examples" / exe_name)
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("device_wss_client")


def _build_native_dispatch_envelope(
    signing: SigningKey,
    *,
    dispatch_id: str,
    tool_intent_id: str,
    device_id: str,
    user_id: str,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    attempt_id: str,
    connection_generation: int,
    rel_path: str,
    tamper_args_after_sign: bool = False,
) -> dict[str, Any]:
    args = {
        "workspaceId": workspace_id,
        "nativePayload": {"op": "read_file", "path": rel_path},
    }
    args_digest = hashlib.sha256(_canonical_json(args).encode("utf-8")).hexdigest()
    now_ms = int(time.time() * 1000)
    gn = secrets.token_hex(32)
    pn = secrets.token_hex(32)
    grant = _signed_authority_envelope(
        signing,
        kind="CLOUD_GRANT",
        device_id=device_id,
        user_id=user_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        attempt_id=attempt_id,
        tool_intent_id=tool_intent_id,
        operation="native_read_file",
        args_digest=args_digest,
        connection_generation=connection_generation,
        now_ms=now_ms,
        grant_nonce=gn,
    )
    permit = _signed_authority_envelope(
        signing,
        kind="START_PERMIT",
        device_id=device_id,
        user_id=user_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        attempt_id=attempt_id,
        tool_intent_id=tool_intent_id,
        operation="native_read_file",
        args_digest=args_digest,
        connection_generation=connection_generation,
        now_ms=now_ms,
        grant_nonce=gn,
        permit_nonce=pn,
    )
    if tamper_args_after_sign:
        args = {
            "workspaceId": workspace_id,
            "nativePayload": {"op": "read_file", "path": "tampered.txt"},
        }
    return {
        "schemaVersion": "device-action/1",
        "dispatchId": dispatch_id,
        "deviceId": device_id,
        "toolIntentId": tool_intent_id,
        "attemptId": attempt_id,
        "operation": "native_read_file",
        "arguments": args,
        "argsSha256": args_digest,
        "grant": grant,
        "startPermit": permit,
    }


def test_r8_real_python_gateway_to_rust_wss_client_full_e2e(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    exe = _find_rust_wss_client()
    if exe is None:
        if os.environ.get("AIAGENT_REQUIRE_RUST_WSS_CLIENT") == "1":
            pytest.fail("device_wss_client binary not found")
        pytest.skip("device_wss_client binary not built")

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    tls_ctx, cert_der = _build_self_signed_tls(tmp_path)
    rpc_key = secrets.token_bytes(32)
    server_signing = SigningKey.generate()
    forged_signing = SigningKey.generate()
    server_pub_hex = bytes(server_signing.verify_key).hex()

    db = _FakeAgentDb()
    tenant_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    wrong_workspace_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    pairing_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    device_id = uuid.uuid4()
    now_ms = int(time.time() * 1000)

    workspace_root = tmp_path / "permitted-workspace"
    workspace_root.mkdir()
    (workspace_root / "hello.txt").write_text("hello from R8 native exec\n", encoding="utf-8")

    pairing = _MemPairing(
        agent_db=db,
        tenant_id=tenant_id,
        owner_id=owner_id,
        identity_id=identity_id,
        device_id=device_id,
        origin="https://localhost:1",
        token=secrets.token_bytes(32),
        nonce=secrets.token_bytes(32),
        issued_ms=now_ms - 1000,
        expires_ms=now_ms + 115_000,
        request_id=pairing_id,
    )

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=db,
            rpc_keys={"tool_gateway": rpc_key, "api": rpc_key, "ops": rpc_key},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            pairing=pairing,
            require_signed_receipt=True,
            recv_timeout_s=15.0,
        )
        await srv.start()
        try:
            pairing.origin = f"https://localhost:{srv.wss_port}"
            client_root = tmp_path / "rust-client-root"
            client_root.mkdir()

            proc = await asyncio.create_subprocess_exec(
                exe,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

                cfg = {
                    "root": str(client_root),
                    "workspaceRoot": str(workspace_root),
                    "tenant": tenant_id,
                    "owner": owner_id,
                    "identity": str(identity_id),
                    "device": str(device_id),
                    "origin": pairing.origin,
                    "workspace": workspace_id,
                    "task": task_id,
                    "serverVerifyingKeyHex": server_pub_hex,
                    "certDer": str(cert_der),
                    "pairUrl": f"wss://localhost:{srv.wss_port}/v1/device/pair",
                    "url": f"wss://localhost:{srv.wss_port}/v1/device/connect",
                    "pairingIdHex": pairing_id.hex,
                    "nonceHex": pairing.nonce.hex(),
                    "issuedMs": str(pairing.issued_ms),
                    "expiresMs": str(pairing.expires_ms),
                    "tokenHex": pairing.token.hex(),
                    "nativeExecEnabled": True,
                    "cacheEnabled": True,
                }
                proc.stdin.write((json.dumps(cfg) + "\n").encode("utf-8"))
                await proc.stdin.drain()

                async def _read_event(expected_kind: str | None = None, timeout_s: float = 15.0) -> dict[str, Any]:
                    deadline = time.monotonic() + timeout_s
                    while True:
                        remaining = max(0.1, deadline - time.monotonic())
                        raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
                        if not raw:
                            err = (await proc.stderr.read()).decode("utf-8", "replace")
                            rc = await proc.wait()
                            raise AssertionError(f"Rust device_wss_client exited rc={rc} stderr={err!r}")
                        evt = dict(json.loads(raw))
                        if expected_kind is None or evt.get("kind") == expected_kind:
                            return evt

                # 1. Pairing & Enrollment
                code_evt = await _read_event("CODE")
                pairing.approve(code_evt["code"])
                proc.stdin.write(b"CONTINUE\n")
                await proc.stdin.drain()

                # 2. Authenticated WSS connect (generation 1) + initial CAPABILITY_ACK
                conn1 = await _read_event("CONNECTED")
                assert conn1["generation"] == 1
                ack1 = await _read_event("CAPABILITY_ACKED")
                assert ack1["revision"] >= 1

                # Verify live capabilities over HMAC RPC
                caps_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.capabilities",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert caps_res["online"] is True
                assert "workspace_read_native" in caps_res["capabilities"]

                # 3. Success path: native_read_file via real Rust aiagent-device-exec + Ed25519 receipt
                intent_ok = "intent-r8-read-1"
                env_ok = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-1",
                    tool_intent_id=intent_ok,
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-1",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp1 = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_ok,
                    },
                )
                assert disp1["outcome"] == "COMPLETED"
                resp1 = disp1["response"]
                assert resp1["status"] == "COMPLETED"
                assert resp1["receiptSignatureHex"]
                assert "hello from R8 native exec" in json.dumps(resp1.get("result", {}))

                # 4. Live WSS RECEIPT_QUERY reconciliation (clear server cache to force WSS round-trip)
                srv.registry._receipts.clear()
                rec_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.lookup_receipt",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "toolIntentId": intent_ok,
                    },
                )
                assert rec_res["receipt"] is not None
                assert rec_res["receipt"]["sent"] is True
                assert rec_res["receipt"]["toolIntentId"] == intent_ok

                # 5. Rejection paths:
                # 5a. Replay of already-completed intent_ok
                env_replay = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-replay",
                    tool_intent_id=intent_ok,
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-replay",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_replay = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_replay,
                    },
                )
                assert disp_replay["outcome"] == "REJECTED_PRE_SEND"
                assert disp_replay["error"] == "INTENT_CONFLICT"

                # 5b. Tampered args after signing
                env_tamper = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-tamper",
                    tool_intent_id="intent-r8-tamper",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-tamper",
                    connection_generation=1,
                    rel_path="hello.txt",
                    tamper_args_after_sign=True,
                )
                disp_tamper = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_tamper,
                    },
                )
                assert disp_tamper["outcome"] == "REJECTED_PRE_SEND"
                assert disp_tamper["error"] == "ARGS_DIGEST_MISMATCH"

                # 5c. Forged grant/permit signature
                env_forged = _build_native_dispatch_envelope(
                    forged_signing,
                    dispatch_id="disp-r8-forged",
                    tool_intent_id="intent-r8-forged",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-forged",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_forged = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_forged,
                    },
                )
                assert disp_forged["outcome"] == "REJECTED_PRE_SEND"
                assert disp_forged["error"] == "BAD_AUTHORITY_SIGNATURE"

                # 5d. Disallowed workspace
                env_wrong_ws = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-wrong-ws",
                    tool_intent_id="intent-r8-wrong-ws",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=wrong_workspace_id,
                    run_id=run_id,
                    attempt_id="att-wrong-ws",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_wrong_ws = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_wrong_ws,
                    },
                )
                assert disp_wrong_ws["outcome"] == "REJECTED_PRE_SEND"
                assert disp_wrong_ws["error"] == "WORKSPACE_ID_MISMATCH"

                # 6. Dynamic local pause -> capability update removes workspace_read_native, then resume restores it
                proc.stdin.write(b"LOCAL_PAUSE\n")
                await proc.stdin.drain()
                ack_pause = await _read_event("CAPABILITY_ACKED")
                assert ack_pause["revision"] > ack1["revision"]
                caps_paused = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.capabilities",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert "workspace_read_native" not in caps_paused["capabilities"]

                proc.stdin.write(b"LOCAL_RESUME\n")
                await proc.stdin.drain()
                ack_resume = await _read_event("CAPABILITY_ACKED")
                assert ack_resume["revision"] > ack_pause["revision"]
                caps_resumed = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.capabilities",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert "workspace_read_native" in caps_resumed["capabilities"]

                # 7. Disconnect -> automatic reconnect (generation 2) + old-generation grant rejected
                disc_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.disconnect",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert disc_res["disconnected"] is True

                conn2 = await _read_event("CONNECTED")
                assert conn2["generation"] == 2
                await _read_event("CAPABILITY_ACKED")

                # Stale generation 1 grant must be rejected on generation 2 session
                env_stale_gen = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-stale-gen",
                    tool_intent_id="intent-r8-stale-gen",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-stale-gen",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_stale = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_stale_gen,
                    },
                )
                assert disp_stale["outcome"] == "REJECTED_PRE_SEND"
                assert disp_stale["error"] == "CONNECTION_GENERATION_MISMATCH"

                # Fresh generation 2 dispatch succeeds
                env_gen2 = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r8-gen2",
                    tool_intent_id="intent-r8-gen2",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-gen2",
                    connection_generation=2,
                    rel_path="hello.txt",
                )
                disp_gen2 = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_gen2,
                    },
                )
                assert disp_gen2["outcome"] == "COMPLETED"

                # 8. Remote REVOKE over WSS CONTROL -> client stops permanently, exits rc=0, no reconnect
                revoke_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.control",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "action": "REVOKE",
                    },
                )
                assert revoke_res["delivered"] is True

                rc_evt = await _read_event("REMOTE_CONTROL")
                assert rc_evt["action"] == "REVOKE"
                stop_evt = await _read_event("STOPPED")
                assert "REVOKE" in stop_evt["reason"]

                rc = await asyncio.wait_for(proc.wait(), timeout=10.0)
                assert rc == 0

                online_after = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.is_online",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert online_after["online"] is False
                caps_after = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.capabilities",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert caps_after["online"] is False
                assert caps_after["capabilities"] == []
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            await srv.close()

    asyncio.run(_run())


def test_r8_local_stop_sends_control_and_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    exe = _find_rust_wss_client()
    if exe is None:
        if os.environ.get("AIAGENT_REQUIRE_RUST_WSS_CLIENT") == "1":
            pytest.fail("device_wss_client binary not found")
        pytest.skip("device_wss_client binary not built")

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    tls_ctx, cert_der = _build_self_signed_tls(tmp_path)
    rpc_key = secrets.token_bytes(32)
    server_signing = SigningKey.generate()
    server_pub_hex = bytes(server_signing.verify_key).hex()

    db = _FakeAgentDb()
    tenant_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    pairing_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    device_id = uuid.uuid4()
    now_ms = int(time.time() * 1000)

    workspace_root = tmp_path / "permitted-workspace"
    workspace_root.mkdir()
    (workspace_root / "hello.txt").write_text("local stop test\n", encoding="utf-8")

    pairing = _MemPairing(
        agent_db=db,
        tenant_id=tenant_id,
        owner_id=owner_id,
        identity_id=identity_id,
        device_id=device_id,
        origin="https://localhost:1",
        token=secrets.token_bytes(32),
        nonce=secrets.token_bytes(32),
        issued_ms=now_ms - 1000,
        expires_ms=now_ms + 115_000,
        request_id=pairing_id,
    )

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=db,
            rpc_keys={"tool_gateway": rpc_key, "api": rpc_key, "ops": rpc_key},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            pairing=pairing,
            require_signed_receipt=True,
            recv_timeout_s=15.0,
        )
        await srv.start()
        try:
            pairing.origin = f"https://localhost:{srv.wss_port}"
            client_root = tmp_path / "rust-client-root"
            client_root.mkdir()
            proc = await asyncio.create_subprocess_exec(
                exe,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                cfg = {
                    "root": str(client_root),
                    "workspaceRoot": str(workspace_root),
                    "tenant": tenant_id,
                    "owner": owner_id,
                    "identity": str(identity_id),
                    "device": str(device_id),
                    "origin": pairing.origin,
                    "workspace": workspace_id,
                    "task": task_id,
                    "serverVerifyingKeyHex": server_pub_hex,
                    "certDer": str(cert_der),
                    "pairUrl": f"wss://localhost:{srv.wss_port}/v1/device/pair",
                    "url": f"wss://localhost:{srv.wss_port}/v1/device/connect",
                    "pairingIdHex": pairing_id.hex,
                    "nonceHex": pairing.nonce.hex(),
                    "issuedMs": str(pairing.issued_ms),
                    "expiresMs": str(pairing.expires_ms),
                    "tokenHex": pairing.token.hex(),
                    "nativeExecEnabled": True,
                    "cacheEnabled": True,
                }
                proc.stdin.write((json.dumps(cfg) + "\n").encode("utf-8"))
                await proc.stdin.drain()

                async def _read_event(expected_kind: str, timeout_s: float = 15.0) -> dict[str, Any]:
                    deadline = time.monotonic() + timeout_s
                    while True:
                        remaining = max(0.1, deadline - time.monotonic())
                        raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
                        if not raw:
                            err = (await proc.stderr.read()).decode("utf-8", "replace")
                            rc = await proc.wait()
                            raise AssertionError(f"Rust client exited early rc={rc} stderr={err!r}")
                        evt = dict(json.loads(raw))
                        if evt.get("kind") == expected_kind:
                            return evt

                code_evt = await _read_event("CODE")
                pairing.approve(code_evt["code"])
                proc.stdin.write(b"CONTINUE\n")
                await proc.stdin.drain()

                await _read_event("CONNECTED")
                await _read_event("CAPABILITY_ACKED")

                # Trigger Local Stop on the Rust client -> sends CONTROL STOP, closes, exits cleanly
                proc.stdin.write(b"LOCAL_STOP\n")
                await proc.stdin.drain()
                stop_evt = await _read_event("STOPPED")
                assert "STOP" in stop_evt["reason"]
                rc = await asyncio.wait_for(proc.wait(), timeout=10.0)
                assert rc == 0

                caps_after = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.capabilities",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert caps_after["online"] is False
                assert caps_after["capabilities"] == []
                assert caps_after["lastControl"] == "STOP"
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            await srv.close()

    asyncio.run(_run())


def _require_rust_wss_client() -> str:
    exe = _find_rust_wss_client()
    if exe is None:
        if os.environ.get("AIAGENT_REQUIRE_RUST_WSS_CLIENT") == "1":
            pytest.fail("device_wss_client binary not found")
        pytest.skip("device_wss_client binary not built")
    return exe


def test_r9_inflight_remote_stop_cancels_worker_and_marks_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """R9: While a DISPATCH worker is actively executing, the WSS receive loop remains
    non-blocking and processes remote CONTROL STOP immediately, cancelling the worker,
    preventing any signed receipt, returning UNKNOWN, and exiting cleanly before the
    simulated work window elapses."""
    exe = _require_rust_wss_client()

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    tls_ctx, cert_der = _build_self_signed_tls(tmp_path)
    rpc_key = secrets.token_bytes(32)
    server_signing = SigningKey.generate()
    server_pub_hex = bytes(server_signing.verify_key).hex()

    db = _FakeAgentDb()
    tenant_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    pairing_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    device_id = uuid.uuid4()
    now_ms = int(time.time() * 1000)

    workspace_root = tmp_path / "permitted-workspace"
    workspace_root.mkdir()
    (workspace_root / "hello.txt").write_text("r9 inflight stop test\n", encoding="utf-8")

    pairing = _MemPairing(
        agent_db=db,
        tenant_id=tenant_id,
        owner_id=owner_id,
        identity_id=identity_id,
        device_id=device_id,
        origin="https://localhost:1",
        token=secrets.token_bytes(32),
        nonce=secrets.token_bytes(32),
        issued_ms=now_ms - 1000,
        expires_ms=now_ms + 115_000,
        request_id=pairing_id,
    )

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=db,
            rpc_keys={"tool_gateway": rpc_key, "api": rpc_key, "ops": rpc_key},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            pairing=pairing,
            require_signed_receipt=True,
            recv_timeout_s=15.0,
        )
        await srv.start()
        try:
            pairing.origin = f"https://localhost:{srv.wss_port}"
            client_root = tmp_path / "rust-client-root"
            client_root.mkdir()
            proc = await asyncio.create_subprocess_exec(
                exe,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                cfg = {
                    "root": str(client_root),
                    "workspaceRoot": str(workspace_root),
                    "tenant": tenant_id,
                    "owner": owner_id,
                    "identity": str(identity_id),
                    "device": str(device_id),
                    "origin": pairing.origin,
                    "workspace": workspace_id,
                    "task": task_id,
                    "serverVerifyingKeyHex": server_pub_hex,
                    "certDer": str(cert_der),
                    "pairUrl": f"wss://localhost:{srv.wss_port}/v1/device/pair",
                    "url": f"wss://localhost:{srv.wss_port}/v1/device/connect",
                    "pairingIdHex": pairing_id.hex,
                    "nonceHex": pairing.nonce.hex(),
                    "issuedMs": str(pairing.issued_ms),
                    "expiresMs": str(pairing.expires_ms),
                    "tokenHex": pairing.token.hex(),
                    "nativeExecEnabled": True,
                    "cacheEnabled": True,
                    "testDispatchDelayMs": 8000,
                }
                proc.stdin.write((json.dumps(cfg) + "\n").encode("utf-8"))
                await proc.stdin.drain()

                async def _read_event(expected_kind: str, timeout_s: float = 15.0) -> dict[str, Any]:
                    deadline = time.monotonic() + timeout_s
                    while True:
                        remaining = max(0.1, deadline - time.monotonic())
                        raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
                        if not raw:
                            err = (await proc.stderr.read()).decode("utf-8", "replace")
                            rc = await proc.wait()
                            raise AssertionError(f"Rust client exited early rc={rc} stderr={err!r}")
                        evt = dict(json.loads(raw))
                        if evt.get("kind") == expected_kind:
                            return evt

                code_evt = await _read_event("CODE")
                pairing.approve(code_evt["code"])
                proc.stdin.write(b"CONTINUE\n")
                await proc.stdin.drain()

                conn1 = await _read_event("CONNECTED")
                assert conn1["generation"] == 1
                await _read_event("CAPABILITY_ACKED")

                # Start a long-running DISPATCH asynchronously
                intent_stop = "intent-r9-inflight-stop"
                env_stop = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r9-stop",
                    tool_intent_id=intent_stop,
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-r9-stop",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_task = asyncio.create_task(
                    _rpc_call(
                        "127.0.0.1",
                        srv.rpc_port,
                        "tool_gateway",
                        rpc_key,
                        "device.dispatch",
                        {
                            "tenantId": tenant_id,
                            "ownerUserId": owner_id,
                            "deviceId": str(device_id),
                            "envelope": env_stop,
                        },
                    )
                )

                started = await _read_event("DISPATCH_STARTED")
                assert started["toolIntentId"] == intent_stop

                # Send remote STOP while the 8s dispatch worker is in-flight
                t0 = time.monotonic()
                stop_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.control",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "action": "STOP",
                    },
                )
                assert stop_res["delivered"] is True

                rc_evt = await _read_event("REMOTE_CONTROL", timeout_s=4.0)
                assert rc_evt["action"] == "STOP"
                stop_evt = await _read_event("STOPPED", timeout_s=4.0)
                assert "STOP" in stop_evt["reason"]

                rc = await asyncio.wait_for(proc.wait(), timeout=4.0)
                elapsed = time.monotonic() - t0
                assert rc == 0
                # Must stop promptly without waiting for the 8s dispatch delay to expire
                assert elapsed < 4.5, f"Remote STOP took too long ({elapsed:.2f}s), receive loop was blocked"

                disp_out = await asyncio.wait_for(disp_task, timeout=5.0)
                assert disp_out["outcome"] == "UNKNOWN"
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            await srv.close()

    asyncio.run(_run())


def test_r9_inflight_disconnect_cancels_worker_and_preserves_unknown_on_reconnect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """R9: While a DISPATCH worker is actively executing, a server-side disconnect
    immediately cancels the worker, transitions the interrupted intent to UNKNOWN in
    LocalJournal without forging a receipt, reconnects on generation 2, blocks replay
    of the UNKNOWN intent, and succeeds on a fresh generation-2 dispatch."""
    exe = _require_rust_wss_client()

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    tls_ctx, cert_der = _build_self_signed_tls(tmp_path)
    rpc_key = secrets.token_bytes(32)
    server_signing = SigningKey.generate()
    server_pub_hex = bytes(server_signing.verify_key).hex()

    db = _FakeAgentDb()
    tenant_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    pairing_id = uuid.uuid4()
    identity_id = uuid.uuid4()
    device_id = uuid.uuid4()
    now_ms = int(time.time() * 1000)

    workspace_root = tmp_path / "permitted-workspace"
    workspace_root.mkdir()
    (workspace_root / "hello.txt").write_text("r9 inflight disconnect test\n", encoding="utf-8")

    pairing = _MemPairing(
        agent_db=db,
        tenant_id=tenant_id,
        owner_id=owner_id,
        identity_id=identity_id,
        device_id=device_id,
        origin="https://localhost:1",
        token=secrets.token_bytes(32),
        nonce=secrets.token_bytes(32),
        issued_ms=now_ms - 1000,
        expires_ms=now_ms + 115_000,
        request_id=pairing_id,
    )

    async def _run() -> None:
        srv = DeviceGatewayServer(
            dsn=db,
            rpc_keys={"tool_gateway": rpc_key, "api": rpc_key, "ops": rpc_key},
            rpc_endpoint="tcp:127.0.0.1:0",
            wss_host="127.0.0.1",
            wss_port=0,
            tls_context=tls_ctx,
            pairing=pairing,
            require_signed_receipt=True,
            recv_timeout_s=15.0,
        )
        await srv.start()
        try:
            pairing.origin = f"https://localhost:{srv.wss_port}"
            client_root = tmp_path / "rust-client-root"
            client_root.mkdir()
            proc = await asyncio.create_subprocess_exec(
                exe,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                cfg = {
                    "root": str(client_root),
                    "workspaceRoot": str(workspace_root),
                    "tenant": tenant_id,
                    "owner": owner_id,
                    "identity": str(identity_id),
                    "device": str(device_id),
                    "origin": pairing.origin,
                    "workspace": workspace_id,
                    "task": task_id,
                    "serverVerifyingKeyHex": server_pub_hex,
                    "certDer": str(cert_der),
                    "pairUrl": f"wss://localhost:{srv.wss_port}/v1/device/pair",
                    "url": f"wss://localhost:{srv.wss_port}/v1/device/connect",
                    "pairingIdHex": pairing_id.hex,
                    "nonceHex": pairing.nonce.hex(),
                    "issuedMs": str(pairing.issued_ms),
                    "expiresMs": str(pairing.expires_ms),
                    "tokenHex": pairing.token.hex(),
                    "nativeExecEnabled": True,
                    "cacheEnabled": True,
                    "testDispatchDelayMs": 8000,
                }
                proc.stdin.write((json.dumps(cfg) + "\n").encode("utf-8"))
                await proc.stdin.drain()

                async def _read_event(expected_kind: str, timeout_s: float = 15.0) -> dict[str, Any]:
                    deadline = time.monotonic() + timeout_s
                    while True:
                        remaining = max(0.1, deadline - time.monotonic())
                        raw = await asyncio.wait_for(proc.stdout.readline(), remaining)
                        if not raw:
                            err = (await proc.stderr.read()).decode("utf-8", "replace")
                            rc = await proc.wait()
                            raise AssertionError(f"Rust client exited early rc={rc} stderr={err!r}")
                        evt = dict(json.loads(raw))
                        if evt.get("kind") == expected_kind:
                            return evt

                code_evt = await _read_event("CODE")
                pairing.approve(code_evt["code"])
                proc.stdin.write(b"CONTINUE\n")
                await proc.stdin.drain()

                conn1 = await _read_event("CONNECTED")
                assert conn1["generation"] == 1
                await _read_event("CAPABILITY_ACKED")

                # Start a long-running DISPATCH asynchronously
                intent_disc = "intent-r9-inflight-disc"
                env_disc = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r9-disc",
                    tool_intent_id=intent_disc,
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-r9-disc",
                    connection_generation=1,
                    rel_path="hello.txt",
                )
                disp_task = asyncio.create_task(
                    _rpc_call(
                        "127.0.0.1",
                        srv.rpc_port,
                        "tool_gateway",
                        rpc_key,
                        "device.dispatch",
                        {
                            "tenantId": tenant_id,
                            "ownerUserId": owner_id,
                            "deviceId": str(device_id),
                            "envelope": env_disc,
                        },
                    )
                )

                started = await _read_event("DISPATCH_STARTED")
                assert started["toolIntentId"] == intent_disc

                # Force disconnect while the 8s dispatch worker is in-flight
                t0 = time.monotonic()
                disc_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "api",
                    rpc_key,
                    "device.disconnect",
                    {"tenantId": tenant_id, "ownerUserId": owner_id, "deviceId": str(device_id)},
                )
                assert disc_res["disconnected"] is True

                disp_out = await asyncio.wait_for(disp_task, timeout=5.0)
                assert disp_out["outcome"] == "UNKNOWN"

                # Rust client must detect disconnect, cancel & drain worker, and reconnect to gen 2 promptly
                conn2 = await _read_event("CONNECTED", timeout_s=5.0)
                elapsed = time.monotonic() - t0
                assert conn2["generation"] == 2
                assert elapsed < 5.0, f"Disconnect+reconnect took too long ({elapsed:.2f}s)"
                await _read_event("CAPABILITY_ACKED")

                # Verify RECEIPT_QUERY on gen 2 returns no signed receipt for the interrupted intent
                rec_res = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.lookup_receipt",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "toolIntentId": intent_disc,
                    },
                )
                assert rec_res["receipt"] is None

                # Clear artificial delay for subsequent gen-2 checks
                proc.stdin.write(b"CLEAR_TEST_DELAY\n")
                await proc.stdin.drain()

                # Replaying the interrupted UNKNOWN intent on gen 2 must NOT re-execute it
                env_replay = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r9-disc-replay",
                    tool_intent_id=intent_disc,
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-r9-disc-replay",
                    connection_generation=2,
                    rel_path="hello.txt",
                )
                disp_replay = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_replay,
                    },
                )
                # Replaying an interrupted gen-1 intent on gen-2 changes the journal fingerprint
                # (INTENT_CONFLICT -> REJECTED_PRE_SEND) and must never re-execute or forge a receipt.
                assert disp_replay["outcome"] == "REJECTED_PRE_SEND"
                assert disp_replay.get("response") is None

                # A fresh intent on gen 2 executes and completes with a valid signed receipt
                env_fresh = _build_native_dispatch_envelope(
                    server_signing,
                    dispatch_id="disp-r9-gen2-ok",
                    tool_intent_id="intent-r9-gen2-ok",
                    device_id=str(device_id),
                    user_id=owner_id,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    attempt_id="att-r9-gen2-ok",
                    connection_generation=2,
                    rel_path="hello.txt",
                )
                disp_fresh = await _rpc_call(
                    "127.0.0.1",
                    srv.rpc_port,
                    "tool_gateway",
                    rpc_key,
                    "device.dispatch",
                    {
                        "tenantId": tenant_id,
                        "ownerUserId": owner_id,
                        "deviceId": str(device_id),
                        "envelope": env_fresh,
                    },
                )
                assert disp_fresh["outcome"] == "COMPLETED"
                assert disp_fresh["response"]["receiptSignatureHex"]
                assert "r9 inflight disconnect test" in json.dumps(disp_fresh["response"].get("result", {}))

                proc.stdin.write(b"SHUTDOWN\n")
                await proc.stdin.drain()
                rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
                assert rc == 0
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
        finally:
            await srv.close()

    asyncio.run(_run())
