"""R4 unit tests: Unified X Authentication, Human Browser Handoff, Vault Storage, Leases, and Lifecycle."""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC, datetime
from typing import Any

import pytest
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.x_v2.auth_lifecycle import (
    MonitoringStopEvent,
    XAccountLifecycleManager,
    XBrowserHandoffService,
    evaluate_session_compatibility,
    extract_x_session_cookies_from_storage_state,
    reject_manual_credential_input,
)
from aiagent_connectors.x_v2.contracts import (
    XCapability,
    XConnectionState,
    XConnectionStatus,
    XCoverageReport,
    XErrorCode,
    XExecutionContext,
    XProviderError,
    XProviderId,
    XQueryResult,
    XResearchQuery,
)
from aiagent_core.logging import redact as redact_core_secrets


def _make_crypto() -> CredentialVaultCrypto:
    return CredentialVaultCrypto({"k-test-v1": secrets.token_bytes(32)}, "k-test-v1")


def _sample_storage_state(
    *,
    session_val: str | None = None,
    ct0_val: str | None = None,
    include_auth_cookie: bool = True,
) -> dict[str, Any]:
    resolved_auth = session_val if session_val is not None else f"val_{secrets.token_hex(8)}"
    resolved_ct0 = ct0_val if ct0_val is not None else f"ct0_{secrets.token_hex(8)}"
    cookies: list[dict[str, Any]] = [
        {"name": "guest_id", "value": "v1%3A999999", "domain": ".x.com"},
        {"name": "kdt", "value": "kdt_should_be_ignored", "domain": ".twitter.com"},
        {"name": "auth_token", "value": "evil_stolen_val", "domain": ".notx.com"},
        {"name": "ct0", "value": "evil_ct0", "domain": "evil-twitter.com"},
        {"name": "session_id", "value": "unrelated_site_cookie", "domain": ".example.com"},
    ]
    if include_auth_cookie:
        cookies.append({"name": "auth_token", "value": resolved_auth, "domain": ".x.com"})
    cookies.append({"name": "ct0", "value": resolved_ct0, "domain": ".twitter.com"})
    return {"cookies": cookies, "origins": []}


class _FakeVerifyProvider:
    def __init__(
        self,
        provider_id: XProviderId = "twifork",
        *,
        account_id: str = "1900000000000000100",
        username: str = "researcher_x",
        state: XConnectionState = XConnectionState.CONNECTED_READ_ONLY,
        raise_error: XProviderError | None = None,
    ) -> None:
        self._provider_id: XProviderId = provider_id
        self.account_id = account_id
        self.username = username
        self.state = state
        self.raise_error = raise_error
        self.verify_calls: list[XExecutionContext] = []

    @property
    def provider_id(self) -> XProviderId:
        return self._provider_id

    @property
    def provider_version(self) -> str:
        return "2.5.0-test"

    @property
    def requires_written_permission(self) -> bool:
        return self._provider_id in {"twifork", "twscrape"}

    def supported_capabilities(self) -> frozenset[XCapability]:
        return frozenset({XCapability.SESSION_VERIFY, XCapability.SEARCH_POSTS})

    async def verify_session(self, ctx: XExecutionContext) -> XConnectionStatus:
        self.verify_calls.append(ctx)
        if self.raise_error is not None:
            raise self.raise_error
        return XConnectionStatus(
            provider_id=self._provider_id,
            state=self.state,
            connected_account_id=self.account_id,
            connected_username=self.username,
            read_enabled=self.state in {XConnectionState.CONNECTED_READ_ONLY, XConnectionState.CONNECTED_READ_WRITE},
            write_enabled=self.state == XConnectionState.CONNECTED_READ_WRITE,
            last_validated_at=datetime.now(UTC).isoformat(),
        )

    async def execute(self, query: XResearchQuery, ctx: XExecutionContext) -> XQueryResult:
        del query, ctx
        return XQueryResult(
            coverage=XCoverageReport(
                complete=True,
                partial=False,
                returned_count=0,
                pages_read=0,
                provider_id=self._provider_id,
                provider_version=self.provider_version,
                source_query_kind="stub",
            )
        )


