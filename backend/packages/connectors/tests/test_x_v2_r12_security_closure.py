"""R12 Security Closure Tests (X-P02, X-P03, X-P08).

Verifies:
- X-P03: Trusted admin XPermissionAuthority (written_permission_attested=True without
  XPermissionRecord -> 0 egress; expired/revoked/write-disallowed/purpose-mismatched -> blocked;
  non-admin rejected; PostgresXPermissionStore + verify_tenant_admin SQL contract).
- X-P02: PostgresBrowserHandoffBridge bound to agent.browser_sessions (AEAD AAD encryption,
  immediate storage wipe/close, cross-owner handoff blocked, expired/replayed handoff blocked).
- X-P08: PostgresXCredentialBrokerAdapter & production vault key guard (missing production vault
  key -> fail-closed; cross-restart persistence; cross-tenant credential blocked; revoked lease
  blocked & ciphertext wiped; CAS rotation + stale credential version blocked; zero secret leakage).
"""

from __future__ import annotations

import logging
import os
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.store import InMemoryConnectorStore
from aiagent_connectors.x_v2.auth_lifecycle import (
    XAccountLifecycleManager,
    extract_x_session_cookies_from_storage_state,
)
from aiagent_connectors.x_v2.browser_handoff_bridge import (
    PostgresBrowserHandoffBridge,
    encrypt_browser_storage_state,
)
from aiagent_connectors.x_v2.contracts import (
    XConnectionState,
    XConnectionStatus,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XProviderId,
)
from aiagent_connectors.x_v2.permission_authority import (
    InMemoryXPermissionStore,
    PostgresXPermissionStore,
    XPermissionAuthority,
    verify_tenant_admin,
)
from aiagent_connectors.x_v2.pg_credential_store import (
    PostgresXCredentialBrokerAdapter,
    require_production_vault_crypto,
)
from aiagent_connectors.x_v2.port import XProviderPort
from aiagent_core import config as core_config
from aiagent_core.logging import JsonFormatter, redact


class _MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _CountingVerifyProvider:
    """Minimal XProviderPort stub counting verify_session egress calls."""

    def __init__(
        self,
        provider_id: XProviderId = "twifork",
        account_id: str = "acct_9001",
        username: str = "researcher_x",
    ) -> None:
        self._provider_id: XProviderId = provider_id
        self._account_id = account_id
        self._username = username
        self.verify_calls: int = 0

    @property
    def provider_id(self) -> XProviderId:
        return self._provider_id

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        self.verify_calls += 1
        state = (
            XConnectionState.CONNECTED_READ_WRITE if ctx.write_scope_granted else XConnectionState.CONNECTED_READ_ONLY
        )
        return XConnectionStatus(
            provider_id=self._provider_id,
            state=state,
            connected_account_id=self._account_id,
            connected_username=self._username,
            read_enabled=True,
            write_enabled=ctx.write_scope_granted,
        )


def _sample_storage_state(auth_val: str, csrf_val: str) -> dict[str, Any]:
    return {
        "cookies": [
            {"name": "auth_token", "value": auth_val, "domain": ".x.com"},
            {"name": "ct0", "value": csrf_val, "domain": ".x.com"},
            {"name": "unrelated", "value": "ignore_me", "domain": ".example.com"},
        ]
    }


class _FakeCursor:
    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self._row = row

    def fetchone(self) -> dict[str, Any] | None:
        return self._row


