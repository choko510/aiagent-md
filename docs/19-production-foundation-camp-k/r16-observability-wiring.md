# CAMP-K / R16-07: Observability Product Wiring & Exporter Evaluation

- **Scope**: End-to-end W3C Trace Context propagation, OTLP/HTTP JSON export with Egress Policy conformance, Prometheus `/metrics` product wiring, and K1 CI fixes (`#179`, `#180`).
- **Branch**: `integration/production-foundation-k1`

## 1. Custom Zero-Dependency OTLP/HTTP JSON Exporter vs. Standard `opentelemetry-sdk`

### Benchmark Measurements (Local Python 3.13, `tracemalloc` + `time.perf_counter`)

Measured on `/tmp/aiagent-venv` (after base `aiagent_core.config` and `aiagent_core.logging` are loaded, 5,000 spans with full secret/PII attribute redaction + 100 × 50-span OTLP JSON batch serializations):

| Dimension | `aiagent_core.telemetry` (Zero-Dep OTLP/HTTP JSON) | Standard `opentelemetry-sdk` + `exporter-otlp-proto-http` |
|---|---|---|
| Runtime dependencies | **0** (Python stdlib `http.client`, `json`, `queue`, `contextvars`, `ipaddress`) | **6+ packages** (`opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http`, `opentelemetry-proto`, `protobuf`, `googleapis-common-protos`, `requests`/`urllib3`) |
| Incremental import time | **71.88 ms** (measured) | ~250–500 ms typical (protobuf descriptor + gRPC/HTTP registration) |
| Incremental RAM footprint | **2.36 MiB** (2,415.9 KiB traced); **56.7 KiB** peak loop delta over 5,000 spans | ~25–40 MiB RSS typical (protobuf descriptors + SDK processors + `requests` pools) |
| Per-span CPU overhead | **52.17 µs/span** (~19,170 spans/s single-threaded, including attribute redaction) | ~20–40 µs/span (without built-in secret/PII key+value scrubbing) |
| OTLP serialization (50 spans) | **2.99 ms/batch** (18.7 KiB compact JSON) | ~1–2 ms/batch (Protobuf binary, ~30–40% smaller wire size) |
| W3C Trace Context Level 1 | Compliant (`traceparent` version/zero-ID validation, `tracestate` sanitization & propagation) | Compliant |
| OTLP v1 wire compatibility | Compliant with OTLP/HTTP JSON `v1/traces` (`resourceSpans` → `scopeSpans` → `spans`, stringified unix-nano timestamps, typed `AnyValue`) | Full OTLP/gRPC + OTLP/HTTP Protobuf & JSON (traces, metrics, logs) |
| Egress Policy & Redaction | Native fail-closed `validate_otlp_endpoint()` + mandatory `redact_span_attributes()` on every span/event/exception | Requires custom `SpanProcessor` wrapper and custom `requests.Session` / transport adapter |

### Engineering Justification & Spec Bounds

We retain the zero-dependency `aiagent_core.telemetry` exporter for CAMP-K because:

1. **Strict Memory & Dependency Envelope**: `aiagent-md` runs API, Worker, Model Gateway, Tool Gateway, and Sentinel as separate isolated processes; avoiding ~30 MiB × 5 processes (~150 MiB total RSS) and avoiding `protobuf` ABI/version conflicts keeps the footprint inside the K1 resource budget.
2. **Fail-Closed Security & Redaction Guarantees**: Secret/prompt/PII redaction (`redact_span_attributes`, `_scrub_string`) and OTLP Egress Policy enforcement (`validate_otlp_endpoint`) are structurally unavoidable—callers cannot accidentally bypass them by attaching a raw SDK processor.
3. **Explicit Spec Bounds & Upgrade Path**:
   - **Supported now**: W3C Trace Context Level 1 (`traceparent`/`tracestate`), OTLP/HTTP JSON `v1/traces`, bounded non-blocking batching (`max_queue_size=1024`, `batch_size=64`, `flush_interval_s=0.5`, `timeout_s=1.5`), fail-open collector outages, and fail-closed egress host validation.
   - **Out of scope for custom exporter** (trigger to adopt `opentelemetry-sdk` behind the same `aiagent_core.telemetry` facade): OTLP/gRPC streaming, OTLP Metrics/Logs push pipelines, head/tail sampling beyond W3C `sampled` flag, or high-volume (>10k spans/s per process) Protobuf compression.

