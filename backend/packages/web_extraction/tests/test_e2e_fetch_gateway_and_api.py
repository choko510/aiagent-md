"""End-to-end tests: HTTP fixture fetch once -> offline worker extraction -> ToolGateway/API grounded Evidence."""

from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from typing import Any

import pytest
from aiagent_api.extraction_routes import build_extraction_router
from aiagent_domain.tools import PROFILE_TOOLS, TOOLS
from aiagent_gateways.executors import from_env as executors_from_env
from aiagent_gateways.extraction_executor import WebExtractionToolExecutor
from aiagent_gateways.web_fetch import HttpFetchExecutor
from aiagent_web_extraction.service import WebExtractionService, web_extraction_availability_decision
from fastapi import FastAPI
from fastapi.testclient import TestClient

_PRODUCT_HTML = """<!doctype html>
<html lang="ja">
  <head>
    <title>Fixture Coffee Grinder</title>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "Product",
      "name": "Fixture Coffee Grinder",
      "sku": "CG-01",
      "offers": {
        "@type": "Offer",
        "price": "8900",
        "priceCurrency": "JPY",
        "availability": "https://schema.org/InStock"
      }
    }
    </script>
  </head>
  <body>
    <div class="item-price">9,200円 (税込)</div>
    <div class="shipping-fee">送料 600円</div>
  </body>
</html>
""".encode()


