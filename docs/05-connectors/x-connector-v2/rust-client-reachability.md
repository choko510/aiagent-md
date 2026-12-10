# Rust-First Client Reachability & Product Wiring (R19-06 / R19-F02 / R19-F03 — CLOSED)

- **Status**: **PASS (`G11_rust_client_static_x_screen_wiring: PASS`)** on Final Code HEAD `1be20d0878c9cddaafc45e386a1fe7760089eb1b` (rebased/merged with `origin/main` `64cc9948cdb4f5ebab8084e2358809a7da663ceb` including PR #168 `client-ui-rs/`).
- **Wired Rust Client Paths**:
  - `client-ui-rs/crates/client-transport/src/routes.rs`: Canonical route constants for `/v1/connectors/x/status`, `/v1/connectors/x/providers/{pid}/toggle`, `/v1/connectors/x/handoff/{start,complete,abort}`, `/v1/connectors/x/disconnect`, `/v1/connectors/x/monitors`, `/v1/connectors/x/monitors/{id}/{pause,resume,stop}`, and `/v1/connectors/providers/official_x_api/oauth/start`.
  - `client-ui-rs/crates/client-app-web/src/workspace_contracts.rs`: Strict request/response builders and parsers with zero raw cookie/password fields.
  - `client-ui-rs/crates/client-app-web/src/workspace/console.rs`: Dedicated X Connector 2.0 section (`id="v8-x-connector-section"`) displaying provider state, verified `@username (account_id)`, `Cred vN`, permission `allowed_hosts`, monitor controls (hydrating backend `status`), Browser Takeover button (`x_handoff_open_takeover`, zero `target="_blank"` external login links), and Official X API OAuth button (`connector_oauth_start`), with full `ws.purge()` tenant cleanup.
  - `client-ui-rs/crates/client-app-web/src/browser_executor.rs`: Dispatches all X Connector actions and wires `x_handoff_open_takeover` -> `POST /v1/browser/sessions/{bsid}/takeover/start` -> `ConsoleSubTab::Browser` + `spawn_browser_observe()`.
- **Verification**:
  - `cargo test -p client-transport -p client-core -p client-app-web`: **216/216 PASS**.
  - `cargo clippy -p client-transport -p client-core -p client-app-web --all-targets -- -D warnings`: **PASS (0 warnings)**.
  - Live compiled Rust client (`x_connector_v2_rust_client_http_roundtrip_contracts`) executed against live FastAPI + PostgreSQL 15 over HTTP/1.1 (`X_LIVE_API_ADDR`): **PASS**.
