"""Wave 3 E2E & security tests: 3-site HTTP fixture -> single fetch -> offline extract -> canonical Evidence & Intelligence."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from aiagent_api.intelligence_routes import build_intelligence_router
from aiagent_gateways.extraction_executor import WebExtractionToolExecutor
from aiagent_gateways.intelligence_executor import IntelligenceToolExecutor
from aiagent_gateways.web_fetch import HttpFetchExecutor
from aiagent_intelligence import (
    CanonicalEvidenceResolver,
    FxRateEvidence,
    InMemoryIntelligenceStore,
    IntelligenceService,
    PostgresIntelligenceStore,
    PriceComponent,
    Principal,
    ResolutionPolicy,
    SourceRecord,
    compare_records,
    intelligence_availability_decision,
    parse_money,
)
from aiagent_web_extraction.contracts import ResponseArtifact
from aiagent_web_extraction.service import OwnerPrincipal
from fastapi import FastAPI, Header
from fastapi.testclient import TestClient

_SITE_A_HTML = """<!doctype html>
<html lang="ja">
  <head><title>Acme Phone X1 256GB Black</title></head>
  <body>
    <h1 class="title">Acme Phone X1 256GB Black</h1>
    <div class="sku">JAN: 4901234567894</div>
    <div class="model">Model: X1-256</div>
    <div class="item-price">40,000円 (税込)</div>
    <div class="shipping-fee">送料 500円</div>
    <div class="stock">在庫あり</div>
  </body>
</html>
""".encode()

_SITE_B_HTML = """<!doctype html>
<html lang="ja">
  <head><title>Acme X1-256 256GB Buyback Quote</title></head>
  <body>
    <h1 class="title">Acme X1-256 256GB</h1>
    <div class="sku">JAN: 4901234567894</div>
    <div class="model">Model: X1-256</div>
    <div class="condition">新品未開封 (買取査定確定)</div>
    <div class="item-price">46,000円 (税込)</div>
  </body>
</html>
""".encode()

_SITE_C_HTML = """<!doctype html>
<html lang="ja">
  <head><title>Acme Phone X2 256GB Black Buyback Quote</title></head>
  <body>
    <h1 class="title">Acme Phone X2 256GB Black</h1>
    <div class="sku">JAN: 4901234567887</div>
    <div class="model">Model: X2-256</div>
    <div class="condition">新品未開封 (買取査定確定)</div>
    <div class="item-price">52,000円 (税込)</div>
  </body>
