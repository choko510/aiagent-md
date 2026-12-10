# Final Acceptance Verdict — X Connector 2.0 (R18 Authentication Lifecycle & Merge Readiness Hotfix)

**Verdict**: `X_CONNECTOR_BLOCKED_INTERNAL_INTEGRATION`

- **Final Code HEAD**: `34a20a587da021a246bdd5809fba9582cd5a64dd`
- **Base `main` (merged)**: `a0250f59` (includes PR #168 `741378e8` + PR #170)
- **Draft PR**: https://github.com/choko510/aiagent-md/pull/172 (`integration/x-connector-v2`)

## Rationale

### Closed in R18 (Authentication Lifecycle, Migration Conflict Resolution, Sentinel Hardening, Independent Review: 100% Accepted)
- **R18-01 (P0) Migration Conflict Resolution (`0063` -> `0067`)**: Merged `origin/main` (`a0250f59`, containing PR #168 migrations `0063..0066`) into `integration/x-connector-v2` without modifying any `main` migrations. Moved X Connector migration cleanly to `0067_r17_x_connector_sentinel_authority.{up,down}.sql` (`APP_SCHEMA_VERSION = 67`), extended `aiagent_sentinel` column-restricted `SELECT` grants on `agent.event_subscriptions` (`generation`, `filter_rules_json`, `purpose`), updated `test_combined_pg.py`, `test_combined_surface.py`, `test_ui_customization_v2_migration_pg.py`, and `test_ui_customization_pg.py`, and verified Fresh Install (`1..67`), Upgrade (`66->67`), and Down/Up roundtrip (`67->66->67`) on real PostgreSQL 15.
- **R18-02 (P1) TwiFork Sentinel Verification**: Updated `TwiForkProvider.verify_session()` (`twifork_adapter.py`) to route `GET https://x.com/i/api/1.1/account/verify_credentials.json` directly through `SentinelHttpxTransport` + `SentinelPermitContext` (with formal Credential Lease, `x-csrf-token`, `is_valid_x_snowflake_id`, and `ctx.is_cancelled()` / `ctx.check_run_fence()`), eliminating unpermitted `x.com` / `abs.twimg.com` fetches.
- **R18-03 (P1) Handoff State Transition & Credential Isolation**: Separated credential acquisition (`store_pending_session_credential` sealing `('pending_verify',)` in `agent.connector_credential_refs` without mutating `agent.connector_connections`) from atomic post-verification promotion (`promote_verified_credential`). Added explicit `phase=verifying` state and `bind_pending_credential` in `PostgresBrowserHandoffBridge`; `finalize_handoff` rejects aborted/expired/non-verifying rows and revokes failed/cancelled rows (`status='revoked'`, `enabled=false`, `revoked_at`). Preserved existing healthy connections on failed/mismatched/cancelled re-login across worker restarts, and enforced `_is_non_pg_double_error` across all bridge methods.
- **R18-04 (P1) twscrape Account ID Verification**: Updated `TwscrapeProvider.verify_session()` and `execute(XCapability.SESSION_VERIFY)` (`twscrape_adapter.py`) to verify real `connected_account_id` via `SentinelHttpxTransport` (`GET https://x.com/i/api/1.1/account/verify_credentials.json` + `_TWS_BEARER_TOKEN` + `is_valid_x_snowflake_id`), never relying on cookie presence alone or fabricating IDs, and propagated `pre_send_validator`/`permit_ctx` into `_XClIdClientContext`. Supports both single-login `x_unofficial_shared` session sharing and direct `twscrape` login with account mismatch rejection.
- **R18-05 (P1) Sentinel Authorization Hardening**: Hardened `aiagent_sentinel/authority.py` (`x_connector_runtime`) to bind exact `credential_ref`, `secret_version`, `provider_id`, `credential_type`, `bound_origin`, `effective_is_write` (`method != "GET"` or write path, never trusting caller `is_write=False` alone), `purpose`, `monitor_subscription` `generation` & `target_provider`, `approval_records.goal_revision`, and isolated `pending_verify` verification strictly for `user_session_verify` under an active unexpired `verifying` handoff.
- **R18-06 (P1) Full Login Completion E2E & CI Wiring**: Added `backend/packages/api/tests/test_x_v2_r18_auth_lifecycle_e2e.py` running against real PostgreSQL 15 with least-privilege roles (`aiagent_sentinel`, `aiagent_api` via `SET LOCAL ROLE`), real `LocalSentinel` (including `verify_connector_control` nonce burn & `EgressDenied` replay rejection), and real `build_x_connector_bundle` covering unconnected -> browser handoff -> encrypted `storage_state` -> `pending_verify` -> Sentinel `verify_session` -> `CONNECTED_READ_ONLY` -> TwiFork search -> `twscrape` shared session -> restart recovery -> disconnect/revoke -> expiry/mismatch/cancellation/re-login preservation. Wired `test_x_v2_r17_product_e2e.py` and `test_x_v2_r18_auth_lifecycle_e2e.py` into `.github/workflows/backend.yml` and `.github/workflows/x-connector-v2-compat.yml`.
- **3-Reviewer Independent Re-Review (Final Code HEAD `34a20a587da021a246bdd5809fba9582cd5a64dd`)**:
  - Handoff Lifecycle Reviewer (`R18-03`): **PASS (0 P0, 0 P1, 0 P2)**
  - Sentinel & Auth Reviewer (`R18-02/04/05`): **PASS (0 P0, 0 P1, 0 P2)**
  - Migration & E2E/CI Reviewer (`R18-01/06`): **PASS (0 P0, 0 P1, 0 P2)**
- **Local Verification on `34a20a587da021a246bdd5809fba9582cd5a64dd`**:
  - **163/163 PASS** on real PostgreSQL 15 (`test_x_v2_*.py`, `test_ui_customization_pg.py`, `test_ui_customization_v2_migration_pg.py`, `test_combined_pg.py`, `test_combined_surface.py`, `test_db_migrations.py`).
  - `ruff format --check` (699 files), `ruff check`, `mypy`, `gen_contracts.py --check`: **PASS (0 issues)**.
  - Rust UI tests (`client-ui-model` 19 tests + `client-view-model` 10 tests): **29/29 PASS**.

### Why `X_CONNECTOR_BLOCKED_INTERNAL_INTEGRATION` (Single Remaining Internal UI Gate)
1. **Rust Client Static Screen Wiring (`client-ui-rs/`)**: `origin/main` (`a0250f59`, including PR #168) is cleanly merged and conflict-free (`mergeable: MERGEABLE`), and backend `canonicalSurface` + `client-ui-model` / `client-view-model` pass all tests. However, `client-ui-rs/` (`client-app-web`) currently exposes generic `/v1/connectors/providers` rather than dedicated `/v1/connectors/x/*` UI screen wiring (explicitly out of scope for the R18 backend/auth hotfix). Once dedicated `/v1/connectors/x/*` screen routes are wired in `client-ui-rs/`, the verdict advances to `X_CONNECTOR_CODE_ACCEPTED_WITH_EXTERNAL_GATES`.

### External Verification Gates (Intentionally Excluded from Offline CI)
1. Formal written authorization from X Corp for unofficial providers (`twifork`, `twscrape`).
2. Live X Human Browser Handoff & cookie refresh against `x.com`.
3. Live Sentinel Forward Proxy egress soak test against `api.x.com` / `x.com`.
4. Live rate-limit, 429 backoff, and upstream GraphQL drift monitoring.
