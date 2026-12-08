# Open PR Conflict Ledger

- **Checked At**: `2026-12-09T00:30:00+09:00`
- **Base `main` SHA**: `9bf0036d8b773752c3c511004e8341acfdc53393` (PR #162 `MERGED` at `2026-12-08T15:12:48Z`)
- **Pagination**: Full paginated query via `gh api --paginate "repos/choko510/aiagent-md/pulls?state=open&per_page=100"` and per-PR `/files?per_page=100`.

## 1. Active Open PR Inventory (8 Open PRs)

| PR | Status | Base | Head | Head SHA | Files | Summary |
| --- | --- | --- | --- | --- | ---: | --- |
| `#149` | Draft | `main` | `docs/cross-platform-generative-ui-research` | `a15492eeb071444b28be976ff65bf2360fa0c8ad` | 4 | Cross-platform generative UI research docs |
| `#158` | Draft | `main` | `docs/ui-v8-reference` | `0ae4f437fd6227cf64e02a0ff91a63fbc3bdb69c` | 2 | Spaces V8 reference docs |
| `#160` | Draft | `main` | `integration/ui-wave0-feasibility` | `7245bedacc332b10d01ba71902835e431fca0e89` | 56 | UI Wave 0 feasibility PoC |
| `#161` | Draft | `integration/ui-wave0-feasibility` | `integration/ui-wave1-ui-engine` | `8368d5f057f8a8e98dfdc55e5529c315de94f84c` | 51 | UI Wave 1 Canonical IR v1 & React/egui scaffold |
| `#164` | Draft | `integration/ui-wave1-ui-engine` | `integration/ui-wave2-product-client` | `9a55647be257c3c0c1ec6e10e6138b51530bd7f4` | 30 | UI Wave 2 product client & migration 0053 |
| `#165` | Draft | `integration/ui-wave2-product-client` | `integration/ui-wave3-customization` | `2bbb90ad6b5b85f95ad4977376c15274700602da` | 26 | UI Wave 3 AI customization studio & migration 0054 |
| `#166` | Draft | `main` | `integration/ui-wave4-cross-platform` | `44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6` | 194 | UI Wave 0–4 cumulative integration (migrations 0053–0055) |
| `#168` | Draft | `integration/ui-wave4-cross-platform` | `integration/rust-mobile-r5-final` | `c7faa7a13d95dbb7a95afcb6c738dd487b47dba0` | 208 | Rust-first / Mobile productization (R0–R5 cumulative) |

*Recently closed/merged PRs checked*: `#162` (MERGED into `main`), `#167`, `#163`, `#159` (closed without merge).

## 2. Protected / Conflicting Paths (Zero-Touch Policy)

None of the 8 Open PRs touch `deploy/`, `backend/packages/sandbox/`, `backend/packages/sentinel/`, `docs/09-security/`, `docs/10-infrastructure/`, `README.md`, `backend/pyproject.toml`, `backend/uv.lock`, `backend/tools/`, `backend/packages/browser/`, `backend/packages/memory/`, or `backend/packages/development/`.

The following paths ARE modified by active Open PRs and are strictly **OFF-LIMITS** during D0–D7:

- `web/`, `client-ui-rs/`, `ui-shared/`, `ui-experiments/`, `contracts/ui/`
- `backend/migrations/` (PR #166 adds 0053–0055; `main` is already at schema 62 — Docker-first adds **0 migrations**)
- `backend/packages/api/` (`app.py`, `ui_spaces_routes.py`, `ui_customization_routes.py`)
- `backend/packages/core/src/aiagent_core/{commands.py,control.py,migrate.py,ui_customization.py}`
- `backend/packages/domain/src/aiagent_domain/ui_ir.py`
- `backend/packages/gateways/src/aiagent_gateways/{model_gateway.py,multimodal_executor.py,providers.py,servers.py}`
- `backend/packages/runtime/src/aiagent_runtime/worker.py`
- `.github/workflows/{backend.yml,ui-spaces-v8.yml,rust-mobile-client-ci.yml}`
- `backend/tests/{test_combined_pg.py,test_combined_surface.py}`

## 3. Semantic & Contract Compatibility Checks

- **DB Schema Version**: Preserved at `62` (`main`). Zero migration additions or renumbering.
- **API / RPC Contracts**: Preserved verbatim. Docker-first adds authenticated TCP hardening and Docker attestation without altering existing wire frame schemas, Grant/Receipt formats, or REST routes.
- **Docker Build Context**: `deploy/docker/Dockerfile` keeps copying `backend/` and remains compatible with future `web/dist` or Rust web-asset mounts via `AIAGENT_WEB_DIST_DIR`.
- **CI Workflows**: New standalone `.github/workflows/docker-first-ci.yml` with unique job names (`docker-first-*`); zero edits to existing workflows.
- **UI Initial Setup Integration (Parked for D8 / post-UI-merge)**: Any future UI onboarding wizard binds to existing `aiagent-ops` JSON contracts (`doctor --json`, `status --json`) and existing `/v1/auth/*` + `/v1/settings/*` endpoints.