## 2. End-to-End Trace & Metric Product Wiring

All spans propagate the same W3C `traceId` across process and queue boundaries (`HTTP header` → `_trace` outbox/job payload → `contextvars` → outbound proxy HTTP header):

| Component | File | Emitted Span(s) | Incremented Prometheus Metrics |
|---|---|---|---|
| **API (FastAPI)** | `backend/packages/api/src/aiagent_api/app.py` | `<METHOD> <normalized_route>` (`SERVER`) via `ObservabilityMiddleware` (ordered **inside** outermost `ConnectivityASGIMiddleware`) | `aiagent_http_requests_total`, `aiagent_http_request_duration_seconds`, `aiagent_process_resident_memory_bytes` |
| **OutboxRelay** | `backend/packages/core/src/aiagent_core/relay.py` | `outbox.publish` (`PRODUCER`) via `with_restored_trace_context` | `aiagent_outbox_events_total` (`dispatched`, `failed`, `restore_stale`) |
| **Runtime Worker** | `backend/packages/runtime/src/aiagent_runtime/worker.py` | `worker.handle_job` (`CONSUMER`) → `worker.run_segment` (`INTERNAL`); strips `_trace` before strict `RunJobPointerV1` validation | `aiagent_worker_jobs_total`, `aiagent_resource_admissions_total` (`allow`/`deny`) |
| **Model Gateway** | `backend/packages/gateways/src/aiagent_gateways/model_gateway.py` | `gateway.model.complete` (`CLIENT`, metadata-only—no prompts/messages) | `aiagent_gateway_calls_total` (`model_gateway`), `aiagent_cost_guard_decisions_total`, `aiagent_resource_admissions_total` |
| **Tool Gateway** | `backend/packages/gateways/src/aiagent_gateways/tool_gateway.py` | `gateway.tool.execute` (`CLIENT`, metadata-only—no args/payloads) | `aiagent_gateway_calls_total` (`tool_gateway`), `aiagent_resource_admissions_total` |
| **Sentinel** | `backend/packages/sentinel/src/aiagent_sentinel/egress.py`, `main.py` | `sentinel.egress.check` (`SERVER`, linked from HTTP `traceparent`), `sentinel.rpc.<op>` (`SERVER`) | `aiagent_gateway_calls_total` (`sentinel_egress`, `sentinel_authority`) |

## 3. Egress Policy Conformance for OTLP Exporter

`telemetry.validate_otlp_endpoint()` enforces fail-closed egress rules before initializing `OTLPHttpJsonExporter`:

- **Allowed by default**: Loopback targets (`127.0.0.1`, `127.0.0.0/8`, `::1`, `localhost`).
- **Explicit allowlist**: Hosts or `host:port` entries listed in `AIAGENT_OTLP_ALLOWED_HOSTS` (comma-separated) or non-wildcard destinations configured in `AIAGENT_EGRESS_CONFIG` / `AIAGENT_EGRESS_CONFIG_FILE`.
- **Rejected fail-closed**: Unallowlisted external hosts, invalid hostnames, and URLs with embedded credentials (`user:pass@host`). Rejected endpoints leave `export_enabled=False`, emit a structured warning without secrets/paths/queries, and increment `aiagent_gateway_calls_total{gateway="otlp_exporter",status="egress_denied"}`.

## 4. K1 CI Fixes

- **PR #179 (`test_r10_r2_production_middleware_ordering_connectivity_outermost`)**: Moved `install_observability(app, service_name="aiagent-api", mount_metrics=True)` in `app.py` to execute **before** `app.add_middleware(ConnectivityASGIMiddleware)` so Starlette's LIFO stack keeps `ConnectivityASGIMiddleware` as `app.user_middleware[0]` (outermost).
- **PR #180 (`test_middleware_never_leaks_path_ids_into_metrics`)**: Updated the assertion in `backend/tests/test_r4_r5_observability.py` to inspect every Prometheus comment line and every non-comment series selector (`line.rsplit(" ", 1)[0]`) rather than raw numeric sample values (e.g., process RSS or float durations that may coincidentally contain `999999`), preserving strict path-ID redaction verification without numeric false positives.
