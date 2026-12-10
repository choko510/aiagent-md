# Integration Audit — PR #171 (`integration/customization-platform-v2`)

- **Audit Date:** 2026-12-10
- **R12 Final Code HEAD (incl. HF-01 & HF-02):** `d6065efee9465a8c13eb36394b3afa7c078f2c86`
- **Prior R12 Code HEAD:** `06c76980e9c99aae096a7e0725c2b7c8dea69fac`
- **Parent Base (`#168` `integration/rust-mobile-r5-final`):** `5d1d5b6e509a7d6e5f3aad34b51d0bad1412a3b3` (0 unmerged commits)
- **`origin/main`:** `9bf0036d8b773752c3c511004e8341acfdc53393` (untouched)
- **Parallel PR `#169` (`integration/docker-first-selfhosting`):** `2cf93109a749af98617a3e654f336300b7f21670` (untouched)
- **Parallel PR `#170` (`integration/device-native-exec-fastsh`):** `762e95873924e5fce0fe85d079d5c02afc5aead5` (untouched)

## 1. Migration & Schema Audit
- `APP_SCHEMA_VERSION` remains `66` (`0066_ui_customization_platform_v2.{up,down}.sql`).
- R12 and Final Hotfix (HF-01 / HF-02) introduced **0 migration changes**: `ConfirmationPreview`, `authSessionBinding`, stable `operationId` receipts, unresolved-operation retention, lease/generation/fencing metadata, and atomic PG15 `pg_advisory_xact_lock` caps reuse existing `agent.ui_capability_runtime_guard` (`FORCED RLS`).
- Migrations `0001`–`0066` remain **100% untouched**.
- Verified on live PostgreSQL 15 in CI (`integration (py3.12/py3.13, core/e2e)` **PASS**, run `48532252397`).

## 2. Parallel PR `#169` & `#170` Isolated Integration Verification
- **PR `#169` (`integration/docker-first-selfhosting`)**:
  - `Isolated PR #168 + PR #169 Real-Docker Integration`: **PASS** (8m32s, run `48532252306` / job `149102550999`).
  - `Clean Self-hosting Docker Smoke (PG15 + Backend Container + Rust/WASM + Restart Persistence)`: **PASS** (3m11s, run `48532252306` / job `149102550829`).
- **PR `#170` (`integration/device-native-exec-fastsh`)**:
  - `git merge-tree --write-tree HEAD origin/integration/device-native-exec-fastsh`: **CLEAN (0 conflicts)**; zero migration numbering collision (`#170` at Schema 62, `#168` at Schema 65, `#171` at Schema 66).

## 3. Zero-React, Static Contracts & Dependency Invariance
- `static-contracts`: **PASS** (run `48532252185` / job `149102366836`)
- `React-free Guard & Rust WASM Clippy`: **PASS** (run `48532252210` / job `149102455195`)
- `client-ui-rs/Cargo.toml` and `client-ui-rs/Cargo.lock`: **0 changes** from `#168` base.
