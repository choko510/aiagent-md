# Integration Audit — PR #171 (`integration/customization-platform-v2`)

- **Audit Date:** 2026-12-10
- **R11 Final Code HEAD:** `ba2ebed1fdc82c9ea36c5d0a028d9ce67c309412`
- **Parent Base (`#168` `integration/rust-mobile-r5-final`):** `5d1d5b6e509a7d6e5f3aad34b51d0bad1412a3b3` (merge-base exact match)
- **`origin/main`:** `9bf0036d8b773752c3c511004e8341acfdc53393` (untouched)
- **Parallel PR `#169` (`integration/docker-first-selfhosting`):** `2cf93109a749af98617a3e654f336300b7f21670` (untouched)
- **Parallel PR `#170` (`integration/device-native-exec-fastsh`):** `762e95873924e5fce0fe85d079d5c02afc5aead5` (untouched)

## 1. Migration & Schema Audit
- `APP_SCHEMA_VERSION` remains `66` (`0066_ui_customization_platform_v2.{up,down}.sql`).
- R11 introduced **0 migration changes**: confirmation challenges/tokens and 3-state idempotency records reuse existing `agent.ui_capability_runtime_guard` (`FORCED RLS`).
- Migrations `0001`–`0065` remain **100% untouched** from `#168` base.
- Verified on live PostgreSQL 15 in CI (`integration (py3.12/py3.13, core/e2e)` **PASS**, run `48481602662`).

## 2. Parallel PR `#169` & `#170` Isolated Integration Verification
- **PR `#169` (`integration/docker-first-selfhosting`)**:
  - `Isolated PR #168 + PR #169 Real-Docker Integration`: **PASS** (8m20s, run `48481602770` / job `148935240176`).
  - `Clean Self-hosting Docker Smoke (PG15 + Backend Container + Rust/WASM + Restart Persistence)`: **PASS** (3m31s, run `48481602770` / job `148935251400`).
- **PR `#170` (`integration/device-native-exec-fastsh`)**:
  - `git merge-tree --write-tree HEAD origin/integration/device-native-exec-fastsh`: **CLEAN (0 conflicts)**; zero migration numbering collision (`#170` at Schema 62, `#168` at Schema 65, `#171` at Schema 66).

## 3. Zero-React, Static Contracts & Dependency Invariance
- `static-contracts`: **PASS** (run `48481602657` / job `148930286286`)
- `React-free Guard & Rust WASM Clippy`: **PASS** (run `48481602836` / job `148930287132`)
- `client-ui-rs/Cargo.toml` and `client-ui-rs/Cargo.lock`: **0 changes** from `#168` base.
