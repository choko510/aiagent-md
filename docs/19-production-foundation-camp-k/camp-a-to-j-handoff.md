# CAMP-K to CAMP-A..CAMP-J Handoff & Residual External Gates (`R15`)

- **Source Campaign**: `CAMP-K` (Production Foundation, Security & Infrastructure Hardening)
- **Audit Baseline**: `SPEC-AUDIT-01` (PR #174 @ `8dacdc11a69049af098524333dccd3bba6a4b715`, read-only — never modified by `CAMP-K`)
- **K1 Branch / Head**: `integration/production-foundation-k1` @ `35b457f96cc95a3e0f4ca107c7d4d3984f657842` (`APP_SCHEMA_VERSION = 70`, all K1 P1/P2 findings remediated)
- **K2 Branch / Head**: `integration/privacy-lifecycle-k2` @ `264d51fc99badf6867713efaedf0fc7dc6fafe72` (`APP_SCHEMA_VERSION = 71`, pending `K2-REV-001`..`K2-REV-005` remediation before Draft PR)

## 1. Out-of-Scope `UNCONFIRMED` Requirement Handoff (`604` Requirements)

Per `unconfirmed-requirement-inventory.json` and `unconfirmed-requirement-closure.json`, all **604** out-of-scope `UNCONFIRMED` requirements from `SPEC-AUDIT-01` are cleanly partitioned by owning campaign (`387` CAMP-K + `604` handoff = `991` total `UNCONFIRMED`):

| Owning Campaign | Handed-Off `UNCONFIRMED` Count | Gated Capabilities in `capability-gate-matrix.json` | Primary Activation Prerequisite |
|---|---:|---|---|
| `CAMP-A` | 91 | *(Core runtime / foundation)* | Foundation & runtime contract verification |
| `CAMP-B` | 57 | `device_control` (`gated_by_contract`) | `device_enabled`, `device_production_gates_met`, `device_gateway_wired` |
| `CAMP-C` | 68 | `memory_autosave` (`intentional_safety_gate`), `memory_semantic` (`gated_by_contract`) | Explicit consent/privacy contract & production Mem0 activation context |
| `CAMP-D` | 104 | `browser_live_observe`, `web_extraction` (`unimplemented_or_pending_campaign`) | Browser isolation closure & web extraction hardening |
| `CAMP-E` | 3 | `connectors_generic` (`unimplemented_or_pending_campaign`) | Generic connector hardening (X Connector 2.0 already `production_ready` via PR #172) |
| `CAMP-F` | 108 | `change_intelligence`, `event_ingestion`, `intelligence`, `watch_auto_dispatch` | Automation, event ingestion, watch runner & intelligence closure |
| `CAMP-G` | 1 | `marketplace`, `mcp_vault` (`unimplemented_or_pending_campaign`) | Marketplace & MCP Vault production closure |
| `CAMP-H` | 79 | `artifact_generation`, `multimodal_general` (`gated_by_contract` / pending) | Isolated parser sandbox / artifact QA closure (Kanaria ASR worker already `production_ready` via PR #175) |
| `CAMP-I` | 79 | *(Unified Rust / mobile / desktop UI)* | Cross-platform UI surface & release verification |
| `CAMP-J` | 14 | *(Development / coding agent workflows)* | Production development sandbox & coding workflow closure |
| **Total** | **604** | **13 pending/gated + 3 intentional safety gates** | **Zero blanket unlocks performed by `CAMP-K`** |

## 2. How Downstream Campaigns Integrate with `CAMP-K` Foundations

1. **Capability Activation (`aiagent_core.capability_gate`)**: Downstream campaigns MUST register or satisfy their `ActivationContract` gates via `evaluate_capability()` rather than removing `*_PRODUCTION_DISABLED` checks or defaulting `AIAGENT_PROFILE` to `development`.
2. **Schema Train**: After K2 merges (`0071_camp_k2_privacy_lifecycle`, `APP_SCHEMA_VERSION = 71`), the next available contiguous migration number is **`0072`**. Historical migrations `0001..0071` are immutable.
3. **Privacy Lifecycle Integration**: Any new personal-data-bearing table added by `CAMP-A`..`CAMP-J` MUST:
   - Enable `ENABLE` + `FORCE ROW LEVEL SECURITY` on `aiagent.tenant_id`,
   - Register a `PrivacyStoreDescriptor` in `aiagent_core.privacy.PRIVACY_DATA_INVENTORY`, and
   - Wire DSAR export, two-step erasure, legal-hold respect, and retention GC support.
4. **Resource Governor & Observability**: Long-running workers and heavy executors should acquire leases via `ResourceGovernor.lease()` and propagate W3C `traceparent` headers via `aiagent_core.telemetry`.

## 3. Explicit External Gates Remaining `PARKED_EXTERNAL`

The following gates depend on external infrastructure, CI runners, cloud storage, or legal/security sign-off outside local repository execution and are explicitly tracked as `PARKED_EXTERNAL`:

| Gate ID | Related Finding(s) | Status | Description |
|---|---|---|---|
| `EXT-OTEL-01` | `SPEC-GAP-0007` | `PARKED_EXTERNAL` | Live OTLP ingestion verification against a production OpenTelemetry Collector / Tempo / Jaeger backend. |
| `EXT-PROM-01` | `SPEC-GAP-0104` | `PARKED_EXTERNAL` | Live Prometheus scrape target configuration, Grafana dashboards, and alert rule firing in production cluster. |
| `EXT-PITR-01` | `SPEC-GAP-0110` | `PARKED_EXTERNAL` | Continuous PostgreSQL WAL archiving (`archive_mode`/`archive_command`) and off-host encrypted object-storage PITR target provisioning. |
| `EXT-OPS-01` | `SPEC-GAP-0111` | `PARKED_EXTERNAL` | Real multi-provider API key provisioning and full Docker Compose production E2E verification on GitHub Actions runners. |
| `EXT-GC-01` | `SPEC-GAP-0105` | `PARKED_EXTERNAL` | Scheduled production orchestration (K8s CronJob / systemd timer) for periodic `/v1/privacy/retention-gc/run` execution and external legal-counsel sign-off on default retention durations. |
| `EXT-CI-01` | All K1/K2 | `PARKED_EXTERNAL` | Remote GitHub Actions CI green status on pushed K1 and K2 Draft PRs (after K2 remediates `K2-REV-001`..`K2-REV-005`) and multi-node soak / pen-test sign-off. |