def test_storage_state_extraction_minimal_cookies_domain_filter_and_redaction() -> None:
    auth_val = f"auth_unique_{secrets.token_hex(6)}"
    ct0_val = f"ct0_unique_{secrets.token_hex(6)}"
    preferred_ct0 = f"ct0_xcom_{secrets.token_hex(6)}"
    state = _sample_storage_state(session_val=auth_val, ct0_val=ct0_val)
    # Add a newer x.com ct0 to ensure x.com takes precedence over legacy twitter.com
    state["cookies"].append({"name": "ct0", "value": preferred_ct0, "domain": ".x.com"})

    material = extract_x_session_cookies_from_storage_state(state)
    assert material.credential_type == "session_ref"
    assert set(material._cookies.keys()) == {"auth_token", "ct0"}
    assert material._cookies["auth_token"] == auth_val
    assert material._cookies["ct0"] == preferred_ct0

    # Secret values must be registered with aiagent_core.logging.register_secret()
    log_line = f"leaked auth={auth_val} ct0={preferred_ct0}"
    redacted = redact_core_secrets(log_line)
    assert auth_val not in redacted
    assert preferred_ct0 not in redacted

    # Missing auth_token must be rejected
    missing_state = _sample_storage_state(include_auth_cookie=False)
    with pytest.raises(XProviderError) as err:
        extract_x_session_cookies_from_storage_state(missing_state)
    assert err.value.code == XErrorCode.LOGIN_REQUIRED

    # Raw manual cookie/password submission from chat/UI is explicitly rejected
    with pytest.raises(XProviderError) as manual_err:
        reject_manual_credential_input("chat_prompt")
    assert manual_err.value.code == XErrorCode.BLOCKED_POLICY

    with pytest.raises(XProviderError) as svc_err:
        XBrowserHandoffService.reject_manual_credential_input("ui_form")
    assert svc_err.value.code == XErrorCode.BLOCKED_POLICY


@pytest.mark.asyncio
async def test_full_lifecycle_policy_gate_handoff_reauth_relogin_and_revoke() -> None:
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    provider = _FakeVerifyProvider("twifork", account_id="1900000000000000100", username="alice_x")

    assert mgr.get_ui_status("t1", "u1", "twifork").state == XConnectionState.DISCONNECTED

    # 1. Policy gate blocks without written_permission_attested
    with pytest.raises(XProviderError) as err_perm:
        mgr.begin_handoff(
            "t1",
            "u1",
            provider_id="twifork",
            written_permission_attested=False,
            user_consent_attested=True,
        )
    assert err_perm.value.code == XErrorCode.BLOCKED_POLICY
    assert mgr.get_ui_status("t1", "u1", "twifork").state == XConnectionState.BLOCKED_POLICY

    # 2. Policy gate blocks without user_consent_attested
    with pytest.raises(XProviderError) as err_consent:
        mgr.begin_handoff(
            "t1",
            "u1",
            provider_id="twifork",
            written_permission_attested=True,
            user_consent_attested=False,
        )
    assert err_consent.value.code == XErrorCode.BLOCKED_POLICY

    # 3. Valid policy attestations -> WAITING_USER_LOGIN
    session = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    assert session.state == XConnectionState.WAITING_USER_LOGIN
    assert mgr.get_ui_status("t1", "u1", "twifork").state == XConnectionState.WAITING_USER_LOGIN

    # 4. Complete handoff & validate -> CONNECTED_READ_ONLY
    status = await mgr.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=provider,
        storage_state=_sample_storage_state(),
    )
    assert status.state == XConnectionState.CONNECTED_READ_ONLY
    assert status.connected_account_id == "1900000000000000100"
    assert status.read_enabled is True
    assert status.write_enabled is False

    # 5. Auth expiry -> NEEDS_REAUTH
    expired_status = await mgr.mark_auth_expired("t1", "u1", "twifork", reason="http_401_expired")
    assert expired_status.state == XConnectionState.NEEDS_REAUTH
    assert expired_status.reason_code == "http_401_expired"
    assert expired_status.read_enabled is False

    with pytest.raises(XProviderError) as lease_err:
        async with mgr.acquire_provider_lease("t1", "u1", "twifork"):
            pass
    assert lease_err.value.code == XErrorCode.NEEDS_REAUTH

    # 6. Re-login with same account succeeds
    relogin_session = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    reconnected = await mgr.complete_handoff_and_validate(
        handoff_id=relogin_session.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=provider,
        storage_state=_sample_storage_state(),
    )
    assert reconnected.state == XConnectionState.CONNECTED_READ_ONLY
    assert reconnected.connected_account_id == "1900000000000000100"

    # 7. Disconnect & revoke -> REVOKED
    revoked_statuses = await mgr.disconnect_and_revoke("t1", "u1", "twifork")
    assert all(s.state == XConnectionState.REVOKED for s in revoked_statuses)
    assert mgr.get_ui_status("t1", "u1", "twifork").state == XConnectionState.REVOKED


