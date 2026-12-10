# R8-Final — Product Remediation & UI PR Consolidation Ledger

- **Date (UTC)**: `2026-12-09T01:01:13Z`
- **Code & Test HEAD**: `ee4e534e28ebcce643509c43de35d66aec78c517`
- **Cumulative UI PR**: [#168](https://github.com/choko510/aiagent-md/pull/168) (`Draft / OPEN`, `integration/rust-mobile-r5-final`)
- **Backend Completion PR**: [#162](https://github.com/choko510/aiagent-md/pull/162) (`Draft / OPEN`, untouched @ `d2c8627339c9c9faaf03afc3f953b6da55938b6a`)

## Track Integration Commits
- **Phase 0 (PR Inventory & #149/#158 Byte-Identical Recovery)**: `963d0702`
- **Section 5 (PR #162 Live Integration & Migration 0063–0065 Verification)**: `4bdace04` (local temp integration HEAD `684b177f`, `67/67` PASS)
- **Track F1 (`fix/r8-final-mobile-safety`)**: `d1969dab` -> merged at `dca66314`
- **Track F2 (`fix/r8-final-product-parity`)**: `c6ea621e` -> merged at `db001033`
- **Track F3 (`test/r8-final-executable-acceptance`)**: `7337b0ed` -> merged at `cf9a2581`
- **Round 1 Independent Review & Parity E2E Fixes** (`ee4e534e`)
- **Orchestrator Post-Merge Rust Stability Fix** (`ChatState::remove_message_by_id` index rebuild + idle SSE pagination preservation): `64b90d6a`

## Key Verified Metrics (1:1 Synced with Evidence JSONs)
- **Rust Workspace (12 crates)**: `192 passed, 0 failed` (`+3` loopback-only = `195 passed, 0 failed`), `cargo fmt --all -- --check` PASS, `cargo clippy --workspace --all-targets --locked -- -D warnings` 0 warnings, `wasm32-unknown-unknown` clippy 0 warnings, `aarch64-apple-ios` check PASS, C99 `client_app_ios.h` `-Wall -Wextra -Werror` PASS.
- **F1 Mobile Safety (`r8-final-mobile-scope-isolation.json`, `r8-final-attachment-cleanup.json`)**: All 11 attachment preparation scope-isolation regression scenarios PASS; all 15 iOS & Android temp file cleanup paths hardened & audited; 5 real Android SAF/TOCTOU gaps fixed; iOS Task Control wired to real `POST /v1/tasks/{id}/cancel` + `GET /v1/tasks/{id}` with live PG15 Apple Transport Queue harness `11/11` flows PASS (incl. `parityThreadsNotesWatchesStudio`) (`iosSimulatorUiE2eStatus: PARKED_EXTERNAL`).
- **F2 Product Parity & Desktop Real SSE (`r8-final-product-parity.json`, `r8-final-desktop-sse.json`)**: Web & iOS Thread/Note/Watch + iOS declarative Studio reachability completed (CUI-T18 dynamic guest WASM ban preserved); Desktop `ProductBridge` live PG15 harness `13/13` flows PASS with **`realSseReceived: true`**, `sseEventsReceived: 11` (`7` delta, `1` final, `3` run state, `windowsGuiE2eStatus: PARKED_EXTERNAL`).
- **F3 Web Executable Acceptance**:
  - `r8-final-web-full-e2e.json`: `16/16` fixed manifest flows PASS (`FORMAL_PASS`), `pageErrorCount: 0`.
  - `r8-final-web-large-history.json`: `10,000` PG15 rows, `pagesLoaded: 8` (`50 -> 400` state msgs), `maxDomMessageNodes: 12`, `duplicateMessageCount: 0`, HTTP 503 failure+retry PASS, `frameP95: 17.2 ms`, `longTaskCount: 0` (`PROVISIONAL_PASS`).
  - `r8-final-client-sse-stress.json` (`CLIENT_SSE_TRANSPORT_STRESS`): 50Hz (`54.2 Hz`) & 100Hz (`101.41 Hz`), worst `p95: 17.1 ms`, 100% SHA-256 match, IME preserved (`PROVISIONAL_PASS`).
  - `r8-final-runtime-sse-stress.json` (`END_TO_END_RUNTIME_STREAMING_STRESS`): Full production Worker/Queue/PG15/SSE path across 50Hz (`50.84 Hz`), 100Hz (`101.0 Hz`), burst, and long-text; 5-stage SHA-256 100% match, `frameP95: 16.8–16.9 ms`, IME preserved, zero cross-channel leakage (`PROVISIONAL_PASS`).
  - `r8-final-web-soak.json`: Honest `121.28s` continuous mixed-traffic run (`208` backend-verified ops, `0` failures, `0` page errors, `verdict: PARTIAL`, `formal60mStatus: NOT_RUN` due to ~590s sandbox command timeout).
- **PR #162 Live Integration (`r8-final-backend-integration.json`, `r8-final-migration-verification.json`)**: Merged Schema 65 (`0063`–`0065` UI migrations) verified on live PG15 (`0->65`, `52->65`, `62->65`, `65->62->65`, FORCED RLS, 237 OpenAPI paths with 0 collisions, `67/67` tests PASS). PR `#168` stays strictly at `APP_SCHEMA_VERSION=55`.
