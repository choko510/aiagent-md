# Final Acceptance Verdict — X Connector 2.0 (R17 Final Trust Boundary & Distributed State Closure)

**Verdict**: `X_CONNECTOR_BLOCKED_INTERNAL_INTEGRATION`

- **Final Code HEAD**: `52cc8b1db2c568c0106ce082c4b685cb7db2039c`
- **Base `main`**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Draft PR**: https://github.com/choko510/aiagent-md/pull/172 (`integration/x-connector-v2`)
- **PR #168 Verified HEAD (Untouched)**: `33347901218256b3d12ed1569776279206d4287e`

## Rationale

### Closed in R17 (Backend Trust Boundary, Distributed State, E2E, Independent Review, and CI: 100% Accepted)
- **R17-01 (P0) Sentinel Authorization Boundary**: Removed synthetic `owner_user_id="system"` / `workspace_id="default"` bypass in `aiagent_sentinel/authority.py` (`x_connector_runtime`). Bound permit issuance, verification, and consumption to Tenant/Owner/Workspace, real Provider ID (`twifork`, `twscrape`, `official_x_api`), Run/RunFence or formal `event_subscriptions` monitor principal (`workspace_id` + `eligibility_state='ok'` + `revoked_at IS NULL`), `user_session_verify` fixed verify paths + active unexpired hashed `x-handoff-<sha256[:24]>` row, Credential Version, Permission Revision, HTTP Method/Host/Full Path+Query, and approved `approval_records` payload SHA-256 on write. Migration `0063_r17_x_connector_sentinel_authority` (`APP_SCHEMA_VERSION=63`) adds column-limited `aiagent_sentinel` grants (excluding `secret_ciphertext`) and `SECURITY DEFINER` `agent.browser_session_provision_handoff`.
- **R17-02 (P0) Credential Provider & Origin Binding**: Enforced Tenant/Owner/Workspace, Provider ID, Credential Type, Bound Origin, OAuth/Session Scope, Credential Version, and Expiry/Revocation in `pg_credential_store.py`, `auth_lifecycle.py`, and `composition.py`. Official X API OAuth2 resolves via formal Credential Broker; `twifork`/`twscrape` session sharing is strictly restricted to `x_unofficial_shared`; negative tests verify 0 outbound sends for cross-provider tokens, type confusion, origin mismatch, revoked/stale credentials, and invalid references.
- **R17-03 (P1) Live PostgreSQL RunFence Revalidation**: Replaced static `run_lease_epoch == expected_lease_epoch` check with live `PostgresRunFenceAuthority` (`check_run_fence` before every outbound send and before result commit) verifying mid-flight run cancel, lease epoch update, goal revision change, worker restart (`restore_incarnation`), stale run rejection, and permission revocation vs permit race.
- **R17-04 (P1) Persistent Provider Configuration**: Replaced in-process `XProviderRegistry._enabled_by_tenant` with PostgreSQL-backed `PostgresXProviderConfigStore` on `agent.connector_connections`, shared across API, Tool Gateway, Intelligence Executor, Event Worker, and Relay. Verified admin check, CAS 409 conflict, restart recovery, and Tenant RLS isolation.
- **R17-05 (P1) Browser Handoff Auto-Provisioning**: Enabled `POST /v1/connectors/x/handoff/start` without pre-existing `browser_session_id` via formal Browser infrastructure (`agent.browser_session_provision_handoff` -> `agent.browser_session_register`), forbidding raw cookie/password input (`extra="forbid"`), verified across restart, expiry, cancel/abort, replay, and multi-API instances.
- **R17-06 (P1) Strengthened Real-PG15 + Real-Sentinel Product E2E**: Added `test_x_v2_r17_product_e2e.py` and `test_x_v2_r17_trust_boundary_and_state.py` verifying TwiFork chat search, cross-process API toggle -> twscrape Deep Research, Official X API authenticated read, browser handoff start/422/abort, credential revocation stop, live RunFence update send/commit rejection, stopped monitor 0 tasks, and Approval/Effect Ledger/`UNKNOWN` safety.
- **3-Reviewer Independent Review (3 Rounds -> 0 P0 / 0 P1)**:
  - Reviewer A (Sentinel・Credential・認可境界): **PASS (0 P0, 0 P1, 0 P2, 0 P3)**
  - Reviewer B (RunFence・永続化・分散処理): **PASS (0 P0, 0 P1)**
  - Reviewer C (製品到達性・Browser・UI・回帰試験): **PASS (0 P0, 0 P1)**
- **Real PostgreSQL 15.20 & Full Suite**: **127/127 X Connector v2 tests PASS** (0 skipped, including 6/6 in `test_x_v2_r17_trust_boundary_and_state.py`, 1/1 comprehensive E2E in `test_x_v2_r17_product_e2e.py`, 8/8 in `test_x_v2_r13_pg_durability.py`, 10/10 in `test_x_v2_r15_product_e2e.py`), `ruff format --check` (660 files, 0 issues), `ruff check` (0 errors), `mypy` (0 errors).
- **GitHub Actions CI on Final Code HEAD (`52cc8b1d`)**: **11/11 required checks PASS** (`Offline Compatibility, Security & Contract Suite`, `Static checks and change scope`, `static-contracts`, `conformance (b)`, `integration (py3.12, core)`, `integration (py3.12, e2e)`, `integration (py3.13, core)`, `integration (py3.13, e2e)`, `cell-and-compose`, `compose-isolation`, `runtime-faults`; `Gated Live X Canary (Opt-In Only)` intentionally skipped).
- **R17-07 Temporary Local Rust UI Integration Build (PR #168 Latest HEAD)**: Re-verified live `GET /v1/connectors/x/ui-ir/settings` `canonicalSurface` (`10 nodes, 7 actions`) against PR #168 latest HEAD (`33347901218256b3d12ed1569776279206d4287e`) via `cargo test` across `client-ui-model` (19 + 1 live reachability test), `client-view-model` (5), and `client-app-web` (85) = **110/110 PASS**. Temporary worktree removed; PR #168 untouched.

### Why `X_CONNECTOR_BLOCKED_INTERNAL_INTEGRATION` (Single Remaining Internal Gate)
1. **Internal Integration Gate — PR #168 (`client-ui-rs/`) Unmerged on `main`**: Although the backend `canonicalSurface` contract is live-verified against PR #168 latest HEAD (`33347901`), PR #168 remains `OPEN` and its `client-app-web` (`console.rs:675`) currently exposes generic `/v1/connectors/providers` UI rather than hardwired `/v1/connectors/x/*` routes. Native Rust screen wiring inside `client-ui-rs/` cannot be committed in PR #172 without violating the non-interference boundary on PR #168. Once PR #168 merges and the static X Connector screen routes are wired, the verdict advances to `X_CONNECTOR_CODE_ACCEPTED_WITH_EXTERNAL_GATES`.

### External Verification Gates (Intentionally Excluded from Offline CI)
1. Formal written authorization from X Corp for unofficial providers (`twifork`, `twscrape`).
2. Live X Human Browser Handoff & cookie refresh against `x.com`.
3. Live Sentinel Forward Proxy egress soak test against `api.x.com` / `x.com`.
4. Live rate-limit, 429 backoff, and upstream GraphQL drift monitoring.