@pytest.mark.asyncio
async def test_vault_encryption_roundtrip_and_tenant_owner_isolation() -> None:
    auth_val = f"auth_plaintext_{secrets.token_hex(8)}"
    ct0_val = f"ct0_plaintext_{secrets.token_hex(8)}"
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    provider = _FakeVerifyProvider("twifork", account_id="1900000000000000200")

    session = mgr.begin_handoff(
        "tenant_alpha",
        "owner_alice",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    await mgr.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="tenant_alpha",
        owner_id="owner_alice",
        provider=provider,
        storage_state=_sample_storage_state(session_val=auth_val, ct0_val=ct0_val),
    )

    # Vault ciphertext must NOT contain plaintext auth_token or ct0
    ciphertext = mgr.inspect_vault_ciphertext("tenant_alpha", "owner_alice", "twifork")
    assert ciphertext is not None and len(ciphertext) > 0
    assert auth_val.encode() not in ciphertext
    assert ct0_val.encode() not in ciphertext

    # Legitimate owner lease roundtrip decrypts exact cookies
    async with mgr.acquire_provider_lease("tenant_alpha", "owner_alice", "twifork") as lease:
        cookies = lease.get_cookies()
        assert cookies == {"auth_token": auth_val, "ct0": ct0_val}
        cred_ref = lease.credential_ref

    # Cross-tenant access using leaked credential_ref raises TENANT_ISOLATION_VIOLATION
    with pytest.raises(XProviderError) as tenant_err:
        async with mgr.acquire_provider_lease(
            "tenant_beta",
            "owner_alice",
            "twifork",
            credential_ref=cred_ref,
        ):
            pass
    assert tenant_err.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION

    # Cross-owner access within same tenant raises TENANT_ISOLATION_VIOLATION
    with pytest.raises(XProviderError) as owner_err:
        async with mgr.acquire_provider_lease(
            "tenant_alpha",
            "owner_bob",
            "twifork",
            credential_ref=cred_ref,
        ):
            pass
    assert owner_err.value.code == XErrorCode.TENANT_ISOLATION_VIOLATION


@pytest.mark.asyncio
async def test_single_flight_lease_serialization_and_ct0_conflict_separation() -> None:
    assert evaluate_session_compatibility(("twifork", "twscrape")) == "shared_serialized"
    assert evaluate_session_compatibility(("twifork", "twscrape"), ct0_conflict_detected=True) == (
        "separated_per_provider"
    )

    shared_auth = f"shared_{secrets.token_hex(6)}"
    shared_ct0 = f"ct0_{secrets.token_hex(6)}"
    isolated_ts_auth = f"isolated_{secrets.token_hex(6)}"
    isolated_ts_ct0 = f"ct0_iso_{secrets.token_hex(6)}"

    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    tf_provider = _FakeVerifyProvider("twifork", account_id="1900000000000000300")
    ts_provider = _FakeVerifyProvider("twscrape", account_id="1900000000000000300")

    # Single Human Browser Handoff authorizes BOTH twifork and twscrape in shared_serialized mode
    session = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    await mgr.complete_handoff_and_validate(
        handoff_id=session.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=tf_provider,
        storage_state=_sample_storage_state(session_val=shared_auth, ct0_val=shared_ct0),
    )
    assert mgr.get_ui_status("t1", "u1", "twifork").state == XConnectionState.CONNECTED_READ_ONLY
    assert mgr.get_ui_status("t1", "u1", "twscrape").state == XConnectionState.CONNECTED_READ_ONLY

    # Verify strict single-flight serialization (no concurrent overlap between twifork and twscrape)
    timeline: list[str] = []
    active_holders = 0
    max_concurrent = 0

    async def _worker(pid: XProviderId, hold_s: float) -> None:
        nonlocal active_holders, max_concurrent
        async with mgr.acquire_provider_lease("t1", "u1", pid) as lease:
            active_holders += 1
            max_concurrent = max(max_concurrent, active_holders)
            timeline.append(f"enter:{pid}")
            assert lease.get_cookies()["auth_token"] == shared_auth
            await asyncio.sleep(hold_s)
            timeline.append(f"exit:{pid}")
            active_holders -= 1

    await asyncio.gather(_worker("twifork", 0.05), _worker("twscrape", 0.05))
    assert max_concurrent == 1
    assert timeline[0].startswith("enter:") and timeline[1].startswith("exit:")
    assert timeline[2].startswith("enter:") and timeline[3].startswith("exit:")

    # Report ct0 conflict on twscrape -> automatic separation per provider
    stop_events: list[MonitoringStopEvent] = []
    mgr.register_monitoring_stop_callback(stop_events.append)

    conflict_status = await mgr.report_ct0_conflict("t1", "u1", "twscrape")
    assert conflict_status.state == XConnectionState.NEEDS_REAUTH
    assert mgr.is_ct0_conflict_detected("t1", "u1", "twscrape") is True
    assert mgr.get_session_mode("t1", "u1", "twscrape") == "separated_per_provider"
    assert mgr.get_session_mode("t1", "u1", "twifork") == "separated_per_provider"
    assert len(stop_events) == 1 and stop_events[0].provider_id == "twscrape"

    # twifork remains connected on its isolated provider-scoped Vault record
    async with mgr.acquire_provider_lease("t1", "u1", "twifork") as tf_lease:
        assert tf_lease.session_mode == "separated_per_provider"
        assert tf_lease.get_cookies()["auth_token"] == shared_auth

    # twscrape requires independent re-auth
    with pytest.raises(XProviderError) as ts_err:
        async with mgr.acquire_provider_lease("t1", "u1", "twscrape"):
            pass
    assert ts_err.value.code == XErrorCode.NEEDS_REAUTH

    # Independent re-auth for twscrape uses separated_per_provider and distinct cookies
    ts_handoff = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twscrape",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    assert ts_handoff.session_mode == "separated_per_provider"
    await mgr.complete_handoff_and_validate(
        handoff_id=ts_handoff.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=ts_provider,
        storage_state=_sample_storage_state(session_val=isolated_ts_auth, ct0_val=isolated_ts_ct0),
    )
    async with mgr.acquire_provider_lease("t1", "u1", "twscrape") as ts_lease:
        assert ts_lease.get_cookies()["auth_token"] == isolated_ts_auth
    async with mgr.acquire_provider_lease("t1", "u1", "twifork") as tf_lease2:
        assert tf_lease2.get_cookies()["auth_token"] == shared_auth


