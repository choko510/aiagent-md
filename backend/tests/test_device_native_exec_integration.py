"""Integration unit tests for Phase 5 & R5 typed read-only native workspace operations."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from aiagent_api.device_routes import ALLOWED_CAPABILITY_KINDS
from aiagent_core import control
from aiagent_core.control import Claim
from aiagent_domain import sha256_hex, uuid7
from aiagent_domain import tools as domain_tools
from aiagent_gateways.device_dispatch import (
    DEVICE_RECEIPT_DOMAIN,
    DeviceAuthoritySigner,
    DeviceDispatchError,
    DeviceOutcomeUnknown,
)
from aiagent_gateways.device_executor import (
    _CAPABILITY_BY_OP,
    _NATIVE_WORKSPACE_READONLY_OPS,
    DeviceExecutor,
    device_real_drivers_enabled,
)
from aiagent_gateways.executors import ExecutorFailed, ExecutorUnknown
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

EXPECTED_NATIVE_OPS = {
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


class _DummyTx:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def __enter__(self) -> _DummyTx:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, _sql: str, _params: tuple[object, ...]) -> _DummyTx:
        return self

    def fetchone(self) -> dict[str, object] | None:
        return self._row


class _DummyDb:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def tx(self, *, tenant: str) -> _DummyTx:
        assert tenant
        return _DummyTx(self._row)


class _DummyDispatcher:
    pass


def _sample_claim() -> Claim:
    return Claim(
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        task_id=uuid7(),
        run_id=uuid7(),
        lease_epoch=1,
        goal_revision=1,
        worker_ref="worker-test",
        restore_incarnation=0,
    )


def test_native_ops_registered_under_workspace_read_native_and_hide_upstream_details() -> None:
    assert "workspace_read_native" in ALLOWED_CAPABILITY_KINDS
    assert _NATIVE_WORKSPACE_READONLY_OPS == EXPECTED_NATIVE_OPS
    for op in EXPECTED_NATIVE_OPS:
        assert _CAPABILITY_BY_OP[op] == "workspace_read_native"

    spec = domain_tools.TOOLS["device_inspect_readonly"]
    enum_ops = set(spec.parameters["properties"]["operation"]["enum"])
    assert EXPECTED_NATIVE_OPS.issubset(enum_ops)
    assert "nativePayload" in spec.parameters["properties"]
    # LLM-facing tool surface must never expose upstream OSS names or implementation details.
    assert "fastsh" not in spec.description.lower()
    assert "fastsh" not in str(spec.parameters).lower()


def test_native_drivers_default_off_and_production_hard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", raising=False)
    allowed, reason = device_real_drivers_enabled(profile="development")
    assert not allowed
    assert reason == "DEVICE_REAL_DRIVERS_DISABLED"

    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    allowed_prod, reason_prod = device_real_drivers_enabled(profile="production")
    assert not allowed_prod
    assert reason_prod == "DEVICE_PRODUCTION_DISABLED"


def test_bind_request_requires_workspace_and_payload_and_hashes_payload() -> None:
    db = _DummyDb({"device_claim_epoch": 3, "paused": False, "emergency_stopped": False, "revoked": False})
    executor = DeviceExecutor(db, dispatcher=_DummyDispatcher())  # type: ignore[arg-type]
    claim = _sample_claim()
    dev_id = uuid7()

    with pytest.raises(ExecutorFailed, match="NATIVE_WORKSPACE_SCOPE_REQUIRED"):
        executor.bind_request(
            "device_inspect_readonly",
            {"deviceId": dev_id, "operation": "native_read_file", "workspaceId": "ws-1"},
            claim=claim,
        )

    with pytest.raises(ExecutorFailed, match="NATIVE_WORKSPACE_SCOPE_REQUIRED"):
        executor.bind_request(
            "device_inspect_readonly",
            {
                "deviceId": dev_id,
                "operation": "native_read_file",
                "nativePayload": {"op": "read_file", "path": "a.txt"},
            },
            claim=claim,
        )

    bound = executor.bind_request(
        "device_inspect_readonly",
        {
            "deviceId": dev_id,
            "operation": "native_read_file",
            "workspaceId": "ws-1",
            "nativePayload": {"op": "read_file", "path": "a.txt"},
        },
        claim=claim,
    )
    assert bound["workspaceId"] == "ws-1"
    assert bound["deviceClaimEpoch"] == 3
    assert len(bound["nativePayloadSha256"]) == 64


def test_validate_consent_scope_enforces_allowed_workspace_ids() -> None:
    db = _DummyDb(None)
    executor = DeviceExecutor(db, dispatcher=_DummyDispatcher())  # type: ignore[arg-type]

    for op in ("native_read_file", "native_search_text", "native_batch_readonly"):
        with pytest.raises(ExecutorFailed, match="WORKSPACE_NOT_PERMITTED"):
            executor._validate_consent_scope(op, {"workspaceId": "ws-evil"}, {"allowedWorkspaceIds": ["ws-good"]})

        with pytest.raises(ExecutorFailed, match="WORKSPACE_NOT_PERMITTED"):
            executor._validate_consent_scope(op, {"workspaceId": "ws-good"}, {})

        executor._validate_consent_scope(op, {"workspaceId": "ws-good"}, {"allowedWorkspaceIds": ["ws-good"]})


class _ProductPathTx:
    def __init__(self, db: _ProductPathDb) -> None:
        self._db = db
        self._row: dict[str, Any] | None = None

    def __enter__(self) -> _ProductPathTx:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...]) -> _ProductPathTx:
        s = sql.strip()
        if "FROM agent.tasks" in s:
            self._row = {"workspace_id": self._db.workspace_id}
        elif "FROM agent.device_identities" in s:
            self._row = dict(self._db.device_row)
        elif "FROM agent.device_consents" in s:
            self._row = {
                "granted": True,
                "target_scope_json": {"allowedWorkspaceIds": [self._db.workspace_id]},
                "revoked_at": None,
                "expires_at": None,
                "expired": False,
            }
        elif "SELECT status, receipt_ref FROM agent.device_dispatches" in s:
            key = (str(params[1]), str(params[2]))
            self._row = self._db.dispatches.get(key)
        elif s.startswith("INSERT INTO agent.device_dispatches"):
            dispatch_id = str(params[1])
            key = (str(params[5]), str(params[7]))
            row = {"id": dispatch_id, "status": "PERMITTED", "receipt_ref": None, "result_json": None}
            self._db.dispatches[key] = row
            self._db.dispatches_by_id[dispatch_id] = row
            self._row = None
        elif s.startswith("UPDATE agent.device_dispatches"):
            status, receipt_ref, result_json, _tenant_id, dispatch_id = params
            row = self._db.dispatches_by_id[str(dispatch_id)]
            row["status"] = str(status)
            row["receipt_ref"] = receipt_ref
            row["result_json"] = json.loads(str(result_json)) if result_json is not None else None
            self._row = None
        else:
            self._row = None
        return self

    def fetchone(self) -> dict[str, Any] | None:
        return self._row


class _ProductPathDb:
    def __init__(self, *, workspace_id: str, device_pubkey: bytes) -> None:
        self.workspace_id = workspace_id
        self.device_row: dict[str, Any] = {
            "device_claim_epoch": 5,
            "connection_generation": 2,
            "revocation_generation": 1,
            "paused": False,
            "emergency_stopped": False,
            "revoked": False,
            "online": True,
            "public_key": device_pubkey,
        }
        self.dispatches: dict[tuple[str, str], dict[str, Any]] = {}
        self.dispatches_by_id: dict[str, dict[str, Any]] = {}

    def tx(self, *, tenant: str) -> _ProductPathTx:
        assert tenant
        return _ProductPathTx(self)


class _RecordingDeviceDispatcher:
    def __init__(self, device_privkey: Ed25519PrivateKey, *, behavior: str = "ok") -> None:
        self._key = device_privkey
        self._behavior = behavior
        self.envelopes: list[dict[str, Any]] = []

    async def dispatch_to_device(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        device_id: str,
        envelope: dict[str, Any],
    ) -> dict[str, Any]:
        self.envelopes.append(envelope)
        if self._behavior == "local_stop":
            raise DeviceDispatchError("DEVICE_LOCAL_STOP")
        if self._behavior == "disconnect":
            raise DeviceOutcomeUnknown("DEVICE_DISCONNECTED_IN_FLIGHT")

        receipt_id = f"rcpt-{envelope['dispatchId']}"
        payload_obj = {
            "version": "1.0",
            "tenantId": tenant_id,
            "ownerUserId": owner_user_id,
            "deviceId": device_id,
            "toolIntentId": envelope["toolIntentId"],
            "dispatchId": envelope["dispatchId"],
            "status": "COMPLETED",
            "receipt": receipt_id,
            "operation": envelope["operation"],
            "argsSha256": envelope["argsSha256"],
        }
        payload_raw = json.dumps(payload_obj, sort_keys=True, separators=(",", ":"))
        sig_hex = self._key.sign(DEVICE_RECEIPT_DOMAIN + payload_raw.encode("utf-8")).hex()
        return {
            "receipt": receipt_id,
            "receiptPayload": payload_raw,
            "receiptSignatureHex": sig_hex,
            "result": {"ok": True, "operation": envelope["operation"]},
        }


def test_r5_product_path_native_read_and_batch_signed_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """R5 E2E: bind_request -> signed CLOUD_GRANT/START_PERMIT -> wire dispatch -> Ed25519 receipt verification."""
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setattr(control, "check_current", lambda _c, _claim: None)
    monkeypatch.setattr(control, "scope_active", lambda _c, _t, _u, _w: True)

    device_priv = Ed25519PrivateKey.generate()
    device_pub = device_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ws_id = uuid7()
    dev_id = uuid7()
    db = _ProductPathDb(workspace_id=ws_id, device_pubkey=device_pub)
    dispatcher = _RecordingDeviceDispatcher(device_priv, behavior="ok")
    executor = DeviceExecutor(
        db,  # type: ignore[arg-type]
        dispatcher=dispatcher,  # type: ignore[arg-type]
        signer=DeviceAuthoritySigner(),
    )
    claim = _sample_claim()

    for op, payload in (
        ("native_read_file", {"op": "read_file", "path": "src/main.rs"}),
        (
            "native_batch_readonly",
            {
                "items": [
                    {
                        "id": "i1",
                        "operation": {"op": "read_file", "path": "src/main.rs"},
                        "after": [],
                    }
                ],
                "maxConcurrency": 2,
                "failFast": False,
            },
        ),
    ):
        args: dict[str, Any] = {
            "deviceId": dev_id,
            "operation": op,
            "workspaceId": ws_id,
            "nativePayload": payload,
        }
        bound = executor.bind_request("device_inspect_readonly", args, claim=claim)
        effect_key = f"{claim.tenant_id}:{uuid7()}"
        executor.context[effect_key] = {
            "tenant_id": claim.tenant_id,
            "owner_user_id": claim.owner_user_id,
            "task_id": claim.task_id,
            "run_id": claim.run_id,
            "lease_epoch": claim.lease_epoch,
            "goal_revision": claim.goal_revision,
            "worker_ref": claim.worker_ref,
            "restore_incarnation": claim.restore_incarnation,
            "intent_id": uuid7(),
            "attempt_id": uuid7(),
            "bound_form": bound,
        }
        out = asyncio.run(executor.execute(effect_key, args, permit=None))
        assert out["operation"] == op
        assert out["untrustedDeviceData"] is True
        assert out["result"]["ok"] is True

        env = dispatcher.envelopes[-1]
        assert env["schemaVersion"] == "device-action/1"
        assert env["operation"] == op
        assert env["argsSha256"] == sha256_hex(args)
        assert env["arguments"] == args
        assert env["grant"] and env["startPermit"]

        persisted = db.dispatches_by_id[env["dispatchId"]]
        assert persisted["status"] == "COMPLETED"
        assert persisted["result_json"]["signatureVerified"] is True


def test_r5_product_path_mid_execution_local_stop_and_disconnect_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 E2E: mid-execution Local Stop marks FAILED; mid-execution disconnect preserves UNKNOWN."""
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setattr(control, "check_current", lambda _c, _claim: None)
    monkeypatch.setattr(control, "scope_active", lambda _c, _t, _u, _w: True)

    device_priv = Ed25519PrivateKey.generate()
    device_pub = device_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ws_id = uuid7()
    dev_id = uuid7()
    claim = _sample_claim()
    args: dict[str, Any] = {
        "deviceId": dev_id,
        "operation": "native_read_file",
        "workspaceId": ws_id,
        "nativePayload": {"op": "read_file", "path": "a.txt"},
    }

    for behavior, expected_exc, expected_status in (
        ("local_stop", ExecutorFailed, "FAILED"),
        ("disconnect", ExecutorUnknown, "UNKNOWN"),
    ):
        db = _ProductPathDb(workspace_id=ws_id, device_pubkey=device_pub)
        dispatcher = _RecordingDeviceDispatcher(device_priv, behavior=behavior)
        executor = DeviceExecutor(
            db,  # type: ignore[arg-type]
            dispatcher=dispatcher,  # type: ignore[arg-type]
            signer=DeviceAuthoritySigner(),
        )
        bound = executor.bind_request("device_inspect_readonly", args, claim=claim)
        effect_key = f"{claim.tenant_id}:{uuid7()}"
        executor.context[effect_key] = {
            "tenant_id": claim.tenant_id,
            "owner_user_id": claim.owner_user_id,
            "task_id": claim.task_id,
            "run_id": claim.run_id,
            "lease_epoch": claim.lease_epoch,
            "goal_revision": claim.goal_revision,
            "worker_ref": claim.worker_ref,
            "restore_incarnation": claim.restore_incarnation,
            "intent_id": uuid7(),
            "attempt_id": uuid7(),
            "bound_form": bound,
        }
        with pytest.raises(expected_exc):
            asyncio.run(executor.execute(effect_key, args, permit=None))
        env = dispatcher.envelopes[-1]
        assert db.dispatches_by_id[env["dispatchId"]]["status"] == expected_status


