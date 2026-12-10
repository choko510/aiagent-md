"""R7 unit tests: Controlled X write operations, default-disabled policy, hash-bound approval, idempotency, UNKNOWN reconciliation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_connectors.x_v2.contracts import XCapability, XErrorCode, XExecutionContext, XProviderError
from aiagent_connectors.x_v2.write_controller import (
    XControlledWriteController,
    XEffectLedger,
    XWriteAction,
    XWriteApproval,
    XWritePolicyConfig,
    XWriteRequest,
)


def _ctx(*, write_scope: bool = True, epoch: int = 3, tenant: str = "t1", owner: str = "u1") -> XExecutionContext:
    return XExecutionContext(
        tenant_id=tenant,
        owner_id=owner,
        run_id="run_1",
        run_lease_epoch=epoch,
        expected_lease_epoch=epoch,
        written_permission_attested=True,
        user_consent_attested=True,
        read_scope_granted=True,
        write_scope_granted=write_scope,
    )


def _enabled_controller(now: datetime | None = None) -> XControlledWriteController:
    fixed_now = now or datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    policy = XWritePolicyConfig(
        writes_enabled=True,
        owner_approved_operations=frozenset(XWriteAction),
    )
    return XControlledWriteController(policy=policy, clock=lambda: fixed_now)


@pytest.mark.asyncio
async def test_default_disabled_and_read_scope_separation_and_bulk_rejection() -> None:
    default_ctrl = XControlledWriteController()
    req = XWriteRequest(action=XWriteAction.CREATE_POST, idempotency_key="idem_00000001", text="hello")

    # Default disabled
    with pytest.raises(XProviderError) as err1:
        default_ctrl.prepare_preview(req, _ctx())
    assert err1.value.code == XErrorCode.BLOCKED_POLICY

    # Enabled policy, but read_scope only (write_scope_granted=False)
    ctrl = _enabled_controller()
    with pytest.raises(XProviderError) as err2:
        ctrl.prepare_preview(req, _ctx(write_scope=False))
    assert err2.value.code == XErrorCode.BLOCKED_POLICY

    # Bulk targets strictly rejected
    bulk_req = XWriteRequest(
        action=XWriteAction.FOLLOW,
        idempotency_key="idem_bulk_001",
        target_user_id="12345",
        bulk_targets=("12345", "12346", "12347"),
    )
    with pytest.raises(XProviderError) as err3:
        ctrl.prepare_preview(bulk_req, _ctx())
    assert err3.value.code == XErrorCode.BLOCKED_POLICY


@pytest.mark.asyncio
async def test_preview_approval_hash_binding_expiry_fence_and_idempotency() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    ctrl = _enabled_controller(now)
    ctx = _ctx(epoch=5)
    req = XWriteRequest(
        action=XWriteAction.REPLY,
        idempotency_key="idem_reply_001",
        target_post_id="1900000000000000001",
        text="Thanks for sharing!",
    )
    preview = ctrl.prepare_preview(req, ctx)
    approval = XWriteApproval(
        approval_id="appr_001",
        tenant_id="t1",
        owner_id="u1",
        approved_by="u1",
        payload_hash=preview.payload_hash,
        approved_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=5)).isoformat(),
        run_lease_epoch=5,
    )

    calls = 0

    async def fake_exec(cap: XCapability, payload: dict[str, Any], c: XExecutionContext) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"post_id": "1900000000000000999", "status": "created"}

    # Tampered text after approval -> hash mismatch rejected
    tampered = req.model_copy(update={"text": "Tampered text!"})
    with pytest.raises(XProviderError) as err_tamper:
        await ctrl.execute_approved_write(tampered, approval, ctx, executor=fake_exec)
    assert err_tamper.value.code == XErrorCode.BLOCKED_POLICY
    assert calls == 0

    # Expired approval rejected
    expired_appr = approval.model_copy(update={"expires_at": (now - timedelta(seconds=1)).isoformat()})
    with pytest.raises(XProviderError) as err_exp:
        await ctrl.execute_approved_write(req, expired_appr, ctx, executor=fake_exec)
    assert err_exp.value.code == XErrorCode.BLOCKED_POLICY

    # Stale RunFence rejected
    stale_appr = approval.model_copy(update={"run_lease_epoch": 4})
    with pytest.raises(XProviderError) as err_fence:
        await ctrl.execute_approved_write(req, stale_appr, ctx, executor=fake_exec)
    assert err_fence.value.code == XErrorCode.STALE_RUN_FENCE

    # Happy path execution
    receipt = await ctrl.execute_approved_write(req, approval, ctx, executor=fake_exec)
    assert calls == 1
    assert receipt.remote_post_id == "1900000000000000999"
    assert receipt.replayed_idempotent is False

    # Duplicate write with same idempotency_key returns cached receipt with 0 extra provider calls
    replayed = await ctrl.execute_approved_write(req, approval, ctx, executor=fake_exec)
    assert calls == 1
    assert replayed.replayed_idempotent is True
    assert replayed.receipt_id == receipt.receipt_id


@pytest.mark.asyncio
async def test_unknown_effect_blocks_auto_resend_and_reconciles() -> None:
    now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    ctrl = _enabled_controller(now)
    ctx = _ctx()
    req = XWriteRequest(action=XWriteAction.CREATE_POST, idempotency_key="idem_unknown_01", text="Post during timeout")
    preview = ctrl.prepare_preview(req, ctx)
    approval = XWriteApproval(
        approval_id="appr_unk_01",
        tenant_id="t1",
        owner_id="u1",
        approved_by="u1",
        payload_hash=preview.payload_hash,
        approved_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=5)).isoformat(),
        run_lease_epoch=3,
    )

    async def timeout_exec(cap: XCapability, payload: dict[str, Any], c: XExecutionContext) -> dict[str, Any]:
        raise XProviderError(XErrorCode.TIMEOUT, "socket closed after send", provider_id="twifork", capability=cap)

    with pytest.raises(XProviderError) as err_unk:
        await ctrl.execute_approved_write(req, approval, ctx, executor=timeout_exec)
    assert err_unk.value.code == XErrorCode.UNKNOWN_EFFECT

    # Ledger snapshot/restore preserves UNKNOWN state
    restored_ledger = XEffectLedger.from_snapshot_json(ctrl.ledger.snapshot_json())
    ctrl2 = XControlledWriteController(policy=ctrl.policy, ledger=restored_ledger, clock=lambda: now)

    # Auto-resend strictly forbidden while UNKNOWN
    with pytest.raises(XProviderError) as err_resend:
        await ctrl2.execute_approved_write(req, approval, ctx, executor=timeout_exec)
    assert err_resend.value.code == XErrorCode.UNKNOWN_EFFECT

    # Reconcile confirms post actually landed on X -> transitions to COMMITTED
    reconciled = await ctrl2.reconcile_unknown(
        tenant_id="t1",
        owner_id="u1",
        idempotency_key="idem_unknown_01",
        lookup_fn=lambda rec: _async_return({"post_id": "1900000000000001234"}),
    )
    assert reconciled.state == "COMMITTED"
    assert reconciled.receipt is not None
    assert reconciled.receipt.reconciled_from_unknown is True
    assert reconciled.receipt.remote_post_id == "1900000000000001234"


async def _async_return(val: dict[str, Any] | None) -> dict[str, Any] | None:
    return val


@pytest.mark.asyncio
async def test_write_controller_to_twifork_adapter_payload_alignment_and_unfollow() -> None:
    """Regression for P1-1: verify all write actions align payload keys and UNFOLLOW calls unfollow_user()."""
    from types import SimpleNamespace

    from aiagent_connectors.x_v2.sentinel_transport import SentinelEgressPolicy
    from aiagent_connectors.x_v2.twifork_adapter import TwiForkProvider

    calls: list[tuple[str, dict[str, Any]]] = []

    async def _noop_close() -> None:
        return None

    class _FakeTwiForkClient:
        http = SimpleNamespace(aclose=_noop_close)

        async def create_tweet(
            self,
            *,
            text: str,
            reply_to: str | None = None,
            attachment_url: str | None = None,
            media_ids: Any = None,
        ) -> Any:
            calls.append(("create_tweet", {"text": text, "reply_to": reply_to, "attachment_url": attachment_url}))
            return SimpleNamespace(id="1900000000000000999")

        async def favorite_tweet(self, post_id: str) -> None:
            calls.append(("favorite_tweet", {"post_id": post_id}))

        async def retweet(self, post_id: str) -> None:
            calls.append(("retweet", {"post_id": post_id}))

        async def bookmark_tweet(self, post_id: str) -> None:
            calls.append(("bookmark_tweet", {"post_id": post_id}))

        async def follow_user(self, user_id: str) -> Any:
            calls.append(("follow_user", {"user_id": user_id}))
            return SimpleNamespace(id=user_id)

        async def unfollow_user(self, user_id: str) -> Any:
            calls.append(("unfollow_user", {"user_id": user_id}))
            return SimpleNamespace(id=user_id)

        async def delete_tweet(self, post_id: str) -> None:
            calls.append(("delete_tweet", {"post_id": post_id}))

        async def send_dm(self, user_id: str, text: str) -> Any:
            calls.append(("send_dm", {"user_id": user_id, "text": text}))
            return SimpleNamespace(id="dm_999")

    async def _cookie_provider(ctx: XExecutionContext) -> dict[str, str]:
        return {"auth_token": "tok_test", "ct0": "ct0_test"}

    provider = TwiForkProvider(
        cookie_provider=_cookie_provider,
        egress_policy=SentinelEgressPolicy(permit_verifier=lambda t, m, h, p: True),
        enable_write_capabilities=True,
    )
    provider._build_client = lambda ctx, cookies: _FakeTwiForkClient()  # type: ignore[method-assign]

    all_actions = frozenset(XWriteAction)
    ctrl = XControlledWriteController(
        policy=XWritePolicyConfig(writes_enabled=True, owner_approved_operations=all_actions)
    )
    ctx = _ctx()

    cases = [
        XWriteRequest(
            action=XWriteAction.REPLY, idempotency_key="align_reply", text="Hi", target_post_id="1900000000000000010"
        ),
        XWriteRequest(
            action=XWriteAction.QUOTE,
            idempotency_key="align_quote",
            text="Quoting",
            attachment_url="https://x.com/a/status/1900000000000000010",
        ),
        XWriteRequest(action=XWriteAction.LIKE, idempotency_key="align_like", target_post_id="1900000000000000010"),
        XWriteRequest(action=XWriteAction.REPOST, idempotency_key="align_repost", target_post_id="1900000000000000010"),
        XWriteRequest(action=XWriteAction.BOOKMARK, idempotency_key="align_bmk", target_post_id="1900000000000000010"),
        XWriteRequest(action=XWriteAction.FOLLOW, idempotency_key="align_follow", target_user_id="9007199254740993"),
        XWriteRequest(
            action=XWriteAction.UNFOLLOW, idempotency_key="align_unfollow", target_user_id="9007199254740993"
        ),
        XWriteRequest(
            action=XWriteAction.DELETE_POST, idempotency_key="align_del", target_post_id="1900000000000000010"
        ),
        XWriteRequest(
            action=XWriteAction.SEND_DM, idempotency_key="align_dm", target_user_id="9007199254740993", text="Hello DM"
        ),
    ]
    for req in cases:
        prev = ctrl.prepare_preview(req, ctx)
        appr = XWriteApproval(
            approval_id=f"appr_{req.idempotency_key}",
            tenant_id="t1",
            owner_id="u1",
            approved_by="u1",
            payload_hash=prev.payload_hash,
            approved_at="2026-12-10T01:00:00Z",
            expires_at=prev.expires_at,
            run_lease_epoch=ctx.run_lease_epoch,
        )
        res = await ctrl.execute_approved_write(req, appr, ctx, executor=provider.execute_write)
        assert res.replayed_idempotent is False

    call_names = [name for name, _ in calls]
    assert call_names == [
        "create_tweet",
        "create_tweet",
        "favorite_tweet",
        "retweet",
        "bookmark_tweet",
        "follow_user",
        "unfollow_user",
        "delete_tweet",
        "send_dm",
    ]
    assert calls[0][1]["reply_to"] == "1900000000000000010"
    assert calls[1][1]["attachment_url"] == "https://x.com/a/status/1900000000000000010"
    assert calls[5] == ("follow_user", {"user_id": "9007199254740993"})
    assert calls[6] == ("unfollow_user", {"user_id": "9007199254740993"})
