# R0 Baseline Audit — X Connector 2.0 Campaign

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Campaign Branch**: `integration/x-connector-v2`
- **Audit Date**: `2026-12-10`
- **Python Environment Verified**: CPython `3.13.18` (`requires-python = ">=3.12,<3.14"`), `uv 0.13.13`, PostgreSQL available locally.
- **Database Schema Version on `main`**: `APP_SCHEMA_VERSION = 62` (`0062_r9_final_safety_hotfix`).

## 1. Historical Baseline & Spec Alignment

- **PR #81 (`820b191a777c01e6b771f811f5e991becbdd162`, 2026-11-10)** updated `docs/05-connectors/x-research.md` (Rev 0.2, Draft/provisional) to replace the Rev 0.1 Official X API default with TwiFork (`twifork`, import `twikit`) + user Human Browser Handoff + fail-closed written-permission policy (`BLOCKED_POLICY`). No subsequent X/TwiFork/twscrape commits exist on `main`.
- **Code vs. Spec Gap Identified**:
  - `backend/packages/connectors/src/aiagent_connectors/adapters.py` (`XResearchReadonlyAdapter`, `adapter_kind="x_research"`) implements **Official X API v2** (`GET https://api.x.com/2/tweets/search/recent`, `oauth2`) only.
  - Neither `twifork` nor `twscrape` existed in `backend/packages/connectors/pyproject.toml` or `backend/uv.lock`.
  - `backend/packages/event_ingestion/src/aiagent_event_ingestion/adapters.py` already contains `XConnectorPollAdapter` implementing `ConnectorPollPort` for `provider="x"` with an abstract `XReadClient`, but no concrete `XReadClient` was wired to `aiagent_connectors`.
  - `docs/13-event-ingestion/event-driven-agent.md` still references `x_timeline_poll` / `x_filtered_stream` from Rev 0.1.

## 2. Existing Infrastructure Verified for Reuse

| Subsystem | Package / File | Reusable Primitives | Gaps Closed by Campaign |
|---|---|---|---|
| Connector Framework | `aiagent_connectors/{contracts,registry,dispatcher,service,store}.py` | `CredentialType` (`session_ref`), `ComplianceSpec`, `HARD_MAX_PAGES=20`, `HARD_MAX_ITEMS=500`, `HARD_MAX_RESPONSE_BYTES=2_097_152`, `HARD_MAX_DEADLINE_S=60.0`, `ForwardProxyConnectorTransport` | Dual-provider routing (`twifork`, `twscrape`, `official_x_api`), unified `XProviderPort`, capability discovery, capability-level health/circuit breaker, write-approval path |
| Credential Broker & Vault | `aiagent_connectors/credentials.py` | `SecretMaterial` (auto-registers secrets with `aiagent_core.logging.register_secret()`), `CredentialVaultCrypto` (AES-256-GCM AAD-bound), `VaultConnectorCredentialBroker` | Browser Takeover -> `session_ref` handoff bridge, provider-scoped leases, single-flight `ct0` session locking |
| Sentinel Egress | `aiagent_sentinel/{authority,egress}.py` | `EgressConfig`, `Sentinel.authorize` / `verify_and_consume`, `authorize_connector_control` / `verify_connector_control`, `EgressProxy` | Sentinel-bound `httpx.AsyncBaseTransport` & `twscrape` HTTP adapter enforcing host allowlist, permits, redirect validation, byte caps |
| Browser Handoff | `aiagent_browser/{takeover_controller,service,worker,pg_fence}.py` | `ObservationMode.TAKEOVER`, sensitive URL frame masking, `export_storage_state()`, `pg_fence.fetch_storage_state()` | Server-side cookie extraction (`auth_token`, `ct0` only) into Vault `session_ref` without exposing raw cookies |
| Tool Gateway & Runtime | `aiagent_gateways/{tool_gateway,connector_executor}.py`, `aiagent_domain/tools.py`, `aiagent_runtime/agent.py` | `connector_invoke_readonly`, `ConnectorToolExecutor`, Approval + Effect Ledger + Receipt + RunFence + `ExecutorUnknown` | X-specific Agent Tools (`x_search`, `x_get_post`, `x_search_users`, `x_get_user`, `x_get_user_posts`, `x_get_replies`, `x_get_quotes`, `x_get_trends`), controlled write approval/idempotency/reconciliation |
| Intelligence & Research | `aiagent_intelligence/{service,evidence_resolver}.py` | `IntelligenceService`, `SourceRecord`, `CanonicalEvidenceResolver` | X Deep Research pipeline (`x_research.py`), query decomposition, thread/quote linking, author dedup, repost non-inflation, untrusted input quarantine |
| Event Ingestion & Automation | `aiagent_event_ingestion/{contracts,adapters,service}.py`, `aiagent_automation/{watch,watch_runner}.py` | `XConnectorPollAdapter`, `Subscription.generation`, `CursorState`, numeric stable user ID validation, Watch dedup keys | Concrete `XProviderReadClient`, `x_twifork_poll` / `x_twscrape_poll` transports, explicit rejection of `x_filtered_stream` (`UNSUPPORTED_TRANSPORT`), gap recording, revocation-stop coupling |
| API & UI | `aiagent_api/{app,connector_routes,event_routes}.py` | `/v1/connectors/*`, `/v1/browser/sessions/*`, `/v1/approvals/*` | `/v1/connectors/x/*` UI projection & lifecycle routes, Rust-first UI contract compatible with `client-ui-rs` (PR #168) without touching deleted `web/` |

## 3. Open PRs Audited at Campaign Start

- **PR #168** (`integration/rust-mobile-r5-final`, base `main`, HEAD `5d1d5b6e509a7d6e5f3aad34b51d0bad1412a3b3`): Deletes `web/`, introduces `client-ui-rs/`, migrations `0063`–`0065` (`APP_SCHEMA_VERSION = 65`).
- **PR #169** (`integration/docker-first-selfhosting`, base `main`, HEAD `2cf93109a749af98617a3e654f336300b7f21670`): Docker-first deployment, touches `app.py`, `browser/`, `sentinel/`, `tool_gateway.py`, no DB migrations (`62`).
- **PR #170** (`integration/device-native-exec-fastsh`, base `main`, HEAD `762e95873924e5fce0fe85d079d5c02afc5aead5`): Native device exec, touches `domain/tools.py`, `runtime/agent.py`, `device_executor.py`, no DB migrations (`62`).
- **PR #171** (`integration/customization-platform-v2`, base `integration/rust-mobile-r5-final`, HEAD `9c526b89a34b10523b4a36012b5b9d65e938d712`): Customization Platform 2.0, migration `0066` (`APP_SCHEMA_VERSION = 66`).

All new code is placed in Zero-Conflict Green Zones (`aiagent_connectors/x_v2/`, `aiagent_event_ingestion/x_v2_monitor.py`, `aiagent_intelligence/x_research.py`, `aiagent_api/x_connector_routes.py`, `aiagent_gateways/connector_executor.py`) with `APP_SCHEMA_VERSION` preserved at `62`.