def test_r5_product_path_rejects_unsigned_receipt_when_rpc_dispatcher_requires_sig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 E2E: RpcDeviceDispatcher enforces signed device receipts and fails closed on missing key."""
    from aiagent_gateways.device_dispatch import RpcDeviceDispatcher

    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setattr(control, "check_current", lambda _c, _claim: None)
    monkeypatch.setattr(control, "scope_active", lambda _c, _t, _u, _w: True)

    ws_id = uuid7()
    dev_id = uuid7()
    db = _ProductPathDb(workspace_id=ws_id, device_pubkey=b"")
    rpc = RpcDeviceDispatcher(endpoint="http://127.0.0.1:9", rpc_key=b"0" * 32)
    executor = DeviceExecutor(
        db,  # type: ignore[arg-type]
        dispatcher=rpc,
        signer=DeviceAuthoritySigner(),
    )
    claim = _sample_claim()
    args: dict[str, Any] = {
        "deviceId": dev_id,
        "operation": "native_read_file",
        "workspaceId": ws_id,
        "nativePayload": {"op": "read_file", "path": "src/main.rs"},
    }
    bound = executor.bind_request("device_inspect_readonly", args, claim=claim)
    effect_key = f"{claim.tenant_id}:{uuid7()}"
    executor.context[effect_key] = {
        "tenant_id": claim.tenant_id,
        "owner_user_id": claim.owner_user_id,
        "task_id": claim.task_id,
        "run_id": claim.run_id,
        "lease_epoch": claim.lease_epoch,
        "goal_revision": claim.goal_revision,
        "worker_ref": claim.worker_ref,
        "restore_incarnation": claim.restore_incarnation,
        "intent_id": uuid7(),
        "attempt_id": uuid7(),
        "bound_form": bound,
    }
    with pytest.raises(ExecutorFailed, match="DEVICE_RECEIPT_KEY_MISSING"):
        asyncio.run(executor.execute(effect_key, args, permit=None))


def test_r7_full_product_path_hmac_rpc_signed_dispatch_replay_auth_stop_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """R7-3 E2E: real HMAC-authenticated TCP RpcServer <-> RpcDeviceDispatcher <-> DeviceExecutor
    with real Ed25519 CLOUD_GRANT/START_PERMIT verification, Ed25519 receipt verification,
    duplicate execution prevention, authorization denial, Local Stop, and Disconnect."""
    import secrets
    import socket

    from aiagent_core.rpc import Endpoint, RpcServer
    from aiagent_gateways.device_dispatch import (
        DRIVER_AUTHORITY_DOMAIN,
        RpcDeviceDispatcher,
    )

    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setattr(control, "check_current", lambda _c, _claim: None)
    monkeypatch.setattr(control, "scope_active", lambda _c, _t, _u, _w: True)

    ws_dir = tmp_path / "ws_r7"
    ws_dir.mkdir()
    (ws_dir / "hello.txt").write_text("hello-from-r7-product-e2e\n", encoding="utf-8")

    rpc_key = secrets.token_bytes(32)
    signer = DeviceAuthoritySigner()
    server_verify_key = signer.public_key()

    device_priv = Ed25519PrivateKey.generate()
    device_pub = device_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ws_id = uuid7()
    dev_id = uuid7()
    db = _ProductPathDb(workspace_id=ws_id, device_pubkey=device_pub)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])

    mode_box = {"mode": "ok"}
    dispatch_calls: list[dict[str, Any]] = []

    async def _handle_device_dispatch(_caller: str, body: dict[str, Any]) -> dict[str, Any]:
        env = body["envelope"]
        dispatch_calls.append(env)

        # Verify real Ed25519 signatures on BOTH CLOUD_GRANT and START_PERMIT
        for key_name, expected_kind in (("grant", "CLOUD_GRANT"), ("startPermit", "START_PERMIT")):
            signed = env[key_name]
            payload_str = signed["payload"]
            sig_bytes = bytes.fromhex(signed["signatureHex"])
            server_verify_key.verify(sig_bytes, DRIVER_AUTHORITY_DOMAIN + payload_str.encode("utf-8"))
            parsed_env = json.loads(payload_str)
            assert parsed_env["kind"] == expected_kind
            assert parsed_env["operation"] == env["operation"]
            assert parsed_env["argsDigest"] == env["argsSha256"]

        if mode_box["mode"] == "local_stop":
            return {"outcome": "REJECTED_PRE_SEND", "error": "DEVICE_LOCAL_STOP"}
        if mode_box["mode"] == "disconnect":
            return {"outcome": "UNKNOWN", "error": "DEVICE_DISCONNECTED_IN_FLIGHT"}

        # Execute bounded read against real workspace file
        args = env["arguments"]
        if env["operation"] == "native_read_file":
            rel = str(args["nativePayload"]["path"])
            content = (ws_dir / rel).read_text(encoding="utf-8")
            result_obj: dict[str, Any] = {"ok": True, "operation": "native_read_file", "content": content}
        else:
            item_rel = str(args["nativePayload"]["items"][0]["operation"]["path"])
            content = (ws_dir / item_rel).read_text(encoding="utf-8")
            result_obj = {"ok": True, "operation": "native_batch_readonly", "succeeded": 1, "content": content}

        receipt_id = f"devrec:{env['dispatchId']}"
        payload_obj = {
            "version": "1.0",
            "tenantId": body["tenantId"],
            "ownerUserId": body["ownerUserId"],
            "deviceId": body["deviceId"],
            "toolIntentId": env["toolIntentId"],
            "dispatchId": env["dispatchId"],
            "status": "COMPLETED",
            "receipt": receipt_id,
            "operation": env["operation"],
            "argsSha256": env["argsSha256"],
        }
        payload_raw = json.dumps(payload_obj, sort_keys=True, separators=(",", ":"))
        receipt_sig_buf = bytearray(device_priv.sign(DEVICE_RECEIPT_DOMAIN + payload_raw.encode("utf-8")))
        if mode_box["mode"] == "forged_receipt":
            receipt_sig_buf[0] ^= 0xFF
        sig_hex = bytes(receipt_sig_buf).hex()
        return {
            "outcome": "COMPLETED",
            "response": {
                "status": "COMPLETED",
                "receipt": receipt_id,
                "receiptPayload": payload_raw,
                "receiptSignatureHex": sig_hex,
                "result": result_obj,
            },
        }

    async def _run_e2e() -> None:
        srv = RpcServer(
            name="device-gateway-r7-e2e",
            endpoint=Endpoint(f"tcp:127.0.0.1:{port}"),
            keys={"tool_gateway": rpc_key},
        )
        srv.register("device.dispatch", _handle_device_dispatch, {"tool_gateway"})
        await srv.start()
        try:
            dispatcher = RpcDeviceDispatcher(f"tcp:127.0.0.1:{port}", rpc_key, caller="tool_gateway")
            executor = DeviceExecutor(
                db,  # type: ignore[arg-type]
                dispatcher=dispatcher,
                signer=signer,
            )
            claim = _sample_claim()

            def _prep(
                op: str,
                payload: dict[str, Any],
                *,
                workspace: str | None = None,
                intent_id: str | None = None,
                attempt_id: str | None = None,
            ) -> tuple[str, dict[str, Any]]:
                args: dict[str, Any] = {
                    "deviceId": dev_id,
                    "operation": op,
                    "workspaceId": workspace or ws_id,
                    "nativePayload": payload,
                }
                bound = executor.bind_request("device_inspect_readonly", args, claim=claim)
                effect_key = f"{claim.tenant_id}:{uuid7()}"
                executor.context[effect_key] = {
                    "tenant_id": claim.tenant_id,
                    "owner_user_id": claim.owner_user_id,
                    "task_id": claim.task_id,
                    "run_id": claim.run_id,
                    "lease_epoch": claim.lease_epoch,
                    "goal_revision": claim.goal_revision,
                    "worker_ref": claim.worker_ref,
                    "restore_incarnation": claim.restore_incarnation,
                    "intent_id": intent_id or uuid7(),
                    "attempt_id": attempt_id or uuid7(),
                    "bound_form": bound,
                }
                return effect_key, args

            # 1. Success path: native_read_file over real HMAC RPC + signed Ed25519 grant/permit/receipt
            intent_read = uuid7()
            attempt_read = uuid7()
            ek_read, args_read = _prep(
                "native_read_file",
                {"op": "read_file", "path": "hello.txt"},
                intent_id=intent_read,
                attempt_id=attempt_read,
            )
            out_read = await executor.execute(ek_read, args_read, permit=None)
            assert out_read["operation"] == "native_read_file"
            assert out_read["result"]["content"] == "hello-from-r7-product-e2e\n"
            assert len(dispatch_calls) == 1

            # 2. Duplicate execution prevention: replaying the same (intent_id, attempt_id) is rejected pre-dispatch
            ek_dup, args_dup = _prep(
                "native_read_file",
                {"op": "read_file", "path": "hello.txt"},
                intent_id=intent_read,
                attempt_id=attempt_read,
            )
            with pytest.raises(ExecutorFailed, match="DISPATCH_REPLAY_REJECTED"):
                await executor.execute(ek_dup, args_dup, permit=None)
            assert len(dispatch_calls) == 1, "duplicate dispatch must not re-dispatch to device"

            # 3. Success path: native_batch_readonly over real HMAC RPC
            ek_batch, args_batch = _prep(
                "native_batch_readonly",
                {
                    "items": [{"id": "b1", "operation": {"op": "read_file", "path": "hello.txt"}, "after": []}],
                    "maxConcurrency": 2,
                    "failFast": False,
                },
            )
            out_batch = await executor.execute(ek_batch, args_batch, permit=None)
            assert out_batch["operation"] == "native_batch_readonly"
            assert out_batch["result"]["succeeded"] == 1
            assert len(dispatch_calls) == 2

            # 4. Authorization denial: disallowed workspace fails closed BEFORE RPC dispatch
            ek_bad_ws, args_bad_ws = _prep(
                "native_read_file",
                {"op": "read_file", "path": "hello.txt"},
                workspace="ws-unauthorized",
            )
            with pytest.raises(ExecutorFailed, match="WORKSPACE_NOT_PERMITTED"):
                await executor.execute(ek_bad_ws, args_bad_ws, permit=None)
            assert len(dispatch_calls) == 2

            # 5. In-flight Local Stop: rejected pre-send -> ExecutorFailed + FAILED status
            mode_box["mode"] = "local_stop"
            ek_stop, args_stop = _prep("native_read_file", {"op": "read_file", "path": "hello.txt"})
            with pytest.raises(ExecutorFailed, match="DEVICE_LOCAL_STOP"):
                await executor.execute(ek_stop, args_stop, permit=None)
            assert db.dispatches_by_id[dispatch_calls[-1]["dispatchId"]]["status"] == "FAILED"

            # 6. In-flight Disconnect: fail-closed ExecutorUnknown + UNKNOWN status
            mode_box["mode"] = "disconnect"
            ek_disc, args_disc = _prep("native_read_file", {"op": "read_file", "path": "hello.txt"})
            with pytest.raises(ExecutorUnknown, match="DEVICE_DISCONNECTED_IN_FLIGHT"):
                await executor.execute(ek_disc, args_disc, permit=None)
            assert db.dispatches_by_id[dispatch_calls[-1]["dispatchId"]]["status"] == "UNKNOWN"

            # 6b. Forged Ed25519 device receipt signature rejected fail-closed (never COMPLETED)
            mode_box["mode"] = "forged_receipt"
            ek_forge, args_forge = _prep("native_read_file", {"op": "read_file", "path": "hello.txt"})
            with pytest.raises((ExecutorFailed, ExecutorUnknown)):
                await executor.execute(ek_forge, args_forge, permit=None)
            assert db.dispatches_by_id[dispatch_calls[-1]["dispatchId"]]["status"] != "COMPLETED"

            # 6c. Wrong RPC HMAC key rejected by live RpcServer before handler executes
            mode_box["mode"] = "ok"
            bad_dispatcher = RpcDeviceDispatcher(
                f"tcp:127.0.0.1:{port}",
                b"wrong-hmac-key-00000000000000000",
                caller="tool_gateway",
            )
            bad_executor = DeviceExecutor(
                db,  # type: ignore[arg-type]
                dispatcher=bad_dispatcher,
                signer=signer,
            )
            ek_bad_hmac, args_bad_hmac = _prep("native_read_file", {"op": "read_file", "path": "hello.txt"})
            bad_executor.context[ek_bad_hmac] = executor.context[ek_bad_hmac]
            calls_before_bad_hmac = len(dispatch_calls)
            with pytest.raises((ExecutorFailed, ExecutorUnknown)):
                await bad_executor.execute(ek_bad_hmac, args_bad_hmac, permit=None)
            assert len(dispatch_calls) == calls_before_bad_hmac, "invalid HMAC must be rejected before handler"

            # 7. Revoked device rejected fail-closed BEFORE RPC dispatch
            count_before_revoke = len(dispatch_calls)
            db.device_row["revoked"] = True
            with pytest.raises(ExecutorFailed):
                _prep("native_read_file", {"op": "read_file", "path": "hello.txt"})
            assert len(dispatch_calls) == count_before_revoke
        finally:
            await srv.close()

    asyncio.run(_run_e2e())
