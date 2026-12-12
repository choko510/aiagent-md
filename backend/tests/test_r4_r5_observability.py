"""Tests for CAMP-K R4 (OpenTelemetry tracing) & R5 (Prometheus metrics)."""

from __future__ import annotations

import http.server
import json
import socket
import threading
import time
from typing import Any

import pytest
from aiagent_core import metrics, telemetry
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _clean_telemetry_and_metrics(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("AIAGENT_OTEL_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("AIAGENT_METRICS_TOKEN", raising=False)
    monkeypatch.delenv("AIAGENT_METRICS_TOKEN_FILE", raising=False)
    telemetry.shutdown_telemetry(timeout_s=1.0)
    metrics.reset_default_registry()
    yield
    telemetry.shutdown_telemetry(timeout_s=1.0)


# ---------------------------------------------------------------------------
# R4: W3C Trace Context & API -> Outbox -> Relay -> Worker -> Gateway roundtrip
# ---------------------------------------------------------------------------


def test_w3c_traceparent_parse_inject_and_validation() -> None:
    tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    ctx = telemetry.extract_trace_context({"Traceparent": tp, "TraceState": "vendor=1"})
    assert ctx is not None
    assert ctx.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert ctx.span_id == "00f067aa0ba902b7"
    assert ctx.trace_flags == 1
    assert ctx.trace_state == "vendor=1"
    assert ctx.is_remote is True
    assert ctx.to_traceparent() == tp

    # ASGI byte-tuple extraction
    asgi_ctx = telemetry.extract_trace_context([(b"TRACEPARENT", tp.encode("ascii"))])
    assert asgi_ctx is not None
    assert asgi_ctx.trace_id == ctx.trace_id

    # Injection into outbound headers
    out: dict[str, str] = {}
    telemetry.inject_trace_context(out, context=ctx)
    assert out["traceparent"] == tp
    assert out["tracestate"] == "vendor=1"

    # Invalid traceparent headers are rejected
    assert telemetry.parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01") is None
    assert telemetry.parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01") is None
    assert telemetry.parse_traceparent("ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") is None
    assert telemetry.parse_traceparent("not-a-valid-header") is None
    assert telemetry.extract_trace_context({}) is None


def test_trace_roundtrip_api_outbox_relay_worker_gateway() -> None:
    incoming_trace_id = "abcdef0123456789abcdef0123456789"
    incoming_parent_span_id = "1111222233334444"
    incoming_tp = f"00-{incoming_trace_id}-{incoming_parent_span_id}-01"

    reg = metrics.register_core_metrics(metrics.MetricsRegistry())
    app = FastAPI()
    telemetry.install_observability(app, service_name="aiagent-api", registry=reg, mount_metrics=False)

    captured_outbox_payload: dict[str, Any] = {}

    @app.post("/v1/runs/{run_id}")
    async def create_run(run_id: str) -> dict[str, Any]:
        payload = telemetry.attach_trace_context({"run_id": run_id, "topic": "run"})
        captured_outbox_payload.update(payload)
        return {"ok": True}

    client = TestClient(app)
    resp = client.post(
        "/v1/runs/550e8400-e29b-41d4-a716-446655440000",
        headers={"traceparent": incoming_tp, "tracestate": "aiagent=prod"},
    )
    assert resp.status_code == 200
    resp_tp = resp.headers.get("traceparent")
    assert resp_tp is not None
    resp_ctx = telemetry.parse_traceparent(resp_tp)
    assert resp_ctx is not None
    assert resp_ctx.trace_id == incoming_trace_id
    assert resp_ctx.span_id != incoming_parent_span_id

    # Outbox payload carries the API span context
    assert telemetry.TRACE_PAYLOAD_KEY in captured_outbox_payload
    restored_for_relay = telemetry.restore_trace_context(captured_outbox_payload)
    assert restored_for_relay is not None
    assert restored_for_relay.trace_id == incoming_trace_id
    assert restored_for_relay.span_id == resp_ctx.span_id

    # Outbox Relay -> Worker -> Gateway all share the exact same trace_id
    with telemetry.with_restored_trace_context(captured_outbox_payload, "relay.publish", kind="PRODUCER") as relay_span:
        assert relay_span.context.trace_id == incoming_trace_id
        assert relay_span.parent_span_id == resp_ctx.span_id
        worker_payload = telemetry.attach_trace_context({"job": "execute_run"})

    with telemetry.with_restored_trace_context(worker_payload, "worker.execute", kind="CONSUMER") as worker_span:
        assert worker_span.context.trace_id == incoming_trace_id
        assert worker_span.parent_span_id == relay_span.context.span_id
        gateway_headers: dict[str, str] = {}
        with telemetry.start_span("gateway.llm.call", kind="CLIENT", tracer_name="aiagent.gateway") as gw_span:
            telemetry.inject_trace_context(gateway_headers)
            assert gw_span.context.trace_id == incoming_trace_id
            assert gw_span.parent_span_id == worker_span.context.span_id

    gw_ctx = telemetry.extract_trace_context(gateway_headers)
    assert gw_ctx is not None
    assert gw_ctx.trace_id == incoming_trace_id
    assert gw_ctx.span_id == gw_span.context.span_id


# ---------------------------------------------------------------------------
# R4: Span attribute secret/prompt/PII redaction
# ---------------------------------------------------------------------------


def test_redact_span_attributes_strips_secrets_prompts_and_pii() -> None:
    raw = {
        "http.request.method": "POST",
        "http.route": "/v1/runs/:id",
        "http.response.status_code": 200,
        "authorization": "Bearer super-secret-jwt-token-123456",
        "Authorization": "Bearer another-secret-token",
        "cookie": "session=abc123def456",
        "api_key": "sk-live-secret1234567890",
        "x-api-key": "top-secret-key",
        "client_secret": "shh-dont-tell",
        "token": "tok_secret_value",
        "prompt": "Tell me my private banking password",
        "system_prompt": "You are a secret system prompt",
        "request_body": '{"prompt": "hello"}',
        "user_email": "alice@example.com",
        "phone_number": "+1-555-0100",
        "ssn": "123-45-6789",
        # Safe key containing embedded secrets in its value must still be scrubbed
        "error.detail": "failed connecting to postgresql://admin:superpass@db:5432/app with sk-abc123456789 and alice@example.com",
    }

    cleaned = telemetry.redact_span_attributes(raw)
    assert cleaned["http.request.method"] == "POST"
    assert cleaned["http.route"] == "/v1/runs/:id"
    assert cleaned["http.response.status_code"] == 200

    for forbidden in (
        "authorization",
        "Authorization",
        "cookie",
        "api_key",
        "x-api-key",
        "client_secret",
        "token",
        "prompt",
        "system_prompt",
        "request_body",
        "user_email",
        "phone_number",
        "ssn",
    ):
        assert forbidden not in cleaned

    detail = cleaned["error.detail"]
    assert "superpass" not in detail
    assert "sk-abc123456789" not in detail
    assert "alice@example.com" not in detail
    assert "***" in detail

    # Verify Span.set_attribute and record_exception also enforce redaction
    with telemetry.start_span("test.op", attributes={"prompt": "secret prompt", "safe": "ok"}) as span:
        span.set_attribute("api_key", "sk-1234567890abcdef")
        span.set_attribute("note", "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
        assert "prompt" not in span.attributes
        assert "api_key" not in span.attributes
        assert span.attributes["safe"] == "ok"
        assert "eyJhbGciOiJIUzI1NiJ9" not in span.attributes["note"]


# ---------------------------------------------------------------------------
# R4: Default disabled OTLP + fail-open unreachable + local mock OTLP server
# ---------------------------------------------------------------------------


def test_otlp_disabled_by_default_and_when_endpoint_missing() -> None:
    rt = telemetry.configure_telemetry()
    assert rt.export_enabled is False
    assert rt.processor is None

    # Even if AIAGENT_OTEL_ENABLED=1, missing endpoint keeps export disabled
    rt2 = telemetry.configure_telemetry(enabled=True, endpoint="")
    assert rt2.export_enabled is False
    assert rt2.processor is None


def test_otlp_exporter_fail_open_and_non_blocking_on_unreachable_endpoint() -> None:
    # Reserve and immediately close a localhost port so connections are refused quickly.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    exporter = telemetry.OTLPHttpJsonExporter(
        f"http://127.0.0.1:{closed_port}",
        timeout_s=0.2,
    )
    rt = telemetry.configure_telemetry(
        service_name="aiagent-test",
        enabled=True,
        exporter=exporter,
        max_queue_size=4,
        batch_size=2,
        flush_interval_s=0.05,
    )
    assert rt.export_enabled is True
    assert rt.processor is not None

    t0 = time.perf_counter()
    for i in range(10):
        with telemetry.start_span(f"work.{i}", attributes={"iter": i}):
            pass
    elapsed = time.perf_counter() - t0
    # Caller path must remain fast and never raise even when collector is unreachable
    assert elapsed < 0.5

    telemetry.flush_telemetry(timeout_s=1.0)
    assert exporter.export_failures >= 1
    assert exporter.export_successes == 0


def test_otlp_exporter_sends_valid_json_to_mock_collector() -> None:
    received: list[dict[str, Any]] = []
    received_paths: list[str] = []
    received_content_types: list[str] = []
    done_evt = threading.Event()

    class _MockOTLPHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received_paths.append(self.path)
            received_content_types.append(self.headers.get("Content-Type", ""))
            received.append(json.loads(raw.decode("utf-8")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")
            done_evt.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _MockOTLPHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rt = telemetry.configure_telemetry(
            service_name="aiagent-api-test",
            enabled=True,
            endpoint=f"http://127.0.0.1:{port}",
            timeout_s=1.0,
            flush_interval_s=0.05,
        )
        assert rt.export_enabled is True

        with telemetry.start_span(
            "api.handle",
            kind="SERVER",
            attributes={"http.route": "/v1/health", "prompt": "NEVER_LEAK_THIS"},
        ) as parent:
            with telemetry.start_span("db.query", kind="CLIENT", attributes={"db.system": "postgresql"}) as child:
                pass

        assert telemetry.flush_telemetry(timeout_s=2.0) is True
        assert done_evt.wait(timeout=2.0) is True

        assert received_paths == ["/v1/traces"]
        assert received_content_types == ["application/json"]
        assert len(received) >= 1

        payload = received[0]
        raw_text = json.dumps(payload)
        assert "NEVER_LEAK_THIS" not in raw_text

        rs = payload["resourceSpans"][0]
        res_attrs = {a["key"]: a["value"] for a in rs["resource"]["attributes"]}
        assert res_attrs["service.name"] == {"stringValue": "aiagent-api-test"}

        spans = [s for ss in rs["scopeSpans"] for s in ss["spans"]]
        by_name = {s["name"]: s for s in spans}
        assert "api.handle" in by_name
        assert "db.query" in by_name
        assert by_name["api.handle"]["traceId"] == parent.context.trace_id
        assert by_name["db.query"]["traceId"] == parent.context.trace_id
        assert by_name["db.query"]["parentSpanId"] == parent.context.span_id
        assert by_name["db.query"]["spanId"] == child.context.span_id
    finally:
        telemetry.shutdown_telemetry(timeout_s=1.0)
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# R5: Prometheus format, cardinality guards, forbidden labels, and /metrics auth
# ---------------------------------------------------------------------------


def test_prometheus_format_and_core_metrics() -> None:
    reg = metrics.default_registry()
    metrics.record_http_request("GET", "/v1/runs/550e8400-e29b-41d4-a716-446655440000", 200, 0.042, registry=reg)
    metrics.record_worker_job("memory_extract", "succeeded", registry=reg)
    metrics.record_outbox_event("dispatched", registry=reg)
    metrics.record_gateway_call("openai", "ok", registry=reg)
    metrics.record_resource_admission("allow", registry=reg)
    metrics.record_cost_guard_decision("catalog", "allow", registry=reg)
    metrics.record_privacy_job("erasure", "completed", registry=reg)

    text = metrics.render_prometheus(reg)

    # All 9 core metrics present with HELP and TYPE
    expected_metrics = (
        ("aiagent_http_requests_total", "counter"),
        ("aiagent_http_request_duration_seconds", "histogram"),
        ("aiagent_worker_jobs_total", "counter"),
        ("aiagent_outbox_events_total", "counter"),
        ("aiagent_gateway_calls_total", "counter"),
        ("aiagent_resource_admissions_total", "counter"),
        ("aiagent_cost_guard_decisions_total", "counter"),
        ("aiagent_privacy_jobs_total", "counter"),
        ("aiagent_process_resident_memory_bytes", "gauge"),
    )
    for name, mtype in expected_metrics:
        assert f"# HELP {name} " in text
        assert f"# TYPE {name} {mtype}" in text

    # Route UUID was normalized to :id
    assert 'aiagent_http_requests_total{method="GET",route="/v1/runs/:id",status_class="2xx"} 1' in text
    assert "550e8400-e29b-41d4-a716-446655440000" not in text

    # Histogram buckets, +Inf, sum, count
    assert 'aiagent_http_request_duration_seconds_bucket{method="GET",route="/v1/runs/:id",le="0.05"} 1' in text
    assert 'aiagent_http_request_duration_seconds_bucket{method="GET",route="/v1/runs/:id",le="0.025"} 0' in text
    assert 'aiagent_http_request_duration_seconds_bucket{method="GET",route="/v1/runs/:id",le="+Inf"} 1' in text
    assert 'aiagent_http_request_duration_seconds_count{method="GET",route="/v1/runs/:id"} 1' in text

    # Live RSS gauge is positive
    rss_gauge = reg.get("aiagent_process_resident_memory_bytes")
    assert isinstance(rss_gauge, metrics.Gauge)
    assert rss_gauge.value() > 0


def test_cardinality_normalization_overflow_and_forbidden_labels() -> None:
    assert (
        metrics.normalize_route("/v1/runs/550e8400-e29b-41d4-a716-446655440000/events/12345")
        == "/v1/runs/:id/events/:id"
    )
    assert metrics.normalize_route("/v1/items/abcdef0123456789abcdef0123456789?token=secret") == "/v1/items/:id"
    assert metrics.normalize_route("/v1/jobs/run_9876543210abcdef") == "/v1/jobs/:id"
    assert metrics.normalize_route("/v1/runs/{run_id}") == "/v1/runs/{run_id}"

    # Forbidden label keys rejected at registration
    reg = metrics.MetricsRegistry()
    for bad_key in ("user_id", "tenant_id", "email", "token", "secret", "prompt", "body", "auth_token", "api_key"):
        with pytest.raises(ValueError, match="forbidden"):
            reg.counter(f"test_bad_{bad_key}", "bad", (bad_key,))

    # Series cap collapses overflow cleanly
    bounded = reg.counter("test_bounded_total", "bounded", ("kind",), max_series=2)
    bounded.labels(kind="a").inc()
    bounded.labels(kind="b").inc()
    bounded.labels(kind="c").inc()
    bounded.labels(kind="d").inc()
    rendered = reg.render_prometheus()
    assert 'test_bounded_total{kind="a"} 1' in rendered
    assert 'test_bounded_total{kind="b"} 1' in rendered
    assert 'test_bounded_total{kind="__overflow__"} 2' in rendered
    assert 'kind="c"' not in rendered


def test_metrics_endpoint_auth_protection_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Production with no auth_dependency and no token -> 403 fail closed
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    reg = metrics.register_core_metrics(metrics.MetricsRegistry())
    app_prod = FastAPI()
    telemetry.install_observability(app_prod, registry=reg, mount_metrics=True)
    client_prod = TestClient(app_prod)
    r_denied = client_prod.get("/metrics")
    assert r_denied.status_code == 403

    # 2. Production with AIAGENT_METRICS_TOKEN -> 401 without/wrong token, 200 with valid Bearer or X-Metrics-Token
    monkeypatch.setenv("AIAGENT_METRICS_TOKEN", "prod-scrape-token-xyz")
    assert client_prod.get("/metrics").status_code == 401
    assert client_prod.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401

    r_ok_bearer = client_prod.get("/metrics", headers={"Authorization": "Bearer prod-scrape-token-xyz"})
    assert r_ok_bearer.status_code == 200
    assert r_ok_bearer.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "aiagent_process_resident_memory_bytes" in r_ok_bearer.text

    r_ok_header = client_prod.get("/metrics", headers={"X-Metrics-Token": "prod-scrape-token-xyz"})
    assert r_ok_header.status_code == 200

    # 3. Explicit auth_dependency (e.g., admin auth) works in production
    monkeypatch.delenv("AIAGENT_METRICS_TOKEN", raising=False)

    async def require_admin(request: Request) -> None:
        if request.headers.get("X-Admin") != "yes":
            raise HTTPException(status_code=401, detail="admin required")

    app_dep = FastAPI()
    telemetry.install_observability(
        app_dep,
        registry=reg,
        mount_metrics=True,
        metrics_auth_dependency=require_admin,
    )
    client_dep = TestClient(app_dep)
    assert client_dep.get("/metrics").status_code == 401
    assert client_dep.get("/metrics", headers={"X-Admin": "yes"}).status_code == 200

    # 4. Development/test profile allows unauthenticated scrape when no token is configured
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    app_dev = FastAPI()
    telemetry.install_observability(app_dev, registry=reg, mount_metrics=True)
    client_dev = TestClient(app_dev)
    r_dev = client_dev.get("/metrics")
    assert r_dev.status_code == 200


def test_middleware_never_leaks_path_ids_into_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    reg = metrics.register_core_metrics(metrics.MetricsRegistry())
    app = FastAPI()
    telemetry.install_observability(app, registry=reg, mount_metrics=True)

    @app.get("/v1/agents/{agent_id}/runs/{run_id}")
    async def get_run(agent_id: str, run_id: str) -> dict[str, str]:
        return {"agent_id": agent_id, "run_id": run_id}

    client = TestClient(app)
    r1 = client.get("/v1/agents/42/runs/550e8400-e29b-41d4-a716-446655440000")
    assert r1.status_code == 200
    r2 = client.get("/v1/nonexistent/999999/550e8400-e29b-41d4-a716-446655440000")
    assert r2.status_code == 404

    body = client.get("/metrics").text
    assert 'route="/v1/agents/{agent_id}/runs/{run_id}",status_class="2xx"} 1' in body
    assert 'route="/v1/nonexistent/:id/:id",status_class="4xx"} 1' in body
    assert "550e8400-e29b-41d4-a716-446655440000" not in body
    assert "999999" not in body


def test_metrics_registry_thread_safety_under_concurrency() -> None:
    reg = metrics.MetricsRegistry()
    counter = reg.counter("concurrent_ops_total", "Concurrent ops", ("kind",))
    hist = reg.histogram("concurrent_latency_seconds", "Concurrent latency", ("kind",), buckets=(0.01, 0.1, 1.0))

    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for i in range(100):
                counter.labels(kind="read").inc()
                hist.labels(kind="read").observe(0.005 if i % 2 == 0 else 0.05)
                if i % 25 == 0:
                    _ = reg.render_prometheus()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    rendered = reg.render_prometheus()
    assert 'concurrent_ops_total{kind="read"} 800' in rendered
    assert 'concurrent_latency_seconds_count{kind="read"} 800' in rendered
    assert 'concurrent_latency_seconds_bucket{kind="read",le="0.01"} 400' in rendered
    assert 'concurrent_latency_seconds_bucket{kind="read",le="0.1"} 800' in rendered


def test_bounded_span_queue_drops_overflow_without_blocking() -> None:
    gate = threading.Event()

    class _SlowExporter:
        def export(self, spans: list[telemetry.CompletedSpan], service_name: str) -> bool:
            gate.wait(timeout=0.5)
            return True

    rt = telemetry.configure_telemetry(
        service_name="aiagent-overflow-test",
        enabled=True,
        exporter=_SlowExporter(),
        max_queue_size=3,
        batch_size=2,
        flush_interval_s=0.05,
    )
    assert rt.processor is not None

    t0 = time.perf_counter()
    for i in range(30):
        with telemetry.start_span(f"burst.{i}"):
            pass
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25
    assert rt.processor.dropped_spans > 0

    gate.set()
    telemetry.shutdown_telemetry(timeout_s=1.0)


def test_metrics_token_file_auth_in_production(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    token_file = tmp_path / "metrics.token"
    token_file.write_text("file-mounted-secret-token\n", encoding="utf-8")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    monkeypatch.setenv("AIAGENT_METRICS_TOKEN_FILE", str(token_file))

    reg = metrics.register_core_metrics(metrics.MetricsRegistry())
    app = FastAPI()
    telemetry.install_observability(app, registry=reg, mount_metrics=True)
    client = TestClient(app)

    assert client.get("/metrics").status_code == 401
    resp = client.get("/metrics", headers={"Authorization": "Bearer file-mounted-secret-token"})
    assert resp.status_code == 200
    assert "aiagent_process_resident_memory_bytes" in resp.text


def test_k1_rev_003_non_ascii_tracestate_does_not_500() -> None:
    import asyncio

    sent: list[dict[str, object]] = []

    async def inner(scope: dict[str, object], receive: object, send: object) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})  # type: ignore[operator]
        await send({"type": "http.response.body", "body": b"ok"})  # type: ignore[operator]

    async def _send(msg: dict[str, object]) -> None:
        sent.append(msg)

    async def _recv() -> dict[str, object]:
        return {"type": "http.request", "body": b""}

    mw = telemetry.ObservabilityMiddleware(inner, service_name="test-api")
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ping",
        "headers": [
            (b"traceparent", b"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"),
            (b"tracestate", b"vendor=h\xe9llo"),
        ],
    }
    asyncio.run(mw(scope, _recv, _send))
    assert any(m.get("status") == 200 for m in sent)