</html>
""".encode()


class _MultiSiteFixtureServer:
    def __init__(self) -> None:
        self.hits: dict[str, int] = {"/site-a": 0, "/site-b": 0, "/site-c": 0}
        self._pages = {
            "/site-a": _SITE_A_HTML,
            "/site-b": _SITE_B_HTML,
            "/site-c": _SITE_C_HTML,
        }
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = outer._pages.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                outer.hits[self.path] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MultiSiteFixtureServer:
        self.thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _make_record_from_extract(
    *,
    source_id: str,
    listing_id: str,
    title: str,
    extracted: dict[str, Any],
    price_role: str,
    model: str,
    gtin: str,
    stock_available: bool | None = None,
    condition_verified: bool | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    price_ev = next(e for e in extracted["evidence"] if e["role"] == "item_price")
    attrs = {"brand": "Acme", "mpn": model, "capacity": "256GB", "gtin": gtin, **(attributes or {})}
    return {
        "source_id": source_id,
        "listing_id": listing_id,
        "entity_kind": "product",
        "title": title,
        "extractor_revision": "wex.v1",
        "fetched_at": extracted["fetchedAt"],
        "observed_at": extracted["extractedAt"],
        "evidence_ref": {
            "evidence_id": f"ev:{source_id}:{listing_id}",
            "source_id": source_id,
            "fetched_at": extracted["fetchedAt"],
            "artifact_id": extracted["artifactId"],
            "content_sha256": extracted["sourceDigest"],
            "source_url_sanitized": extracted["baseUrl"],
            "locator": price_ev["locator"],
        },
        "currency": price_ev["currency"],
        "price_minor": int(price_ev["normalizedValue"]),
        "price_exponent": 0,
        "price_role": price_role,
        "condition": "NEW",
        "bundle_count": 1,
        "region": "JP",
        "stock_available": stock_available,
        "condition_verified": condition_verified,
        "attributes": attrs,
    }


def test_three_site_http_fetch_once_extract_compare_and_evidence_security(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_WEB_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_INTELLIGENCE_ENABLED", "1")

    web_exec = WebExtractionToolExecutor(db=None)
    fetch_exec = HttpFetchExecutor(
        allow_private_addrs=frozenset({"127.0.0.1"}), artifact_sink=web_exec.record_fetch_response
    )
    intel_store = InMemoryIntelligenceStore()
    intel_exec = IntelligenceToolExecutor(db=None, store=intel_store, web_artifact_store=web_exec.service.store)

    ctx = {
        "tenant_id": "t1",
        "owner_user_id": "u1",
        "workspace_id": "w1",
        "task_id": "task-1",
    }

    with _MultiSiteFixtureServer() as srv:
        fetched_pages: dict[str, dict[str, Any]] = {}
        extracted_pages: dict[str, dict[str, Any]] = {}
        for idx, path in enumerate(("/site-a", "/site-b", "/site-c"), start=1):
            fetch_exec.context[f"f-{idx}"] = dict(ctx)
            fetched = asyncio.run(fetch_exec.execute(f"f-{idx}", {"url": f"http://127.0.0.1:{srv.port}{path}"}, None))
            fetched_pages[path] = fetched
            web_exec.context[f"e-{idx}"] = dict(ctx)
            extracted_pages[path] = asyncio.run(
                web_exec.execute(f"e-{idx}", {"artifactId": fetched["artifactId"]}, None)
            )

        # Strictly fetched ONCE per site
        assert srv.hits == {"/site-a": 1, "/site-b": 1, "/site-c": 1}

    rec_a = _make_record_from_extract(
        source_id="site_a",
        listing_id="a1",
        title="Acme Phone X1 256GB Black",
        extracted=extracted_pages["/site-a"],
        price_role="purchase_offer",
        model="X1-256",
        gtin="4901234567894",
        stock_available=True,
    )
    rec_b = _make_record_from_extract(
        source_id="site_b",
        listing_id="b1",
        title="Acme X1-256 256GB",
        extracted=extracted_pages["/site-b"],
        price_role="buyback_quote",
        model="X1-256",
        gtin="4901234567894",
        condition_verified=True,
    )
    rec_c = _make_record_from_extract(
        source_id="site_c",
        listing_id="c1",
        title="Acme Phone X2 256GB Black",
        extracted=extracted_pages["/site-c"],
        price_role="buyback_quote",
        model="X2-256",
        gtin="4901234567887",
        condition_verified=True,
    )

    # 1. ToolGateway Intelligence execution promotes DB-verified WEX SERVER_FETCH + byte-verified locator -> VERIFIED_ACQUISITION
    intel_exec.context["i-1"] = dict(ctx)
    res = asyncio.run(
        intel_exec.execute(
            "i-1",
            {"action": "analyze", "records": [rec_a, rec_b, rec_c], "targetCurrency": "JPY"},
            None,
        )
    )
    assert srv.hits == {"/site-a": 1, "/site-b": 1, "/site-c": 1}
    payload = res["result"]["payload"]
    assert payload["verifiedAcquisition"] is True
    assert payload["unverifiedInput"] is False
    # Identical X1-256 matched; different model X2-256 rejected (blocking or compare veto)
    assert any(c["decision"] == "MATCH" for c in payload["comparisons"])
    p1 = Principal(tenant_id="t1", owner_user_id="u1", workspace_id="w1")
    # Reliability receipts recorded ONLY for verified acquisition
    assert len(intel_store.list_reliability_receipts(p1)) == 3

    # Direct ER check between X1 and X2 rejects differing model
    resolver = CanonicalEvidenceResolver(wex_store=web_exec.service.store)
    sr_a = resolver.resolve_record(p1, rec_a)
    sr_c = resolver.resolve_record(p1, rec_c)
    assert compare_records(sr_a, sr_c).decision == "REJECT"
    assert "VETO_GTIN_CONFLICT" in compare_records(sr_a, sr_c).veto_codes
    assert "VETO_MODEL_CONFLICT" in compare_records(sr_a, sr_c).veto_codes

    # 2. Missing explicit shipping/fees keeps profit UNKNOWN (INSUFFICIENT_DATA, meetsMinProfitConfirmed=False)
    assert payload["decisionRisks"][0]["status"] == "INSUFFICIENT_DATA"
    assert payload["decisionRisks"][0]["meetsMinProfitConfirmed"] is False

    # 3. With explicit shipping + tax_included + stock + grading -> CONFIRMED profit (46,000 - 40,000 - 500 = 5,500)
    svc = IntelligenceService(store=InMemoryIntelligenceStore())
    sr_a_tax = resolver.resolve_record(p1, {**rec_a, "attributes": {**rec_a["attributes"], "tax_included": True}})
    sr_b = resolver.resolve_record(p1, rec_b)
    grounded = svc.analyze_records(
        p1,
        [sr_a_tax, sr_b],
        target_currency="JPY",
        min_profit_minor=3000,
        extra_buy_components=(
            PriceComponent(
                component_id="ship-1",
                kind="shipping",
                direction="COST",
                amount=parse_money("500", "JPY"),
                quality="CONFIRMED",
            ),
        ),
    )
    assert grounded["payload"]["decisionRisks"][0]["status"] == "ELIGIBLE"
    assert grounded["payload"]["decisionRisks"][0]["netPnl"]["worstMinor"] == "5500"
    assert grounded["payload"]["decisionRisks"][0]["meetsMinProfitConfirmed"] is True

    # 4. API route _bind_records security checks: tampered, cross-owner, expired, revoked, user-provided spoof
    def _scope(
        x_user: str = Header(default="u1"), x_tenant: str = Header(default="t1"), x_ws: str = Header(default="w1")
    ) -> SimpleNamespace:
        return SimpleNamespace(tenant_id=x_tenant, user_id=x_user, workspace_id=x_ws)

    app = FastAPI()
    app.include_router(
        build_intelligence_router(
            lambda: None,
            _scope,
            profile="test",
            service_factory=lambda: svc,
            web_artifact_store=web_exec.service.store,
        )
    )
    client = TestClient(app)

    # User-supplied strings trying to spoof provenance="VERIFIED_ACQUISITION" stay USER_PROVIDED
    spoof_raw = {
        "source_id": "fake_shop",
        "listing_id": "fake-1",
        "entity_kind": "product",
        "title": "Acme Phone X1 256GB Black",
        "extractor_revision": "v1",
        "fetched_at": "2026-11-30T10:00:00Z",
        "evidence_ref": {"evidence_id": "ev-fake", "source_id": "fake_shop", "fetched_at": "2026-11-30T10:00:00Z"},
        "currency": "JPY",
        "price_minor": 40000,
        "price_exponent": 0,
        "price_role": "purchase_offer",
        "provenance": "VERIFIED_ACQUISITION",
        "condition": "NEW",
        "attributes": {"brand": "Acme", "mpn": "X1-256", "capacity": "256GB", "gtin": "4901234567894"},
    }
    spoof_res = client.post("/v1/intelligence/analyze", json={"records": [spoof_raw, rec_b]})
    assert spoof_res.status_code == 200
    assert spoof_res.json()["payload"]["unverifiedInput"] is True
    assert spoof_res.json()["payload"]["verifiedAcquisition"] is False

    # High retail_reference NEVER creates confirmed buyback profit
    retail_high = {**rec_b, "listing_id": "retail-hi", "price_role": "retail_reference", "price_minor": 99000}
    retail_res = client.post("/v1/intelligence/analyze", json={"records": [rec_a, retail_high], "minProfitMinor": 3000})
    assert retail_res.status_code == 200
    assert retail_res.json()["payload"]["decisionRisks"][0]["status"] == "INSUFFICIENT_DATA"
    assert retail_res.json()["payload"]["decisionRisks"][0]["meetsMinProfitConfirmed"] is False

    # Tampered locator excerpt rejected (422 EVIDENCE_LOCATOR_MISMATCH)
    tampered_loc_rec = {
        **rec_a,
        "evidence_ref": {
            **rec_a["evidence_ref"],
            "locator": {**rec_a["evidence_ref"]["locator"], "excerpt": "100円"},
        },
    }
    tampered_res = client.post("/v1/intelligence/analyze", json={"records": [tampered_loc_rec, rec_b]})
    assert tampered_res.status_code == 422
    assert tampered_res.json()["detail"]["error"] == "EVIDENCE_LOCATOR_MISMATCH"

    # Tampered digest rejected (422 EVIDENCE_DIGEST_MISMATCH)
    tampered_sha_rec = {
        **rec_a,
        "evidence_ref": {**rec_a["evidence_ref"], "content_sha256": "0" * 64},
    }
    tampered_sha_res = client.post("/v1/intelligence/analyze", json={"records": [tampered_sha_rec, rec_b]})
    assert tampered_sha_res.status_code == 422
    assert tampered_sha_res.json()["detail"]["error"] == "EVIDENCE_DIGEST_MISMATCH"

    # Cross-owner artifactId returns 404 EVIDENCE_NOT_FOUND
    cross_res = client.post(
        "/v1/intelligence/analyze",
        json={"records": [rec_a, rec_b]},
        headers={"x-user": "u2"},
    )
    assert cross_res.status_code == 404
    assert cross_res.json()["detail"]["error"] == "EVIDENCE_NOT_FOUND"

    # Expired WEX artifact rejected (410 EVIDENCE_EXPIRED)
    exp_owner = OwnerPrincipal("t1", "u1", "w1")
    exp_art = web_exec.service.register_artifact(
        exp_owner,
        ResponseArtifact.from_bytes(
            content_bytes=_SITE_A_HTML,
            base_url="https://shop.example.test/exp",
            provenance_kind="SERVER_FETCH",
        ),
        expires_at=datetime.now(UTC) - timedelta(seconds=5),
    )
    exp_rec = {
        **rec_a,
        "evidence_ref": {
            **rec_a["evidence_ref"],
            "artifact_id": exp_art.artifact_id,
            "content_sha256": exp_art.artifact.source_digest,
        },
    }
    exp_res = client.post("/v1/intelligence/analyze", json={"records": [exp_rec, rec_b]})
    assert exp_res.status_code == 410
    assert exp_res.json()["detail"]["error"] == "EVIDENCE_EXPIRED"

    # Revoked WEX artifact rejected (410 EVIDENCE_REVOKED)
    web_exec.service.revoke_artifact(exp_owner, rec_a["evidence_ref"]["artifact_id"])
    rev_res = client.post("/v1/intelligence/analyze", json={"records": [rec_a, rec_b]})
    assert rev_res.status_code == 410
    assert rev_res.json()["detail"]["error"] == "EVIDENCE_REVOKED"


def test_input_digest_invalidates_on_fx_policy_evidence_and_attribute_changes() -> None:
    p = Principal(tenant_id="t1", owner_user_id="u1", workspace_id="w1")
    svc = IntelligenceService(store=InMemoryIntelligenceStore())
    t0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)

    buy = SourceRecord.model_validate(
        {
            "tenant_id": "t1",
            "owner_user_id": "u1",
            "workspace_id": "w1",
            "source_id": "us_shop",
            "listing_id": "b1",
            "entity_kind": "product",
            "title": "Acme Widget 256GB",
            "extractor_revision": "v1",
            "fetched_at": t0,
            "observed_at": t0,
            "evidence_ref": {
                "evidence_id": "ev-b",
                "source_id": "us_shop",
                "fetched_at": t0,
                "content_sha256": "a" * 64,
            },
            "currency": "USD",
            "price_minor": 10000,
            "price_exponent": 2,
            "price_role": "purchase_offer",
            "provenance": "VERIFIED_ACQUISITION",
            "stock_available": True,
            "condition": "NEW",
            "attributes": {"brand": "Acme", "mpn": "AW-256", "capacity": "256GB"},
        }
    )
    sell = SourceRecord.model_validate(
        {
            "tenant_id": "t1",
            "owner_user_id": "u1",
            "workspace_id": "w1",
            "source_id": "jp_buyback",
            "listing_id": "s1",
            "entity_kind": "product",
            "title": "Acme Widget 256GB",
            "extractor_revision": "v1",
            "fetched_at": t0,
            "observed_at": t0,
            "evidence_ref": {
                "evidence_id": "ev-s",
                "source_id": "jp_buyback",
                "fetched_at": t0,
                "content_sha256": "b" * 64,
            },
            "currency": "JPY",
            "price_minor": 20000,
            "price_exponent": 0,
            "price_role": "buyback_quote",
            "provenance": "VERIFIED_ACQUISITION",
            "condition_verified": True,
            "condition": "NEW",
            "attributes": {"brand": "Acme", "mpn": "AW-256", "capacity": "256GB"},
        }
    )
    fx1 = FxRateEvidence(
        base_currency="USD",
        quote_currency="JPY",
        rate_decimal=Decimal("150.00"),
        quoted_at=t0,
        evidence_ref=buy.evidence_ref,
    )
    fx2 = FxRateEvidence(
        base_currency="USD",
        quote_currency="JPY",
        rate_decimal=Decimal("155.00"),
        quoted_at=t0,
        evidence_ref=buy.evidence_ref,
    )
    ship = (
        PriceComponent(
            component_id="ship",
            kind="shipping",
            direction="COST",
            amount=parse_money("500", "JPY"),
            quality="CONFIRMED",
        ),
    )

    r1 = svc.analyze_records(p, [buy, sell], fx_rates=[fx1], extra_buy_components=ship, now=t0)
    r_same = svc.analyze_records(p, [buy, sell], fx_rates=[fx1], extra_buy_components=ship, now=t0)
    assert r1["inputDigest"] == r_same["inputDigest"]

    r_fx = svc.analyze_records(p, [buy, sell], fx_rates=[fx2], extra_buy_components=ship, now=t0)
    assert r_fx["inputDigest"] != r1["inputDigest"]

    r_pol = svc.analyze_records(
        p,
        [buy, sell],
        fx_rates=[fx1],
        extra_buy_components=ship,
        resolution_policy=ResolutionPolicy(allow_deterministic_auto_match=False),
        now=t0,
    )
    assert r_pol["inputDigest"] != r1["inputDigest"]

    buy_changed_ev = buy.model_copy(
        update={"evidence_ref": buy.evidence_ref.model_copy(update={"content_sha256": "c" * 64})}
    )
    r_ev = svc.analyze_records(p, [buy_changed_ev, sell], fx_rates=[fx1], extra_buy_components=ship, now=t0)
    assert r_ev["inputDigest"] != r1["inputDigest"]

    r_metric = svc.analyze_records(
        p, [buy, sell], fx_rates=[fx1], extra_buy_components=ship, trend_metric="buyback_price", now=t0
    )
    assert r_metric["inputDigest"] != r1["inputDigest"]


def test_multi_workspace_non_collision_multi_record_trend_and_stale_recheck() -> None:
    # 1. Multi-workspace isolation for same user & tenant
    store = InMemoryIntelligenceStore()
    svc = IntelligenceService(store=store)
    p_ws1 = Principal(tenant_id="t1", owner_user_id="u1", workspace_id="ws-1")
    p_ws2 = Principal(tenant_id="t1", owner_user_id="u1", workspace_id="ws-2")
    t0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)

    def _rec(
        ws: str, idx: int, *, role: str = "purchase_offer", price: int = 40000, cond: str = "NEW", h_off: int = 0
    ) -> SourceRecord:
        ts = t0 + timedelta(hours=h_off)
        return SourceRecord.model_validate(
            {
                "tenant_id": "t1",
                "owner_user_id": "u1",
                "workspace_id": ws,
                "source_id": f"src_{idx}",
                "listing_id": f"item_{idx}",
                "entity_kind": "product",
                "title": "Acme Camera Z9 256GB",
                "extractor_revision": "v1",
                "fetched_at": ts,
                "observed_at": ts,
                "evidence_ref": {"evidence_id": f"ev-{ws}-{idx}", "source_id": f"src_{idx}", "fetched_at": ts},
                "currency": "JPY",
                "price_minor": price,
                "price_exponent": 0,
                "price_role": role,
                "provenance": "VERIFIED_ACQUISITION",
                "stock_available": True,
                "condition_verified": True,
                "condition": cond,
                "attributes": {"brand": "Acme", "mpn": "Z9-256", "capacity": "256GB", "gtin": "4901234567894"},
            }
        )

    res_ws1 = svc.analyze_records(p_ws1, [_rec("ws-1", 1), _rec("ws-1", 2, role="buyback_quote", price=45000)])
    res_ws2 = svc.analyze_records(p_ws2, [_rec("ws-2", 1), _rec("ws-2", 2, role="buyback_quote", price=45000)])
    assert res_ws1["assessmentId"] != res_ws2["assessmentId"]
    assert len(store.list_source_records(p_ws1)) == 2
    assert len(store.list_source_records(p_ws2)) == 2
    assert len(store.list_mappings(p_ws1)) == 1
    assert len(store.list_mappings(p_ws2)) == 1
    assert len(store.list_reliability_receipts(p_ws1)) == 2
    assert len(store.list_reliability_receipts(p_ws2)) == 2

    # 2. Multi-record trend & trade pair selection beyond [0..1] (4 records in one matched cluster)
    recs_4 = [
        _rec("ws-1", 10, role="retail_reference", price=55000, h_off=0),
        _rec("ws-1", 11, role="retail_reference", price=54000, h_off=1),
        _rec("ws-1", 12, role="purchase_offer", price=40000, h_off=2),
        _rec("ws-1", 13, role="buyback_quote", price=48000, h_off=3),
    ]
    res_4 = svc.analyze_records(
        p_ws1,
        recs_4,
        extra_buy_components=(
            PriceComponent(
                component_id="ship-4",
                kind="shipping",
                direction="COST",
                amount=parse_money("500", "JPY"),
                quality="CONFIRMED",
            ),
        ),
        now=t0 + timedelta(hours=5),
    )
    # Trend covers all 4 points across the 4 hours, not just [0..1]
    assert res_4["payload"]["trendAssessments"][0]["totalRawPoints"] == 4
    # Actionable ELIGIBLE trade pair (12 -> 13) is surfaced first even though [0..1] were retail_reference
    assert res_4["payload"]["decisionRisks"][0]["status"] == "ELIGIBLE"
    assert res_4["payload"]["decisionRisks"][0]["netPnl"]["worstMinor"] == "7500"

    # 3. Stale mapping re-check against counter-evidence (same pair_key turns USED -> VETO_CONDITION_MISMATCH)
    r_left = _rec("ws-1", 20, role="purchase_offer", price=40000, cond="NEW")
    r_right = _rec("ws-1", 21, role="buyback_quote", price=46000, cond="NEW")
    first = svc.analyze_records(p_ws1, [r_left, r_right])
    assert first["payload"]["mappings"][0]["decision"] == "MATCH"

    r_right_used = _rec("ws-1", 21, role="buyback_quote", price=46000, cond="USED")
    second = svc.analyze_records(p_ws1, [r_left, r_right_used])
    assert second["payload"]["mappings"][0]["decision"] == "REJECT"
    assert second["payload"]["mappings"][0]["revision"] == 2
    assert "RECHECKED_COUNTER_EVIDENCE" in second["payload"]["mappings"][0]["reason_codes"]
    # Prior assessment was invalidated to STALE
    old_loaded = svc.get_analysis(p_ws1, first["assessmentId"])
    assert old_loaded["status"] == "STALE"

    # 4. Verify PostgresIntelligenceStore SQL strings include workspace_id in ON CONFLICT
    class _SpyConn:
        def __init__(self) -> None:
            self.sqls: list[str] = []

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
            del params
            self.sqls.append(" ".join(sql.split()))
            return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [], rowcount=1)

    class _SpyDb:
        def __init__(self) -> None:
            self.conn = _SpyConn()

        def tx(self, *, tenant: str | None = None) -> Any:
            del tenant
            conn = self.conn

            class _C:
                def __enter__(self) -> _SpyConn:
                    return conn

                def __exit__(self, *_a: Any) -> None:
                    return None

            return _C()

    spy_db = _SpyDb()
    pg_intel = PostgresIntelligenceStore(spy_db)  # type: ignore[arg-type]
    pg_intel.upsert_source_record(p_ws1, r_left)
    assert (
        "ON CONFLICT (tenant_id, owner_user_id, workspace_id, source_id, listing_id, extractor_revision)"
        in spy_db.conn.sqls[-1]
    )

    # 5. Production hard-off preserved
    assert intelligence_availability_decision(profile="production", enabled=True, allow_production=True) == (
        False,
        "INTELLIGENCE_PRODUCTION_DISABLED",
    )