class _FixtureServer:
    def __init__(self) -> None:
        self.hits = 0
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(_PRODUCT_HTML)))
                self.end_headers()
                self.wfile.write(_PRODUCT_HTML)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> _FixtureServer:
        self.thread.start()
        return self

    def __exit__(self, *_args: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_http_fixture_fetch_once_then_extract_offline_returns_grounded_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    monkeypatch.setenv("AIAGENT_WEB_EXTRACTION_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_WEB_FETCH_ALLOW_PRIVATE", "127.0.0.1")

    execs = executors_from_env(db=None)
    assert "web_extraction" in execs
    fetch_exec = execs["http_fetch"]
    web_exec = execs["web_extraction"]
    assert isinstance(fetch_exec, HttpFetchExecutor)
    assert isinstance(web_exec, WebExtractionToolExecutor)
    assert web_exec.destination() is None

    with _FixtureServer() as srv:
        url = f"http://127.0.0.1:{srv.port}/product"
        ctx = {
            "tenant_id": "01940000-0000-7000-8000-000000000001",
            "owner_user_id": "01940000-0000-7000-8000-000000000002",
            "task_id": "01940000-0000-7000-8000-000000000003",
            "workspace_id": "01940000-0000-7000-8000-000000000004",
        }
        fetch_exec.context["eff-1"] = dict(ctx)
        fetched = asyncio.run(fetch_exec.execute("eff-1", {"url": url}, None))
        assert srv.hits == 1
        artifact_id = fetched["artifactId"]

        # Extract in isolated offline worker WITHOUT hitting the HTTP server again!
        web_exec.context["eff-2"] = dict(ctx)
        extracted = asyncio.run(web_exec.execute("eff-2", {"artifactId": artifact_id}, None))
        assert srv.hits == 1  # strictly fetched once
        assert extracted["untrustedData"] is True
        assert extracted["artifactId"] == artifact_id
        assert extracted["sourceDigest"] == fetched["contentSha256"]
        assert any(c["role"] == "item_price" for c in extracted["contradictions"])
        assert any(
            ev["verified"] is True
            and ev["verifiedAcquisition"] is True
            and ev["provenanceKind"] == "SERVER_FETCH"
            and ev["role"] == "shipping_fee"
            for ev in extracted["evidence"]
        )

        # Cross-owner access via executor must fail closed
        other_ctx = {**ctx, "owner_user_id": "01940000-0000-7000-8000-000000009999"}
        web_exec.context["eff-3"] = other_ctx
        from aiagent_gateways.executors import ExecutorFailed

        with pytest.raises(ExecutorFailed, match="NOT_FOUND"):
            asyncio.run(web_exec.execute("eff-3", {"artifactId": artifact_id}, None))


def test_default_flag_off_and_production_fail_closed_and_profile_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AIAGENT_WEB_EXTRACTION_ENABLED", raising=False)
    monkeypatch.delenv("AIAGENT_WEB_EXTRACTION_ISOLATED_ATTESTED", raising=False)
    monkeypatch.setenv("AIAGENT_PROFILE", "development")

    assert web_extraction_availability_decision() == (False, "WEB_EXTRACTION_DISABLED")
    execs_off = executors_from_env(db=None)
    assert "web_extraction" not in execs_off

    monkeypatch.setenv("AIAGENT_WEB_EXTRACTION_ENABLED", "1")
    assert web_extraction_availability_decision(profile="production") == (False, "WEB_EXTRACTION_PRODUCTION_DISABLED")

    assert "web_extract_artifact" in TOOLS
    assert TOOLS["web_extract_artifact"].risk_class == "read"
    assert TOOLS["web_extract_artifact"].approval_required is False
    assert "web_extract_artifact" not in PROFILE_TOOLS["default"]
    assert "web_extract_artifact" not in PROFILE_TOOLS["development"]


def test_api_extraction_routes_owner_scoped_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_WEB_EXTRACTION_ENABLED", "1")
    current_user = {"uid": "01940000-0000-7000-8000-000000000011"}

    def _scope() -> SimpleNamespace:
        return SimpleNamespace(
            tenant_id="01940000-0000-7000-8000-000000000001",
            user_id=current_user["uid"],
            workspace_id="01940000-0000-7000-8000-000000000002",
        )

    app = FastAPI()
    svc = WebExtractionService()
    app.include_router(build_extraction_router(_scope, service=svc, profile="test"))

    with TestClient(app) as client:
        caps = client.get("/v1/web-extraction/capabilities")
        assert caps.status_code == 200
        assert caps.json()["enabled"] is True

        admitted = client.post(
            "/v1/web-extraction/artifacts",
            json={
                "baseUrl": "https://shop.example.test/item/7",
                "statusCode": 200,
                "html": '<html><body><span class="price">1,280円</span></body></html>',
            },
        )
        assert admitted.status_code == 201
        assert admitted.json()["provenanceKind"] == "USER_PROVIDED"
        assert admitted.json()["sourceKind"] == "user_upload"
        aid = admitted.json()["artifactId"]

        # Spoofing http_fetch provenance over public API is rejected (422).
        spoofed = client.post(
            "/v1/web-extraction/artifacts",
            json={
                "baseUrl": "https://shop.example.test/item/7",
                "sourceKind": "http_fetch",
                "html": "<html><body>100円</body></html>",
            },
        )
        assert spoofed.status_code == 422

        # Streaming body cap rejects > 5 MiB payload with 413.
        oversized = client.post(
            "/v1/web-extraction/artifacts",
            content=b"{" + (b" " * (5 * 1024 * 1024 + 32)) + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413

        extracted = client.post(f"/v1/web-extraction/artifacts/{aid}/extract", json={})
        assert extracted.status_code == 200
        body = extracted.json()
        assert body["untrustedData"] is True
        assert body["provenanceKind"] == "USER_PROVIDED"
        assert any(f["role"] == "item_price" and f["normalizedValue"] == "1280" for f in body["fields"])
        price_ev = next(e for e in body["evidence"] if e["role"] == "item_price")
        assert price_ev["provenanceKind"] == "USER_PROVIDED"
        assert price_ev["verifiedAcquisition"] is False
        assert price_ev["verifiedLocator"] is True
        assert price_ev["verified"] is False
        assert price_ev["verification"] == "locator_only_unverified_source"

        # Job create -> cancel -> run stays CANCELLED
        job_resp = client.post("/v1/web-extraction/jobs", json={"artifactId": aid})
        assert job_resp.status_code == 201
        jid = job_resp.json()["jobId"]
        cancelled = client.post(f"/v1/web-extraction/jobs/{jid}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "CANCELLED"
        ran = client.post(f"/v1/web-extraction/jobs/{jid}/run", json={})
        assert ran.status_code == 200
        assert ran.json()["status"] == "CANCELLED"

        # Cross-owner requests return 404
        current_user["uid"] = "01940000-0000-7000-8000-000000000099"
        assert client.get(f"/v1/web-extraction/artifacts/{aid}").status_code == 404
        assert client.post(f"/v1/web-extraction/artifacts/{aid}/extract", json={}).status_code == 404
        assert client.get(f"/v1/web-extraction/jobs/{jid}").status_code == 404
