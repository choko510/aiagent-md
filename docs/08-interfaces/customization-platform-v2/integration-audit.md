# Integration Audit — PR #171 (`integration/customization-platform-v2`)

- **Audit Date:** 2026-12-10
- **Final Code HEAD:** `490f304b89fbf853d83b9906978b6fec25274487`
- **Parent Base (`#168` `integration/rust-mobile-r5-final`):** `5d1d5b6e` (merged cleanly at `d72ab722`)
- **`origin/main`:** `9bf0036d8b773752c3c511004e8341acfdc53393` (untouched)
- **Parallel PR `#169` (`integration/docker-first-selfhosting`):** `2cf93109a749af98617a3e654f336300b7f21670` (untouched)
- **Parallel PR `#170` (`integration/device-native-exec-fastsh`):** `7b47830050e02ab66f552c8739541d8a0e9ee782` (untouched)

## 1. Migration & Schema Audit
- `APP_SCHEMA_VERSION` incremented from `65` (`#168`) to `66` (`0066_ui_customization_platform_v2.up.sql` / `.down.sql`).
- Migrations `0001`–`0065` verified **100% untouched** (`git diff origin/integration/rust-mobile-r5-final..HEAD --name-only -- backend/migrations/` returns only `0066_ui_customization_platform_v2.{up,down}.sql`).
- Verified on live PostgreSQL 15 in CI (`integration (py3.12/py3.13, core/e2e)` **PASS**):
  - Sequential `0001`–`0066` up/down roundtrip and role grants (`PASS`)
  - `FORCE ROW LEVEL SECURITY` on all `0066` tables including `agent.ui_capability_runtime_guard` (`PASS`)
  - Concurrent multi-extension installs & `ui_workspace_config_head` CAS mutex (`PASS`)

## 2. Parallel PR `#169` & `#170` Isolated Integration Verification
- **PR `#169` (`integration/docker-first-selfhosting`)**:
  - `Isolated PR #168 + PR #169 Real-Docker Integration`: **PASS** (6m28s, run `48464723075` / job `148873720177`).
  - `Clean Self-hosting Docker Smoke (PG15 + Backend Container + Rust/WASM + Restart Persistence)`: **PASS** (3m31s, run `48464723075` / job `148873720535`).
- **PR `#170` (`integration/device-native-exec-fastsh`)**:
  - `git merge-tree --write-tree HEAD origin/integration/device-native-exec-fastsh`: **CLEAN (0 conflicts)**; zero migration numbering collision (`#170` at Schema 62, `#168` at Schema 65, `#171` at Schema 66).

## 3. Zero-React, Static Contracts & Dependency Invariance
- `static-contracts`: **PASS** (run `48464723082` / job `148873719966`)
- `React-free Guard & Rust WASM Clippy`: **PASS** (run `48464723073` / job `148873719829`)
- `client-ui-rs/Cargo.toml` and `client-ui-rs/Cargo.lock`: **0 changes** from `#168` base.
