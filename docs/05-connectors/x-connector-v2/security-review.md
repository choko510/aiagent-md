# X Connector 2.0 — Independent Security & Acceptance Review Record

**Final Code HEAD**: `b3e4e352a888a8dcc8577d905318f4ee081fdc09`  
**Final Review Verdict**: **ACCEPTED** (`0 P0`, `0 P1`, `0 P2` open)

## Round 1 — R1–R4 Independent Security Review & Remediation

All **2 P0**, **7 P1**, and **6 P2** findings identified in Round 1 were remediated and independently verified fixed:

| ID | Severity | Component | Finding | Remediation & Verification |
| --- | --- | --- | --- | --- |
| R1-P0-1 | P0 | `twscrape_adapter.py` | Un-Sentineled `CurlClient` egress branch when proxy configured | Removed `CurlClient`; routed `sentinel_forward_proxy_url` via `httpx.AsyncHTTPTransport(proxy=...)` wrapped by `SentinelHttpxTransport`. |
| R1-P0-2 | P0 | `twscrape_adapter.py` | Cloudflare `XClIdParseError` and `AbortReqError` 401/403/429 could trigger failover | Mapped challenge/Cloudflare to `CHALLENGE_OR_CAPTCHA` and 401/403/429 to `NEEDS_REAUTH`/`FORBIDDEN`/`RATE_LIMITED` (all in `NO_FALLBACK_ERROR_CODES`). |
| R1-P1-1 | P1 | `sentinel_transport.py` | Unbounded `aread()`, missing port/userinfo rejection, redirect close/method preservation | Enforced chunked streaming `aiter_bytes()` byte cap with immediate `aclose()`, rejected non-443 ports and URL userinfo, closed 3xx responses on error, preserved 307/308 methods. |
| R1-P1-2 | P1 | `twscrape_adapter.py` | Potential secret leakage in exception strings / `__repr__` | Added `_sanitize_twscrape_message()`, redacted `SentinelBoundAccount.__repr__()`, called `register_secret()` on `auth_token`/`ct0` in both adapters. |
| R1-P1-3 | P1 | `port.py` | Global `CapabilityCircuitBreaker` allowed cross-tenant DoS; `BUDGET_EXCEEDED` missing from non-fallback set | Keyed circuit breaker by `(tenant_id, provider_id, capability)`; added `BUDGET_EXCEEDED` to `NO_FALLBACK_ERROR_CODES`; added RunFence/cancel checks to `OfficialXApiV2Provider` and `TwiForkProvider.verify_session()`. |
| R1-P1-4 | P1 | `twscrape_adapter.py` | Global `_XCLID_CLIENT_LOCK` contention, username collision, upstream telemetry | Replaced lock with fail-closed `ContextVar`-backed `twscrape.xclid._make_client`, SHA-256 + nonce `make_synthetic_username()`, and no-op monkeypatch for `twscrape.telemetry.{capture,flush}`. |
| R1-P1-5 | P1 | `twifork_adapter.py` | `asyncio.CancelledError` swallowed as `UPSTREAM_ERROR` | Mapped `CancelledError` to `CANCELLED`; mapped generic `TwitterException` 403/429/challenge to non-fallback codes. |
| R1-P1-6 | P1 | `twifork_adapter.py` | Missing attestation checks in `execute_write()` | Enforced `written_permission_attested` and `user_consent_attested` fail-closed. |
| R1-P1-7 | P1 | `auth_lifecycle.py` | Single-flight lock race on `session_mode` switch; `twscrape` peer write flag | Added lock re-acquisition loop on `session_mode` switch; kept `twscrape` peer strictly `CONNECTED_READ_ONLY` (`write_enabled=False`). |

## Round 2 — R5–R10 Final Independent Acceptance Review & Remediation

Round 2 audited all R5–R10 files (`agent_tools.py`, `x_research.py`, `x_v2_monitor.py`, `write_controller.py`, `x_connector_routes.py`, `app.py`, `maintenance.py`, `.github/workflows/x-connector-v2-compat.yml`) and identified **1 P0**, **1 P1**, and **2 P2** findings, all remediated in commit `3aa74e21af1a1335cb9bbbf75d3e0fad966d1b67` and independently re-verified **ACCEPTED (`0 P0 / 0 P1 / 0 P2`)**:

| ID | Severity | Component | Finding | Remediation & Verification |
| --- | --- | --- | --- | --- |
| R2-P0-1 | P0 | `x_connector_routes.py`, `app.py` | `/v1/connectors/x/*` routes lacked `scope_dep` authentication and trusted caller-supplied `tenant_id`/`owner_id` | Required `scope_dep=scope` (fail-closed if `None`), injected `Depends(scope_dep)` on all 5 routes, derived authoritative `(tenant_id, owner_id)` from `Scope`, returned HTTP `403` (`TENANT_ISOLATION_VIOLATION`) on mismatch. Regression-tested for 401 & 403 in `test_x_v2_r8_ui_api.py`. |
| R2-P1-1 | P1 | `twifork_adapter.py`, `write_controller.py` | Payload key mismatch (`target_post_id`/`target_user_id`/`attachment_url`) and `UNFOLLOW` calling `follow_user()` | Aligned `TwiForkProvider.execute_write()` with canonical keys + legacy aliases and routed `payload.get("unfollow")` to `client.unfollow_user()`. Verified end-to-end across all 9 write actions in `test_x_v2_r7_writes.py`. |
| R2-P2-1 | P2 | `x_connector_routes.py` | `circuit_breaker.health_map()` omitted `tenant_id` | Passed `tenant_id=auth_tenant`; verified per-tenant isolation in `test_x_v2_r8_ui_api.py`. |
| R2-P2-2 | P2 | `x_v2_monitor.py` | `poll_once()` did not assert `ctx.tenant_id`/`ctx.owner_id` match subscription scope | Added fail-closed `TENANT_ISOLATION_VIOLATION` guard in `poll_once()`; verified in `test_x_v2_r6_monitoring.py`. |