class _FakeBrowserDB:
    """In-memory fake DB implementing the exact `agent.browser_sessions` SQL contract."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.handoff_rows: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    def add_session(self, *, session_id: str, tenant_id: str, owner_id: str, task_id: str) -> None:
        self.sessions[session_id] = {
            "id": session_id,
            "tenant_id": tenant_id,
            "owner_user_id": owner_id,
            "task_id": task_id,
            "state": "OPEN",
            "mode": "AGENT",
            "closed_at": None,
            "storage_state_nonce": None,
            "storage_state_ciphertext": None,
            "storage_state_key_id": None,
            "storage_state_sha256": None,
        }

    @contextmanager
    def tx(self, *, tenant: str) -> Any:
        del tenant
        yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        self.calls.append(sql)
        if "FROM agent.browser_sessions" in sql and "storage_state_nonce" not in sql:
            sid = str(params[0])
            row = self.sessions.get(sid)
            if row is None or row["closed_at"] is not None:
                return _FakeCursor(None)
            return _FakeCursor(dict(row))
        if "agent.browser_session_takeover_start" in sql:
            tid, sid, uid, _reason = params
            row = self.sessions.get(str(sid))
            if row is None or row["tenant_id"] != tid or row["owner_user_id"] != uid or row["closed_at"] is not None:
                return _FakeCursor(None)
            row["state"] = "HUMAN_TAKEOVER"
            row["mode"] = "HUMAN"
            return _FakeCursor(
                {"generation": 2, "goal_revision": 1, "lease_epoch": 1, "state": "HUMAN_TAKEOVER", "mode": "HUMAN"}
            )
        if "agent.browser_session_takeover_set_storage" in sql:
            tid, sid, uid, nonce, ciphertext, key_id, sha_hex, _url = params
            row = self.sessions.get(str(sid))
            if row is None or row["tenant_id"] != tid or row["owner_user_id"] != uid:
                return _FakeCursor({"ok": False})
            row["storage_state_nonce"] = bytes(nonce)
            row["storage_state_ciphertext"] = bytes(ciphertext)
            row["storage_state_key_id"] = str(key_id)
            row["storage_state_sha256"] = str(sha_hex)
            return _FakeCursor({"ok": True})
        if "storage_state_nonce" in sql and "FROM agent.browser_sessions" in sql:
            tid, uid, sid = params
            row = self.sessions.get(str(sid))
            if row is None or row["tenant_id"] != tid or row["owner_user_id"] != uid or row["closed_at"] is not None:
                return _FakeCursor(None)
            return _FakeCursor(dict(row))
        if "agent.browser_session_takeover_complete" in sql:
            tid, sid, uid = params
            row = self.sessions.get(str(sid))
            if row is None or row["tenant_id"] != tid or row["owner_user_id"] != uid:
                return _FakeCursor(None)
            row["state"] = "OPEN"
            row["mode"] = "AGENT"
            return _FakeCursor(
                {"generation": 3, "goal_revision": 1, "lease_epoch": 1, "state": "OPEN", "mode": "AGENT"}
            )
        if "agent.browser_session_takeover_abort" in sql:
            tid, sid, uid = params
            row = self.sessions.get(str(sid))
            if row is None or row["tenant_id"] != tid or row["owner_user_id"] != uid:
                return _FakeCursor({"ok": False})
            row["state"] = "CLOSED"
            row["closed_at"] = "2026-12-10T12:00:01Z"
            # Simulates DB trigger `browser_session_wipe_closed`
            row["storage_state_nonce"] = None
            row["storage_state_ciphertext"] = None
            row["storage_state_key_id"] = None
            row["storage_state_sha256"] = None
            return _FakeCursor({"ok": True})
        if "INSERT INTO agent.connector_connections" in sql:
            tid, _rid, uid, ws, prov, scopes = params
            self.handoff_rows[(str(tid), str(uid), str(ws), str(prov))] = {
                "granted_scopes": list(scopes),
                "status": "active",
                "enabled": True,
                "revoked_at": None,
            }
            return _FakeCursor({"ok": True})
        if "FROM agent.connector_connections" in sql and "SELECT status, enabled, revoked_at, granted_scopes" in sql:
            tid, uid, ws, prov = params
            hrow = self.handoff_rows.get((str(tid), str(uid), str(ws), str(prov)))
            return _FakeCursor(dict(hrow) if hrow is not None else None)
        if "FROM agent.connector_connections" in sql and "WHERE tenant_id=%s AND provider_id=%s" in sql:
            tid, prov = params
            for (rtid, ruid, rws, rprov), hrow in self.handoff_rows.items():
                if rtid == str(tid) and rprov == str(prov):
                    return _FakeCursor(
                        {
                            "id": "cc_fake_1",
                            "tenant_id": rtid,
                            "owner_user_id": ruid,
                            "workspace_id": rws,
                            "granted_scopes": list(hrow["granted_scopes"]),
                            "status": hrow["status"],
                        }
                    )
            return _FakeCursor(None)
        if "UPDATE agent.connector_connections" in sql:
            if "status='revoked'" in sql:
                # finalize or abort
                if len(params) == 5:
                    scopes, tid, uid, ws, prov = params
                    key = (str(tid), str(uid), str(ws), str(prov))
                    hrow = self.handoff_rows.get(key)
                    if (
                        hrow is None
                        or hrow["status"] != "active"
                        or hrow["enabled"] is not True
                        or hrow["revoked_at"] is not None
                    ):
                        return _FakeCursor(None)
                    hrow["granted_scopes"] = list(scopes)
                    hrow["status"] = "revoked"
                    hrow["enabled"] = False
                    hrow["revoked_at"] = "now"
                    return _FakeCursor({"granted_scopes": list(hrow["granted_scopes"])})
                elif len(params) == 4:
                    tid, uid, ws, prov = params
                    hrow = self.handoff_rows.get((str(tid), str(uid), str(ws), str(prov)))
                    if hrow is not None:
                        hrow["status"] = "revoked"
                        hrow["enabled"] = False
                        hrow["revoked_at"] = "now"
                    return _FakeCursor({"ok": True})
            elif "SET status=%s, enabled=false" in sql and len(params) == 4:
                new_status, scopes, tid, _row_id = params
                for (rtid, _ruid, _rws, _rprov), hrow in self.handoff_rows.items():
                    if rtid == str(tid):
                        hrow["status"] = str(new_status)
                        hrow["enabled"] = False
                        hrow["granted_scopes"] = list(scopes)
                        if new_status == "revoked":
                            hrow["revoked_at"] = "now"
                        return _FakeCursor({"granted_scopes": list(hrow["granted_scopes"])})
                return _FakeCursor(None)
            elif len(params) == 3:
                scopes, tid, _row_id = params
                for (rtid, _ruid, _rws, _rprov), hrow in self.handoff_rows.items():
                    if rtid == str(tid):
                        hrow["granted_scopes"] = list(scopes)
                        return _FakeCursor({"granted_scopes": list(hrow["granted_scopes"])})
                return _FakeCursor(None)
            elif len(params) == 5:
                scopes, tid, uid, ws, prov = params
                hrow = self.handoff_rows.get((str(tid), str(uid), str(ws), str(prov)))
                if (
                    hrow is None
                    or hrow["status"] != "active"
                    or hrow["enabled"] is not True
                    or hrow["revoked_at"] is not None
                ):
                    return _FakeCursor(None)
                hrow["granted_scopes"] = list(scopes)
                return _FakeCursor({"granted_scopes": list(hrow["granted_scopes"])})
        raise AssertionError(f"Unexpected SQL: {sql}")


class _FakePermissionDB:
    """In-memory fake DB verifying `agent.connector_manifests` and `agent.tenant_memberships` SQL."""

    def __init__(self, admins: set[tuple[str, str]]) -> None:
        self.admins = admins
        self.rows: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.queries: list[str] = []

    @contextmanager
    def tx(self, *, tenant: str) -> Any:
        del tenant
        yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        self.queries.append(sql)
        if "FROM agent.tenant_memberships" in sql:
            tid, uid = str(params[0]), str(params[1])
            return _FakeCursor({"?column?": 1} if (tid, uid) in self.admins else None)
        if "INSERT INTO agent.connector_manifests" in sql:
            (
                tenant_id,
                perm_id,
                owner_id,
                workspace_id,
                provider_id,
                version,
                digest,
                manifest_jsonb,
                stage,
                activation_rev,
                rev_epoch,
                tos_approved,
                expires_at,
                reviewed_by,
                reviewed_at,
            ) = params
            key = (str(tenant_id), str(owner_id), str(workspace_id), str(provider_id), str(version))
            self.rows[key] = {
                "id": perm_id,
                "stage": stage,
                "manifest_json": manifest_jsonb.obj,
                "activation_revision": activation_rev,
                "revocation_epoch": rev_epoch,
                "tos_approved": tos_approved,
                "compliance_expires_at": expires_at,
                "reviewed_by": reviewed_by,
                "reviewed_at": reviewed_at,
                "manifest_digest": digest,
            }
            return _FakeCursor(None)
        if "pg_advisory_xact_lock" in sql:
            return _FakeCursor(None)
        if "MAX(activation_revision)" in sql and "FROM agent.connector_manifests" in sql:
            tid, uid, wid, pid = (str(p) for p in params)
            matches = [
                int(row["activation_revision"])
                for (rt, ru, rw, rp, _rv), row in self.rows.items()
                if (rt, ru, rw, rp) == (tid, uid, wid, pid)
            ]
            return _FakeCursor({"max_rev": max(matches) if matches else 0})
        if "FROM agent.connector_manifests" in sql:
            tid, uid, wid, pid = (str(p) for p in params)
            matches = [
                row for (rt, ru, rw, rp, _rv), row in self.rows.items() if (rt, ru, rw, rp) == (tid, uid, wid, pid)
            ]
            if not matches:
                return _FakeCursor(None)
            matches.sort(key=lambda r: int(r["activation_revision"]), reverse=True)
            return _FakeCursor(dict(matches[0]))
        if "UPDATE agent.connector_manifests" in sql:
            if len(params) == 4:
                digest, manifest_jsonb, tid, row_id = params
                for (rt, _ru, _rw, _rp, _rv), row in self.rows.items():
                    if rt == str(tid) and str(row["id"]) == str(row_id):
                        row["stage"] = "revoked"
                        row["revocation_epoch"] += 1
                        row["manifest_digest"] = digest
                        row["manifest_json"] = manifest_jsonb.obj
                return _FakeCursor(None)
            digest, manifest_jsonb, tid, uid, wid, pid, ver = params
            key = (str(tid), str(uid), str(wid), str(pid), str(ver))
            if key in self.rows:
                self.rows[key]["stage"] = "revoked"
                self.rows[key]["revocation_epoch"] += 1
                self.rows[key]["manifest_digest"] = digest
                self.rows[key]["manifest_json"] = manifest_jsonb.obj
            return _FakeCursor(None)
        raise AssertionError(f"Unexpected SQL: {sql}")


# ---------------------------------------------------------------------------
# X-P03: Trusted Admin Permission Authority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xp03_written_permission_boolean_without_record_blocks_with_zero_egress() -> None:
    clock = _MutableClock()
    crypto = CredentialVaultCrypto(active_key_id="v1", keys={"v1": os.urandom(32)})
    authority = XPermissionAuthority(
        InMemoryXPermissionStore(),
        admin_verifier=lambda tid, uid: (tid, uid) == ("t1", "admin_1"),
        clock=clock,
    )
    mgr = XAccountLifecycleManager(crypto=crypto, permission_authority=authority, clock=clock)
    provider = _CountingVerifyProvider("twifork")

    # Even with caller-supplied written_permission_attested=True, missing XPermissionRecord MUST fail closed.
    with pytest.raises(XProviderError) as exc_info:
        mgr.begin_handoff(
            "t1",
            "user_1",
            provider_id="twifork",
            written_permission_attested=True,
            user_consent_attested=True,
            purpose="x_research",
        )
    assert exc_info.value.code == XErrorCode.BLOCKED_POLICY
    assert mgr.get_ui_status("t1", "user_1", "twifork").state == XConnectionState.BLOCKED_POLICY
    assert provider.verify_calls == 0


@pytest.mark.asyncio
async def test_xp03_non_admin_cannot_issue_and_expired_or_revoked_permission_blocks_leases() -> None:
    clock = _MutableClock()
    crypto = CredentialVaultCrypto(active_key_id="v1", keys={"v1": os.urandom(32)})
    authority = XPermissionAuthority(
        InMemoryXPermissionStore(),
        admin_verifier=lambda tid, uid: (tid, uid) == ("t1", "admin_1"),
        clock=clock,
    )
    mgr = XAccountLifecycleManager(crypto=crypto, permission_authority=authority, clock=clock)
    provider = _CountingVerifyProvider("twifork")

    # Non-admin rejected
    with pytest.raises(XProviderError) as non_admin_exc:
        authority.issue_permission(
            tenant_id="t1",
            owner_id="user_1",
            provider_id="twifork",
            purpose="x_research",
            evidence_ref="ticket:SEC-42",
            reviewed_by="user_1",
            expires_at=(clock.now + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
        )
    assert non_admin_exc.value.code == XErrorCode.BLOCKED_POLICY

    # Verified admin issues read-only permission
    perm = authority.issue_permission(
        tenant_id="t1",
        owner_id="user_1",
        provider_id="twifork",
        purpose="x_research",
        evidence_ref="ticket:SEC-42",
        reviewed_by="admin_1",
        expires_at=(clock.now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        read_allowed=True,
        write_allowed=False,
    )
    assert perm.policy_revision == 1

    # Write handoff blocked when write_allowed=False
    with pytest.raises(XProviderError) as write_exc:
        mgr.begin_handoff(
            "t1",
            "user_1",
            provider_id="twifork",
            user_consent_attested=True,
            requested_scope="read_write",
            purpose="x_research",
        )
    assert write_exc.value.code == XErrorCode.BLOCKED_POLICY

    # Purpose mismatch blocked
    with pytest.raises(XProviderError) as purpose_exc:
        mgr.begin_handoff(
            "t1",
            "user_1",
            provider_id="twifork",
            user_consent_attested=True,
            requested_scope="read",
            purpose="unrelated_purpose",
        )
    assert purpose_exc.value.code == XErrorCode.BLOCKED_POLICY

    # Valid read handoff succeeds even when caller passes written_permission_attested=False
    auth_val = secrets.token_hex(16)
    csrf_val = secrets.token_hex(16)
    session = mgr.begin_handoff(
        "t1",
        "user_1",
        provider_id="twifork",
        written_permission_attested=False,
        user_consent_attested=True,
        requested_scope="read",
        purpose="x_research",
    )
    status = await mgr.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="t1",
        owner_id="user_1",
        provider=cast(XProviderPort, provider),
        storage_state=_sample_storage_state(auth_val, csrf_val),
    )
    assert status.state == XConnectionState.CONNECTED_READ_ONLY
    assert provider.verify_calls == 1

    # Revoking permission blocks subsequent leases immediately
    authority.revoke_permission("t1", "user_1", "twifork", revoked_by="admin_1")
    with pytest.raises(XProviderError) as revoked_exc:
        async with mgr.acquire_provider_lease("t1", "user_1", "twifork", scope="read"):
            pytest.fail("Revoked permission must never issue a lease")
    assert revoked_exc.value.code == XErrorCode.BLOCKED_POLICY

    # Re-issue short-lived permission, then advance clock past expiry -> blocked
    authority.issue_permission(
        tenant_id="t1",
        owner_id="user_1",
        provider_id="twifork",
        purpose="x_research",
        evidence_ref="ticket:SEC-43",
        reviewed_by="admin_1",
        expires_at=(clock.now + timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
    )
    clock.advance(60.0)
    with pytest.raises(XProviderError) as exp_exc:
        async with mgr.acquire_provider_lease("t1", "user_1", "twifork", scope="read"):
            pytest.fail("Expired permission must never issue a lease")
    assert exp_exc.value.code == XErrorCode.BLOCKED_POLICY


def test_xp03_postgres_permission_store_and_verify_tenant_admin() -> None:
    clock = _MutableClock()
    fake_db = _FakePermissionDB(admins={("t1", "admin_1")})
    assert verify_tenant_admin(fake_db, "t1", "admin_1") is True
    assert verify_tenant_admin(fake_db, "t1", "regular_user") is False

    store = PostgresXPermissionStore(fake_db)
    authority = XPermissionAuthority(store, db=fake_db, clock=clock)
    rec = authority.issue_permission(
        tenant_id="t1",
        owner_id="user_1",
        provider_id="twifork",
        purpose="x_research",
        evidence_ref="legal-approval-2026-01",
        reviewed_by="admin_1",
        expires_at=(clock.now + timedelta(days=7)).isoformat().replace("+00:00", "Z"),
    )
    loaded = store.get_permission("t1", "user_1", "default", "twifork")
    assert loaded is not None
    assert loaded.permission_id == rec.permission_id
    assert loaded.evidence_ref == "legal-approval-2026-01"
    assert any("x_perm_twifork" in str(k) for k in fake_db.rows)

    revoked = authority.revoke_permission("t1", "user_1", "twifork", revoked_by="admin_1")
    assert revoked is not None and revoked.revoked_at is not None
    with pytest.raises(XProviderError) as exc_info:
        authority.assert_permitted("t1", "user_1", "twifork", purpose="x_research")
    assert exc_info.value.code == XErrorCode.BLOCKED_POLICY


# ---------------------------------------------------------------------------
# X-P02: PostgreSQL Browser Handoff Bridge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_xp02_browser_handoff_bridge_roundtrip_wipe_and_negative_guards() -> None:
    clock = _MutableClock()
    crypto = CredentialVaultCrypto(active_key_id="v1", keys={"v1": os.urandom(32)})
    fake_db = _FakeBrowserDB()
    fake_db.add_session(session_id="bs_1", tenant_id="t1", owner_id="user_1", task_id="task_1")
    fake_db.add_session(session_id="bs_2", tenant_id="t1", owner_id="user_1", task_id="task_2")
    storage_key = {"v1": os.urandom(32)}

    bridge = PostgresBrowserHandoffBridge(
        db=fake_db,
        storage_keyring=storage_key,
        handoff_ttl_s=120.0,
        clock=clock,
    )
    mgr = XAccountLifecycleManager(crypto=crypto, browser_handoff_bridge=bridge, clock=clock)
    provider = _CountingVerifyProvider("twifork")

    session = mgr.begin_handoff(
        "t1",
        "user_1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        browser_session_id="bs_1",
    )
    assert fake_db.sessions["bs_1"]["state"] == "HUMAN_TAKEOVER"

    auth_val = secrets.token_hex(16)
    csrf_val = secrets.token_hex(16)
    bridge.store_takeover_storage_state(
        handoff_id=session.handoff_id,
        tenant_id="t1",
        owner_id="user_1",
        storage_state=_sample_storage_state(auth_val, csrf_val),
        current_url="https://x.com/home",
    )
    # Stored ciphertext must not expose plaintext cookies
    raw_ct = fake_db.sessions["bs_1"]["storage_state_ciphertext"]
    assert isinstance(raw_ct, bytes)
    assert auth_val.encode() not in raw_ct
    assert csrf_val.encode() not in raw_ct

    # Cross-owner handoff attempt MUST fail closed without consuming the valid owner's handoff
    with pytest.raises(XProviderError) as cross_owner_exc:
        await mgr.complete_handoff_and_validate(
            handoff_id=session.handoff_id,
            tenant_id="t1",
            owner_id="user_2",
            provider=cast(XProviderPort, provider),
        )
    assert cross_owner_exc.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION
    assert provider.verify_calls == 0

    # Valid owner completes handoff via server-side storage_state_fetcher
    status = await mgr.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="t1",
        owner_id="user_1",
        provider=cast(XProviderPort, provider),
    )
    assert status.state == XConnectionState.CONNECTED_READ_ONLY
    # Browser session storage is immediately wiped and closed
    assert fake_db.sessions["bs_1"]["state"] == "CLOSED"
    assert fake_db.sessions["bs_1"]["storage_state_ciphertext"] is None
    assert fake_db.sessions["bs_1"]["storage_state_nonce"] is None

    # Replay of consumed handoff MUST fail closed
    with pytest.raises(XProviderError) as replay_exc:
        await bridge.storage_state_fetcher(session.handoff_id, "t1", "user_1", "bs_1")
    assert replay_exc.value.code == XErrorCode.AUTH_EXPIRED

    # Expired handoff MUST fail closed
    await mgr.mark_auth_expired("t1", "user_1", "twifork")
    session2 = mgr.begin_handoff(
        "t1",
        "user_1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        browser_session_id="bs_2",
    )
    clock.advance(700.0)
    with pytest.raises(XProviderError) as expired_exc:
        await mgr.complete_handoff_and_validate(
            handoff_id=session2.handoff_id,
            tenant_id="t1",
            owner_id="user_1",
            provider=cast(XProviderPort, provider),
        )
    assert expired_exc.value.code == XErrorCode.AUTH_EXPIRED


@pytest.mark.asyncio
async def test_xp02_tampered_aad_storage_state_rejected() -> None:
    clock = _MutableClock()
    fake_db = _FakeBrowserDB()
    fake_db.add_session(session_id="bs_tamper", tenant_id="t1", owner_id="user_1", task_id="task_real")
    storage_key = {"v1": os.urandom(32)}
    bridge = PostgresBrowserHandoffBridge(db=fake_db, storage_keyring=storage_key, clock=clock)
    bridge.start_takeover_handoff(
        handoff_id="xhnd_tamper",
        browser_session_id="bs_tamper",
        tenant_id="t1",
        owner_id="user_1",
        workspace_id="default",
        provider_id="twifork",
    )
    # Seal with wrong task_id AAD and inject into DB
    nonce, ct, kid, sha = encrypt_browser_storage_state(
        _sample_storage_state(secrets.token_hex(12), secrets.token_hex(12)),
        storage_keyring=storage_key,
        tenant_id="t1",
        owner_id="user_1",
        task_id="task_other",
        browser_session_id="bs_tamper",
    )
    fake_db.sessions["bs_tamper"].update(
        {
            "storage_state_nonce": nonce,
            "storage_state_ciphertext": ct,
            "storage_state_key_id": kid,
            "storage_state_sha256": sha,
        }
    )
    with pytest.raises(XProviderError) as exc_info:
        await bridge.storage_state_fetcher("xhnd_tamper", "t1", "user_1", "bs_tamper")
    assert exc_info.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION


# ---------------------------------------------------------------------------
# X-P08: Credential Broker & Production Vault Key Guard
# ---------------------------------------------------------------------------


def test_xp08_missing_production_vault_key_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    for var in (
        "CONNECTOR_VAULT_KEY",
        "CONNECTOR_VAULT_KEY_FILE",
        "CONNECTOR_VAULT_KEYS",
        "CONNECTOR_VAULT_KEYS_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    assert core_config.profile() == "production"

    with pytest.raises(XProviderError) as exc_info:
        require_production_vault_crypto()
    assert exc_info.value.code == XErrorCode.BLOCKED_POLICY
    assert "CONNECTOR_VAULT_KEY_MISSING" in str(exc_info.value)

    # Test profile succeeds cleanly
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    crypto = require_production_vault_crypto()
    assert crypto is not None


@pytest.mark.asyncio
async def test_xp08_broker_persistence_isolation_cas_rotation_revocation_and_zero_leakage() -> None:
    clock = _MutableClock()
    crypto = CredentialVaultCrypto(active_key_id="v1", keys={"v1": os.urandom(32)})
    shared_store = InMemoryConnectorStore()
    broker = PostgresXCredentialBrokerAdapter(store=shared_store, crypto=crypto)

    # Manager A connects and persists into shared broker store
    mgr_a = XAccountLifecycleManager(credential_broker=broker, clock=clock)
    provider = _CountingVerifyProvider("twifork")
    auth_val = secrets.token_hex(16)
    csrf_val = secrets.token_hex(16)

    session = mgr_a.begin_handoff(
        "tenant_alpha",
        "owner_a",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    status_a = await mgr_a.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="tenant_alpha",
        owner_id="owner_a",
        provider=cast(XProviderPort, provider),
        storage_state=_sample_storage_state(auth_val, csrf_val),
    )
    assert status_a.state == XConnectionState.CONNECTED_READ_ONLY

    # Simulate process restart: Manager B has empty in-memory `_records` but shares `broker`
    mgr_b = XAccountLifecycleManager(credential_broker=broker, clock=clock)
    status_b = mgr_b.get_ui_status("tenant_alpha", "owner_a", "twifork")
    assert status_b.state == XConnectionState.CONNECTED_READ_ONLY

    ct = mgr_b.inspect_vault_ciphertext("tenant_alpha", "owner_a", "twifork")
    assert ct is not None
    assert auth_val.encode() not in ct
    assert csrf_val.encode() not in ct

    async with mgr_b.acquire_provider_lease("tenant_alpha", "owner_a", "twifork", scope="read") as lease:
        cred_ref = lease.credential_ref
        # v1 was isolated pending_verify; atomic promotion on verify_session success produces v2 (R18-03).
        assert lease.credential_version == 2
        leased_cookies = lease.get_cookies()
        assert leased_cookies["auth_token"] == auth_val
        assert leased_cookies["ct0"] == csrf_val
        # Zero secret leakage in repr / status / logs
        assert auth_val not in repr(lease)
        assert csrf_val not in repr(lease)
        assert auth_val not in status_b.model_dump_json()
        assert csrf_val not in status_b.model_dump_json()

    # Verify structured JSON log redaction (register_secret + JsonFormatter/redact)
    fmt = JsonFormatter("x-test")
    log_rec = logging.LogRecord(
        name="test_x_v2_r12_redaction",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="debug auth=%s csrf=%s",
        args=(auth_val, csrf_val),
        exc_info=None,
    )
    formatted = fmt.format(log_rec)
    assert auth_val not in formatted
    assert csrf_val not in formatted
    assert auth_val not in redact(f"raw {auth_val} {csrf_val}")
    assert csrf_val not in redact(f"raw {auth_val} {csrf_val}")

    # Cross-tenant credential lease MUST fail closed with TENANT_ISOLATION_VIOLATION
    with pytest.raises(XProviderError) as cross_tenant_exc:
        async with mgr_b.acquire_provider_lease(
            "tenant_beta",
            "owner_b",
            "twifork",
            scope="read",
            credential_ref=cred_ref,
        ):
            pytest.fail("Cross-tenant credential access must fail closed")
    assert cross_tenant_exc.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION

    # CAS rotation to secret_version=2; stale expected_credential_version=1 MUST fail closed
    new_auth_val = secrets.token_hex(16)
    new_csrf_val = secrets.token_hex(16)
    rotated_meta, _ = broker.store_session_credential(
        tenant_id="tenant_alpha",
        owner_id="owner_a",
        workspace_id="default",
        provider_id="twifork",
        material=extract_x_session_cookies_from_storage_state(_sample_storage_state(new_auth_val, new_csrf_val)),
        provider_scope="x_unofficial_shared",
        credential_ref=cred_ref,
        expected_version=2,
    )
    assert rotated_meta.secret_version == 3

    with pytest.raises(XProviderError) as stale_exc:
        async with mgr_b.acquire_provider_lease(
            "tenant_alpha",
            "owner_a",
            "twifork",
            scope="read",
            expected_credential_version=2,
        ):
            pytest.fail("Stale credential version must fail closed")
    assert stale_exc.value.code == XErrorCode.AUTH_EXPIRED

    # Revocation atomically wipes ciphertext and blocks further leases
    await mgr_b.disconnect_and_revoke("tenant_alpha", "owner_a", "twifork")
    assert mgr_b.inspect_vault_ciphertext("tenant_alpha", "owner_a", "twifork") is None
    assert (
        broker.inspect_ciphertext(
            tenant_id="tenant_alpha",
            owner_id="owner_a",
            workspace_id="default",
            credential_ref=cred_ref,
        )
        is None
    )
    with pytest.raises(XProviderError) as revoked_exc:
        async with mgr_b.acquire_provider_lease("tenant_alpha", "owner_a", "twifork", scope="read"):
            pytest.fail("Revoked connection must fail closed")
    assert revoked_exc.value.code == XErrorCode.AUTH_EXPIRED
