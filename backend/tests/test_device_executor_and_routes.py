"""Unit tests for AI-03 local device executor, Ed25519 grant/permit signing, and /v1/devices routes."""

from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_api.device_routes import build_device_router
from aiagent_core import config
from aiagent_core.commands import Scope
from aiagent_core.step4_gate import capability_snapshot
from aiagent_domain import tools as domain_tools
from aiagent_domain import uuid7
from aiagent_gateways.device_dispatch import (
    DRIVER_AUTHORITY_DOMAIN,
    ActiveDeviceRegistry,
    DeviceAuthoritySigner,
    DeviceDispatchError,
    DeviceOutcomeUnknown,
    build_signed_grant_and_permit,
)
from aiagent_gateways.device_executor import DeviceExecutor, device_real_drivers_enabled
from aiagent_gateways.executors import ExecutorFailed, ExecutorUnknown
from aiagent_gateways.executors import from_env as executors_from_env
from fastapi import FastAPI
from fastapi.testclient import TestClient

TENANT_A = "01940000-0000-7000-8000-0000000000a1"
TENANT_B = "01940000-0000-7000-8000-0000000000b2"
OWNER_A = "01940000-0000-7000-8000-000000000011"
OWNER_B = "01940000-0000-7000-8000-000000000022"
WORKSPACE_A = "01940000-0000-7000-8000-000000000031"
WORKSPACE_B = "01940000-0000-7000-8000-000000000032"


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeDeviceDb:
    """In-memory tenant/owner-scoped mock matching PostgreSQL SQL in DeviceExecutor and device_routes."""

    def __init__(self) -> None:
        self.pairings: dict[str, dict[str, Any]] = {}
        self.devices: dict[str, dict[str, Any]] = {}
        self.consents: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.dispatches: list[dict[str, Any]] = []
        self.tasks: dict[str, dict[str, Any]] = {}
        self.active_tenant: str | None = None

    @contextmanager
    def tx(self, *, tenant: str | None = None) -> Any:
        conn = _FakeConn(self, tenant)
        yield conn


