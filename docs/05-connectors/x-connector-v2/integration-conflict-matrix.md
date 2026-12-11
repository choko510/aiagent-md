# R0 Integration Conflict Matrix — Open PRs (#168, #169, #170, #171)

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Campaign Branch**: `integration/x-connector-v2`
- **Audit Date**: `2026-12-10`

## 1. Open PR Inventory (Untouched by This Campaign)

| PR | Branch | Base | HEAD SHA | DB Migrations | `APP_SCHEMA_VERSION` |
|---|---|---|---|---|---|
| #168 | `integration/rust-mobile-r5-final` | `main` | `5d1d5b6e509a7d6e5f3aad34b51d0bad1412a3b3` | `0063`–`0065` | `65` |
| #169 | `integration/docker-first-selfhosting` | `main` | `2cf93109a749af98617a3e654f336300b7f21670` | None | `62` |
| #170 | `integration/device-native-exec-fastsh` | `main` | `762e95873924e5fce0fe85d079d5c02afc5aead5` | None | `62` |
| #171 | `integration/customization-platform-v2` | `integration/rust-mobile-r5-final` | `9c526b89a34b10523b4a36012b5b9d65e938d712` | `0066` | `66` |

## 2. Shared Surface Conflict & Avoidance Plan

| Shared Area | Conflicting PRs | Conflict Risk | Avoidance Strategy in `integration/x-connector-v2` |
|---|---|---|---|
| `APP_SCHEMA_VERSION` & `backend/migrations/` | #168 (`0063`–`0065`), #171 (`0066`) | **CRITICAL** | **Zero DB migrations added**; `APP_SCHEMA_VERSION` remains `62`. Reuse `0035`/`0038`/`0042`/`0045` tables. Reserve `0067+` if dedicated X tables are added post-merge. |
| `web/` (React UI) | #168 (deletes `web/` completely) | **CRITICAL** | **Zero edits to `web/`.** Deliver Rust-first UI contracts (`x_connector_routes.py` JSON APIs + UI IR projection models + JSON schema) ready for `client-ui-rs` post-#168 merge. |
| `backend/packages/api/src/aiagent_api/app.py` | #168, #169, #171 | **HIGH** | Implement all new routes in `x_connector_routes.py`; limit `app.py` edit to a single additive `register_x_connector_routes(...)` call. |
| `backend/packages/browser/` | #169 | **HIGH** | **Zero edits to `browser/`.** Implement server-side handoff bridge in `aiagent_connectors/x_v2/auth_lifecycle.py` consuming existing `fetch_storage_state()` / `export_storage_state()` interfaces. |
| `backend/packages/sentinel/` | #169 | **HIGH** | **Zero edits to `sentinel/`.** Wrap existing `Sentinel` / `ForwardProxyConnectorTransport` / `EgressConfig` from `aiagent_connectors/x_v2/sentinel_transport.py`. |
| `backend/packages/gateways/src/aiagent_gateways/tool_gateway.py` | #169 | **HIGH** | Keep X execution inside `connector_executor.py` (untouched by #168–#171) and additive routing hooks; minimize or avoid `tool_gateway.py` edits. |
| `backend/packages/domain/src/aiagent_domain/tools.py` & `runtime/agent.py` | #170 | **MEDIUM** | Add X tools cleanly at end of registries in isolated additive blocks with zero rewrites of existing tools. |
| `.github/workflows/backend.yml` | #168 | **MEDIUM** | Place all new tests under `backend/packages/connectors/tests/` and `backend/packages/event_ingestion/tests/` (auto-discovered by existing `backend.yml`); add a dedicated new workflow `.github/workflows/x-connector-v2-compat.yml` for R9 upstream maintenance CI. |
| `audit/muse/spec-provenance.json` | #168 | **MEDIUM** | Keep campaign docs in `docs/05-connectors/x-connector-v2/`; avoid gratuitous edits to `spec-provenance.json` unless `x-research.md` is updated (syncing provenance cleanly if edited). |
| **Green Zones (Zero Conflict)** | None | **LOW** | `backend/packages/connectors/**`, `backend/packages/event_ingestion/**`, `backend/packages/intelligence/**`, `backend/packages/automation/**`, `backend/packages/gateways/src/aiagent_gateways/connector_executor.py`, `backend/packages/api/src/aiagent_api/x_connector_routes.py`. |
