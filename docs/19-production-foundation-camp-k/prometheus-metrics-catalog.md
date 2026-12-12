# CAMP-K Phase K1 Prometheus Metrics Catalog (`SPEC-GAP-0104`)

- **Module**: `backend/packages/core/src/aiagent_core/metrics.py`
- **Commit**: `5519402ae81481ad3f2370a2a628a07ad8a7357c` (`feat(observability): add OpenTelemetry W3C tracing and Prometheus /metrics exposition`)
- **Exposition Format**: Prometheus text exposition format `0.0.4` (`text/plain; version=0.0.4; charset=utf-8`), zero third-party dependency, thread-safe (`threading.Lock`).
- **Endpoint**: `GET /metrics` mounted by `install_observability(app, ..., mount_metrics=True)` (`include_in_schema=False`).

## 1. Registered Core Metrics (9 Total)

Registered automatically on `default_registry()` via `register_core_metrics()`:

| # | Metric Name | Type | Labels | Buckets / Allowlists | Convenience Recorder | Runtime Wiring Status |
|---|---|---|---|---|---|---|
| 1 | `aiagent_http_requests_total` | `counter` | `method`, `route`, `status_class` | `method` allowlist (`GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `HEAD`, `OPTIONS`, `OTHER`); `status_class` allowlist (`1xx`–`5xx`, `other`); `route` normalized | `record_http_request()` | Active (`ObservabilityMiddleware`) |
| 2 | `aiagent_http_request_duration_seconds` | `histogram` | `method`, `route` | Buckets `(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)` + `+Inf`; `method` allowlist; `route` normalized | `record_http_request()` | Active (`ObservabilityMiddleware`) |
| 3 | `aiagent_worker_jobs_total` | `counter` | `kind`, `status` | Bounded series (`max_series=1000`) | `record_worker_job()` | Registered (caller wiring pending; see P3-1) |
| 4 | `aiagent_outbox_events_total` | `counter` | `status` | Bounded series (`max_series=1000`); emits `dispatched`, `failed`, `restore_stale` | `record_outbox_event()` | Active (`OutboxRelay.run_once()`) |
| 5 | `aiagent_gateway_calls_total` | `counter` | `gateway`, `status` | Bounded series (`max_series=1000`) | `record_gateway_call()` | Registered (caller wiring pending; see P3-1) |
| 6 | `aiagent_resource_admissions_total` | `counter` | `decision` | Bounded series (`max_series=1000`) | `record_resource_admission()` | Registered (caller wiring pending; see P3-1) |
| 7 | `aiagent_cost_guard_decisions_total` | `counter` | `pricing_source`, `decision` | Bounded series (`max_series=1000`) | `record_cost_guard_decision()` | Registered (caller wiring pending; see P3-1) |
| 8 | `aiagent_privacy_jobs_total` | `counter` | `kind`, `status` | Bounded series (`max_series=1000`) | `record_privacy_job()` | Registered (Phase K2 caller wiring) |
| 9 | `aiagent_process_resident_memory_bytes` | `gauge` | *(none)* | Live callback `read_process_resident_memory_bytes()` (`/proc/self/statm` with `resource.getrusage` fallback) | *(callback gauge)* | Active (live on scrape) |

## 2. Cardinality Bounds & Label Safety

- **Dynamic route normalization (`normalize_route`)**: Strips query/fragment strings, preserves FastAPI template segments (`{run_id}`), and rewrites UUIDs, numeric IDs, ≥16-char hex hashes, opaque prefixed IDs (`^[a-zA-Z]{2,8}_[0-9a-zA-Z_-]{8,}$`), and ≥20-char mixed alphanumeric high-entropy segments to `:id`.
- **Forbidden label keys (`validate_label_key`)**: Rejects at registration and observation time any key in `FORBIDDEN_LABEL_KEYS` (`user_id`, `tenant_id`, `email`, `token`, `secret`, `prompt`, `body`, `password`, `passwd`, `api_key`, `apikey`, `authorization`, `cookie`, `session_id`, `access_token`, `refresh_token`, `client_secret`, `phone`, `ssn`, `ip`, `ip_address`, `payload`) or containing forbidden substrings (`secret`, `password`, `passwd`, `token`, `api_key`, `apikey`, `authorization`, `cookie`, `prompt`, `email`, `ssn`).
- **Value & series caps**:
  - Label values are single-line sanitized and truncated to `MAX_LABEL_VALUE_LENGTH = 128`.
  - Values outside an allowlist fold to `"other"` / `"OTHER"` / `"__overflow__"`.
  - Distinct series per metric are capped at `DEFAULT_MAX_SERIES = 1000`; overflow observations fold into the `"__overflow__"` key.
- **Self-scrape exclusion**: `ObservabilityMiddleware` excludes `metrics_path` (`/metrics`) from HTTP request metrics.

## 3. `/metrics` Authentication Policy (`create_metrics_handler`)

1. If `auth_dependency` is passed to `install_observability()` / `create_metrics_handler()`, FastAPI enforces `Depends(auth_dependency)`.
2. Otherwise, if `AIAGENT_METRICS_TOKEN_FILE` (preferred for secret files) or `AIAGENT_METRICS_TOKEN` is set, callers must present a constant-time (`hmac.compare_digest`) matching `Authorization: Bearer <token>` or `X-Metrics-Token: <token>` header; missing or invalid tokens receive **401 Unauthorized**.
3. Otherwise, when `AIAGENT_PROFILE == "production"`, requests fail closed with **403 Forbidden**.
4. Only in `development` / `test` with no token or auth dependency configured is `/metrics` directly readable.

## 4. Verification Summary

- Verified via `backend/tests/test_r4_r5_observability.py`: Prometheus `0.0.4` formatting for all 9 metrics, route ID normalization, overflow capping, forbidden label rejection, production 403 fail-closed & `AIAGENT_METRICS_TOKEN` / `AIAGENT_METRICS_TOKEN_FILE` 401/200 enforcement, and multi-threaded registry safety.
