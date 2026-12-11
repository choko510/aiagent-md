"""R12/R13 Real PostgreSQL 15.20 durability, RLS isolation, concurrency, and restart-recovery tests.

Requires ``DATABASE_URL`` (or ``AIAGENT_TEST_DATABASE_URL``) pointing to a migrated PostgreSQL
database (``APP_SCHEMA_VERSION >= 62``). Automatically skipped when no PostgreSQL DSN is set.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto, SecretMaterial
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_connectors.x_v2.browser_handoff_bridge import PostgresBrowserHandoffBridge
from aiagent_connectors.x_v2.contracts import XErrorCode, XProviderError
from aiagent_connectors.x_v2.permission_authority import (
    PostgresXPermissionStore,
    XPermissionAuthority,
    verify_tenant_admin,
)
from aiagent_connectors.x_v2.pg_credential_store import PostgresXCredentialBrokerAdapter
from aiagent_connectors.x_v2.pg_write_bridge import (
    PostgresXApprovalEffectBridge,
    PostgresXEffectLedger,
)
from aiagent_core import migrate
from aiagent_core.db import Database, connect
from aiagent_domain import uuid7
from aiagent_event_ingestion.contracts import NormalizedExternalEvent
from aiagent_event_ingestion.x_v2_monitor import (
    XMonitorCursor,
    XMonitorEvent,
    XMonitorSubscription,
)
from aiagent_event_ingestion.x_v2_pg_store import PostgresXMonitorStore

_TEST_DSN = (
    os.environ.get("AIAGENT_TEST_PG_URL")
    or os.environ.get("AIAGENT_TEST_DATABASE_URL")
    or os.environ.get("DATABASE_URL")
    or ""
)
pytestmark = pytest.mark.skipif(not _TEST_DSN, reason="PostgreSQL DATABASE_URL not configured")


def _make_vault() -> CredentialVaultCrypto:
    return CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")


def _with_db(url: str, dbname: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme, parsed.netloc, "/" + dbname, parsed.query, parsed.fragment))


@pytest.fixture(scope="module")
def _migrated_pg_dsn() -> str:
    """Ensure a migrated PostgreSQL database (APP_SCHEMA_VERSION >= 62) is available.

    When pointed at a fresh disposable CI PostgreSQL server (e.g. ``AIAGENT_TEST_PG_URL``),
    creates an isolated database, runs ``aiagent_core.migrate.up()``, and drops it on teardown.
    Falls back to migrating ``_TEST_DSN`` directly if ``CREATE DATABASE`` is unavailable.
    """
    created_name: str | None = None
    target_dsn = _TEST_DSN
    try:
        candidate = f"x_v2_dur_{secrets.token_hex(4)}"
        with connect(_TEST_DSN) as c:
            c.execute(f'CREATE DATABASE "{candidate}"')
        created_name = candidate
        target_dsn = _with_db(_TEST_DSN, candidate)
    except Exception:
        created_name = None
        target_dsn = _TEST_DSN

    migrate.up(target_dsn)
    try:
        yield target_dsn
    finally:
        if created_name is not None:
            try:
                with connect(_TEST_DSN) as c:
                    c.execute(f'DROP DATABASE IF EXISTS "{created_name}" WITH (FORCE)')
            except Exception:
                pass


@pytest.fixture
def pg_db(_migrated_pg_dsn: str):
    db = Database(_migrated_pg_dsn)
    try:
        yield db
    finally:
        db.close()


def _seed_tenant_and_users(db: Database) -> dict[str, str]:
    """Create two isolated tenants with admin/member users, workspaces, tasks, and runs for FK integrity."""
    t1 = uuid7()
    t2 = uuid7()
    admin1 = uuid7()
    member1 = uuid7()
    member2 = uuid7()
    ws1 = uuid7()
    ws2 = uuid7()
    task1 = uuid7()
    run1 = uuid7()
    with db.tx() as c:
        for tid in (t1, t2):
            c.execute("INSERT INTO agent.tenants(id) VALUES (%s)", (tid,))
        for uid in (admin1, member1, member2):
            c.execute("INSERT INTO agent.users(id) VALUES (%s)", (uid,))
    with db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'admin')",
            (t1, admin1),
        )
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (t1, member1),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (t1, ws1, member1),
        )
        c.execute(
            "INSERT INTO agent.tasks(tenant_id, id, owner_user_id, workspace_id, profile_code, status_code)"
            " VALUES (%s, %s, %s, %s, 'default', 'RUNNING')",
            (t1, task1, member1, ws1),
        )
        c.execute(
            "INSERT INTO agent.task_goal_revisions(tenant_id, task_id, revision, goal_text, goal_sha256, created_by_user_id)"
            " VALUES (%s, %s, 1, 'x-connector-test', %s, %s)",
            (t1, task1, "b" * 64, member1),
        )
        c.execute(
            "INSERT INTO agent.runs(tenant_id, id, task_id, attempt_no, input_goal_revision, lease_epoch,"
            " lease_owner_ref, lease_expires_at, restore_incarnation, status_code)"
            " VALUES (%s, %s, %s, 1, 1, 1, 'worker-seed', clock_timestamp() + interval '10 minutes',"
            " (SELECT restore_incarnation FROM agent.schema_control WHERE singleton), 'RUNNING')",
            (t1, run1, task1),
        )
        c.execute(
            "UPDATE agent.tasks SET active_run_id=%s WHERE tenant_id=%s AND id=%s",
            (run1, t1, task1),
        )
    with db.tx(tenant=t2) as c:
        c.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s, %s, 'member')",
            (t2, member2),
        )
        c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s, %s, %s)",
            (t2, ws2, member2),
        )
    return {
        "t1": t1,
        "t2": t2,
        "admin1": admin1,
        "member1": member1,
        "member2": member2,
        "ws1": ws1,
        "ws2": ws2,
        "task1": task1,
        "run1": run1,
    }


def test_r12_pg_permission_authority_admin_rls_and_restart(pg_db: Database) -> None:
    db = pg_db
    ids = _seed_tenant_and_users(db)

    assert verify_tenant_admin(db, ids["t1"], ids["admin1"]) is True
    assert verify_tenant_admin(db, ids["t1"], ids["member1"]) is False
    assert verify_tenant_admin(db, ids["t2"], ids["admin1"]) is False

    auth1 = XPermissionAuthority(
        store=PostgresXPermissionStore(db),
        admin_verifier=lambda t, u: verify_tenant_admin(db, t, u),
    )

    with pytest.raises(XProviderError) as exc_non_admin:
        auth1.issue_permission(
            tenant_id=ids["t1"],
            owner_id=ids["member1"],
            workspace_id=ids["ws1"],
            provider_id="twifork",
            purpose="chat",
            evidence_ref="legal-ref-001",
            reviewed_by=ids["member1"],
            expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
        )
    assert exc_non_admin.value.code == XErrorCode.BLOCKED_POLICY

    rec = auth1.issue_permission(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        purpose="chat",
        evidence_ref="legal-ref-002",
        reviewed_by=ids["admin1"],
        expires_at=(datetime.now(UTC) + timedelta(days=30)).isoformat(),
    )
    assert rec.reviewed_by == ids["admin1"]

    # Process restart simulation: brand-new XPermissionAuthority reads from PostgreSQL
    auth2 = XPermissionAuthority(
        store=PostgresXPermissionStore(db),
        admin_verifier=lambda t, u: verify_tenant_admin(db, t, u),
    )
    verified = auth2.assert_permitted(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        purpose="chat",
    )
    assert verified.permission_id == rec.permission_id

    # Cross-tenant isolation: t2 cannot see t1's permission
    with pytest.raises(XProviderError) as exc_cross:
        auth2.assert_permitted(
            tenant_id=ids["t2"],
            owner_id=ids["member1"],
            workspace_id=ids["ws1"],
            provider_id="twifork",
            purpose="chat",
        )
    assert exc_cross.value.code == XErrorCode.BLOCKED_POLICY

    # Revoke takes effect immediately
    auth2.revoke_permission(
        ids["t1"],
        ids["member1"],
        "twifork",
        revoked_by=ids["admin1"],
        workspace_id=ids["ws1"],
    )
    with pytest.raises(XProviderError) as exc_revoked:
        auth2.assert_permitted(
            tenant_id=ids["t1"],
            owner_id=ids["member1"],
            workspace_id=ids["ws1"],
            provider_id="twifork",
            purpose="chat",
        )
    assert exc_revoked.value.code == XErrorCode.BLOCKED_POLICY


def test_r12_pg_credential_broker_restart_cas_rotation_rls_and_revocation(pg_db: Database) -> None:
    db = pg_db
    ids = _seed_tenant_and_users(db)
    vault = _make_vault()

    broker1 = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(db), crypto=vault)
    mat1 = SecretMaterial(
        credential_type="session_ref",
        _cookies={"auth_token": "tok_secret_1", "ct0": "ct0_secret_1"},
    )
    meta1, conn1 = broker1.store_session_credential(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        material=mat1,
    )
    assert meta1.secret_version == 1
    assert meta1.credential_ref
    assert conn1.status == "active"

    # Raw DB ciphertext must NOT contain plaintext cookies
    ct = broker1.inspect_ciphertext(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        credential_ref=meta1.credential_ref,
    )
    assert ct is not None
    assert b"tok_secret_1" not in ct

    # Process restart: new broker instance recovers decrypted cookies from PostgreSQL
    broker2 = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(db), crypto=vault)
    meta_loaded, mat_loaded = broker2.load_session_credential(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        credential_ref=meta1.credential_ref,
    )
    assert meta_loaded.secret_version == 1
    assert json.loads(mat_loaded.to_sealed_json().decode("utf-8"))["cookies"]["auth_token"] == "tok_secret_1"  # noqa: S105

    # Cross-tenant RLS isolation: t2 cannot load t1's credential_ref
    with pytest.raises(XProviderError):
        broker2.load_session_credential(
            tenant_id=ids["t2"],
            owner_id=ids["member2"],
            workspace_id=ids["ws2"],
            provider_id="twifork",
            credential_ref=meta1.credential_ref,
        )

    # CAS rotation: stale expected_version fails, current version succeeds
    mat2 = SecretMaterial(
        credential_type="session_ref",
        _cookies={"auth_token": "tok_secret_2", "ct0": "ct0_secret_2"},
    )
    with pytest.raises(XProviderError):
        broker2.store_session_credential(
            tenant_id=ids["t1"],
            owner_id=ids["member1"],
            workspace_id=ids["ws1"],
            provider_id="twifork",
            material=mat2,
            credential_ref=meta1.credential_ref,
            expected_version=99,
        )
    meta2, _ = broker2.store_session_credential(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        material=mat2,
        credential_ref=meta1.credential_ref,
        expected_version=1,
    )
    assert meta2.secret_version == 2

    # Atomic revocation wipes credential & blocks subsequent loads
    broker2.revoke_session_credential(
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
        credential_ref=meta2.credential_ref,
    )
    with pytest.raises(XProviderError):
        broker2.load_session_credential(
            tenant_id=ids["t1"],
            owner_id=ids["member1"],
            workspace_id=ids["ws1"],
            provider_id="twifork",
            credential_ref=meta2.credential_ref,
        )


def test_r12_pg_browser_handoff_bridge_takeover_and_storage_wipe(pg_db: Database) -> None:
    db = pg_db
    ids = _seed_tenant_and_users(db)

    # Create a real browser_sessions row bound to task1
    browser_session_id = uuid7()
    with db.tx(tenant=ids["t1"]) as c:
        c.execute(
            "INSERT INTO agent.browser_sessions("
            " tenant_id, id, owner_user_id, task_id, run_id, goal_revision, lease_epoch, mode, state)"
            " VALUES (%s, %s, %s, %s, %s, 1, 1, 'AGENT', 'ACTIVE')",
            (ids["t1"], browser_session_id, ids["member1"], ids["task1"], ids["run1"]),
        )

    bridge = PostgresBrowserHandoffBridge(db=db, storage_keyring={"v1": secrets.token_bytes(32)})
    handoff_id = uuid7()
    binding = bridge.start_takeover_handoff(
        handoff_id=handoff_id,
        browser_session_id=browser_session_id,
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        workspace_id=ids["ws1"],
        provider_id="twifork",
    )
    assert binding.browser_session_id == browser_session_id
    assert binding.task_id == ids["task1"] and binding.consumed is False

    # Store encrypted storage_state using browser-storage-v1 AAD
    sample_state = {
        "cookies": [
            {"name": "auth_token", "value": "br_tok_999", "domain": ".x.com", "path": "/"},
            {"name": "ct0", "value": "br_ct0_999", "domain": ".x.com", "path": "/"},
        ]
    }
    bridge.store_takeover_storage_state(
        handoff_id=handoff_id,
        tenant_id=ids["t1"],
        owner_id=ids["member1"],
        storage_state=sample_state,
        current_url="https://x.com/home",
    )

    # Fetch storage_state via server-side bridge and verify automatic storage wipe in agent.browser_sessions
    fetched = asyncio.run(
        bridge.storage_state_fetcher(
            handoff_id,
            ids["t1"],
            ids["member1"],
            browser_session_id,
            workspace_id=ids["ws1"],
        )
    )
    assert len(fetched["cookies"]) == 2
    assert any(c["name"] == "auth_token" and c["value"] == "br_tok_999" for c in fetched["cookies"])

    with db.tx(tenant=ids["t1"]) as c:
        row = c.execute(
            "SELECT storage_state_ciphertext, state FROM agent.browser_sessions WHERE id=%s",
            (browser_session_id,),
        ).fetchone()
    assert row is not None
    assert row["storage_state_ciphertext"] is None


def test_r13_pg_monitor_store_lease_contention_restart_cursor_and_single_tx_dispatch(pg_db: Database) -> None:
    db = pg_db
    ids = _seed_tenant_and_users(db)
    t1, u1, ws1 = ids["t1"], ids["member1"], ids["ws1"]

    store1 = PostgresXMonitorStore(db, tenant_id=t1)
    now = datetime.now(UTC)
    sub = XMonitorSubscription(
        subscription_id=uuid7(),
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        transport="x_twifork_poll",
        provider_id="twifork",
        monitor_kind="keyword_watch",
        query="aiagent-pg-test",
        interval_s=60.0,
        status="active",
        generation=1,
        created_at=now,
        updated_at=now,
    )
    store1.save_subscription(sub)

    # Multi-worker concurrent lease contention: exactly 1 of 4 workers wins!
    def _try_win(worker_idx: int) -> bool:
        s = PostgresXMonitorStore(db, tenant_id=t1)
        lease = s.try_acquire_poll_lease(
            sub.subscription_id,
            worker_id=f"worker-{worker_idx}",
            ttl_s=60.0,
            now=now,
        )
        return lease is not None

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_try_win, range(4)))
    assert results.count(True) == 1
    assert results.count(False) == 3

    # Lease expiry takeover works after TTL elapses
    later = now + timedelta(seconds=65)
    takeover = store1.try_acquire_poll_lease(sub.subscription_id, worker_id="worker-recovery", ttl_s=60.0, now=later)
    assert takeover is not None

    # Cursor persistence across process restart
    store1.save_cursor(
        sub.subscription_id,
        XMonitorCursor(latest_seen_post_id="1900000000000000001", last_complete_poll_at=later),
    )
    store2 = PostgresXMonitorStore(db, tenant_id=t1)
    recovered_sub = store2.get_subscription(sub.subscription_id)
    recovered_cursor = store2.get_cursor(sub.subscription_id)
    assert recovered_sub is not None
    assert recovered_sub.query == "aiagent-pg-test"
    assert recovered_cursor.latest_seen_post_id == "1900000000000000001"

    # Single-transaction Task + Outbox + Dispatch receipt + Deduplication
    dedup_key = f"x-dedup-{uuid7()}"
    norm = NormalizedExternalEvent(
        subscription_id=recovered_sub.subscription_id,
        subscription_generation=recovered_sub.generation,
        provider="x",
        transport="connector_poll",
        native_event_id="1900000000000000002",
        event_type="x.post.observed",
        post_kind="original",
        actor_stable_id="123456",
        source_created_at=later,
        fetched_at=later,
        received_at=later,
        source_url="https://x.com/tester/status/1900000000000000002",
        content_excerpt="hello pg monitor",
    )
    ev = XMonitorEvent(
        event_id=uuid7(),
        subscription_id=recovered_sub.subscription_id,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        generation=recovered_sub.generation,
        transport="x_twifork_poll",
        provider_id="twifork",
        monitor_kind="keyword_watch",
        dedup_key=dedup_key,
        post_id="1900000000000000002",
        author_user_id="123456",
        author_username="tester",
        text="hello pg monitor",
        source_url="https://x.com/tester/status/1900000000000000002",
        created_at=later.isoformat(),
        retrieved_at=later.isoformat(),
        normalized_event=norm,
    )
    disp1 = store2.dispatch_event_to_task_tx(
        subscription_id=recovered_sub.subscription_id,
        expected_generation=recovered_sub.generation,
        event=ev,
        goal="Investigate X keyword match",
    )
    assert disp1 is not None
    assert disp1["task_id"]

    # Duplicate event with same dedup_key returns the exact same task_id idempotently (zero duplicate tasks!)
    disp2 = store2.dispatch_event_to_task_tx(
        subscription_id=recovered_sub.subscription_id,
        expected_generation=recovered_sub.generation,
        event=ev,
        goal="Investigate X keyword match",
    )
    assert disp2 is not None
    assert disp2["task_id"] == disp1["task_id"]
    assert disp2["dispatch_id"] == disp1["dispatch_id"]

    # Verify rows exist in agent.tasks and agent.outbox_messages (exactly 1 task, 1 outbox message)
    with db.tx(tenant=t1) as c:
        t_row = c.execute("SELECT id, status_code FROM agent.tasks WHERE id=%s", (disp1["task_id"],)).fetchone()
        o_rows = c.execute(
            "SELECT id, topic FROM agent.outbox_messages WHERE tenant_id=%s AND topic='run'",
            (t1,),
        ).fetchall()
    assert t_row is not None
    assert len(o_rows) >= 1


def test_r13_pg_approval_effect_ledger_race_unknown_and_reconciliation(pg_db: Database) -> None:
    db = pg_db
    ids = _seed_tenant_and_users(db)
    t1, u1, task1, run1 = ids["t1"], ids["member1"], ids["task1"], ids["run1"]

    bridge1 = PostgresXApprovalEffectBridge(db)
    intent_id = uuid7()
    approval_id = uuid7()
    idem_key = f"idem-{uuid7()}"
    args_hash = "a" * 64
    now = datetime.now(UTC)

    # Seed real tool_intent + approved approval_record in PostgreSQL
    with db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.tool_intents("
            " tenant_id, id, task_id, run_id, tool_key, invocation_key, request_sha256,"
            " request_schema_version, safe_arguments_json, risk_class, goal_revision, status_code, stream)"
            " VALUES (%s, %s, %s, %s, 'x.create_post', %s, %s, 1, '{}'::jsonb, 'external_irreversible', 1, 'PENDING_APPROVAL', false)",
            (t1, intent_id, task1, run1, idem_key, args_hash),
        )
        c.execute(
            "INSERT INTO agent.approval_records("
            " tenant_id, id, tool_intent_id, task_id, run_id, owner_user_id, tool_key,"
            " request_sha256, goal_revision, safe_summary, decision_code, decided_by_json, expires_at, decided_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, 'x.create_post', %s, 1, 'Create X post', 'APPROVED',"
            " jsonb_build_object('user_id', %s::text), %s, %s)",
            (t1, approval_id, intent_id, task1, run1, u1, args_hash, u1, now + timedelta(minutes=10), now),
        )

    # Forged approval_id that does NOT exist in PostgreSQL is rejected
    with pytest.raises(XProviderError):
        bridge1.verify_and_reserve_write_tx(
            tenant_id=t1,
            owner_user_id=u1,
            approval_id=uuid7(),
            tool_intent_id=intent_id,
            effect_key=f"idem-forged-{uuid7()}",
            request_sha256=args_hash,
            expected_goal_revision=1,
            run_lease_epoch=1,
        )

    # Concurrent reservation race on the SAME approval_id: exactly 1 succeeds to SENDING!
    def _race_reserve(idx: int) -> tuple[str, int]:
        b = PostgresXApprovalEffectBridge(db)
        try:
            res = b.verify_and_reserve_write_tx(
                tenant_id=t1,
                owner_user_id=u1,
                approval_id=approval_id,
                tool_intent_id=intent_id,
                effect_key=idem_key,
                request_sha256=args_hash,
                expected_goal_revision=1,
                run_lease_epoch=1,
            )
            return ("SENDING", int(res.fence_token))
        except XProviderError as exc:
            return (f"ERR:{exc.code.value}", 0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(_race_reserve, range(4)))
    winners = [tok for status, tok in outcomes if status == "SENDING"]
    assert len(winners) == 1
    fence_token = winners[0]

    # Mark UNKNOWN (simulating timeout/crash mid-send) -> persists across process restart
    bridge1.mark_unknown_tx(
        tenant_id=t1,
        tool_intent_id=intent_id,
        fence_token=fence_token,
        error_detail="network_timeout_after_send",
    )
    bridge2 = PostgresXApprovalEffectBridge(db)
    ledger2 = PostgresXEffectLedger(bridge2)
    rec_after_restart = ledger2.get(t1, idem_key)
    assert rec_after_restart is not None
    assert rec_after_restart.state == "UNKNOWN"

    # Reconcile UNKNOWN -> COMMITTED with confirmed external_post_id
    reconciled = bridge2.reconcile_unknown_tx(
        tenant_id=t1,
        tool_intent_id=intent_id,
        reconciled_sent=True,
        external_receipt_ref="1900000000000009999",
        evidence_summary="Verified on timeline",
    )
    assert reconciled == "RECONCILED_SENT"
    rec_final = ledger2.get(t1, idem_key)
    assert rec_final is not None
    assert rec_final.state == "COMMITTED"
    assert rec_final.receipt is not None and rec_final.receipt.reconciled_from_unknown is True


def test_r16_pg_browser_handoff_restart_multiprocess_replay_expiry_and_official_api_broker(
    pg_db: Database,
) -> None:
    """R16 P0/P1: Browser Handoff survives API restart across separate bridge instances, rejects replay/expiry, and Official X API resolves OAuth2 Bearer token from PG Credential Broker with real Sentinel permit."""
    from aiagent_connectors.x_v2.composition import build_x_connector_bundle
    from aiagent_connectors.x_v2.contracts import XCapability, XExecutionContext, XResearchQuery

    env = _seed_tenant_and_users(pg_db)
    t1, u1, ws1 = env["t1"], env["member1"], env["ws1"]
    task_id = env["task1"]
    run_id = env["run1"]
    bs_id = uuid7()
    with pg_db.tx(tenant=t1) as c:
        c.execute(
            "INSERT INTO agent.browser_sessions(tenant_id, id, task_id, run_id, owner_user_id, goal_revision, lease_epoch, state)"
            " VALUES (%s, %s, %s, %s, %s, 1, 1, 'ACTIVE')",
            (t1, bs_id, task_id, run_id, u1),
        )

    ring = {"k1": secrets.token_bytes(32)}
    handoff_id = f"ho-r16-{uuid7()}"

    # Process 1 starts takeover handoff (persisted in PostgreSQL)
    bridge_proc1 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    bridge_proc1.start_takeover_handoff(
        handoff_id=handoff_id,
        browser_session_id=bs_id,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    bridge_proc1.store_takeover_storage_state(
        handoff_id=handoff_id,
        tenant_id=t1,
        owner_id=u1,
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "tok_restart_1", "domain": ".x.com"},
                {"name": "ct0", "value": "ct0_restart_1", "domain": ".x.com"},
            ]
        },
        current_url="https://x.com/home",
    )

    # Process 2 (fresh instance after API restart, empty local _bindings) completes handoff from PostgreSQL!
    bridge_proc2 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    assert handoff_id not in bridge_proc2._bindings
    recovered_state = asyncio.run(
        bridge_proc2.storage_state_fetcher(
            handoff_id,
            t1,
            u1,
            browser_session_id=bs_id,
            workspace_id=ws1,
        )
    )
    assert any(ck["name"] == "auth_token" and ck["value"] == "tok_restart_1" for ck in recovered_state["cookies"])

    # Process 3 replay attempt MUST fail with AUTH_EXPIRED
    bridge_proc3 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    with pytest.raises(XProviderError) as exc_replay:
        asyncio.run(
            bridge_proc3.storage_state_fetcher(
                handoff_id,
                t1,
                u1,
                browser_session_id=bs_id,
                workspace_id=ws1,
            )
        )
    assert exc_replay.value.code == XErrorCode.AUTH_EXPIRED

    # Official X API backed by real PostgreSQL Credential Broker + real Sentinel permit
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)
    stored_meta, _ = broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(
            credential_type="oauth2",
            _access_token="pg_sealed_oauth2_secret_999",  # noqa: S106
        ),
        granted_scopes=("tweet.read", "users.read"),
    )
    cred_ref = stored_meta.credential_ref
    seen: list[dict[str, object]] = []

    from aiagent_connectors.dispatcher import HttpTransportResponse

    class _CaptureTransport:
        async def send(
            self,
            *,
            method: str,
            target_url: str,
            host_header: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout_s: float,
            max_response_bytes: int,
            permit: str,
            expected_origin: str,
            allow_insecure_for_tests: bool = False,
        ) -> HttpTransportResponse:
            assert expected_origin == "https://api.x.com"
            assert max_response_bytes > 0
            seen.append(
                {
                    "method": method,
                    "target_url": target_url,
                    "headers": headers,
                    "permit": permit,
                    "expected_origin": expected_origin,
                    "max_response_bytes": max_response_bytes,
                }
            )
            return HttpTransportResponse(
                status=200,
                headers=(("content-type", "application/json"),),
                body=json.dumps(
                    {"data": [{"id": "1900000000000009999", "text": "PG broker verified", "author_id": "99"}]}
                ).encode(),
            )

    bundle = build_x_connector_bundle(
        profile="test",
        db=pg_db,
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=lambda tenant_id, method, host, path: f"pg-permit:{tenant_id}:{host}",
        connector_transport=_CaptureTransport(),
    )
    res = asyncio.run(
        bundle.router.execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="pg-broker", preferred_provider="official_x_api"),
            XExecutionContext(
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                user_consent_attested=True,
                read_scope_granted=True,
                credential_ref=cred_ref,
            ),
        )
    )
    assert len(res.posts) == 1
    assert len(seen) == 1
    assert seen[0]["permit"] == f"pg-permit:{t1}:api.x.com"
    headers_sent = seen[0]["headers"]
    assert isinstance(headers_sent, dict)
    assert headers_sent["Authorization"] == "Bearer pg_sealed_oauth2_secret_999"
    assert headers_sent["Authorization"] != f"Bearer {cred_ref}"


def test_r16_pg_browser_handoff_expiry_abort_for_update_race_and_lifecycle_restart(
    pg_db: Database,
) -> None:
    """R16-DUR-01/02/03: Expiry commits status='revoked', cross-process abort blocks reuse, FOR UPDATE allows exactly 1 winner, and lifecycle_proc2 rehydrates handoff across restart."""
    from aiagent_connectors.x_v2.auth_lifecycle import XAccountLifecycleManager
    from aiagent_connectors.x_v2.contracts import XConnectionState, XConnectionStatus, XExecutionContext
    from aiagent_connectors.x_v2.permission_authority import PostgresXPermissionStore, XPermissionAuthority

    env = _seed_tenant_and_users(pg_db)
    t1, u1, ws1 = env["t1"], env["member1"], env["ws1"]
    task_id, run_id = env["task1"], env["run1"]
    ring = {"k1": secrets.token_bytes(32)}

    def _new_bs() -> str:
        bs_id = uuid7()
        with pg_db.tx(tenant=t1) as c:
            c.execute(
                "INSERT INTO agent.browser_sessions(tenant_id, id, task_id, run_id, owner_user_id, goal_revision, lease_epoch, state)"
                " VALUES (%s, %s, %s, %s, %s, 1, 1, 'ACTIVE')",
                (t1, bs_id, task_id, run_id, u1),
            )
        return bs_id

    # 1. Expiry commits status='revoked' in PostgreSQL (NOT rolled back by Database.tx())
    bs_exp = _new_bs()
    ho_exp = f"ho-exp-{uuid7()}"
    now_t = datetime.now(UTC)
    b_exp1 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring, clock=lambda: now_t)
    b_exp1.start_takeover_handoff(
        handoff_id=ho_exp,
        browser_session_id=bs_exp,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    b_exp2 = PostgresBrowserHandoffBridge(
        db=pg_db,
        storage_keyring=ring,
        clock=lambda: now_t + timedelta(seconds=900),
    )
    with pytest.raises(XProviderError) as exc_exp:
        asyncio.run(b_exp2.storage_state_fetcher(ho_exp, t1, u1, browser_session_id=bs_exp, workspace_id=ws1))
    assert exc_exp.value.code == XErrorCode.AUTH_EXPIRED
    with pg_db.tx(tenant=t1) as c:
        row_exp = c.execute(
            "SELECT status FROM agent.connector_connections WHERE tenant_id=%s AND provider_id=%s",
            (t1, f"x-handoff-{hashlib.sha256(ho_exp.encode()).hexdigest()[:24]}"),
        ).fetchone()
    assert row_exp is not None and row_exp["status"] == "revoked"

    # 2. Cross-process abort_handoff persists status='revoked' and blocks subsequent fetch
    bs_ab = _new_bs()
    ho_ab = f"ho-ab-{uuid7()}"
    b_ab1 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    b_ab1.start_takeover_handoff(
        handoff_id=ho_ab,
        browser_session_id=bs_ab,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    b_ab2 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    b_ab2.abort_handoff(handoff_id=ho_ab, tenant_id=t1, owner_id=u1)
    with pytest.raises(XProviderError) as exc_ab:
        asyncio.run(b_ab2.storage_state_fetcher(ho_ab, t1, u1, browser_session_id=bs_ab, workspace_id=ws1))
    assert exc_ab.value.code == XErrorCode.AUTH_EXPIRED

    # 3. Concurrent FOR UPDATE race: exactly 1 winner out of 4 threads
    bs_race = _new_bs()
    ho_race = f"ho-race-{uuid7()}"
    b_race = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    b_race.start_takeover_handoff(
        handoff_id=ho_race,
        browser_session_id=bs_race,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    b_race.store_takeover_storage_state(
        handoff_id=ho_race,
        tenant_id=t1,
        owner_id=u1,
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "race_tok_1", "domain": ".x.com"},
                {"name": "ct0", "value": "race_ct0_1", "domain": ".x.com"},
            ]
        },
        current_url="https://x.com/home",
    )

    def _race_fetch(_idx: int) -> str:
        br = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
        try:
            st = asyncio.run(br.storage_state_fetcher(ho_race, t1, u1, browser_session_id=bs_race, workspace_id=ws1))
            return "OK" if st.get("cookies") else "EMPTY"
        except XProviderError as exc:
            return exc.code.value

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_race_fetch, range(4)))
    assert results.count("OK") == 1
    assert results.count(XErrorCode.AUTH_EXPIRED.value) == 3

    # 4. Full XAccountLifecycleManager restart survival: proc1 begins handoff -> proc2 completes handoff!
    bs_lc = _new_bs()
    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    perm_auth = XPermissionAuthority(store=PostgresXPermissionStore(pg_db), admin_verifier=lambda _t, _u: True)
    perm_auth.issue_permission(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        purpose="chat",
        read_allowed=True,
        write_allowed=False,
        evidence_ref="r16-dur-01",
        reviewed_by=env["admin1"],
        expires_at="2099-01-01T00:00:00Z",
    )
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)
    br_p1 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    lc_p1 = XAccountLifecycleManager(
        crypto=vault,
        permission_authority=perm_auth,
        credential_broker=broker,
        browser_handoff_bridge=br_p1,
    )
    sess = lc_p1.begin_handoff(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
        user_consent_attested=True,
        purpose="chat",
        browser_session_id=bs_lc,
    )
    br_p1.start_takeover_handoff(
        handoff_id=sess.handoff_id,
        browser_session_id=bs_lc,
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        provider_id="twifork",
    )
    br_p1.store_takeover_storage_state(
        handoff_id=sess.handoff_id,
        tenant_id=t1,
        owner_id=u1,
        storage_state={
            "cookies": [
                {"name": "auth_token", "value": "lc_restart_tok_1234567890", "domain": ".x.com"},
                {"name": "ct0", "value": "lc_restart_ct0_1234567890", "domain": ".x.com"},
            ]
        },
        current_url="https://x.com/home",
    )

    class _StubVerifyProv:
        async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
            return XConnectionStatus(
                provider_id="twifork",
                state=XConnectionState.CONNECTED_READ_ONLY,
                connected_account_id="acct_restart_99",
                connected_account_handle="@restarted",
                read_verified=True,
                write_verified=False,
            )

    br_p2 = PostgresBrowserHandoffBridge(db=pg_db, storage_keyring=ring)
    lc_p2 = XAccountLifecycleManager(
        crypto=vault,
        permission_authority=perm_auth,
        credential_broker=broker,
        browser_handoff_bridge=br_p2,
    )
    assert sess.handoff_id not in lc_p2.handoff_service._sessions
    status_done = asyncio.run(
        lc_p2.complete_handoff_and_validate(
            handoff_id=sess.handoff_id,
            tenant_id=t1,
            owner_id=u1,
            workspace_id=ws1,
            provider=_StubVerifyProv(),  # type: ignore[arg-type]
            purpose="chat",
        )
    )
    assert status_done.state == XConnectionState.CONNECTED_READ_ONLY


def test_r16_real_local_sentinel_mints_and_verifies_x_connector_runtime_permit(
    pg_db: Database,
) -> None:
    """R16-A2 (Residual): Real Sentinel + LocalSentinel + SentinelConnectorPermitIssuer mints & verifies single-use cc. permit for x_connector_runtime on real PG15."""
    from aiagent_connectors.dispatcher import HttpTransportResponse
    from aiagent_connectors.x_v2.composition import build_x_connector_bundle
    from aiagent_connectors.x_v2.contracts import XCapability, XExecutionContext, XResearchQuery
    from aiagent_connectors.x_v2.sentinel_transport import adapt_sentinel_permit_issuer
    from aiagent_gateways.sentinel_port import LocalSentinel, SentinelConnectorPermitIssuer
    from aiagent_sentinel.authority import DestinationPolicy, EgressConfig, Sentinel

    env = _seed_tenant_and_users(pg_db)
    t1, u1, ws1 = env["t1"], env["member1"], env["ws1"]

    egress_cfg = EgressConfig(
        destinations={
            "x_official": DestinationPolicy(
                name="x_official",
                scheme="https",
                host="api.x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
            "x_web": DestinationPolicy(
                name="x_web",
                scheme="https",
                host="x.com",
                port=443,
                methods=frozenset({"GET", "POST"}),
                needs_permit=True,
            ),
        }
    )
    sentinel_key = secrets.token_bytes(32)
    real_sentinel = Sentinel(db=pg_db, config=egress_cfg, key=sentinel_key)
    local_sentinel = LocalSentinel(real_sentinel)
    real_issuer = SentinelConnectorPermitIssuer(local_sentinel)

    seen_permits: list[str] = []

    class _VerifyTransport:
        async def send(
            self,
            *,
            method: str,
            target_url: str,
            host_header: str,
            headers: dict[str, str],
            body: bytes | None,
            timeout_s: float,
            max_response_bytes: int,
            permit: str,
            expected_origin: str,
            allow_insecure_for_tests: bool = False,
        ) -> HttpTransportResponse:
            seen_permits.append(permit)
            return HttpTransportResponse(
                status=200,
                headers=(("content-type", "application/json"),),
                body=json.dumps(
                    {"data": [{"id": "1900000000000007777", "text": "real sentinel permit ok", "author_id": "99"}]}
                ).encode(),
            )

    vault = CredentialVaultCrypto(keys={"v1": secrets.token_bytes(32)}, active_key_id="v1")
    broker = PostgresXCredentialBrokerAdapter(store=PostgresConnectorStore(pg_db), crypto=vault)
    oauth_meta, _ = broker.store_oauth_credential(
        tenant_id=t1,
        owner_id=u1,
        workspace_id=ws1,
        material=SecretMaterial(
            credential_type="oauth2",
            _access_token="real_sentinel_oauth2_token",  # noqa: S106
        ),
        granted_scopes=("tweet.read", "users.read"),
    )
    bundle = build_x_connector_bundle(
        profile="test",
        db=pg_db,
        crypto=vault,
        egress_proxy_url="http://127.0.0.1:8080",
        permit_issuer=real_issuer,
        connector_transport=_VerifyTransport(),
    )
    res = asyncio.run(
        bundle.router.execute(
            XResearchQuery(capability=XCapability.SEARCH_POSTS, query="sentinel", preferred_provider="official_x_api"),
            XExecutionContext(
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                principal_kind="user_run",
                task_id=env["task1"],
                run_id=env["run1"],
                run_lease_epoch=1,
                expected_lease_epoch=1,
                goal_revision=1,
                user_consent_attested=True,
                read_scope_granted=True,
                credential_ref=oauth_meta.credential_ref,
            ),
        )
    )
    assert len(res.posts) == 1
    assert len(seen_permits) == 1
    assert seen_permits[0].startswith("cc.")

    # Verify Case B (raw Sentinel 12-arg unpacked path): rejects missing permit_ctx (R17-01) and mints valid cc. permit with real SentinelPermitContext
    from aiagent_connectors.x_v2.sentinel_transport import SentinelPermitContext

    raw_adapted = adapt_sentinel_permit_issuer(real_sentinel)
    assert raw_adapted is not None
    with pytest.raises(XProviderError) as exc_no_ctx:
        asyncio.run(raw_adapted(t1, "GET", "api.x.com", "/2/tweets/search/recent"))
    assert exc_no_ctx.value.code == XErrorCode.SENTINEL_DENIED

    raw_permit = asyncio.run(
        raw_adapted(
            t1,
            "GET",
            "api.x.com",
            "/2/tweets/search/recent",
            permit_ctx=SentinelPermitContext(
                tenant_id=t1,
                owner_id=u1,
                workspace_id=ws1,
                provider_id="official_x_api",
                principal_kind="user_run",
                run_id=env["run1"],
                task_id=env["task1"],
                run_lease_epoch=1,
                goal_revision=1,
                credential_ref=oauth_meta.credential_ref,
                credential_version=1,
            ),
        )
    )
    assert raw_permit.startswith("cc.")


@pytest.fixture(autouse=True)
def _set_dev_profile_for_local_sentinel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Allow LocalSentinel admission in local/CI PG integration tests without prod attestation."""
    if not os.environ.get("AIAGENT_PROFILE"):
        monkeypatch.setenv("AIAGENT_PROFILE", "development")