@pytest.mark.asyncio
async def test_account_mismatch_on_relogin_is_rejected_and_transitions_to_needs_reauth() -> None:
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    original_provider = _FakeVerifyProvider("twifork", account_id="1900000000000000400", username="orig_user")
    wrong_provider = _FakeVerifyProvider("twifork", account_id="1900000000000000999", username="wrong_user")

    h1 = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    await mgr.complete_handoff_and_validate(
        handoff_id=h1.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=original_provider,
        storage_state=_sample_storage_state(),
    )

    await mgr.mark_auth_expired("t1", "u1", "twifork", reason="cookie_expired")
    h2 = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )

    with pytest.raises(XProviderError) as mismatch_err:
        await mgr.complete_handoff_and_validate(
            handoff_id=h2.handoff_id,
            tenant_id="t1",
            owner_id="u1",
            provider=wrong_provider,
            storage_state=_sample_storage_state(),
        )
    assert mismatch_err.value.code == XErrorCode.NEEDS_REAUTH

    st = mgr.get_ui_status("t1", "u1", "twifork")
    assert st.state == XConnectionState.NEEDS_REAUTH
    assert st.reason_code == "account_mismatch"
    assert st.connected_account_id == "1900000000000000400"


@pytest.mark.asyncio
async def test_disconnect_revoke_wipes_credentials_and_triggers_monitoring_stop_and_ui_has_zero_secrets() -> None:
    auth_val = f"auth_super_{secrets.token_hex(8)}"
    ct0_val = f"ct0_super_{secrets.token_hex(8)}"
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    provider = _FakeVerifyProvider("twifork", account_id="1900000000000000500", username="monitor_user")

    sync_events: list[MonitoringStopEvent] = []
    async_events: list[MonitoringStopEvent] = []

    def _on_stop_sync(ev: MonitoringStopEvent) -> None:
        sync_events.append(ev)

    async def _on_stop_async(ev: MonitoringStopEvent) -> None:
        await asyncio.sleep(0)
        async_events.append(ev)

    mgr.register_monitoring_stop_callback(_on_stop_sync)
    mgr.register_monitoring_stop_callback(_on_stop_async)

    handoff = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    status = await mgr.complete_handoff_and_validate(
        handoff_id=handoff.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=provider,
        storage_state=_sample_storage_state(session_val=auth_val, ct0_val=ct0_val),
    )

    # UI status JSON must contain ZERO secret substrings
    serialized_ui = status.model_dump_json()
    assert auth_val not in serialized_ui
    assert ct0_val not in serialized_ui
    assert "auth_token" not in serialized_ui
    assert "ct0" not in serialized_ui

    # Acquire active lease, then disconnect while lease is held
    lease = await mgr.acquire_provider_lease("t1", "u1", "twifork")
    assert auth_val not in repr(lease)
    assert ct0_val not in repr(lease)

    await mgr.disconnect_and_revoke("t1", "u1")

    # Active lease is immediately revoked and wiped
    assert lease.is_revoked is True
    with pytest.raises(XProviderError) as revoked_lease_err:
        lease.get_cookies()
    assert revoked_lease_err.value.code == XErrorCode.AUTH_EXPIRED
    lease.release()

    # Vault record is permanently wiped -> subsequent lease fails (zero reuse)
    assert mgr.inspect_vault_ciphertext("t1", "u1", "twifork") is None
    with pytest.raises(XProviderError) as post_revoke_err:
        async with mgr.acquire_provider_lease("t1", "u1", "twifork"):
            pass
    assert post_revoke_err.value.code == XErrorCode.AUTH_EXPIRED

    # Monitoring stop callbacks were invoked for both sync and async listeners
    assert any(ev.new_state == XConnectionState.REVOKED and ev.provider_id == "twifork" for ev in sync_events)
    assert any(ev.new_state == XConnectionState.REVOKED and ev.provider_id == "twifork" for ev in async_events)


