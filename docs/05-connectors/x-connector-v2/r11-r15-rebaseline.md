# X Connector 2.0 — R11–R15 Rebaseline Audit

- **Starting Verdict**: `X_CONNECTOR_INCOMPLETE`
- **Branch**: `integration/x-connector-v2`
- **Draft PR**: https://github.com/choko510/aiagent-md/pull/172
- **Base HEAD (`main`)**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **R11 Starting HEAD**: `00f6f005fcc1181acc733ab2ed91fbef31770d8c`
- **Open PRs Audited (Untouched)**:
  - `#168` (`integration/rust-mobile-r5-final` -> `main`, HEAD `5d1d5b6e509a7d6e5f3aad34b51d0bad1412a3b3`, migrations `0063`–`0065`)
  - `#169` (`integration/docker-first-selfhosting` -> `main`, HEAD `2cf93109a749af98617a3e654f336300b7f21670`, schema `62`)
  - `#170` (`integration/device-native-exec-fastsh` -> `main`, HEAD `762e95873924e5fce0fe85d079d5c02afc5aead5`, schema `62`)
  - `#171` (`integration/customization-platform-v2` -> `integration/rust-mobile-r5-final`, HEAD `955f565b0e63ba5fd1312ffb77e490ec0995756d`, migration `0066`)

## 1. Confirmed Gaps Across X-P01 to X-P12 (at `00f6f005`)

| ID | Severity | Confirmed Gap at `00f6f005` | Existing `aiagent-md` Target Surface |
| --- | --- | --- | --- |
| **X-P01** | P0 | `app.py:3103-3114` registers only `OfficialXApiV2Provider()` (no `transport_fetch`), omits `TwiForkProvider` and `TwscrapeProvider`, and keeps registry local to `app.py`. | `app.py`, `executors.py`, `x_v2/composition.py` (new shared factory), `XResearchReadonlyAdapter` / `ForwardProxyConnectorTransport` |
| **X-P02** | P0 | `XBrowserHandoffService` returns `https://x.com/i/flow/login` without creating/binding a real `agent.browser_sessions` takeover session or wiring `storage_state_fetcher`. | `agent.browser_sessions`, `browser_session_takeover_*` SQL funcs, `PostgresFencePort`, `_encrypt_browser_storage_state` AAD (`browser-storage-v1`) |
| **X-P03** | P0 | `x_connector_routes.py:36,235` trusts caller-supplied `written_permission_attested: bool`. | `agent.tenant_memberships` (`role_code='admin'`), `agent.connector_manifests` / PostgreSQL-backed `XPermissionAuthority`, admin-only API routes |
| **X-P04** | P0 | `SentinelHttpxTransport` falls back to direct `httpx.AsyncHTTPTransport` and stub `permit_verifier` instead of routing through Sentinel Forward Proxy (`send_via_forward_proxy_raw` + single-use permits). | `aiagent_core.egress_http.send_via_forward_proxy_raw`, `SentinelConnectorPermitIssuer`, `ForwardProxyConnectorTransport`, `AIAGENT_EGRESS_PROXY` |
| **X-P05** | P1 | `XAgentToolDispatcher` (8 `x.*` tools) is not registered in `ConnectorToolExecutor`, `ToolGateway`, or `Agent Runtime` discovery. | `ConnectorToolExecutor` (`list_run_connectors`, `destination_for_tool`, `execute`), `executors.py`, `tool_gateway.py` |
| **X-P06** | P1 | `XDeepResearchPipeline` is not wired into `IntelligenceToolExecutor` (`intelligence_analyze`) or `intelligence_routes.py`. | `IntelligenceToolExecutor`, `aiagent_domain/tools.py`, `aiagent_runtime/agent.py`, `intelligence_routes.py` |
| **X-P07** | P1 | `XAutonomousMonitorService` uses `InMemoryXMonitorStateStore` and `register_x_connector_routes` passes `monitor_list_fn=None`, `monitor_stop_fn=None` (empty list / HTTP 501). | `agent.event_subscriptions`, `agent.event_ingress_receipts`, `agent.event_dispatch_receipts`, `agent.outbox_messages`, `agent.tasks`, `PostgresEventIngestionStore`, `EventWorkerSupervisor` |
| **X-P08** | P1 | `XAccountLifecycleManager` stores records/vault/leases in process dicts and `app.py:3107-3112` falls back to an ephemeral Vault key in production. | `agent.connector_credential_refs` (`credential_type='session_ref'`), `agent.connector_connections`, `PostgresConnectorStore`, `CredentialVaultCrypto.from_env(allow_ephemeral_test_key=(config.profile() == "test"))` |
| **X-P09** | P1 | `XControlledWriteController` uses in-memory `XEffectLedger` and accepts caller-constructed `XWriteApproval` objects. | `agent.tool_intents`, `agent.approval_records`, `agent.tool_attempts`, `agent.side_effect_records`, `decide_approval`, `ToolGateway.reconcile` |
| **X-P10** | P1 | `x_connector_routes.py` returns custom JSON not validated against `aiagent.basic.v1` Declarative UI IR, and `client-ui-rs/` lives on unmerged PR #168. | Declarative UI IR (`aiagent.basic.v1`, `SCHEMA_VERSION=1`), `/v1/connectors/x/ui-ir/*`, and PR #168 compatibility/integration verification |
| **X-P11** | P1 | No full product-boot E2E tests (E2E-01 through E2E-14) through `create_app()` / `ToolGateway` / real PostgreSQL. | New `test_x_v2_r15_product_e2e.py` + `test_x_v2_r13_pg_durability.py` |
| **X-P12** | P2 | PR #172 body, docs, and `docs/05-connectors/x-research.md` claimed completion prior to R11–R15 integration closure. | Sync all `docs/05-connectors/x-connector-v2/*`, `docs/05-connectors/x-research.md`, and PR #172 body at R15 completion |

## 2. Schema & Migration Strategy (Zero Collision with PRs #168 / #171)

Existing `main` schema (`APP_SCHEMA_VERSION = 62`) **already contains** the required tables with `FORCE ROW LEVEL SECURITY` and transactional guarantees:
- Credentials & Connections: `agent.connector_credential_refs` (`session_ref`), `agent.connector_connections`
- Trusted Permissions & Compliance: `agent.connector_manifests` (`tos_approved`, `compliance_expires_at`, `reviewed_by`, `reviewed_at`, `manifest_json`) + `agent.tenant_memberships` (`role_code='admin'`)
- Browser Handoff: `agent.browser_sessions` + `agent.human_takeover_nonces` + `browser_session_takeover_*` SQL functions
- Monitoring & Outbox: `agent.event_subscriptions` (`provider='x'`, `transport='connector_poll'`, `generation`, `cursor_json`), `agent.event_ingress_receipts`, `agent.event_dispatch_receipts`, `agent.outbox_messages`, `agent.tasks`
- Approvals & Effect Ledger: `agent.tool_intents`, `agent.approval_records`, `agent.tool_attempts`, `agent.side_effect_records`, `agent.egress_permits`, `agent.egress_receipts`

By integrating directly into these existing PostgreSQL tables and stores, X Connector 2.0 achieves **full PostgreSQL durability, RLS isolation, and distributed locking** with **zero schema version collisions** against PR #168 (`0063`–`0065`) and PR #171 (`0066`).
