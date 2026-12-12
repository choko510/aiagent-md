# CAMP-K R0 Baseline Snapshot (`R0-01`)

- **Campaign**: `CAMP-K` (Production Foundation, Security & Infrastructure Hardening)
- **Working Branch**: `integration/production-foundation-k1`
- **Current `main` HEAD**: `93d55bbb11f8e5ab97ca509ba9e3a8d66e5cc7ff` (`feat(connectivity): Universal Connectivity & Remote Access (R0-R9) (#177)`)
- **Prior Audit Baseline (`SPEC-AUDIT-01`)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb` (extracted from PR #174 commit `8dacdc11a69049af098524333dccd3bba6a4b715`)
- **Database Schema Version**: `APP_SCHEMA_VERSION = 70` (`APP_MIN_READER = 5`, `APP_MIN_WRITER = 5`, `backend/packages/core/src/aiagent_core/migrate.py:27-29`)
- **Diff Since `64cc9948`**: `660 files changed, 122,657 insertions(+), 11,086 deletions(-)` across 6 merged PRs (`#172`, `#173`, `#175`, `#176`, `#178`, `#177`)

## 1. Upstream Merged PRs Since `64cc9948`

| PR | Title | Merge Commit | Schema Bump | Key Impact on `CAMP-K` |
|---|---|---|---|---|
| `#172` | X Connector 2.0 — Dual Provider Integration | `fbe044d5` | `66 -> 67` (`0067_r17_x_connector_sentinel_authority`) | Adds fail-closed production path for X Connector 2.0 (`x_v2/composition.py`); generic `CONNECTORS_PRODUCTION_DISABLED` stays closed. |
| `#173` | Unified Rust Client & Windows Local Device Agent | `74e1dcbf` | `67 -> 68` (`0068_device_consents_workspace_read_native`) | Consolidates `client-ui-rs/` + `device-client/` into `client/`, drops Tauri. Zero conflict with K1 backend work. |
| `#175` | Kanaria Japanese ASR & Unified Audio Processing | `e362c00b` | `68 -> 69` (`0069_mmi_artifacts_audio_video_formats`) | Upgrades `mmi_availability_decision()` to `OK_ASR_WORKER_ONLY` when isolated ASR worker RPC + key are verified; adds ASR-only JSON `/metrics` (not Prometheus/OTel). |
| `#176` | CI Speedup via Parallelization & Caching | `21793b31` | None | Shards backend integration (`core`, `core-shard-2`, `e2e`) and parallelizes Docker image builds (`.github/ci/docker-first-images.hcl`). |
| `#178` | Periodic & Tagged Multi-Platform Release Workflow | `8bd657c9` | None | Adds `.github/workflows/release.yml`. Zero conflict with `CAMP-K`. |
| `#177` | Universal Connectivity & Remote Access (R0–R9) | `93d55bbb` | `69 -> 70` (`0070_device_gateway_pairing_rls`) | Upgrades `DEVICE_PRODUCTION_DISABLED` to full multi-gate fail-closed activation (`device_gates.py:415-574`); adds 1 new fail-open `AIAGENT_PROFILE='development'` default at `device_gates.py:418` (`SPEC-GAP-0108`). |

## 2. Active CI Workflows on `main` (14 Workflows)

- **Core Backend & Contracts**: `backend.yml`, `agent-runtime-conformance.yml`, `package-isolation.yml`, `spec-audit.yml`, `dev-free-ai-offline.yml`, `marketplace-mkt1.yml`, `x-connector-v2-compat.yml`
- **Docker & Self-Hosting**: `docker-first-ci.yml` (includes `Real Production Compose E2E`, `Docker ASR Product E2E`, `Real Distribution Universal Connectivity Product E2E`)
- **Clients & Releases**: `rust-mobile-client-ci.yml`, `ui-spaces-v8.yml`, `ai06-device-windows.yml`, `release.yml`
- **Governance / Legacy Gates**: `round6-lock-candidate.yml`, `round7-integrated-premerge.yml`

## 3. Open PR #174 Status (Read-Only)

- **PR `#174`**: `docs(audit): SPEC-AUDIT-01 Specification-to-Product Exhaustive Audit & Residual Implementation Discovery` (`audit/spec-to-product-exhaustive` @ `8dacdc11a69049af098524333dccd3bba6a4b715`, `OPEN`, `MERGEABLE`)
- **CI Check Status**: `Specification and contract audits (static only)` / `static-contracts` — **`FAILURE`** (completed `2026-12-10T18:06:21Z`)
- **Policy**: Recorded read-only. `CAMP-K` **MUST NOT** modify, push to, or rebase PR #174.

## 4. Finding Rebaseline & UNCONFIRMED Reconciliation Summary

- **12 Frozen `CAMP-K` Findings** (`finding-rebaseline.json`): **11 `STILL_OPEN`**, **1 `PARTIALLY_FIXED`** (`SPEC-GAP-0115`), **0 `ALREADY_FIXED`**.
- **991 `UNCONFIRMED` Requirements** (`unconfirmed-requirement-inventory.json`): **387** assigned to `CAMP-K` (`371` across core domains `security` [126], `contracts` [95], `qa` [90], `infrastructure` [60] + `16` cross-domain budget/recovery/outbox requirements) and **604** handed off to `CAMP-A`..`CAMP-J`.