class _FakeConn:
    def __init__(self, db: _FakeDeviceDb, tenant: str | None) -> None:
        self._db = db
        self._tenant = tenant

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeResult:
        q = " ".join(sql.split())
        now = datetime.now(tz=UTC)

        if "FROM agent.tasks" in q and "SELECT workspace_id" in q:
            tid, task_id, uid = params
            row = self._db.tasks.get(str(task_id))
            if row and row["tenant_id"] == str(tid) and row["owner_user_id"] == str(uid):
                return _FakeResult([row])
            return _FakeResult([])

        if "INSERT INTO agent.device_pairing_requests" in q:
            (
                tid,
                pid,
                uid,
                wid,
                ident_id,
                dev_id,
                dname,
                origin,
                tok_dig,
                nonce,
                expires_at,
            ) = params
            self._db.pairings[str(pid)] = {
                "tenant_id": str(tid),
                "id": str(pid),
                "owner_user_id": str(uid),
                "workspace_id": str(wid),
                "identity_id": str(ident_id),
                "device_id": str(dev_id),
                "display_name": dname,
                "origin": origin,
                "token_digest": tok_dig,
                "nonce": nonce,
                "verification_code_digest": None,
                "public_key": None,
                "binding_digest": None,
                "state": "WAITING_DEVICE",
                "failures": 0,
                "expires_at": expires_at,
            }
            return _FakeResult([])

        if "FROM agent.device_pairing_requests" in q and q.startswith("SELECT"):
            tid, uid, wid, pid = params
            row = self._db.pairings.get(str(pid))
            if (
                row
                and row["tenant_id"] == str(tid)
                and row["owner_user_id"] == str(uid)
                and row["workspace_id"] == str(wid)
            ):
                out = dict(row)
                out["expired"] = row["expires_at"] <= now
                return _FakeResult([out])
            return _FakeResult([])

        if "UPDATE agent.device_pairing_requests SET public_key=%s" in q:
            pub, bind, cdig, tid, pid = params
            row = self._db.pairings[str(pid)]
            if row["tenant_id"] == str(tid):
                row["public_key"] = pub
                row["binding_digest"] = bind
                row["verification_code_digest"] = cdig
                row["state"] = "WAITING_APPROVAL"
            return _FakeResult([])

        if "UPDATE agent.device_pairing_requests SET failures=%s" in q:
            fails, state, tid, pid = params
            row = self._db.pairings[str(pid)]
            if row["tenant_id"] == str(tid):
                row["failures"] = fails
                row["state"] = state
            return _FakeResult([])

        if "UPDATE agent.device_pairing_requests SET state='CONSUMED'" in q:
            tid, pid = params
            row = self._db.pairings[str(pid)]
            if row["tenant_id"] == str(tid):
                row["state"] = "CONSUMED"
                row["consumed_at"] = now
            return _FakeResult([])

        if "INSERT INTO agent.device_identities" in q:
            tid, ident_id, uid, wid, dev_id, dname, origin, pub, bind = params
            key = f"{tid}:{uid}:{dev_id}"
            existing = self._db.devices.get(key)
            epoch = (int(existing["device_claim_epoch"]) + 1) if existing else 1
            self._db.devices[key] = {
                "tenant_id": str(tid),
                "id": str(ident_id),
                "owner_user_id": str(uid),
                "workspace_id": str(wid),
                "device_id": str(dev_id),
                "display_name": dname,
                "origin": origin,
                "public_key": pub,
                "binding_digest": bind,
                "device_claim_epoch": epoch,
                "connection_generation": 1,
                "revocation_generation": 0,
                "online": True,
                "paused": False,
                "emergency_stopped": False,
                "revoked": False,
                "last_seen_at": now,
                "updated_at": now,
                "created_at": now,
            }
            return _FakeResult([])

        if "FROM agent.device_identities" in q and q.startswith("SELECT"):
            if len(params) == 3 and "workspace_id=%s" not in q:
                tid, uid, dev_id = params
                row = self._db.devices.get(f"{tid}:{uid}:{dev_id}")
                return _FakeResult([dict(row)]) if row else _FakeResult([])
            if len(params) == 3 and "workspace_id=%s" in q:
                tid, uid, wid = params
                rows = [
                    dict(d)
                    for d in self._db.devices.values()
                    if d["tenant_id"] == str(tid) and d["owner_user_id"] == str(uid) and d["workspace_id"] == str(wid)
                ]
                return _FakeResult(rows)
            if len(params) == 4:
                tid, uid, wid, dev_id = params
                row = self._db.devices.get(f"{tid}:{uid}:{dev_id}")
                if row and row["workspace_id"] == str(wid):
                    return _FakeResult([dict(row)])
                return _FakeResult([])

        if "INSERT INTO agent.device_consents" in q:
            tid, _cid, uid, wid, dev_id, cap, scope_s, granted, exp, rev_at = params
            ckey = (str(tid), str(uid), str(dev_id), str(cap))
            prev = self._db.consents.get(ckey)
            ver = (int(prev["consent_version"]) + 1) if prev else 1
            self._db.consents[ckey] = {
                "tenant_id": str(tid),
                "owner_user_id": str(uid),
                "workspace_id": str(wid),
                "device_id": str(dev_id),
                "capability_kind": str(cap),
                "target_scope_json": json.loads(scope_s),
                "granted": bool(granted),
                "consent_version": ver,
                "expires_at": exp,
                "revoked_at": rev_at,
                "updated_at": now,
            }
            return _FakeResult([])

        if "FROM agent.device_consents" in q and q.startswith("SELECT"):
            if len(params) == 4:
                tid, uid, dev_id, cap = params
                row = self._db.consents.get((str(tid), str(uid), str(dev_id), str(cap)))
                if row is None:
                    return _FakeResult([])
                out = dict(row)
                out["expired"] = row["expires_at"] is not None and row["expires_at"] <= now
                return _FakeResult([out])
            tid, uid, dev_id = params
            rows = [
                dict(v)
                for (t, u, d, _c), v in self._db.consents.items()
                if t == str(tid) and u == str(uid) and d == str(dev_id)
            ]
            return _FakeResult(rows)

        if "UPDATE agent.device_identities" in q:
            if "SET emergency_stopped=true" in q:
                revoke, tid, uid, dev_id = params
                dev = self._db.devices[f"{tid}:{uid}:{dev_id}"]
                dev["emergency_stopped"] = True
                dev["paused"] = True
                dev["revoked"] = bool(dev["revoked"] or revoke)
                dev["revocation_generation"] += 1
                dev["device_claim_epoch"] += 1
                dev["updated_at"] = now
            elif "SET paused=true" in q:
                tid, uid, dev_id = params
                dev = self._db.devices[f"{tid}:{uid}:{dev_id}"]
                dev["paused"] = True
                dev["device_claim_epoch"] += 1
                dev["updated_at"] = now
            elif "SET paused=false" in q:
                tid, uid, dev_id = params
                dev = self._db.devices[f"{tid}:{uid}:{dev_id}"]
                dev["paused"] = False
                dev["device_claim_epoch"] += 1
                dev["updated_at"] = now
            elif "SET device_claim_epoch=device_claim_epoch + 1" in q:
                tid, uid, dev_id = params
                dev = self._db.devices[f"{tid}:{uid}:{dev_id}"]
                dev["device_claim_epoch"] += 1
                dev["revocation_generation"] += 1
                dev["updated_at"] = now
            return _FakeResult([])

        if "UPDATE agent.device_consents SET granted=false" in q:
            tid, uid, dev_id = params
            for (t, u, d, _c), row in self._db.consents.items():
                if t == str(tid) and u == str(uid) and d == str(dev_id) and row["granted"]:
                    row["granted"] = False
                    row["revoked_at"] = now
                    row["updated_at"] = now
            return _FakeResult([])

        if "INSERT INTO agent.device_dispatches" in q:
            (
                tid,
                did,
                uid,
                wid,
                dev_id,
                intent_id,
                run_id,
                att_id,
                claim_ep,
                lease_ep,
                op,
                fp,
                asha,
                pnonce,
                win_id,
                win_gen,
                exp,
            ) = params
            self._db.dispatches.append(
                {
                    "tenant_id": str(tid),
                    "id": str(did),
                    "owner_user_id": str(uid),
                    "workspace_id": str(wid),
                    "device_id": str(dev_id),
                    "tool_intent_id": str(intent_id),
                    "run_id": str(run_id),
                    "attempt_id": str(att_id),
                    "device_claim_epoch": claim_ep,
                    "lease_epoch": lease_ep,
                    "operation": op,
                    "target_fingerprint": fp,
                    "args_sha256": asha,
                    "permit_nonce": pnonce,
                    "window_identity": win_id,
                    "window_generation": win_gen,
                    "status": "PERMITTED",
                    "receipt_ref": None,
                    "result_json": None,
                    "expires_at": exp,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            return _FakeResult([])

        if "FROM agent.device_dispatches" in q and q.startswith("SELECT"):
            if "tool_intent_id=%s AND attempt_id=%s" in q:
                tid, iid, aid = params
                rows = [
                    dict(d)
                    for d in self._db.dispatches
                    if d["tenant_id"] == str(tid) and d["tool_intent_id"] == str(iid) and d["attempt_id"] == str(aid)
                ]
                return _FakeResult(rows)
            if "WHERE tenant_id=%s AND tool_intent_id=%s" in q:
                tid, iid = params
                rows = [
                    dict(d)
                    for d in self._db.dispatches
                    if d["tenant_id"] == str(tid) and d["tool_intent_id"] == str(iid)
                ]
                return _FakeResult(list(reversed(rows))[:1])
            tid, uid, dev_id = params
            rows = [
                dict(d)
                for d in self._db.dispatches
                if d["tenant_id"] == str(tid) and d["owner_user_id"] == str(uid) and d["device_id"] == str(dev_id)
            ]
            return _FakeResult(list(reversed(rows)))

        if "UPDATE agent.device_dispatches" in q:
            if "SET status=%s, receipt_ref=%s" in q:
                st, rref, rjson, tid, did = params
                for d in self._db.dispatches:
                    if d["tenant_id"] == str(tid) and d["id"] == str(did):
                        d["status"] = st
                        d["receipt_ref"] = rref
                        d["result_json"] = json.loads(rjson) if rjson else None
                        d["updated_at"] = now
            elif "status='PERMITTED'" in q:
                tid, uid, dev_id = params
                for d in self._db.dispatches:
                    if (
                        d["tenant_id"] == str(tid)
                        and d["owner_user_id"] == str(uid)
                        and d["device_id"] == str(dev_id)
                        and d["status"] == "PERMITTED"
                    ):
                        d["status"] = "REVOKED"
                        d["updated_at"] = now
            elif "status='DISPATCHED'" in q:
                tid, uid, dev_id = params
                for d in self._db.dispatches:
                    if (
                        d["tenant_id"] == str(tid)
                        and d["owner_user_id"] == str(uid)
                        and d["device_id"] == str(dev_id)
                        and d["status"] == "DISPATCHED"
                    ):
                        d["status"] = "UNKNOWN"
                        d["updated_at"] = now
            return _FakeResult([])

        raise AssertionError(f"unexpected SQL in fake DB: {q}")


def test_tool_registry_and_flags_default_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    for var in (
        "AIAGENT_DEVICE_REAL_DRIVERS_ENABLED",
        "AIAGENT_DEVICE_GATEWAY_ATTESTED",
        "AIAGENT_PROFILE",
        "AIAGENT_ISOLATION_ATTESTATION_FILE",
    ):
        monkeypatch.delenv(var, raising=False)

    assert "device_inspect_readonly" in domain_tools.TOOLS
    assert "device_action" in domain_tools.TOOLS
    assert domain_tools.TOOLS["device_inspect_readonly"].risk_class == "read"
    assert domain_tools.TOOLS["device_inspect_readonly"].approval_required is False
    assert domain_tools.TOOLS["device_action"].risk_class == "external_irreversible"
    assert domain_tools.TOOLS["device_action"].approval_required is True
    assert "device_inspect_readonly" not in domain_tools.PROFILE_TOOLS["default"]
    assert "device_action" not in domain_tools.PROFILE_TOOLS["default"]
    assert "device_inspect_readonly" not in domain_tools.PROFILE_TOOLS["development"]
    assert "device_action" not in domain_tools.PROFILE_TOOLS["development"]
    snap = {str(item["component"]): item for item in capability_snapshot()}
    assert snap["device"]["integrationState"] == "INTEGRATION_PENDING"

    assert device_real_drivers_enabled() == (False, "DEVICE_REAL_DRIVERS_DISABLED")
    assert "device" not in executors_from_env(db=None, sentinel=None)

    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_PRODUCTION_DISABLED")

    att_file = tmp_path / "att.json"
    att_file.write_text(json.dumps({k: True for k in config.REQUIRED_ATTESTATION}), encoding="utf-8")
    monkeypatch.setenv("AIAGENT_ISOLATION_ATTESTATION_FILE", str(att_file))
    monkeypatch.setenv("AIAGENT_DEVICE_GATEWAY_ATTESTED", "1")
    assert device_real_drivers_enabled(profile="production") == (False, "DEVICE_PRODUCTION_DISABLED")
    assert device_real_drivers_enabled(profile="development") == (True, "ok")
    assert "device" not in executors_from_env(db=object(), sentinel=None)  # type: ignore[arg-type]


def test_ed25519_grant_permit_signing_and_registry() -> None:
    signer = DeviceAuthoritySigner()
    dev_id = uuid7()
    intent_id = uuid7()
    grant_env, permit_env, nonce = build_signed_grant_and_permit(
        signer,
        device_id=dev_id,
        user_id=OWNER_A,
        tenant_id=TENANT_A,
        workspace_id=WORKSPACE_A,
        run_id=uuid7(),
        attempt_id=uuid7(),
        tool_intent_id=intent_id,
        operation="desktop_input",
        window_identity="notepad.exe",
        window_generation="42",
        args_digest="a" * 64,
        device_claim_epoch=1,
        lease_epoch=2,
        goal_revision=3,
        restore_incarnation=0,
        connection_generation=1,
        now_ms=1_700_000_000_000,
    )
    assert len(nonce) == 64
    grant_payload = json.loads(grant_env["payload"])
    permit_payload = json.loads(permit_env["payload"])
    assert grant_payload["kind"] == "CLOUD_GRANT"
    assert grant_payload["permitNonce"] is None
    assert permit_payload["kind"] == "START_PERMIT"
    assert permit_payload["permitNonce"] == nonce
    signer.public_key().verify(
        bytes.fromhex(permit_env["signatureHex"]),
        DRIVER_AUTHORITY_DOMAIN + permit_env["payload"].encode("utf-8"),
    )
    with pytest.raises(ValueError, match="TTL"):
        build_signed_grant_and_permit(
            signer,
            device_id=dev_id,
            user_id=OWNER_A,
            tenant_id=TENANT_A,
            workspace_id=WORKSPACE_A,
            run_id="r",
            attempt_id="a",
            tool_intent_id="i",
            operation="desktop_input",
            window_identity="w",
            window_generation="1",
            args_digest="a" * 64,
            device_claim_epoch=1,
            lease_epoch=1,
            goal_revision=1,
            restore_incarnation=0,
            connection_generation=1,
            grant_ttl_ms=5_000,
            permit_ttl_ms=10_000,
        )

    reg = ActiveDeviceRegistry()
    with pytest.raises(DeviceDispatchError, match="DEVICE_OFFLINE"):
        asyncio.run(reg.dispatch_to_device(tenant_id=TENANT_A, owner_user_id=OWNER_A, device_id=dev_id, envelope={}))

    class _TimeoutChan:
        async def send_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
            del payload
            raise TimeoutError("timed out after send")

        async def query_receipt(self, tool_intent_id: str) -> dict[str, Any] | None:
            del tool_intent_id
            return None

    asyncio.run(reg.register(TENANT_A, OWNER_A, dev_id, _TimeoutChan()))
    with pytest.raises(DeviceOutcomeUnknown, match="DEVICE_DISPATCH_TIMEOUT"):
        asyncio.run(reg.dispatch_to_device(tenant_id=TENANT_A, owner_user_id=OWNER_A, device_id=dev_id, envelope={}))


def test_device_executor_fencing_replay_expiry_stop_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setattr("aiagent_gateways.device_executor.control.check_current", lambda _c, _cl: None)
    monkeypatch.setattr("aiagent_gateways.device_executor.control.scope_active", lambda *_a: True)

    db = _FakeDeviceDb()
    dev_id = uuid7()
    task_id = uuid7()
    run_id = uuid7()
    db.tasks[task_id] = {"tenant_id": TENANT_A, "owner_user_id": OWNER_A, "workspace_id": WORKSPACE_A}
    db.devices[f"{TENANT_A}:{OWNER_A}:{dev_id}"] = {
        "tenant_id": TENANT_A,
        "id": uuid7(),
        "owner_user_id": OWNER_A,
        "workspace_id": WORKSPACE_A,
        "device_id": dev_id,
        "display_name": "Desk",
        "origin": "https://localhost",
        "device_claim_epoch": 1,
        "connection_generation": 1,
        "revocation_generation": 0,
        "online": True,
        "paused": False,
        "emergency_stopped": False,
        "revoked": False,
        "last_seen_at": datetime.now(tz=UTC),
        "updated_at": datetime.now(tz=UTC),
        "created_at": datetime.now(tz=UTC),
    }
    db.consents[(TENANT_A, OWNER_A, dev_id, "desktop_input")] = {
        "tenant_id": TENANT_A,
        "owner_user_id": OWNER_A,
        "workspace_id": WORKSPACE_A,
        "device_id": dev_id,
        "capability_kind": "desktop_input",
        "target_scope_json": {"allowedWindowIdentities": ["notepad.exe"], "allowedWindowGenerations": ["7"]},
        "granted": True,
        "consent_version": 1,
        "expires_at": datetime.now(tz=UTC) + timedelta(minutes=10),
        "revoked_at": None,
        "updated_at": datetime.now(tz=UTC),
    }

    class _StubChan:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.sent_envelopes: list[dict[str, Any]] = []

        async def send_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.sent_envelopes.append(payload)
            if self.mode == "reject":
                return {"status": "REJECTED_PRE_SEND", "error": "WINDOW_GENERATION_STALE"}
            if self.mode == "drop":
                raise ConnectionResetError("socket vanished post-send")
            return {"status": "COMPLETED", "receipt": "devrec-001", "result": {"ok": True}}

        async def query_receipt(self, tool_intent_id: str) -> dict[str, Any] | None:
            return {"sent": True, "receipt": f"rec-{tool_intent_id[:8]}"} if self.mode == "reconcile" else None

    reg = ActiveDeviceRegistry()
    chan = _StubChan("ok")
    asyncio.run(reg.register(TENANT_A, OWNER_A, dev_id, chan))
    ex = DeviceExecutor(db, dispatcher=reg)  # type: ignore[arg-type]

    intent1 = uuid7()
    att1 = uuid7()
    base_ctx = {
        "tenant_id": TENANT_A,
        "owner_user_id": OWNER_A,
        "task_id": task_id,
        "run_id": run_id,
        "intent_id": intent1,
        "attempt_id": att1,
        "goal_revision": 1,
        "lease_epoch": 1,
        "worker_ref": "w1",
        "restore_incarnation": 0,
    }
    good_args = {
        "deviceId": dev_id,
        "operation": "desktop_input",
        "windowIdentity": "notepad.exe",
        "windowGeneration": "7",
        "text": "hello",
    }

    # 1. Missing window binding fails bind_request
    with pytest.raises(ExecutorFailed, match="WINDOW_BINDING_REQUIRED"):
        ex.bind_request(
            "device_action",
            {"deviceId": dev_id, "operation": "desktop_input"},
            claim=type("C", (), {"tenant_id": TENANT_A, "owner_user_id": OWNER_A})(),
        )  # type: ignore[arg-type]

    # 2. Window mismatch denied without dispatching
    ex.context[f"{TENANT_A}:{intent1}"] = base_ctx
    with pytest.raises(ExecutorFailed, match="WINDOW_IDENTITY_MISMATCH"):
        asyncio.run(ex.execute(f"{TENANT_A}:{intent1}", {**good_args, "windowGeneration": "999"}, None))
    assert len(chan.sent_envelopes) == 0

    # 3. Expired permit denied without dispatching
    with pytest.raises(ExecutorFailed, match="EXPIRED_PERMIT"):
        asyncio.run(ex.execute(f"{TENANT_A}:{intent1}", {**good_args, "expiresAtMs": 1000}, None))
    assert len(chan.sent_envelopes) == 0

    # 4. Valid dispatch succeeds and stores signed CLOUD_GRANT + START_PERMIT
    res = asyncio.run(ex.execute(f"{TENANT_A}:{intent1}", good_args, None))
    assert res["receipt"] == "devrec-001"
    assert len(chan.sent_envelopes) == 1

    # 5. Replay on same (intent_id, attempt_id) rejected pre-dispatch
    with pytest.raises(ExecutorFailed, match="DISPATCH_REPLAY_REJECTED"):
        asyncio.run(ex.execute(f"{TENANT_A}:{intent1}", good_args, None))
    assert len(chan.sent_envelopes) == 1

    # 6. Post-send disconnect raises ExecutorUnknown and preserves UNKNOWN (no retry!)
    intent2 = uuid7()
    chan_drop = _StubChan("drop")
    asyncio.run(reg.register(TENANT_A, OWNER_A, dev_id, chan_drop))
    ex.context[f"{TENANT_A}:{intent2}"] = {**base_ctx, "intent_id": intent2}
    with pytest.raises(ExecutorUnknown, match="DEVICE_DISPATCH_LOST"):
        asyncio.run(ex.execute(f"{TENANT_A}:{intent2}", good_args, None))
    assert asyncio.run(ex.query(f"{TENANT_A}:{intent2}")) is None

    # 7. Reconciliation succeeds only when positive receipt exists
    chan_rec = _StubChan("reconcile")
    asyncio.run(reg.register(TENANT_A, OWNER_A, dev_id, chan_rec))
    reconciled = asyncio.run(ex.query(f"{TENANT_A}:{intent2}"))
    assert reconciled is not None and reconciled["sent"] is True

    # 8. Emergency-stopped device rejects execution before dispatch
    db.devices[f"{TENANT_A}:{OWNER_A}:{dev_id}"]["emergency_stopped"] = True
    intent3 = uuid7()
    ex.context[f"{TENANT_A}:{intent3}"] = {**base_ctx, "intent_id": intent3}
    with pytest.raises(ExecutorFailed, match="DEVICE_EMERGENCY_STOPPED"):
        asyncio.run(ex.execute(f"{TENANT_A}:{intent3}", good_args, None))


def test_device_routes_lifecycle_and_cross_owner_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    db = _FakeDeviceDb()
    current_scope = {"s": Scope(TENANT_A, OWNER_A, WORKSPACE_A)}

    app = FastAPI()
    app.include_router(build_device_router(lambda: db, lambda: current_scope["s"]))
    client = TestClient(app)

    cap = client.get("/v1/devices/capabilities")
    assert cap.status_code == 200
    assert cap.json()["enabled"] is False
    assert cap.json()["realDriversWired"] is False
    assert cap.json()["mode"] == "foundation_disabled"
    assert cap.json()["productionReady"] is False

    # Pair start -> attach -> bad code rejection -> valid code approval
    r_start = client.post("/v1/devices/pair/start", json={"displayName": "WinLaptop", "origin": "https://localhost"})
    assert r_start.status_code == 200
    pair_data = r_start.json()
    pid = pair_data["pairingId"]
    dev_id = pair_data["deviceId"]

    r_attach = client.post(
        "/v1/devices/pair/attach",
        json={
            "pairingId": pid,
            "pairingTokenHex": pair_data["pairingTokenHex"],
            "publicKeyHex": secrets.token_hex(32),
            "bindingDigestHex": secrets.token_hex(32),
        },
    )
    assert r_attach.status_code == 200
    code = r_attach.json()["verificationCode"]

    r_bad = client.post("/v1/devices/pair/approve", json={"pairingId": pid, "verificationCode": "000000"})
    assert r_bad.status_code == 403

    r_ok = client.post("/v1/devices/pair/approve", json={"pairingId": pid, "verificationCode": code})
    assert r_ok.status_code == 200
    assert r_ok.json()["state"] == "CONSUMED"

    # Reject unknown fields (extra="forbid")
    assert client.post("/v1/devices/pair/start", json={"displayName": "X", "extra": 1}).status_code == 422

    # Grant consent & check owner detail
    r_consent = client.post(
        f"/v1/devices/{dev_id}/consents",
        json={
            "capabilityKind": "desktop_capture_roi",
            "granted": True,
            "targetScope": {"allowedWindowIdentities": ["notepad.exe"]},
            "ttlSeconds": 600,
        },
    )
    assert r_consent.status_code == 200
    assert r_consent.json()["consent"]["granted"] is True

    # Add one DISPATCHED row to verify emergency-stop turns it to UNKNOWN
    db.dispatches.append(
        {
            "tenant_id": TENANT_A,
            "id": uuid7(),
            "owner_user_id": OWNER_A,
            "workspace_id": WORKSPACE_A,
            "device_id": dev_id,
            "tool_intent_id": uuid7(),
            "run_id": uuid7(),
            "attempt_id": uuid7(),
            "device_claim_epoch": 1,
            "lease_epoch": 1,
            "operation": "desktop_input",
            "target_fingerprint": "a" * 64,
            "args_sha256": "b" * 64,
            "permit_nonce": "c" * 64,
            "window_identity": "notepad.exe",
            "window_generation": "1",
            "status": "DISPATCHED",
            "receipt_ref": None,
            "result_json": None,
            "expires_at": datetime.now(tz=UTC) + timedelta(seconds=30),
            "created_at": datetime.now(tz=UTC),
            "updated_at": datetime.now(tz=UTC),
        }
    )

    # Cross-owner / cross-tenant access fails closed with 404
    current_scope["s"] = Scope(TENANT_A, OWNER_B, WORKSPACE_A)
    assert client.get(f"/v1/devices/{dev_id}").status_code == 404
    assert client.post(f"/v1/devices/{dev_id}/emergency-stop").status_code == 404
    current_scope["s"] = Scope(TENANT_B, OWNER_A, WORKSPACE_B)
    assert client.get(f"/v1/devices/{dev_id}").status_code == 404

    # Original owner executes emergency-stop -> revokes consent & marks DISPATCHED -> UNKNOWN
    current_scope["s"] = Scope(TENANT_A, OWNER_A, WORKSPACE_A)
    r_stop = client.post(f"/v1/devices/{dev_id}/emergency-stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["device"]["emergencyStopped"] is True
    assert client.post(f"/v1/devices/{dev_id}/resume").status_code == 409

    detail = client.get(f"/v1/devices/{dev_id}").json()
    assert detail["unknownCount"] == 1
    assert detail["consents"][0]["granted"] is False


def test_ldc02_registry_binds_exact_dispatch_id_and_rejects_mismatched_receipt() -> None:
    reg = ActiveDeviceRegistry()
    dev_id = uuid7()
    intent_id = uuid7()
    dispatch_id = uuid7()

    class _StrictChan:
        def __init__(self, reply: dict[str, Any]) -> None:
            self.reply = reply

        async def send_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
            del payload
            return dict(self.reply)

        async def query_receipt(self, tool_intent_id: str) -> dict[str, Any] | None:
            del tool_intent_id
            return None

    asyncio.run(
        reg.register(
            TENANT_A,
            OWNER_A,
            dev_id,
            _StrictChan({"status": "COMPLETED", "receipt": "rc-exact", "dispatchId": dispatch_id}),
        )
    )
    asyncio.run(
        reg.dispatch_to_device(
            tenant_id=TENANT_A,
            owner_user_id=OWNER_A,
            device_id=dev_id,
            envelope={"toolIntentId": intent_id, "dispatchId": dispatch_id},
        )
    )
    stored = asyncio.run(reg.lookup_receipt(TENANT_A, OWNER_A, dev_id, intent_id))
    assert stored is not None and stored["dispatchId"] == dispatch_id

    asyncio.run(
        reg.register(
            TENANT_A,
            OWNER_A,
            dev_id,
            _StrictChan({"status": "COMPLETED", "receipt": "rc-bad", "dispatchId": uuid7()}),
        )
    )
    with pytest.raises(DeviceOutcomeUnknown, match="DEVICE_RECEIPT_MISMATCH"):
        asyncio.run(
            reg.dispatch_to_device(
                tenant_id=TENANT_A,
                owner_user_id=OWNER_A,
                device_id=dev_id,
                envelope={"toolIntentId": uuid7(), "dispatchId": dispatch_id},
            )
        )


def test_r2_02_unwired_device_executor_and_factory_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiagent_core.control import Claim

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    db = _FakeDeviceDb()

    # Normal factory does not register device while real WSS drivers remain unwired.
    assert "device" not in executors_from_env(db=db, sentinel=None)  # type: ignore[arg-type]

    # Directly constructed DeviceExecutor without an injected dispatcher fails closed.
    unwired = DeviceExecutor(db)  # type: ignore[arg-type]
    assert unwired.dispatcher_wired is False
    claim = Claim(
        tenant_id=TENANT_A,
        owner_user_id=OWNER_A,
        task_id=uuid7(),
        run_id=uuid7(),
        lease_epoch=1,
        goal_revision=1,
        worker_ref="w-unwired",
        restore_incarnation=1,
    )
    args = {"deviceId": uuid7(), "operation": "desktop_enumerate_windows"}
    with pytest.raises(ExecutorFailed, match="DEVICE_REAL_DRIVERS_UNWIRED"):
        unwired.bind_request("device_inspect_readonly", args, claim=claim)
    with pytest.raises(ExecutorFailed, match="DEVICE_REAL_DRIVERS_UNWIRED"):
        asyncio.run(unwired.execute(f"{TENANT_A}:{uuid7()}", args, None))

    # Capabilities API exposes honest enabled=False with DEVICE_REAL_DRIVERS_UNWIRED while allowing management.
    app = FastAPI()
    app.include_router(build_device_router(lambda: db, lambda: Scope(TENANT_A, OWNER_A, WORKSPACE_A)))
    client = TestClient(app)
    cap = client.get("/v1/devices/capabilities")
    assert cap.status_code == 200
    body = cap.json()
    assert body["enabled"] is False
    assert body["reason"] == "DEVICE_REAL_DRIVERS_UNWIRED"
    assert body["realDriversFlagEnabled"] is True
    assert body["realDriversWired"] is False
    assert body["managementAvailable"] is True
    assert body["mode"] == "foundation_disabled"
