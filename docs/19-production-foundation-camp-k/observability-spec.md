# CAMP-K Phase K1 Observability Specification (`SPEC-GAP-0007`)

- **Module**: `backend/packages/core/src/aiagent_core/telemetry.py`
- **Commit**: `5519402ae81481ad3f2370a2a628a07ad8a7357c` (`feat(observability): add OpenTelemetry W3C tracing and Prometheus /metrics exposition`)
- **Integration Points**:
  - FastAPI ASGI app: `backend/packages/api/src/aiagent_api/app.py:3502-3504` (`install_observability(app, service_name="aiagent-api", mount_metrics=True)`)
  - Background worker: `backend/packages/runtime/src/aiagent_runtime/worker.py:955-956` (`configure_telemetry(service_name="aiagent-worker")`)
  - Outbox relay: `backend/packages/core/src/aiagent_core/relay.py:98,107-110` (`with_restored_trace_context(m.payload, "outbox.publish", kind="PRODUCER", ...)`)

## 1. Default-Off OTLP Export & Fail-Open Exporter

- **Zero-collector default**: `configure_telemetry()` leaves OTLP export **disabled** unless **both**:
  1. `AIAGENT_OTEL_ENABLED` is truthy (`1`, `true`, `yes`, `on`; default `"0"`), **and**
  2. `OTEL_EXPORTER_OTLP_ENDPOINT` (or explicit `endpoint` / custom `exporter`) is configured with a valid `http://` or `https://` URL.
- **Service name resolution**: `service_name` argument → `OTEL_SERVICE_NAME` → `AIAGENT_SERVICE_NAME` → `"aiagent"`.
- **Transport**: `OTLPHttpJsonExporter` uses Python stdlib `http.client` (`POST <endpoint>/v1/traces`, `Content-Type: application/json`, default `timeout_s=1.5`). Collector errors or unreachable endpoints increment `export_failures` and return `False` without raising.
- **Non-blocking batching**: `BoundedBatchSpanProcessor` runs a daemon thread (`aiagent-otel-exporter`) backed by a bounded `queue.Queue(maxsize=1024)` (`batch_size=64`, `flush_interval_s=0.5`). `enqueue()` uses `put_nowait()` and drops excess spans into `dropped_spans` rather than blocking request/worker threads.
- **Review Note (`P1-1`)**: `install_observability()` / `create_app()` does not currently invoke `configure_telemetry(service_name="aiagent-api")`, so `AIAGENT_OTEL_ENABLED=1` is not yet activated in the API process unless `configure_telemetry()` is called. See `k1-independent-review.json`.

## 2. W3C Trace Context Propagation

- **Header format**: W3C Trace Context Level 1 (`traceparent: 00-<32-hex-trace-id>-<16-hex-span-id>-<2-hex-flags>`) plus optional `tracestate`.
- **Validation (`parse_traceparent`)**: Rejects version `ff`, all-zero `trace_id` (`0` × 32), and all-zero `span_id` (`0` × 16).
- **HTTP boundary (`ObservabilityMiddleware`)**:
  - Extracts incoming `traceparent`/`tracestate` via `extract_trace_context(scope.get("headers"))`.
  - Starts a `SERVER` span bound to `_CURRENT_SPAN` (`contextvars.ContextVar`).
  - Echoes active `traceparent` (and `tracestate` when present) on `http.response.start` headers.
  - Records normalized `http.route` and `http.response.status_code`; marks span status `ERROR` for `status_code >= 500`.
  - **Review Note (`P2-1`)**: `extract_trace_context()` decodes `tracestate` as `latin-1` (`telemetry.py:273`), whereas `ObservabilityMiddleware` re-encodes it as strict `ascii` (`telemetry.py:993`); non-ASCII `tracestate` bytes must be sanitized before encoding.
- **Async / Outbox / Worker / Gateway boundary**:
  - `attach_trace_context(payload)` / `trace_context_for_payload()` embeds `_trace: {"traceparent": ..., "tracestate": ...}`.
  - `restore_trace_context(payload)` and `with_restored_trace_context(payload, span_name, kind="CONSUMER"|"PRODUCER")` restore the parent context across transactional outbox and worker boundaries.
  - `inject_trace_context(headers)` injects `traceparent` / `tracestate` into outbound gateway HTTP headers.

## 3. Attribute & Exception Redaction

- **Key stripping (`redact_span_attributes`)**: Drops any attribute whose normalized key matches `_FORBIDDEN_ATTR_KEYS` (54 exact keys including `secret`, `api_key`, `token`, `authorization`, `cookie`, `prompt`, `system_prompt`, `user_prompt`, `request_body`, `response_body`, `body`, `payload`, `email`, `phone`, `ssn`, `pii`, `credit_card`) or `_FORBIDDEN_ATTR_SUBSTRINGS` (`secret`, `api_key`, `apikey`, `api-key`, `token`, `password`, `passwd`, `authorization`, `cookie`, `credential`, `private_key`, `prompt`, `email`, `phone`, `ssn`, `credit_card`, `card_number`, `pii`, `.body`, `_body`).
- **Value scrubbing (`_scrub_string`)**: Passes every string attribute, list element (capped at 32 items), status message, and `record_exception()` message through `aiagent_core.logging.redact()` plus regex scrubbers for GitHub tokens (`gh[pousr]_*`), Google API keys (`AIza*`), Slack tokens (`xox[baprs]-*`), and email addresses, then truncates to `MAX_ATTRIBUTE_STRING_LENGTH = 512`.

## 4. Verification Summary

- Verified via `backend/tests/test_r4_r5_observability.py` (13/13 passed): W3C parse/inject/validation, API → Outbox → Relay → Worker → Gateway trace roundtrip, secret/prompt/PII redaction, default-off OTLP, unreachable-collector fail-open, mock OTLP JSON export, and bounded queue overflow drop.
