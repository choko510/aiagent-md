"""Wave 3 R2 remediation minimal regression matrix (A1, A2, B1, B2, B3, C1, C2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.mcp_registry import InMemoryMcpRegistryStore, configured_runtime_mcp_provider
from aiagent_automation.change_intelligence import ChangeSeriesKey
from aiagent_domain import uuid7
from aiagent_gateways.device_dispatch import (
    DEVICE_RECEIPT_DOMAIN,
    ActiveDeviceRegistry,
    DeviceOutcomeUnknown,
    RpcDeviceDispatcher,
    verify_device_signed_receipt,
)
from aiagent_gateways.device_executor import DeviceExecutor
from aiagent_gateways.executors import ExecutorUnknown
from aiagent_intelligence import CanonicalEvidenceResolver, Principal
from aiagent_web_extraction import (
    resolve_locator_node_against_bytes,
    to_canonical_observation_snapshot,
)
from aiagent_web_extraction.contracts import EvidenceLocator, ExtractedField, ExtractRequest, ResponseArtifact
from aiagent_web_extraction.service import InMemoryWebArtifactStore, OwnerPrincipal
from aiagent_web_extraction.worker import SubprocessWebExtractionWorker
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException

TENANT_R2 = "018f0000-0000-7000-8000-000000000101"
USER_R2 = "018f0000-0000-7000-8000-000000000102"
WS_R2 = "018f0000-0000-7000-8000-000000000103"


def _signed_receipt_raw(priv: Ed25519PrivateKey, raw_json: str) -> str:
    return priv.sign(DEVICE_RECEIPT_DOMAIN + raw_json.encode("utf-8")).hex()


# ------------------------------------------------------------------ A1: R2-DEV-01
def test_r2_a1_device_receipt_requires_exact_operation_and_args_sha256() -> None:
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    device_id = uuid7()
    dispatch_id = uuid7()
    intent_id = uuid7()
    attempt_id = uuid7()
    args_sha = hashlib.sha256(b'{"deviceId":"' + device_id.encode() + b'"}').hexdigest()

    base = {
        "version": "1.0",
        "dispatchId": dispatch_id,
        "toolIntentId": intent_id,
        "attemptId": attempt_id,
        "deviceId": device_id,
        "tenantId": TENANT_R2,
        "ownerUserId": USER_R2,
        "operation": "desktop_enumerate_windows",
        "argsSha256": args_sha,
        "status": "COMPLETED",
        "receipt": "rc-a1-1",
    }

    def _verify(raw_json: str) -> None:
        sig_hex = _signed_receipt_raw(priv, raw_json)
        verify_device_signed_receipt(
            pub,
            {
                "receipt": "rc-a1-1",
                "receiptPayload": raw_json,
                "receiptSignatureHex": sig_hex,
            },
            expected_tenant_id=TENANT_R2,
            expected_owner_user_id=USER_R2,
            expected_device_id=device_id,
            expected_tool_intent_id=intent_id,
            expected_dispatch_id=dispatch_id,
            expected_operation="desktop_enumerate_windows",
            expected_args_sha256=args_sha,
        )

    # Exact match passes
    _verify(json.dumps(base, separators=(",", ":")))

    # Missing/null/mismatched operation rejected
    no_op = {k: v for k, v in base.items() if k != "operation"}
    for bad_payload in (
        json.dumps(no_op, separators=(",", ":")),
        json.dumps({**base, "operation": None}, separators=(",", ":")),
        json.dumps({**base, "operation": "desktop_screenshot"}, separators=(",", ":")),
    ):
        with pytest.raises(DeviceOutcomeUnknown):
            _verify(bad_payload)

    # Missing/null/mismatched argsSha256 rejected
    no_sha = {k: v for k, v in base.items() if k != "argsSha256"}
    for bad_payload in (
        json.dumps(no_sha, separators=(",", ":")),
        json.dumps({**base, "argsSha256": None}, separators=(",", ":")),
        json.dumps({**base, "argsSha256": "0" * 64}, separators=(",", ":")),
    ):
        with pytest.raises(DeviceOutcomeUnknown):
            _verify(bad_payload)

    # Duplicate JSON keys rejected (parity with WSS strict parser)
    dup_json = (
        f'{{"version":"1.0","dispatchId":"{dispatch_id}","toolIntentId":"{intent_id}",'
        f'"deviceId":"{device_id}","tenantId":"{TENANT_R2}","ownerUserId":"{USER_R2}",'
        f'"operation":"desktop_enumerate_windows","operation":"desktop_screenshot",'
        f'"argsSha256":"{args_sha}","status":"COMPLETED","receipt":"rc-a1-1"}}'
    )
    with pytest.raises(DeviceOutcomeUnknown):
        _verify(dup_json)


# ------------------------------------------------------------------ A2: R2-DEV-02
def test_r2_a2_cache_empty_lookup_preserves_signed_receipt_through_executor_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from backend.device_gateway.relay_rpc import build_device_relay_server
    from test_device_executor_and_routes import OWNER_A, _FakeDeviceDb
    from test_device_executor_and_routes import TENANT_A as DT_A
    from test_device_executor_and_routes import WORKSPACE_A as DW_A

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    monkeypatch.setattr("aiagent_gateways.device_executor.control.check_current", lambda _c, _cl: None)
    monkeypatch.setattr("aiagent_gateways.device_executor.control.scope_active", lambda *_a: True)

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    wrong_priv = Ed25519PrivateKey.generate()
    db = _FakeDeviceDb()
    dev_id = uuid7()
    task_id = uuid7()
    run_id = uuid7()
    now = datetime.now(tz=UTC)
    db.tasks[task_id] = {"tenant_id": DT_A, "owner_user_id": OWNER_A, "workspace_id": DW_A}
    db.devices[f"{DT_A}:{OWNER_A}:{dev_id}"] = {
        "tenant_id": DT_A,
        "id": uuid7(),
        "owner_user_id": OWNER_A,
        "workspace_id": DW_A,
        "device_id": dev_id,
        "display_name": "Desk",
        "origin": "https://localhost",
        "public_key": pub,
        "binding_digest": b"\x04" * 32,
        "device_claim_epoch": 1,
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
    db.consents[(DT_A, OWNER_A, dev_id, "desktop_enumerate")] = {
        "tenant_id": DT_A,
        "owner_user_id": OWNER_A,
        "workspace_id": DW_A,
        "device_id": dev_id,
        "capability_kind": "desktop_enumerate",
        "target_scope_json": {},
        "granted": True,
        "consent_version": 1,
        "expires_at": now + timedelta(minutes=10),
        "revoked_at": None,
        "updated_at": now,
    }

    registry = ActiveDeviceRegistry()
    rpc_key = secrets.token_bytes(32)

    class _QueryChan:
        def __init__(self, mode: str) -> None:
            self.mode = mode
            self.last_env: dict[str, Any] | None = None

        async def send_dispatch(self, payload: dict[str, Any]) -> dict[str, Any]:
            self.last_env = dict(payload)
            raise TimeoutError("lost ACK")

        async def query_receipt(self, tool_intent_id: str) -> dict[str, Any] | None:
            assert self.last_env is not None
            signer = wrong_priv if self.mode == "tampered_sig" else priv
            disp_id = uuid7() if self.mode == "wrong_dispatch" else str(self.last_env["dispatchId"])
            rec_id = f"rc-{disp_id[:12]}"
            rec_payload = json.dumps(
                {
                    "version": "1.0",
                    "dispatchId": disp_id,
                    "toolIntentId": tool_intent_id,
                    "attemptId": str(self.last_env["attemptId"]),
                    "deviceId": dev_id,
                    "tenantId": DT_A,
                    "ownerUserId": OWNER_A,
                    "operation": "desktop_enumerate_windows",
                    "argsSha256": str(self.last_env["argsSha256"]),
                    "status": "COMPLETED",
                    "receipt": rec_id,
                },
                separators=(",", ":"),
            )
            return {
                "sent": True,
                "status": "COMPLETED",
                "receipt": rec_id,
                "toolIntentId": tool_intent_id,
                "dispatchId": disp_id,
                "ownerUserId": OWNER_A,
                "deviceId": dev_id,
                "receiptPayload": rec_payload,
                "receiptSignatureHex": _signed_receipt_raw(signer, rec_payload),
            }

    async def _run() -> None:
        srv = build_device_relay_server({"tool_gateway": rpc_key}, "tcp:127.0.0.1:0", registry)
        await srv.start()
        try:
            disp = RpcDeviceDispatcher(f"tcp:127.0.0.1:{srv.port}", rpc_key, caller="tool_gateway")
            ex = DeviceExecutor(db=db, dispatcher=disp)  # type: ignore[arg-type]

            # 1) Cache intentionally empty: Lost ACK triggers query_receipt -> signed envelope -> CONFIRMED
            await registry.register(DT_A, OWNER_A, dev_id, _QueryChan("ok"))
            intent_ok = uuid7()
            ex.context[f"{DT_A}:{intent_ok}"] = {
                "tenant_id": DT_A,
                "owner_user_id": OWNER_A,
                "task_id": task_id,
                "run_id": run_id,
                "intent_id": intent_ok,
                "attempt_id": uuid7(),
                "goal_revision": 1,
                "lease_epoch": 1,
                "worker_ref": "w-r2",
                "restore_incarnation": 0,
            }
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{intent_ok}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            assert registry._receipts == {}
            q_ok = await ex.query(f"{DT_A}:{intent_ok}")
            assert q_ok is not None and q_ok["sent"] is True and q_ok["receipt"].startswith("rc-")

            # 2) Tampered signature from query_receipt -> None (UNKNOWN)
            await registry.register(DT_A, OWNER_A, dev_id, _QueryChan("tampered_sig"))
            intent_tamper = uuid7()
            ex.context[f"{DT_A}:{intent_tamper}"] = {
                **ex.context[f"{DT_A}:{intent_ok}"],
                "intent_id": intent_tamper,
                "attempt_id": uuid7(),
            }
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{intent_tamper}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            assert await ex.query(f"{DT_A}:{intent_tamper}") is None

            # 3) Mismatched dispatchId from query_receipt -> None (UNKNOWN)
            await registry.register(DT_A, OWNER_A, dev_id, _QueryChan("wrong_dispatch"))
            intent_disp = uuid7()
            ex.context[f"{DT_A}:{intent_disp}"] = {
                **ex.context[f"{DT_A}:{intent_ok}"],
                "intent_id": intent_disp,
                "attempt_id": uuid7(),
            }
            with pytest.raises(ExecutorUnknown):
                await ex.execute(
                    f"{DT_A}:{intent_disp}", {"deviceId": dev_id, "operation": "desktop_enumerate_windows"}, None
                )
            assert await ex.query(f"{DT_A}:{intent_disp}") is None
        finally:
            await srv.close()

    asyncio.run(_run())


# ------------------------------------------------------------------ B1: R2-EVD-01
def test_r2_b1_evidence_resolver_mixed_offer_isolation_and_integrity() -> None:
    mixed_html = (
        "<!doctype html><html><head><title>Store Catalog — Widget A</title></head><body>"
        '<section id="offer-a" class="product">'
        '<h1 class="title">Widget A Retail</h1>'
        '<div class="price">10,000円</div>'
        '<div class="stock">在庫切れ</div>'
        '<div class="condition">中古</div>'
        '<div class="tax">税別</div>'
        '<div class="meta">MPN: W-A</div>'
        "</section>"
        '<aside id="ad-b" class="buyback-banner">'
        '<h2 class="title">Other Product B 買取査定確定</h2>'
        '<div class="price">50,000円</div>'
        '<div class="stock">在庫あり</div>'
        '<div class="condition">新品</div>'
        '<div class="meta">MPN: MODEL-B</div>'
        "</aside>"
        "</body></html>"
    ).encode()
    cap_html = (
        "<!doctype html><html><head><title>Buyback Cap</title></head><body>"
        '<section class="offer"><h1>Widget A</h1><div class="price">10,000円</div>'
        '<div class="note">買取上限 10,000円 新品</div></section>'
        "</body></html>"
    ).encode()
    frac_html = (
        "<!doctype html><html><head><title>Frac JPY</title></head><body>"
        '<section class="offer"><h1>Widget F</h1><div class="price">100.5円</div></section>'
        "</body></html>"
    ).encode()
    clean_html = (
        "<!doctype html><html><head><title>Widget C</title></head><body>"
        '<section id="clean-offer"><h1>Widget C</h1>'
        '<div class="price">12,000円</div><div class="stock">在庫あり</div>'
        '<div class="condition">新品</div><div class="tax">税込</div><div>MPN: W-C</div></section>'
        "</body></html>"
    ).encode()

    store = InMemoryWebArtifactStore()
    owner = OwnerPrincipal(TENANT_R2, USER_R2, WS_R2)
    principal = Principal(tenant_id=TENANT_R2, owner_user_id=USER_R2, workspace_id=WS_R2)
    resolver = CanonicalEvidenceResolver(wex_store=store)

    art_mix = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=mixed_html, base_url="https://shop-mix.example.test/p/a", provenance_kind="SERVER_FETCH"
        ),
    )
    art_cap = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=cap_html, base_url="https://buyback-cap.example.test/q", provenance_kind="SERVER_FETCH"
        ),
    )
    art_frac = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=frac_html, base_url="https://shop-frac.example.test/p", provenance_kind="SERVER_FETCH"
        ),
    )
    art_clean = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=clean_html, base_url="https://shop-clean.example.test/c", provenance_kind="SERVER_FETCH"
        ),
    )

    def _rec(art: Any, selector: str, excerpt: str, **overrides: Any) -> dict[str, Any]:
        sid = str(
            overrides.pop("source_id", art.artifact.base_url.split("//", 1)[1].split(".", 1)[0].replace("-", "_"))
        )
        out: dict[str, Any] = {
            "source_id": sid,
            "listing_id": "l-r2",
            "entity_kind": "product",
            "title": "Widget A Retail",
            "extractor_revision": "v1",
            "evidence_ref": {
                "evidence_id": uuid7(),
                "source_id": sid,
                "fetched_at": art.artifact.fetched_at,
                "artifact_id": art.artifact_id,
                "content_sha256": art.artifact.source_digest,
                "locator": {
                    "kind": "css",
                    "selector": selector,
                    "excerpt": excerpt,
                    "sourceDigest": art.artifact.source_digest,
                },
            },
            "currency": "JPY",
            "price_minor": 10000,
            "price_exponent": 0,
            "price_role": "purchase_offer",
            "stock_available": False,
            "condition": "USED",
            "attributes": {"mpn": "W-A"},
        }
        out.update(overrides)
        return out

    # Truthful claims scoped to #offer-a pass on mixed page
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", attributes={"mpn": "W-A", "tax_included": False}),
        ).provenance
        == "VERIFIED_ACQUISITION"
    )
    # Retail -> buyback_quote spoof despite buyback ad elsewhere on same page -> rejected
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", price_role="buyback_quote"),
        ).provenance
        == "USER_PROVIDED"
    )
    # Cross-product stock / condition_verified / attributes / title from #ad-b claimed on #offer-a -> rejected
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", stock_available=True),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", condition="NEW", condition_verified=True),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", attributes={"mpn": "MODEL-B"}),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", title="Imaginary Product Z"),
        ).provenance
        == "USER_PROVIDED"
    )
    # tax_included / ungrounded valid_until rejected
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", attributes={"mpn": "W-A", "tax_included": True}),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_mix, "#offer-a .price", "10,000円", valid_until="2099-01-01T00:00:00Z"),
        ).provenance
        == "USER_PROVIDED"
    )
    # Upper-bound buyback cap (買取上限) rejected
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_cap, ".offer .price", "10,000円", price_role="buyback_quote", title="Widget A"),
        ).provenance
        == "USER_PROVIDED"
    )
    # Fractional minor unit (100.5 JPY) rejected
    assert (
        resolver.resolve_record(
            principal,
            _rec(art_frac, ".offer .price", "100.5円", price_minor=100, title="Widget F"),
        ).provenance
        == "USER_PROVIDED"
    )
    # Clean single-offer passes AND upstream_origin_id is canonically overwritten from base_url host
    clean_rec = _rec(
        art_clean,
        "#clean-offer .price",
        "12,000円",
        source_id="shop_clean",
        title="Widget C",
        price_minor=12000,
        stock_available=True,
        condition="NEW",
        condition_verified=True,
        attributes={"mpn": "W-C", "tax_included": True},
        upstream_origin_id="spoofed-independent-origin",
    )
    clean_rec["evidence_ref"]["source_id"] = "shop_clean"
    ok_sr = resolver.resolve_record(principal, clean_rec)
    assert ok_sr.provenance == "VERIFIED_ACQUISITION"
    assert ok_sr.upstream_origin_id == "shop-clean.example.test"

    # R3-EVD-01: Single-offer page WITHOUT any SKU/MPN/GTIN rejects made-up attributes, ungrounded title, generic condition cues, and non-net net_payout
    no_id_html = (
        "<!doctype html><html><head><title>Widget C</title></head><body>"
        '<section id="single"><h1>Widget C</h1>'
        '<div class="price">12,000円</div><div>在庫あり 新品</div></section>'
        "</body></html>"
    ).encode()
    art_no_id = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=no_id_html, base_url="https://shop-noid.example.test/p", provenance_kind="SERVER_FETCH"
        ),
    )
    no_id_base = _rec(
        art_no_id,
        "#single .price",
        "12,000円",
        source_id="shop_noid",
        title="Widget C",
        price_minor=12000,
        stock_available=True,
        condition="NEW",
        condition_verified=True,
        attributes={},
    )
    assert resolver.resolve_record(principal, no_id_base).provenance == "VERIFIED_ACQUISITION"
    assert (
        resolver.resolve_record(principal, {**no_id_base, "attributes": {"mpn": "MADE-UP-999"}}).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(principal, {**no_id_base, "attributes": {"gtin": "4900000000000"}}).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(principal, {**no_id_base, "attributes": {"color": "Gold"}}).provenance
        == "USER_PROVIDED"
    )
    assert resolver.resolve_record(principal, {**no_id_base, "title": "Other Product"}).provenance == "USER_PROVIDED"
    assert (
        resolver.resolve_record(
            principal, {**no_id_base, "condition": "REFURBISHED", "condition_verified": True}
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal, {**no_id_base, "condition": "UNKNOWN", "condition_verified": True}
        ).provenance
        == "USER_PROVIDED"
    )

    generic_cond_html = (
        "<!doctype html><html><head><title>Generic Cond</title></head><body>"
        '<section class="offer"><h1>Widget G</h1><div class="price">15,000円</div>'
        '<div class="cond">状態確認済 買取査定確定</div></section>'
        "</body></html>"
    ).encode()
    art_gen = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=generic_cond_html,
            base_url="https://buyback-gen.example.test/q",
            provenance_kind="SERVER_FETCH",
        ),
    )
    gen_base = _rec(
        art_gen,
        ".offer .price",
        "15,000円",
        source_id="buyback_gen",
        title="Widget G",
        price_minor=15000,
        stock_available=None,
        condition="NEW",
        condition_verified=True,
        price_role="buyback_quote",
        attributes={},
    )
    # Generic "状態確認済" without actual 新品 keyword cannot satisfy condition_verified=True for NEW
    assert resolver.resolve_record(principal, gen_base).provenance == "USER_PROVIDED"
    # Generic buyback cue cannot promote net_payout
    assert (
        resolver.resolve_record(
            principal, {**gen_base, "condition_verified": False, "price_role": "net_payout"}
        ).provenance
        == "USER_PROVIDED"
    )

    net_payout_html = (
        "<!doctype html><html><head><title>Net Payout</title></head><body>"
        '<section class="offer"><h1>Widget N</h1><div class="price">14,500円</div>'
        '<div class="note">新品 手取り額 (手数料控除後)</div></section>'
        "</body></html>"
    ).encode()
    art_net = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=net_payout_html,
            base_url="https://buyback-net.example.test/n",
            provenance_kind="SERVER_FETCH",
        ),
    )
    net_rec = _rec(
        art_net,
        ".offer .price",
        "14,500円",
        source_id="buyback_net",
        title="Widget N",
        price_minor=14500,
        stock_available=None,
        condition="NEW",
        condition_verified=True,
        price_role="net_payout",
        attributes={},
    )
    assert resolver.resolve_record(principal, net_rec).provenance == "VERIFIED_ACQUISITION"

    # R3-final EVD-01a: Unique amount <-> price_role binding inside a multi-amount offer
    split_role_html = (
        "<!doctype html><html><head><title>Widget Split</title></head><body>"
        '<section class="offer"><h1>Widget Split</h1>'
        '<div class="gross">査定価格 20,000円</div>'
        '<div class="net">手取り額 18,000円 (手数料控除後)</div>'
        "<div>新品</div></section>"
        "</body></html>"
    ).encode()
    art_split_role = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=split_role_html,
            base_url="https://buyback-split.example.test/s",
            provenance_kind="SERVER_FETCH",
        ),
    )
    # Gross amount (20,000) CANNOT borrow sibling net_payout cue attached to 18,000
    assert (
        resolver.resolve_record(
            principal,
            _rec(
                art_split_role,
                ".gross",
                "20,000円",
                source_id="buyback_split",
                title="Widget Split",
                price_minor=20000,
                stock_available=None,
                condition="NEW",
                condition_verified=True,
                price_role="net_payout",
                attributes={},
            ),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(
                art_split_role,
                ".gross",
                "20,000円",
                source_id="buyback_split",
                title="Widget Split",
                price_minor=20000,
                stock_available=None,
                condition="NEW",
                condition_verified=True,
                price_role="buyback_quote",
                attributes={},
            ),
        ).provenance
        == "VERIFIED_ACQUISITION"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(
                art_split_role,
                ".net",
                "18,000円",
                source_id="buyback_split",
                title="Widget Split",
                price_minor=18000,
                stock_available=None,
                condition="NEW",
                condition_verified=True,
                price_role="net_payout",
                attributes={},
            ),
        ).provenance
        == "VERIFIED_ACQUISITION"
    )

    # R3-final EVD-01b: Mutually exclusive condition classification
    mix_cond_html = (
        "<!doctype html><html><head><title>Widget CondMix</title></head><body>"
        '<section class="offer"><h1>Widget CondMix</h1><div class="price">12,000円</div><div>新品 中古</div></section>'
        "</body></html>"
    ).encode()
    art_mix_cond = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=mix_cond_html, base_url="https://cond-mix.example.test/c", provenance_kind="SERVER_FETCH"
        ),
    )
    for c_name in ("NEW", "USED"):
        assert (
            resolver.resolve_record(
                principal,
                _rec(
                    art_mix_cond,
                    ".offer .price",
                    "12,000円",
                    source_id="cond_mix",
                    title="Widget CondMix",
                    price_minor=12000,
                    stock_available=None,
                    condition=c_name,
                    condition_verified=True,
                    attributes={},
                ),
            ).provenance
            == "USER_PROVIDED"
        )

    refurb_html = (
        "<!doctype html><html><head><title>Widget Refurb</title></head><body>"
        '<section class="offer"><h1>Widget Refurb</h1><div class="price">12,000円</div><div>再生品</div></section>'
        "</body></html>"
    ).encode()
    art_refurb = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=refurb_html, base_url="https://cond-refurb.example.test/r", provenance_kind="SERVER_FETCH"
        ),
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(
                art_refurb,
                ".offer .price",
                "12,000円",
                source_id="cond_refurb",
                title="Widget Refurb",
                price_minor=12000,
                stock_available=None,
                condition="USED",
                condition_verified=True,
                attributes={},
            ),
        ).provenance
        == "USER_PROVIDED"
    )
    assert (
        resolver.resolve_record(
            principal,
            _rec(
                art_refurb,
                ".offer .price",
                "12,000円",
                source_id="cond_refurb",
                title="Widget Refurb",
                price_minor=12000,
                stock_available=None,
                condition="REFURBISHED",
                condition_verified=True,
                attributes={},
            ),
        ).provenance
        == "VERIFIED_ACQUISITION"
    )

    # R3-final EVD-01c: Typed attribute kind/value binding rejects cross-kind misattribution (e.g. SKU as GTIN)
    typed_html = (
        "<!doctype html><html><head><title>Widget Typed 256GB</title></head><body>"
        '<section class="offer"><h1>Widget Typed 256GB</h1><div class="price">30,000円</div>'
        "<div>SKU: SKU-W99 / ASIN: B00012345X / JAN: 4901234567894 / MPN: M-99 / 新品</div></section>"
        "</body></html>"
    ).encode()
    art_typed = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=typed_html, base_url="https://typed-id.example.test/t", provenance_kind="SERVER_FETCH"
        ),
    )
    typed_base = _rec(
        art_typed,
        ".offer .price",
        "30,000円",
        source_id="typed_id",
        title="Widget Typed 256GB",
        price_minor=30000,
        stock_available=None,
        condition="NEW",
        condition_verified=True,
    )
    for bad_attrs in (
        {"gtin": "SKU-W99"},
        {"asin": "SKU-W99"},
        {"sku": "4901234567894"},
        {"mpn": "SKU-W99"},
        {"capacity": "Widget"},
    ):
        assert resolver.resolve_record(principal, {**typed_base, "attributes": bad_attrs}).provenance == "USER_PROVIDED"
    assert (
        resolver.resolve_record(
            principal,
            {
                **typed_base,
                "attributes": {
                    "sku": "SKU-W99",
                    "asin": "B00012345X",
                    "gtin": "4901234567894",
                    "mpn": "M-99",
                    "capacity": "256GB",
                },
            },
        ).provenance
        == "VERIFIED_ACQUISITION"
    )


# ------------------------------------------------------------------ B2: R2-EVD-02
def test_r2_b2_canonical_watch_snapshot_replays_stock_tax_article_and_time() -> None:
    prefix = "First 256+ chars legitimate article body: " + ("alpha " * 45)
    forged_suffix = " FORGED_APPENDED_SUFFIX_BEYOND_256_CHARS"
    html = (
        "<!doctype html><html><head><title>Watch Page</title></head><body>"
        '<div class="price">8,800円 税別</div>'
        '<div class="stock">在庫切れ</div>'
        f'<article class="main">{prefix}</article>'
        "</body></html>"
    ).encode()

    store = InMemoryWebArtifactStore()
    owner = OwnerPrincipal(TENANT_R2, USER_R2, WS_R2)
    server_fetched = "2026-12-01T12:00:00+00:00"
    art = ResponseArtifact.from_bytes(
        content_bytes=html,
        base_url="https://watch.example.test/p/1",
        provenance_kind="SERVER_FETCH",
        fetched_at=server_fetched,
    )
    stored = store.put(owner, art)
    extracted = SubprocessWebExtractionWorker().execute(ExtractRequest(artifact=stored.artifact))

    spoofed_fields = []
    for fld in extracted.fields:
        if fld.role == "stock":
            spoofed_fields.append(replace(fld, normalized_value="in_stock"))
        elif fld.role in ("item_price", "total_price", "unit_price"):
            spoofed_fields.append(replace(fld, condition="tax_included"))
        else:
            spoofed_fields.append(fld)

    tampered_res = replace(
        extracted,
        main_text=f"{prefix}{forged_suffix}",
        fields=tuple(spoofed_fields),
        extracted_at="2099-01-01T00:00:00+00:00",
    )
    snap = to_canonical_observation_snapshot(
        extract_result=tampered_res,
        owner=owner,
        watch_id="w-r2-b2",
        watch_definition_revision=1,
        series_key=ChangeSeriesKey(
            tenant_id=TENANT_R2,
            owner_user_id=USER_R2,
            target_id="t-b2",
            entity_mapping_ref="ent:b2",
            locale="ja-JP",
            region="JP",
            session_profile="default",
            condition="NEW",
            currency="JPY",
            extractor_revision="v1",
        ),
        store=store,
        artifact_id=stored.artifact_id,
        require_verified_server_artifact=True,
    )

    stock_obs = next(f for f in snap.fields if f.kind == "stock")
    assert stock_obs.status != "valid"
    assert stock_obs.value != "in_stock"

    price_obs = next(f for f in snap.fields if f.kind == "price")
    assert price_obs.status != "valid" or (price_obs.value is not None and price_obs.value.tax_mode != "included")

    # Article suffix tampered past 256 chars must NOT become valid!
    article_obs = [f for f in snap.fields if f.kind == "article"]
    assert not article_obs or all(f.status != "valid" for f in article_obs)

    # Clean snapshot uses server fetched_at as observed_at rather than spoofed extracted_at
    clean_snap = to_canonical_observation_snapshot(
        extract_result=replace(extracted, extracted_at="2099-01-01T00:00:00+00:00"),
        owner=owner,
        watch_id="w-r2-b2-clean",
        watch_definition_revision=1,
        series_key=ChangeSeriesKey(
            tenant_id=TENANT_R2,
            owner_user_id=USER_R2,
            target_id="t-b2",
            entity_mapping_ref="ent:b2",
            locale="ja-JP",
            region="JP",
            session_profile="default",
            condition="NEW",
            currency="JPY",
            extractor_revision="v1",
        ),
        store=store,
        artifact_id=stored.artifact_id,
        require_verified_server_artifact=True,
    )
    assert clean_snap.status == "ok"
    assert clean_snap.observed_at is not None
    assert clean_snap.observed_at.isoformat() == "2026-12-01T12:00:00+00:00"

    # R3-EVD-02: Price role spoof (unit_price/shipping claimed as total_price/item_price), non-main article, and unverified published_at -> downgraded
    role_html = (
        "<!doctype html><html><head><title>Role Watch Page</title>"
        '<meta name="pubdate" content="2026-11-28T00:00:00+00:00" />'
        "</head><body>"
        '<aside id="sidebar-text">Aside non-main promotional blurb</aside>'
        '<article class="main"><div class="unit-price">単価 400円</div></article>'
        "</body></html>"
    ).encode()
    art_role = ResponseArtifact.from_bytes(
        content_bytes=role_html,
        base_url="https://watch.example.test/p/role",
        provenance_kind="SERVER_FETCH",
        fetched_at=server_fetched,
    )
    stored_role = store.put(owner, art_role)
    role_ext = SubprocessWebExtractionWorker().execute(ExtractRequest(artifact=stored_role.artifact))
    unit_fld = next(f for f in role_ext.fields if f.role == "unit_price")
    pub_fld = next(f for f in role_ext.fields if f.role == "published_at")
    spoof_role_res = replace(
        role_ext,
        main_text="Aside non-main promotional blurb",
        fields=(
            replace(unit_fld, role="total_price"),
            replace(pub_fld, locator=None, verified=False),
        ),
    )
    role_snap = to_canonical_observation_snapshot(
        extract_result=spoof_role_res,
        owner=owner,
        watch_id="w-r3-b2-role",
        watch_definition_revision=1,
        series_key=clean_snap.series_key,
        store=store,
        artifact_id=stored_role.artifact_id,
        require_verified_server_artifact=True,
    )
    spoofed_price_obs = next(f for f in role_snap.fields if f.kind == "price")
    assert spoofed_price_obs.status != "valid"
    assert spoofed_price_obs.value is None
    assert spoofed_price_obs.confidence == "unknown"
    spoofed_art_obs = next(f for f in role_snap.fields if f.kind == "article")
    assert spoofed_art_obs.status != "valid"
    assert spoofed_art_obs.confidence == "unknown"
    assert role_snap.source_at is None

    # R3-final EVD-02: published_at locator semantics reject updated_at/dateModified spoofing while preserving true published_at
    pub_html = (
        "<!doctype html><html><head><title>Pub Watch Page</title>"
        '<meta property="article:modified_time" content="2026-12-01T00:00:00+00:00" />'
        '<meta property="article:published_time" content="2026-11-28T00:00:00+00:00" />'
        '<script type="application/ld+json">'
        '{"@type":"Article","dateModified":"2026-12-01T08:00:00+00:00","datePublished":"2026-11-28T00:00:00+00:00"}'
        "</script></head><body>"
        '<div class="price">3,200円</div>'
        '<time class="updated-at" itemprop="dateModified">更新日: 2026-12-01T09:00:00+00:00</time>'
        '<time class="published-at" itemprop="datePublished">公開日: 2026-11-28T00:00:00+00:00</time>'
        "</body></html>"
    )
    art_pub = ResponseArtifact.from_bytes(
        content_bytes=pub_html.encode("utf-8"),
        base_url="https://watch.example.test/p/pub",
        provenance_kind="SERVER_FETCH",
        fetched_at=server_fetched,
    )
    stored_pub = store.put(owner, art_pub)
    pub_ext = SubprocessWebExtractionWorker().execute(ExtractRequest(artifact=stored_pub.artifact))
    base_price_fld = next(f for f in pub_ext.fields if f.role == "item_price")

    def _pub_snap(fld: ExtractedField, wid: str) -> Any:
        return to_canonical_observation_snapshot(
            extract_result=replace(pub_ext, fields=(base_price_fld, fld)),
            owner=owner,
            watch_id=wid,
            watch_definition_revision=1,
            series_key=clean_snap.series_key,
            store=store,
            artifact_id=stored_pub.artifact_id,
            require_verified_server_artifact=True,
        )

    # Spoofed updated_at locators (meta modified_time, json_ld /dateModified, css .updated-at) -> source_at is None
    assert (
        _pub_snap(
            ExtractedField(
                field_key="article:published_time",
                role="published_at",
                value_state="observed",
                normalized_value="2026-12-01T00:00:00+00:00",
                source_layer="meta",
                raw_excerpt="2026-12-01T00:00:00+00:00",
                locator=EvidenceLocator(
                    kind="meta",
                    selector="meta[property='article:modified_time']",
                    byte_span=None,
                    char_span=None,
                    excerpt="2026-12-01T00:00:00+00:00",
                    source_digest=stored_pub.artifact.source_digest,
                ),
                source_digest=stored_pub.artifact.source_digest,
                verified=True,
            ),
            "w-pub-spoof-meta",
        ).source_at
        is None
    )
    assert (
        _pub_snap(
            ExtractedField(
                field_key="datePublished",
                role="published_at",
                value_state="observed",
                normalized_value="2026-12-01T08:00:00+00:00",
                source_layer="json_ld",
                raw_excerpt="2026-12-01T08:00:00+00:00",
                locator=EvidenceLocator(
                    kind="json_ld",
                    selector="/0/dateModified",
                    byte_span=None,
                    char_span=None,
                    excerpt="2026-12-01T08:00:00+00:00",
                    source_digest=stored_pub.artifact.source_digest,
                ),
                source_digest=stored_pub.artifact.source_digest,
                verified=True,
            ),
            "w-pub-spoof-jld",
        ).source_at
        is None
    )
    upd_str = "更新日: 2026-12-01T09:00:00+00:00"
    upd_c0 = pub_html.index(upd_str)
    upd_c1 = upd_c0 + len(upd_str)
    upd_b0 = len(pub_html[:upd_c0].encode("utf-8"))
    upd_b1 = len(pub_html[:upd_c1].encode("utf-8"))
    assert (
        _pub_snap(
            ExtractedField(
                field_key="published_at",
                role="published_at",
                value_state="observed",
                normalized_value="2026-12-01T09:00:00+00:00",
                source_layer="dom",
                raw_excerpt=upd_str,
                locator=EvidenceLocator(
                    kind="css",
                    selector="time.updated-at",
                    byte_span=(upd_b0, upd_b1),
                    char_span=(upd_c0, upd_c1),
                    excerpt=upd_str,
                    source_digest=stored_pub.artifact.source_digest,
                ),
                source_digest=stored_pub.artifact.source_digest,
                verified=True,
            ),
            "w-pub-spoof-css",
        ).source_at
        is None
    )

    # Genuine published_at locators (meta article:published_time, json_ld /0/datePublished, css time.published-at) -> preserved
    snap_meta_ok = _pub_snap(
        ExtractedField(
            field_key="article:published_time",
            role="published_at",
            value_state="observed",
            normalized_value="2026-11-28T00:00:00+00:00",
            source_layer="meta",
            raw_excerpt="2026-11-28T00:00:00+00:00",
            locator=EvidenceLocator(
                kind="meta",
                selector="meta[property='article:published_time']",
                byte_span=None,
                char_span=None,
                excerpt="2026-11-28T00:00:00+00:00",
                source_digest=stored_pub.artifact.source_digest,
            ),
            source_digest=stored_pub.artifact.source_digest,
            verified=True,
        ),
        "w-pub-ok-meta",
    )
    assert snap_meta_ok.source_at is not None
    assert snap_meta_ok.source_at.isoformat() == "2026-11-28T00:00:00+00:00"

    snap_jld_ok = _pub_snap(
        ExtractedField(
            field_key="published_at",
            role="published_at",
            value_state="observed",
            normalized_value="2026-11-28T00:00:00+00:00",
            source_layer="json_ld",
            raw_excerpt="2026-11-28T00:00:00+00:00",
            locator=EvidenceLocator(
                kind="json_ld",
                selector="/0/datePublished",
                byte_span=None,
                char_span=None,
                excerpt="2026-11-28T00:00:00+00:00",
                source_digest=stored_pub.artifact.source_digest,
            ),
            source_digest=stored_pub.artifact.source_digest,
            verified=True,
        ),
        "w-pub-ok-jld",
    )
    assert snap_jld_ok.source_at is not None
    assert snap_jld_ok.source_at.isoformat() == "2026-11-28T00:00:00+00:00"

    pub_str = "公開日: 2026-11-28T00:00:00+00:00"
    pub_c0 = pub_html.index(pub_str)
    pub_c1 = pub_c0 + len(pub_str)
    pub_b0 = len(pub_html[:pub_c0].encode("utf-8"))
    pub_b1 = len(pub_html[:pub_c1].encode("utf-8"))
    snap_css_ok = _pub_snap(
        ExtractedField(
            field_key="published_at",
            role="published_at",
            value_state="observed",
            normalized_value="2026-11-28T00:00:00+00:00",
            source_layer="dom",
            raw_excerpt=pub_str,
            locator=EvidenceLocator(
                kind="css",
                selector="time.published-at",
                byte_span=(pub_b0, pub_b1),
                char_span=(pub_c0, pub_c1),
                excerpt=pub_str,
                source_digest=stored_pub.artifact.source_digest,
            ),
            source_digest=stored_pub.artifact.source_digest,
            verified=True,
        ),
        "w-pub-ok-css",
    )
    assert snap_css_ok.source_at is not None
    assert snap_css_ok.source_at.isoformat() == "2026-11-28T00:00:00+00:00"


# ------------------------------------------------------------------ B3: R2-EVD-03
def test_r2_b3_compound_locator_span_node_binding_and_uniqueness() -> None:
    html_str = (
        "<!doctype html><html><body>"
        '<div id="product-a"><span class="price">10,000円</span></div>'
        '<div id="product-b"><span class="price">10,000円</span></div>'
        "</body></html>"
    )
    html_bytes = html_str.encode("utf-8")
    art = ResponseArtifact.from_bytes(
        content_bytes=html_bytes,
        base_url="https://multi.example.test/items",
        provenance_kind="SERVER_FETCH",
    )

    c1 = html_str.index("10,000円")
    c1_end = c1 + len("10,000円")
    c2 = html_str.index("10,000円", c1_end)
    c2_end = c2 + len("10,000円")

    b1 = len(html_str[:c1].encode("utf-8"))
    b1_end = len(html_str[:c1_end].encode("utf-8"))
    b2 = len(html_str[:c2].encode("utf-8"))
    b2_end = len(html_str[:c2_end].encode("utf-8"))

    # byteSpan vs charSpan mismatch pointing at different nodes rejected
    ok_split, _, _, _ = resolve_locator_node_against_bytes(
        art,
        {"byteSpan": [b1, b1_end], "charSpan": [c2, c2_end], "excerpt": "10,000円", "sourceDigest": art.source_digest},
    )
    assert ok_split is False

    # #product-a selector combined with #product-b span rejected
    ok_cross, _, _, _ = resolve_locator_node_against_bytes(
        art,
        {
            "kind": "css",
            "selector": "#product-a .price",
            "byteSpan": [b2, b2_end],
            "charSpan": [c2, c2_end],
            "excerpt": "10,000円",
            "sourceDigest": art.source_digest,
        },
    )
    assert ok_cross is False

    # Ambiguous unanchored selector matching two nodes rejected
    ok_ambig, _, _, _ = resolve_locator_node_against_bytes(
        art,
        {"kind": "css", "selector": ".price", "excerpt": "10,000円", "sourceDigest": art.source_digest},
    )
    assert ok_ambig is False

    # Clean single node with matching byteSpan/charSpan succeeds
    ok_exact, txt, node, _ = resolve_locator_node_against_bytes(
        art,
        {
            "kind": "css",
            "selector": "#product-a .price",
            "byteSpan": [b1, b1_end],
            "charSpan": [c1, c1_end],
            "excerpt": "10,000円",
            "sourceDigest": art.source_digest,
        },
    )
    assert ok_exact is True and "10,000" in txt and node is not None

    # R3-EVD-03: Compound json_ld / meta + byteSpan/charSpan rejected; unambiguous selector-only accepted
    sem_html = (
        "<!doctype html><html><head>"
        '<meta property="og:price:amount" content="22000" />'
        '<script type="application/ld+json">{"@type":"Product","offers":{"@type":"Offer","price":"22000"}}</script>'
        "</head><body><p>Body</p></body></html>"
    )
    art_sem = ResponseArtifact.from_bytes(
        content_bytes=sem_html.encode("utf-8"),
        base_url="https://multi.example.test/sem",
        provenance_kind="SERVER_FETCH",
    )
    c_val = sem_html.index("22000")
    c_val_end = c_val + len("22000")
    b_val = len(sem_html[:c_val].encode("utf-8"))
    b_val_end = len(sem_html[:c_val_end].encode("utf-8"))

    ok_jld_compound, _, _, _ = resolve_locator_node_against_bytes(
        art_sem,
        {
            "kind": "json_ld",
            "selector": "/offers/price",
            "charSpan": [c_val, c_val_end],
            "excerpt": "22000",
            "sourceDigest": art_sem.source_digest,
        },
    )
    assert ok_jld_compound is False
    ok_jld_sel, txt_jld, _, _ = resolve_locator_node_against_bytes(
        art_sem,
        {
            "kind": "json_ld",
            "selector": "/offers/price",
            "excerpt": "22000",
            "sourceDigest": art_sem.source_digest,
        },
    )
    assert ok_jld_sel is True and txt_jld == "22000"

    ok_meta_compound, _, _, _ = resolve_locator_node_against_bytes(
        art_sem,
        {
            "kind": "meta",
            "selector": "meta[property='og:price:amount']",
            "byteSpan": [b_val, b_val_end],
            "excerpt": "22000",
            "sourceDigest": art_sem.source_digest,
        },
    )
    assert ok_meta_compound is False
    ok_meta_sel, txt_meta, _, _ = resolve_locator_node_against_bytes(
        art_sem,
        {
            "kind": "meta",
            "selector": "meta[property='og:price:amount']",
            "excerpt": "22000",
            "sourceDigest": art_sem.source_digest,
        },
    )
    assert ok_meta_sel is True and txt_meta == "22000"


# ------------------------------------------------------------------ C1: R2-MKT-01
def test_r2_c1_sync_marketplace_staging_cancel_rejected_while_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    tests_dir = str(Path(__file__).resolve().parent)
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from test_marketplace_live import TENANT as MT
    from test_marketplace_live import WS_A as MWS
    from test_marketplace_live import _build_api, _skill_zip, _StubEgress

    monkeypatch.setenv("AIAGENT_MARKETPLACE_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_SKILLS_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    sha = "0123456789abcdef0123456789abcdef01234567"
    zip_bytes = _skill_zip(name="r2-c1-skill", version="1.0.0", prefix="repo/packs/one/")

    entered_stage = threading.Event()
    release_stage = threading.Event()

    class _BarrierEgress(_StubEgress):
        def fetch_bytes(self, url: str, *, max_bytes: int) -> bytes:
            entered_stage.set()
            assert release_stage.wait(timeout=5.0)
            return super().fetch_bytes(url, max_bytes=max_bytes)

    egress = _BarrierEgress(
        {
            "https://api.github.com/repos/octo/skills": {"owner": {"id": 88, "login": "octo"}},
            f"https://api.github.com/repos/octo/skills/commits/{sha}": {"sha": sha},
        },
        {f"https://api.github.com/repos/octo/skills/zipball/{sha}": zip_bytes},
    )
    client, _, _, job_store = _build_api(tmp_path, egress=egress)

    stage_result: dict[str, Any] = {}

    def _run_stage() -> None:
        resp = client.post(
            "/v1/marketplace/skills/stage",
            headers={"Idempotency-Key": "r2-c1-stage"},
            json={
                "sourceKind": "github",
                "locator": f"octo/skills@{sha}#packs/one",
                "expectedPublisherHandle": "octo",
            },
        )
        stage_result["status_code"] = resp.status_code
        stage_result["body"] = resp.json()

    worker = threading.Thread(target=_run_stage, daemon=True)
    worker.start()
    try:
        assert entered_stage.wait(timeout=5.0)
        running_jobs = list(job_store._jobs.values())
        assert len(running_jobs) == 1
        job_id = running_jobs[0]["id"]
        assert running_jobs[0]["status"] == "running"

        cancel_running = client.post(f"/v1/marketplace/jobs/{job_id}/cancel")
        assert cancel_running.status_code == 409
        assert cancel_running.json()["detail"]["error"] == "JOB_IN_PROGRESS"
    finally:
        release_stage.set()
        worker.join(timeout=5.0)

    assert stage_result["status_code"] == 201
    assert stage_result["body"]["job"]["status"] == "succeeded"

    # Queued cancel still works and preserves terminal CAS
    q_job, replayed = job_store.create_or_replay(
        tenant_id=MT,
        owner_user_id=running_jobs[0]["ownerUserId"],
        workspace_id=MWS,
        kind="skill_ingest",
        idempotency_key="r2-c1-queued",
        request_payload={"k": "v"},
        target_ref="t",
    )
    assert replayed is False and q_job["status"] == "queued"
    q_cancel = client.post(f"/v1/marketplace/jobs/{q_job['id']}/cancel")
    assert q_cancel.status_code == 200
    assert q_cancel.json()["job"]["status"] == "cancelled"
    with pytest.raises(HTTPException) as cas_exc:
        job_store.update(
            MT,
            running_jobs[0]["ownerUserId"],
            q_job["id"],
            status="running",
            progress_pct=40,
            expected_statuses=("queued",),
        )
    assert cas_exc.value.status_code == 409

    # Unexpected internal error marks job failed instead of stranding in running
    class _BoomEgress(_StubEgress):
        def fetch_bytes(self, url: str, *, max_bytes: int) -> bytes:
            raise RuntimeError("unexpected_zip_boom")

    boom_client, _, _, boom_jobs = _build_api(
        tmp_path / "boom",
        egress=_BoomEgress(egress.json_map, egress.byte_map),
    )
    with _Raise500Guard(boom_client) as bc:
        boom_resp = bc.post(
            "/v1/marketplace/skills/stage",
            headers={"Idempotency-Key": "r2-c1-boom"},
            json={
                "sourceKind": "github",
                "locator": f"octo/skills@{sha}#packs/one",
                "expectedPublisherHandle": "octo",
            },
        )
        assert boom_resp.status_code == 500
    failed_jobs = list(boom_jobs._jobs.values())
    assert len(failed_jobs) == 1 and failed_jobs[0]["status"] == "failed"


class _Raise500Guard:
    def __init__(self, client: Any) -> None:
        self.client = client

    def __enter__(self) -> Any:
        self.prev = getattr(self.client, "raise_server_exceptions", True)
        self.client.raise_server_exceptions = False
        return self.client

    def __exit__(self, *_args: Any) -> None:
        self.client.raise_server_exceptions = self.prev


# ------------------------------------------------------------------ C2: R2-MKT-02
def test_r2_c2_mcp_readiness_enforces_exact_endpoint_auth_tools_snapshot_and_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryMcpRegistryStore()
    tools = [
        {
            "name": "echo",
            "description": "Echo",
            "inputSchema": {"type": "object", "properties": {}},
            "riskClass": "read",
            "approvalRequired": False,
        }
    ]
    reg, _ = store.register(
        tenant_id=TENANT_R2,
        owner_user_id=USER_R2,
        workspace_id=WS_R2,
        provider_id="r2_mcp",
        display_name="R2 MCP",
        source_kind="manual",
        catalog_identity=None,
        source_url=None,
        endpoint_url="https://mcp.example.test/mcp/v2",
        transport="streamable_http",
        pinned_version="1.0.0",
        manifest={"version": "1.0.0"},
        allowed_tools=["echo"],
        tool_schemas=tools,
        auth_mode="bearer",
        connector_provider_id=None,
        credential_binding_ref="vault://mcp/r2_mcp",
        vetting_status="vetted",
        request_id="r2-c2-reg",
    )
    reg, _ = store.approve(
        tenant_id=TENANT_R2,
        owner_user_id=USER_R2,
        workspace_id=WS_R2,
        actor_user_id=USER_R2,
        actor_role="owner",
        actor_type="human",
        self_approved=False,
        provider_id="r2_mcp",
        expected_record_version=reg.record_version,
        expected_manifest_digest=reg.manifest_digest,
        expected_schema_digest=reg.schema_digest,
        request_id="r2-c2-app",
    )
    reg, snap = store.pin(
        tenant_id=TENANT_R2,
        owner_user_id=USER_R2,
        workspace_id=WS_R2,
        provider_id="r2_mcp",
        expected_record_version=reg.record_version,
        expected_schema_digest=reg.schema_digest,
        tools=tools,
        request_id="r2-c2-pin",
    )
    reg, snap = store.enable(
        tenant_id=TENANT_R2,
        owner_user_id=USER_R2,
        workspace_id=WS_R2,
        provider_id="r2_mcp",
        expected_record_version=reg.record_version,
        expected_manifest_digest=reg.manifest_digest,
        expected_schema_digest=reg.schema_digest,
        connector_connected=True,
        request_id="r2-c2-en",
    )
    conn_ok = {"providerId": "r2_mcp", "connected": True, "authState": "connected"}

    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    monkeypatch.setenv("AIAGENT_MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_ADAPTER_ENABLED", "1")

    def _set_cfg(entry: dict[str, Any]) -> None:
        monkeypatch.setenv("AIAGENT_MCP_PROVIDERS_JSON", json.dumps([entry]))

    base_cfg = {
        "provider_id": "r2_mcp",
        "tenant_id": TENANT_R2,
        "owner_user_id": USER_R2,
        "display_name": "R2 MCP",
        "endpoint": "https://mcp.example.test/mcp/v2",
        "auth_mode": "bearer",
        "credential_binding_ref": "vault://mcp/r2_mcp",
        "allowed_tools": ["echo"],
        "enabled": True,
    }

    # Same origin, different path -> ENDPOINT_MISMATCH / config_required
    _set_cfg({**base_cfg, "endpoint": "https://mcp.example.test/mcp/v1"})
    ok, reason = configured_runtime_mcp_provider(
        tenant_id=TENANT_R2,
        owner_user_id=USER_R2,
        provider_id="r2_mcp",
        endpoint_url=reg.endpoint_url,
        auth_mode=reg.auth_mode,
        credential_binding_ref=reg.credential_binding_ref,
        allowed_tools=reg.allowed_tools,
        endpoint_fingerprint=reg.endpoint_fingerprint,
    )
    assert ok is False and reason == "ENDPOINT_MISMATCH"
    w_ep = reg.to_wire(connector_summary=conn_ok, snapshot=snap, runtime_verified=True)
    assert w_ep["executionReadiness"] == "config_required"
    assert w_ep["runtimeExecutable"] is False and w_ep["connected"] is False

    # Auth mismatch -> config_required
    _set_cfg({**base_cfg, "auth_mode": "none", "credential_binding_ref": None})
    w_auth = reg.to_wire(connector_summary=conn_ok, snapshot=snap, runtime_verified=True)
    assert w_auth["executionReadiness"] == "config_required"
    assert w_auth["runtimeConfigReason"] == "AUTH_MODE_MISMATCH"

    # allowed_tools mismatch -> config_required
    _set_cfg({**base_cfg, "allowed_tools": ["echo", "extra_tool"]})
    w_tools = reg.to_wire(connector_summary=conn_ok, snapshot=snap, runtime_verified=True)
    assert w_tools["executionReadiness"] == "config_required"
    assert w_tools["runtimeConfigReason"] == "ALLOWED_TOOLS_MISMATCH"

    # Missing or expired snapshot -> snapshot_required even with matching config
    _set_cfg(base_cfg)
    assert reg.to_wire(connector_summary=conn_ok, snapshot=None, runtime_verified=True)["executionReadiness"] == (
        "snapshot_required"
    )
    stale_snap = snap.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(seconds=10)})
    assert (
        reg.to_wire(connector_summary=conn_ok, snapshot=stale_snap, runtime_verified=True)["executionReadiness"]
        == "snapshot_required"
    )

    # Full static match WITHOUT runtime_verified -> configured_unverified (never connected=True)
    w_unverified = reg.to_wire(connector_summary=conn_ok, snapshot=snap)
    assert w_unverified["executionReadiness"] == "configured_unverified"
    assert w_unverified["runtimeConfigured"] is True
    assert w_unverified["runtimeVerified"] is False
    assert w_unverified["runtimeExecutable"] is False
    assert w_unverified["enabled"] is False and w_unverified["connected"] is False

    # Full match + valid snapshot + runtime_verified=True -> ready
    w_ready = reg.to_wire(connector_summary=conn_ok, snapshot=snap, runtime_verified=True)
    assert w_ready["executionReadiness"] == "ready"
    assert w_ready["runtimeVerified"] is True
    assert w_ready["runtimeExecutable"] is True
    assert w_ready["enabled"] is True and w_ready["connected"] is True