@pytest.mark.asyncio
async def test_p1_7_acquire_lease_reacquires_updated_lock_when_session_mode_changes() -> None:
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    tf_provider = _FakeVerifyProvider("twifork", account_id="1900000000000000777")

    handoff = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
    )
    await mgr.complete_handoff_and_validate(
        handoff_id=handoff.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=tf_provider,
        storage_state=_sample_storage_state(),
    )

    # Hold the shared_serialized lock via lease1
    lease1 = await mgr.acquire_provider_lease("t1", "u1", "twifork")
    assert lease1.session_mode == "shared_serialized"

    # Start lease2 waiter which blocks on the shared_serialized lock
    waiter = asyncio.create_task(mgr.acquire_provider_lease("t1", "u1", "twifork").__aenter__())
    await asyncio.sleep(0.02)

    # While waiter is blocked on the shared lock, ct0 conflict separates twifork to separated_per_provider
    await mgr.report_ct0_conflict("t1", "u1", "twscrape")
    assert mgr.get_session_mode("t1", "u1", "twifork") == "separated_per_provider"

    # Release lease1 so waiter wakes up, detects session_mode change, releases stale lock, and acquires separated lock
    lease1.release()
    lease2 = await asyncio.wait_for(waiter, timeout=2.0)
    try:
        assert lease2.session_mode == "separated_per_provider"
        expected_sep_lock = mgr._lock_for(
            tenant_id="t1",
            owner_id="u1",
            workspace_id="default",
            connected_account_id="1900000000000000777",
            provider_id="twifork",
            session_mode="separated_per_provider",
        )
        assert lease2._lock is expected_sep_lock
        assert expected_sep_lock.locked() is True
    finally:
        lease2.release()


@pytest.mark.asyncio
async def test_p2_4_shared_serialized_never_enables_write_on_twscrape_peer() -> None:
    mgr = XAccountLifecycleManager(crypto=_make_crypto())
    tf_provider = _FakeVerifyProvider(
        "twifork",
        account_id="1900000000000000888",
        state=XConnectionState.CONNECTED_READ_WRITE,
    )

    handoff = mgr.begin_handoff(
        "t1",
        "u1",
        provider_id="twifork",
        written_permission_attested=True,
        user_consent_attested=True,
        requested_scope="read_write",
    )
    tf_status = await mgr.complete_handoff_and_validate(
        handoff_id=handoff.handoff_id,
        tenant_id="t1",
        owner_id="u1",
        provider=tf_provider,
        storage_state=_sample_storage_state(),
        write_scope_granted=True,
    )
    assert tf_status.state == XConnectionState.CONNECTED_READ_WRITE
    assert tf_status.write_enabled is True

    # twscrape peer MUST remain strictly CONNECTED_READ_ONLY with write_enabled=False
    ts_status = mgr.get_ui_status("t1", "u1", "twscrape")
    assert ts_status.state == XConnectionState.CONNECTED_READ_ONLY
    assert ts_status.read_enabled is True
    assert ts_status.write_enabled is False

    with pytest.raises(XProviderError) as err_w:
        async with mgr.acquire_provider_lease("t1", "u1", "twscrape", scope="read_write"):
            pass
    assert err_w.value.code == XErrorCode.BLOCKED_POLICY
