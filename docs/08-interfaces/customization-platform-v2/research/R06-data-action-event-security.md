# R06 Research & Audit: Data Binding, Typed Capabilities, Action/Event Engine & Security

- **Campaign**: AI Customization Platform 2.0
- **Branch**: `integration/customization-platform-v2` (base PR #168 HEAD `1bf7e4a6d750230467c01ba49348218b3cf7d34b`)
- **Date**: 2026-12-10
- **Scope**: Backend API / Gateway / Approval / Runtime / `client-runtime` / `client-transport` audit; Authoritative Capability Registry & Contract Schema; Action Engine, Event Engine, and Multi-Tenant/Secret Isolation Security Model.

---

## 1. Executive Summary

This report audits the real backend API surface (`backend/packages/api/src/aiagent_api/`), internal RPC gateways (`backend/packages/gateways/`), transactional command/approval authority (`backend/packages/core/src/aiagent_core/commands.py`), and Rust client runtime (`client-ui-rs/crates/client-runtime/`, `client-transport/`, `client-ui-model/`) to establish an honest, fail-closed foundation for **AI Customization Platform 2.0**.

### Key Audit Findings

1. **Rich Backend Surface, Specific Platform 2.0 Gaps**: `app.py` mounts **70 direct routes + 16 routers** (~260+ HTTP/WS/SSE endpoints) with strong tenant RLS (`db.tx(tenant=s.tenant_id)`), owner predicates, same-origin + CSRF validation, and immutable approval intent hashing (`request_sha256` + `expected_record_version` + `goal_revision`). However, **4 of the 6 required sample extensions hit real backend API gaps**:
   - **Context usage + compaction**: `aiagent_context.compaction.ContextService` and Model Gateway RPCs (`model.context_eligible`, `model.context_compact`) exist internally for `{"runtime"}` callers only; **zero HTTP endpoints** expose context window breakdown or manual compaction to clients.
   - **Cost/usage display**: `GET /v1/tasks/{task_id}/usage` exists per-task, but **no workspace/channel/period rollup endpoint** exists for dashboard or session cost displays.
   - **Message translation**: **No lightweight non-agentic translation/transform endpoint** exists; posting to `/v1/ui/channels/{channel_id}/messages` dispatches a full agent task, and `model.studio_complete` is hardcoded for Studio IR generation.
   - **Extension KV / preferences storage**: `persist_view_pref` is listed in `ALLOWED_CAPABILITIES` (`ui_customization.py:61`), yet **no backend extension KV storage endpoint** exists to persist preferences or canned prompt presets across devices.
2. **Client-Transport Route Drift (`routes.rs` vs `aiagent_api`)**: Auditing `client-ui-rs/crates/client-transport/src/routes.rs` against mounted FastAPI routes uncovered **14 `ROUTE_*` constants with no matching backend route** (e.g., `/v1/auth/login` vs actual `/v1/auth/session`, `/v1/notifications/outbox` vs `/v1/notifications`, `/v1/memory/items` vs `/v1/tasks/{task_id}/memory`, `/v1/mcp/discover` vs `/v1/mcp/providers/discover`) plus **3 prefix-only constants** (notably `ROUTE_APPROVALS = "/v1/approvals"`, which has no list endpoint—only `POST /v1/approvals/{approval_id}/decision`). Platform 2.0 capabilities must bind strictly to verified backend endpoints and never fabricate mock responses.
3. **Strong Client Fencing Primitives Ready to Extend**: `client-runtime` already implements `RuntimeScopeEnvelope` (`session_epoch`, `revocation_epoch`, `principal`, `RuntimeScope`, `TransportIdentityEnvelope` with monotonic non-reused `SessionInstanceId` + `TransportInstanceId` rejecting `A -> B -> A` origin switches) and honest `TransportError::OutcomeUnknown` propagation. However, `mapping.rs:278-288` still hardcodes static `Capabilities` booleans on login, and UI IR v1 (`ui_ir.py`, `client-ui-model/src/types.rs`) only supports 5 primitive `ActionKind` variants with no multi-step action engine, no typed capability registry, and no reactive event bus.

---

## 2. Existing Codebase Audit

### 2.1 Backend HTTP API Inventory (`backend/packages/api/src/aiagent_api/`)

Every authenticated route in `app.py` depends on `scope` (`app.py:680-705`), which resolves either:
- `Authorization: Bearer <token>` -> SHA-256 lookup via `agent.resolve_api_token(%s)` -> `Scope(tenant_id, user_id, workspace_id)`, or
- `aiagent_session` cookie -> SHA-256 lookup via `agent.resolve_web_session(%s)` + `_same_origin_request(request)` + `hmac.compare_digest(x-csrf-token, expected_csrf)` on all mutations (`POST`/`PUT`/`PATCH`/`DELETE`).

| Module | Mount Prefix | Routes | Feature Gate / Default State | Security & Isolation Invariants |
| :--- | :--- | ---: | :--- | :--- |
| `app.py` (core) | `/`, `/v1/*` | 70 | Always mounted | Auth/session, tasks, approvals, memory, context-policy, browser takeover, campaigns, watches, notifications, system status, Rust/WASM static assets |
| `ui_spaces_routes.py` | `/v1/ui` | 29 | Always mounted | Chats, spaces, channels, messages, `studio-reply`, SSE stream, threads, notes, space proposals, activity, artifacts; strict UUID validation & `Idempotency-Key` |
| `ui_customization_routes.py` | `/v1/ui/studio` | 12 | Always mounted (Tier 2 WASM hard-disabled) | Generate (bounded repair loop), space-proposal, approve/install/activate/disable/quarantine/revoke/rollback/export; SHA-256 pin & `revocationEpoch` |
| `model_routes.py` | `/v1/models*`, `/v1/tasks/{id}/usage` | 3 | Always mounted (degrades gracefully if Model Gateway unwired) | Catalog, passive health, owner-scoped task usage (`agent.model_attempts`, `MEASURED`/`ESTIMATED`/`UNKNOWN`) |
| `device_routes.py` | `/v1/devices` | 12 | Routes mounted; real drivers default-OFF (`AIAGENT_DEVICE_REAL_DRIVERS_ENABLED`) | Pairing (`start`/`attach`/`approve`), granular consents, `pause`/`resume`/`emergency-stop`/`revoke`, dispatch history |
| `completion_routes.py` | `/v1/*` | 15 | Always mounted | Feedback learning, goals CRUD + pause/resume/cancel, notification evaluate, Telegram pairing/inbound, managed memory extract/retrieve |
| `multimodal_api.py` | `/v1/multimodal` | 14 | Always mounted | Chunked uploads, artifacts, parser jobs, context/answer/citations, maintenance purge |
| `browser_observe_routes.py` | `/v1/browser/sessions/*` | 6 | Always mounted | Live observation status, subscriptions, tab switch, close, WebSocket frame stream |
| `extraction_routes.py` | `/v1/web-extraction` | 10 | Always mounted | Capabilities, artifacts admit/extract/revoke, extraction jobs |
| `artifact_gen_routes.py` | `/v1/artifacts/generated` | 8 | Always mounted | Capabilities, generate, list, get, preview, download, revise, revoke |
| `intelligence_routes.py` | `/v1/intelligence` | 8 | Always mounted | Status, analyze, analyses, mappings + override, reliability, radar plan |
| `skills.py` | `/v1/skills*`, `/v1/extensions/skills/*` | 19 | Gated by `skill_lifecycle_enabled` | Separate ingest, approval, install, enable, disable, update, rollback, remove, revoke, pin; `Idempotency-Key` + expected revision |
| `development_routes.py` | `/v1/development` | 23 | Always mounted | Projects, cycles, design/demo decisions, preview leases, debug evidence, PR integration, NTLint dry-run (outbound approval blocked) |
| `event_routes.py` | `/v1/events` | 14 | Default-OFF (`AIAGENT_EVENT_INGESTION_ENABLED=1`) | Subscriptions CRUD/enable/pause/resume/rotate-secret/dry-run/deliveries, HMAC-verified webhook ingress |
| `connector_routes.py` | `/v1/connectors` | 13 | Default-OFF (`AIAGENT_CONNECTORS_ENABLED=1`) | Provider catalog, manifest stage/review/activate/publish, enable/disable/revoke, encrypted credential bind, OAuth start/callback, test |
| `change_routes.py` | `/v1/watches` | 4 | Default-OFF (`AIAGENT_CHANGE_INTELLIGENCE_ENABLED=1`, hard-OFF in prod) | `/{watch_id}/changes`, `/preview`, `/evaluate`, `/rebaseline`; `If-Match` CAS + `confirmRebaseline` |
| `marketplace_routes.py` + `mcp_registry.py` | `/v1/marketplace/*`, `/v1/mcp/*` | 20 | Always mounted (MCP adapter gated) | Catalog items, skill staging/jobs, MCP provider discover/register/approve/pin/enable/disable/revoke/upgrade/credentials |

### 2.2 Internal Gateway, Approval & Core Audit

- **Model Gateway (`backend/packages/gateways/src/aiagent_gateways/servers.py`)**:
  - Exposes `model.complete`, `model.context_eligible`, `model.context_compact`, `model.context` strictly to `{"runtime"}`.
  - Exposes `model.catalog`, `model.health`, `model.probe`, `model.embed`, `model.embed_info`, `model.studio_complete`, `memory.semantic.retrieve`, `memory.artifact.put` to `{"api"}` (subset also to `{"runtime", "ops"}`).
  - **Finding**: `model.context_eligible` and `model.context_compact` (backed by `aiagent_context.compaction.ContextService` and `HybridCompactionPipeline`) are already implemented, but `api` is not in their caller allowlist and no HTTP route invokes them.
- **Tool Gateway & Approval Authority (`commands.py:544-607`, `app.py:1211-1222`)**:
  - `commands.decide_approval` executes inside a single tenant-RLS transaction with `SELECT ... FOR UPDATE OF a`, verifying: (1) owner match, (2) `decision_code == 'PENDING'`, (3) `record_version == expected_record_version`, (4) `request_sha256 == cmd.request_sha256`, (5) not expired, (6) `a.goal_revision == task.goal_revision`. It atomically updates `approval_records`, appends `approval.decided`, and enqueues `run.resume` via outbox.
  - `commands.cancel` (`commands.py:417-473`) inspects `agent.tool_intents` for `status_code IN ('SENDING', 'UNKNOWN')`: if any exist, the run transitions to `WAITING_RECONCILIATION` rather than fabricating `CANCELLED`.
  - `app.py:79-95` (`_public_approval_arguments`) redacts sensitive argument keys (`body`, `content`, `message`, `prompt`, `query`, `text`) and runs `redact_secrets` before returning approval metadata.
- **Studio Core (`aiagent_core/ui_customization.py`)**:
  - Current `ALLOWED_CAPABILITIES` has only **5 untyped strings**: `read_channel_summary`, `emit_action_intent`, `persist_view_pref`, `read_workspace_theme`, `read_space_metadata`.
  - `FORBIDDEN_CAPABILITIES` explicitly bans 10 dangerous classes: `shell`, `secret_read`, `raw_html`, `raw_js`, `raw_css`, `wasm_guest`, `network_unbounded`, `auto_approve`, `exec`, `filesystem_write`.
  - UI IR v1 (`aiagent_domain/ui_ir.py:86-100`, `client-ui-model/src/types.rs:276-282`) permits only 5 `ActionKind`s (`LocalSelect`, `LocalToggle`, `ReadProjection`, `SubmitForm`, `ProposeToolIntent`) and explicitly rejects `SPOOFED_ACTION_KINDS` (`ApproveToolIntent`, `RejectToolIntent`, `DisableEmergencyStop`, `EmergencyStop`, `BypassApproval`, `GrantApproval`, `OverrideAuth`) and `FORBIDDEN_AUTHORITY_KEYS` (`tenantId`, `userId`, `ownerUserId`, `workspaceId`, `approved`, `approvalGrant`).

### 2.3 Client Runtime & Transport Audit (`client-runtime`, `client-transport`)

- **Strong Existing Mechanisms**:
  - `client-transport/src/routes.rs:143-270`: Monotonic, process-unique `SessionInstanceId` and `TransportInstanceId` inside `TransportIdentityEnvelope` (`session_instance_id`, `transport_instance_id`, `session_generation`, `canonical_origin`). `verify_match` strictly prevents `A -> B -> A` origin switch contamination.
  - `client-runtime/src/scope.rs:42-135`: `RuntimeScopeEnvelope` fences `session_epoch`, `revocation_epoch`, `principal`, `RuntimeScope(account_id, tenant_id, workspace_id, channel_id, task_id)`, and `transport_identity`.
  - `client-runtime/src/executor.rs`: Exhaustive `execute_effect` and `execute_command` with `is_envelope_stale` checks before dispatch, `RuntimeEvent::OperationOutcomeUnknown` and `ApprovalOutcomeUnknown` on `TransportError::OutcomeUnknown` (no blind retry), and manual `Debug` redaction of credentials/tokens.
  - `client-runtime/src/studio.rs`: Enforces `confirm_reauth == true` on LKG rollback and `expected_artifact_sha256` digest verification on approve/install/activate/revoke.
- **Audited Gaps & Drift**:
  1. **Route Drift in `client-transport/src/routes.rs`**: The following constants in `routes.rs` do **not** match any mounted route in `aiagent_api`:

| `routes.rs` Constant | Declared Path in `routes.rs` | Actual Mounted Backend Path | Severity |
| :--- | :--- | :--- | :--- |
| `ROUTE_AUTH_LOGIN` | `/v1/auth/login` | `POST /v1/auth/session` | High |
| `ROUTE_NOTIFICATIONS_OUTBOX` | `/v1/notifications/outbox` | `GET /v1/notifications` | Medium |
| `ROUTE_NOTIFICATIONS_SEND` | `/v1/notifications/send` | `POST /v1/notifications` + `/v1/notifications/dispatch` | Medium |
| `ROUTE_DEVELOPMENT_NTLINT_CANDIDATES` | `/v1/development/ntlint/candidates` | `/v1/development/projects/{pid}/cycles/{cid}/ntlint/candidates` | Medium |
| `ROUTE_MARKETPLACE_INSTALL_SKILL` | `/v1/marketplace/skills/install` | `POST /v1/marketplace/skills/stage` + `/v1/extensions/skills/releases/{id}/install` | High |
| `ROUTE_SKILLS_STAGE_{GITHUB,CLAWHUB,ZIP}` | `/v1/extensions/skills/stage/*` | `POST /v1/extensions/skills/ingest` & `/ingest-source` | High |
| `ROUTE_SKILLS_INGEST_JOBS` | `/v1/extensions/skills/ingest/jobs` | Not mounted (sync ingest endpoints) | Medium |
| `ROUTE_MCP_DISCOVER` | `/v1/mcp/discover` | `POST /v1/mcp/providers/discover` | Medium |
| `ROUTE_LIVE_SESSIONS` | `/v1/live/sessions` | `/v1/browser/sessions/{id}/live-observation` & `/observations` | Medium |
| `ROUTE_WEB_EXTRACTION_EXTRACT` | `/v1/web-extraction/extract` | `POST /v1/web-extraction/artifacts/{id}/extract` | Medium |
| `ROUTE_CHANGE_SNAPSHOTS` | `/v1/changes/snapshots` | `GET /v1/watches/{watch_id}/changes` | Medium |
| `ROUTE_EVENT_DELIVERIES` | `/v1/events/deliveries` | `GET /v1/events/subscriptions/{sub_id}/deliveries` | Medium |
| `ROUTE_MEMORY_ITEMS` | `/v1/memory/items` | `GET /v1/tasks/{task_id}/memory` | High |
| `ROUTE_APPROVALS` *(prefix-only)* | `/v1/approvals` | Only `POST /v1/approvals/{id}/decision`; list via `/v1/ui/activity?filter=approval` | High |

  2. **Hardcoded Login Capabilities (`mapping.rs:278-288`)**: `make_login_action` sets `can_approve: false`, `can_manage_studio: false`, `can_observe_browser: false`, etc. statically instead of hydrating from `/v1/auth/session` + `/v1/ui/studio/state` + `/v1/step4/capabilities`.
  3. **Post-Response Stale Fencing**: `executor.rs` checks `is_envelope_stale(&envelope)` *before* invoking `ProductClient`, and relies on callers to re-check on emitted `RuntimeEvent`s. Platform 2.0 multi-step actions require **both pre-step and post-step re-verification** inside the Action Engine itself, including `release_digest` and `extension_enabled` checks.

---

## 3. Authoritative Capability Registry Audit

### 3.1 Namespace-by-Namespace Mapping (Real Backend vs. Gaps)

**Rule**: Every capability MUST map to a verified backend endpoint/service or pure local client-shell state. If a backend endpoint does not exist, it is marked **GAP** and MUST return `CAPABILITY_UNAVAILABLE` (or remain unregistered) until the real backend endpoint is implemented—never stubbed with fake success.

| Namespace | Candidate Capability IDs | Status | Real Backend Endpoint / Service | Gap / Required Real Backend Work |
| :--- | :--- | :--- | :--- | :--- |
| **`chat`** | `chat.list`, `chat.messages.list`, `chat.messages.send`, `chat.threads.list`, `chat.threads.create`, `chat.stream.subscribe` | **READY** | `GET/POST /v1/ui/chats`, `GET/POST /v1/ui/channels/{id}/messages`, `GET /v1/ui/channels/{id}/stream`, `GET/POST /v1/ui/channels/{id}/threads`, `GET/POST /v1/ui/threads/{id}/messages` | None for core messaging. |
| **`chat`** *(transform)* | `chat.message.translate` | **GAP** | None (posting a message triggers a full agent run; `model.studio_complete` is Studio-only) | Add `POST /v1/ui/messages/{message_id}/translate` (or `POST /v1/model/translate`) backed by a dedicated non-agentic Model Gateway RPC `model.utility_transform` (no tools, strict token/rate cap, owner-scoped message read). |
| **`context`** | `context.policy.read`, `context.policy.update` | **READY** | `GET/PUT /v1/tasks/{task_id}/context-policy` | Only covers policy flags, not live token occupancy. |
| **`context`** *(usage & compact)* | `context.usage.read`, `context.compact.run` | **GAP** | `GET /v1/tasks/{id}` only returns coarse `budget.{tokenBudget, tokensUsed}`; `model.context_eligible` & `model.context_compact` exist in Model Gateway RPC for `runtime` only (`aiagent_context.compaction.ContextService`) | Add `GET /v1/tasks/{task_id}/context/usage` (and channel-resolved `GET /v1/ui/channels/{channel_id}/context`) + `POST /v1/tasks/{task_id}/context/compact`; allowlist `"api"` on `model.context_eligible` & `model.context_compact` RPCs with tenant/owner verification. |
| **`model`** | `model.catalog.read`, `model.health.read` | **READY** | `GET /v1/models`, `GET /v1/models/health` | None. |
| **`model`** *(channel default)* | `model.selection.update` | **GAP** | Per-message `model` field in `POST /v1/ui/channels/{id}/messages` exists, but no persisted channel default model setting | Either store channel default model in `storage.kv.set` (client/workspace pref) or add `defaultModel` field to `PATCH /v1/ui/channels/{channel_id}`. |
| **`agent`** | `agent.tasks.list`, `agent.task.read`, `agent.task.submit`, `agent.task.steer`, `agent.task.pause`, `agent.task.resume`, `agent.task.cancel`, `agent.events.stream`, `agent.activity.read` | **READY** | `GET/POST /v1/tasks`, `GET /v1/tasks/{id}`, `POST /v1/tasks/{id}/{steer,pause,resume,cancel}`, `GET /v1/tasks/{id}/events/stream`, `GET /v1/ui/activity` | Dedicated `GET /v1/approvals` does not exist; read pending approvals via `GET /v1/ui/activity?filter=approval` or `GET /v1/tasks/{id}`. **Approval decisions are FORBIDDEN as extension capabilities** (host trusted shell only). |
| **`memory`** | `memory.items.list`, `memory.consents.read`, `memory.semantic.status`, `memory.managed.retrieve` | **READY** *(metadata/scoped)* | `GET /v1/tasks/{id}/memory`, `GET /v1/memory/consents`, `GET /v1/memory/semantic/status`, `POST /v1/memory/managed/retrieve` | **Security rule**: Memory plaintext never leaves encrypted artifacts into unapproved extensions; `memory.items.list` exposes metadata/IDs only unless explicitly granted `memory.read.projected` with user consent. |
| **`workspace`** | `workspace.spaces.list`, `workspace.channels.list`, `workspace.notes.list`, `workspace.notes.create`, `workspace.notes.update`, `workspace.artifacts.list`, `workspace.system.status` | **READY** | `GET/POST/PATCH /v1/ui/spaces`, `GET/POST /v1/ui/spaces/{id}/channels`, `GET/POST/PATCH/DELETE /v1/ui/notes`, `GET /v1/ui/artifacts`, `GET /v1/system/status` | None. |
| **`automation`** | `automation.watches.list`, `automation.watches.control`, `automation.campaigns.list`, `automation.campaigns.read`, `automation.changes.read`, `automation.events.list` | **READY** *(feature-gated)* | `GET/POST /v1/watches`, `/v1/watches/{id}/{pause,resume,trigger}`, `GET /v1/campaigns*`, `GET /v1/watches/{id}/changes` (flag-gated), `GET /v1/events/subscriptions` (flag-gated) | Extensions MUST gracefully degrade when `AIAGENT_CHANGE_INTELLIGENCE_ENABLED` or `AIAGENT_EVENT_INGESTION_ENABLED` returns `503`. |
| **`connector`** | `connector.providers.list`, `connector.provider.read`, `connector.provider.test` | **READY** *(feature-gated)* | `GET /v1/connectors/providers`, `GET /v1/connectors/providers/{id}`, `POST .../test` (`AIAGENT_CONNECTORS_ENABLED=1`) | Credential binding & OAuth flows remain host-only (`FORBIDDEN` for Tier 1 extensions). |
| **`device`** | `device.list`, `device.read`, `device.capabilities.read`, `device.dispatches.list` | **READY** *(read-only)* | `GET /v1/devices`, `GET /v1/devices/{id}`, `GET /v1/devices/capabilities`, `GET /v1/devices/{id}/dispatches` | Pairing, consent grant, and emergency stop remain host-trusted-shell-only; extensions may read status only. |
| **`storage`** | `storage.kv.get`, `storage.kv.set`, `storage.kv.delete`, `storage.kv.list` | **GAP** | None on backend (only local client KV / `ui_notes` exists; `persist_view_pref` in `ui_customization.py` has no backend persistence API) | Add extension-namespaced KV endpoints: `GET/PUT/DELETE /v1/ui/extensions/{extension_id}/storage/{key}` and `GET /v1/ui/extensions/{extension_id}/storage` with strict RLS `(tenant_id, owner_user_id, workspace_id, extension_id)`, 64 KiB total quota per extension, secret-pattern rejection, and automatic purge on uninstall/revoke. |
| **`ui`** | `ui.navigation.open`, `ui.composer.insert`, `ui.toast.show`, `ui.dialog.confirm`, `ui.clipboard.copy`, `ui.slot.badge.set`, `ui.theme.tokens.read` | **READY** *(client-local)* | Executed by Rust `client-runtime` / `client-core` host bridge (no new backend route required) | Must enforce protected-shell invariants: cannot hide approval/stop controls, cannot spoof system modals, cannot read clipboard silently. |
| **`usage`** | `usage.task.read` | **READY** | `GET /v1/tasks/{task_id}/usage` (`model_routes.py:252-270`) | Per-task only. |
| **`usage`** *(workspace / channel rollup)* | `usage.summary.read`, `usage.channel.read` | **GAP** | None (`agent.model_attempts` table + catalog rates exist, but no aggregate query endpoint) | Add `GET /v1/usage/summary?window=24h|7d|30d` and `GET /v1/ui/channels/{channel_id}/usage` aggregating `agent.model_attempts` under tenant RLS + owner predicate, returning `currency`, `totalInputTokens`, `totalOutputTokens`, `estimatedCostMicroUsd`, `byModel[]`, `qualityCounts`, `hasUnknownUsage`. |

### 3.2 Sample Extension Feasibility Audit (6 Required Extensions)

| # | Sample Extension | Required Capabilities | Current Backend Readiness | Exact Gaps to Close Before Shipping |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Context Usage + Compaction** | `context.usage.read`, `context.compact.run`, `ui.toast.show` | **BLOCKED (GAP)** | 1) Allowlist `"api"` on `model.context_eligible` & `model.context_compact` RPCs; 2) Add `GET /v1/ui/channels/{channel_id}/context` (or `/v1/tasks/{id}/context/usage`) returning `{usedTokens, windowTokens, utilizationRatio, eligibleForCompaction, lastCompactedAt}`; 3) Add `POST /v1/tasks/{task_id}/context/compact` (idempotent, approval-gated or explicit-confirm write). |
| **2** | **Cost / Usage Display** | `usage.task.read`, `usage.summary.read`, `usage.channel.read`, `model.catalog.read` | **PARTIAL** | Per-task works via `GET /v1/tasks/{id}/usage`; add `GET /v1/usage/summary` and `GET /v1/ui/channels/{id}/usage` for session/workspace cost badges & breakdowns. Must render `UNKNOWN` / `ESTIMATED` quality indicators honestly. |
| **3** | **Message Translation** | `chat.messages.list`, `chat.message.translate`, `storage.kv.get/set` (preferred target language), `ui.clipboard.copy` | **BLOCKED (GAP)** | Add `POST /v1/ui/messages/{message_id}/translate` (inputs: `targetLang`, optional `model`; output: `{translatedText, detectedSourceLang, modelUsed, usage}`) routed through dedicated non-agentic Model Gateway RPC `model.utility_transform` with strict max-input (16 KiB), max-output (2048 tokens), and per-user rate limit. |
| **4** | **Quick / Canned Prompt Action** | `ui.composer.insert`, `chat.messages.send` (optional direct send with confirm), `storage.kv.get/set` (saved templates) | **PARTIAL** | Direct send works via `POST /v1/ui/channels/{id}/messages` (`Idempotency-Key`); `ui.composer.insert` is client-local; add `storage.kv.*` backend endpoints so user templates sync across Desktop/Web/iOS/Android. |
| **5** | **Agent Progress** | `agent.task.read`, `agent.tasks.list`, `agent.events.stream`, `agent.activity.read`, `agent.task.{pause,resume,cancel}` | **READY** | All backend endpoints exist (`app.py`, `ui_spaces_routes.py`). Wire SSE `task.events.stream` + `channel.stream` into the typed Event Bus; ensure `cancel` surfaces `WAITING_RECONCILIATION` honestly. |
| **6** | **Custom Home / Dashboard** | `workspace.spaces.list`, `chat.list`, `agent.activity.read`, `agent.tasks.list`, `automation.watches.list`, `workspace.notes.list`, `usage.summary.read`, `storage.kv.get/set`, `ui.navigation.open` | **PARTIAL** | 7 of 9 capabilities are ready today; add `usage.summary.read` for cost KPI card and `storage.kv.*` for persisting dashboard layout/pinned widgets across devices. |

### 3.3 Exact Capability Contract Schema

Every capability registered in the Platform 2.0 Capability Registry MUST conform to this canonical contract schema (validated identically in Python `aiagent_domain` and native `client-ui-model` / `client-runtime`):

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://aiagent.local/schemas/capability-contract-v2.json",
  "title": "CapabilityContractV2",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "id",
    "version",
    "input_schema",
    "output_schema",
    "mode",
    "resource_scope",
    "required_permission",
    "requires_approval",
    "idempotent",
    "rate_limit",
    "supported_platforms",
    "error_codes",
    "offline_policy"
  ],
  "properties": {
    "id": {
      "type": "string",
      "pattern": "^(chat|context|model|agent|memory|workspace|automation|connector|device|storage|ui|usage)\\.[a-z][a-z0-9_]*(\\.[a-z][a-z0-9_]*){0,2}$",
      "description": "Globally unique namespaced capability identifier (e.g., context.compact.run)."
    },
    "version": {
      "type": "string",
      "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$",
      "description": "SemVer contract version; breaking schema changes increment major."
    },
    "input_schema": {
      "type": "object",
      "description": "Strict JSON Schema (additionalProperties: false) for capability arguments."
    },
    "output_schema": {
      "type": "object",
      "description": "Strict JSON Schema for sanitized capability output returned to data bindings."
    },
    "mode": {
      "type": "string",
      "enum": ["read", "write"]
    },
    "resource_scope": {
      "type": "string",
      "enum": ["client_local", "extension", "channel", "thread", "task", "space", "workspace", "account"],
      "description": "Narrowest isolation boundary enforced by both client runtime and backend RLS."
    },
    "required_permission": {
      "type": "string",
      "pattern": "^[a-z][a-z0-9_.-]{2,63}$",
      "description": "Permission token that must appear in the release's approvedCapabilities list."
    },
    "requires_approval": {
      "type": "string",
      "enum": ["never", "user_confirm", "host_approval_record"],
      "description": "never = silent allowed (read/safe local); user_confirm = trusted shell modal; host_approval_record = backend immutable approval_records flow."
    },
    "idempotent": {
      "type": "boolean",
      "description": "True if safe to retry with the same Idempotency-Key without duplicate side effects."
    },
    "rate_limit": {
      "type": "object",
      "additionalProperties": false,
      "required": ["max_calls", "window_seconds", "burst", "scope"],
      "properties": {
        "max_calls": { "type": "integer", "minimum": 1, "maximum": 10000 },
        "window_seconds": { "type": "integer", "minimum": 1, "maximum": 86400 },
        "burst": { "type": "integer", "minimum": 1, "maximum": 100 },
        "scope": { "type": "string", "enum": ["per_extension", "per_workspace", "per_user"] }
      }
    },
    "supported_platforms": {
      "type": "array",
      "minItems": 1,
      "uniqueItems": true,
      "items": { "type": "string", "enum": ["desktop", "web", "android", "ios"] }
    },
    "error_codes": {
      "type": "array",
      "minItems": 1,
      "uniqueItems": true,
      "items": { "type": "string", "pattern": "^[A-Z][A-Z0-9_]{2,63}$" },
      "description": "Exhaustive machine-readable error codes the capability may return."
    },
    "offline_policy": {
      "type": "string",
      "enum": ["fail_closed", "serve_stale_cache", "local_only", "queue_idempotent_only"],
      "description": "Deterministic behavior when transport is offline. Non-idempotent writes MUST use fail_closed."
    }
  }
}
```

#### Canonical Contract Invariants
- Any capability with `mode == "write"` and `idempotent == false` MUST set `offline_policy = "fail_closed"`.
- Any capability whose backend route is feature-gated MUST include `CAPABILITY_UNAVAILABLE` in `error_codes`.
- All capabilities inherit universal error codes: `PERMISSION_DENIED`, `SCOPE_VIOLATION`, `STALE_SESSION_EPOCH`, `REVOKED_RELEASE`, `RATE_LIMITED`, `APPROVAL_REQUIRED`, `APPROVAL_REJECTED`, `OUTCOME_UNKNOWN`, `INVALID_INPUT`, `OFFLINE_UNAVAILABLE`.

---

## 4. Action Engine Design

### 4.1 Bounded Multi-Step Sequential & Conditional Execution

UI IR v2 replaces ad-hoc single actions with a declarative, bounded **Action Pipeline** (`ActionPlanV2`) executed strictly inside `client-runtime` (never by guest code):

```text
ActionPlanV2 {
  action_id: String,
  trigger: "user_click" | "form_submit" | "event_handler",
  max_steps: 1..=8,           // Hard ceiling: 8 steps per invocation
  max_branch_depth: 0..=2,    // Hard ceiling: 2 nested if/else branches; NO loops/recursion
  timeout_ms: 100..=30_000,   // Total wall-clock budget per pipeline invocation
  steps: Vec<ActionStepV2>    // InvokeCapability | SetLocalState | Branch | EmitLocalEvent | Stop
}
```

- **Explicit Error Handling**: Every `InvokeCapability` step declares an explicit `on_error` policy:
  - `abort` (default): halt pipeline immediately, preserve prior committed step receipts, surface structured error to UI.
  - `fallback_step`: jump to a single bounded recovery step (e.g., `ui.toast.show`), without retrying the failed write.
  - `continue_with_null`: allowed **only** for `mode == "read"` capabilities (e.g., dashboard optional widget); **forbidden** for `mode == "write"`.
- **No Unbounded Loops or Dynamic Capability Names**: `capability_id` MUST be a static string literal in the validated IR (never interpolated from data bindings or user input), so static install-time permission analysis is 100% sound.

### 4.2 Per-Step Re-Verification Fence

Before **every step dispatch** AND before **committing every step result** to local state or chaining to step `N+1`, the Action Engine executes a mandatory 7-point verification gate against the live `RuntimeExecutor` state:

| Check # | Dimension | Failure Action |
| :--- | :--- | :--- |
| 1 | **Capability & Permission** | Verify `capability_id` is in the registry and `contract.required_permission` is in the active release's `approved_capabilities`. Reject with `PERMISSION_DENIED`. |
| 2 | **Resource Scope** | Verify target `channel_id` / `task_id` / `space_id` / `workspace_id` matches the active `RuntimeScopeEnvelope` and `contract.resource_scope`. Reject with `SCOPE_VIOLATION`. |
| 3 | **Release Digest Pinning** | Verify the invoking extension's `artifact_sha256` equals the currently active release digest in `StudioState`. Reject with `RELEASE_DIGEST_MISMATCH`. |
| 4 | **Revocation Epoch** | Verify `envelope.revocation_epoch == active.revocation_epoch` AND extension status is `ACTIVE` (not `DISABLED`, `QUARANTINED`, or `REVOKED`). Reject with `REVOKED_RELEASE`. |
| 5 | **Session & Transport Identity** | Verify `session_epoch`, `SessionInstanceId`, `TransportInstanceId`, `session_generation`, and `canonical_origin` via `TransportIdentityEnvelope::verify_match`. Reject with `STALE_SESSION_EPOCH`. |
| 6 | **Rate Limit & Budget** | Deduct 1 token from the capability's token bucket and verify remaining `step_budget` and `timeout_ms`. Reject with `RATE_LIMITED` or `EXECUTION_BUDGET_EXCEEDED`. |
| 7 | **Offline Policy** | If transport is offline, enforce `contract.offline_policy` (`fail_closed` rejects immediately with `OFFLINE_UNAVAILABLE`). |

### 4.3 Immutable Intent Binding for Approvals

Extensions can **never** approve actions or render spoofed approval buttons. When a step invokes a capability with `requires_approval != "never"`:

1. **Freeze & Hash Intent**: The host computes a canonical SHA-256 intent digest over the exact resolved parameters:
   ```text
   intent_sha256 = SHA256(canonical_json({
     "tenant_id": active.tenant_id,
     "workspace_id": active.workspace_id,
     "extension_id": ext.id,
     "release_digest": ext.artifact_sha256,
     "capability_id": step.capability_id,
     "resource_scope": resolved_scope,
     "arguments": validated_args,
     "goal_revision": active.goal_revision,
     "record_version": active.record_version,
     "nonce": uuid7()
   }))
   ```
2. **Trusted Shell Presentation**: The host pauses the Action Pipeline and displays a non-spoofable, OS/host-rendered approval sheet showing: Extension Name + Release Digest prefix, Capability human summary, Target Scope, and Redacted Argument preview (never trusting extension-supplied labels for security-critical text).
3. **Bound Execution**:
   - For `user_confirm`: user confirmation yields a single-use host `ApprovalToken(intent_sha256, session_epoch, revocation_epoch, expires_at_ms)`. Before dispatch, the engine re-verifies `intent_sha256` matches the frozen step payload and that no epoch changed during the prompt.
   - For `host_approval_record`: the action submits a proposal to the backend, creating a server-side `agent.approval_records` row; only the authenticated owner can settle it via `POST /v1/approvals/{id}/decision` bound to `request_sha256`, `expected_record_version`, and `goal_revision` (`commands.py:544-607`).

### 4.4 Delayed Response Rejection Matrix

Any in-flight async response arriving after a security boundary transition MUST be discarded silently (emitting `RuntimeEvent::StaleDiscarded` for diagnostics, zero state mutation, zero continuation of subsequent pipeline steps):

| Boundary Event | Mutated Fence Counter(s) | In-Flight Request / SSE / Pipeline Disposition |
| :--- | :--- | :--- |
| **Extension Revoke / Quarantine** | `revocation_epoch += 1`; release marked `REVOKED`/`QUARANTINED` | Abort pipeline, cancel extension subscriptions, purge extension KV cache, reject all delayed responses. |
| **Extension Disable** | `extension_activation_gen[ext_id] += 1` | Abort pipeline for that `ext_id`, reject delayed responses carrying prior `extension_activation_gen`. |
| **Workspace Switch** | `session_epoch += 1`, `workspace_id` changes | Cancel all streams (`executor.cancel_all_streams()`), reject all responses from old workspace. |
| **Account Switch / Logout** | `session_epoch += 1`, new `SessionInstanceId` + `TransportInstanceId`, `PurgeSecretStore` | Reject all responses including `A -> B -> A` re-login to the same origin (`TransportIdentityEnvelope::verify_match`). |

### 4.5 Honest `OutcomeUnknown` Handling

When a `write` capability encounters an ambiguous transport failure (HTTP timeout after request dispatch, TCP reset before response headers, `502`/`504` without a deterministic server error body, or `TransportError::OutcomeUnknown`):

1. **Zero Automatic Retry**: The Action Engine **MUST NOT** automatically retry the step (even if `idempotent == true`, automatic retries on unknown state can violate user expectations or mask partial state; for `idempotent == false`, retry is strictly prohibited).
2. **Immediate Pipeline Halt**: All subsequent steps in the `ActionPlanV2` are aborted immediately (`status = HaltedOutcomeUnknown`).
3. **Structured Unknown Receipt**: Emit `ActionOutcome::OutcomeUnknown { action_id, step_id, capability_id, logical_op_id, idempotency_key, reconcile_hint }` to the UI and audit log.
4. **Explicit Reconciliation Path**: The UI displays an honest "Outcome unknown — verify before retrying" state with a read-only reconciliation trigger (e.g., `agent.task.read`, `chat.messages.list`, or `context.usage.read`) matching `executor.rs:1292-1314` and `commands.cancel` (`WAITING_RECONCILIATION`).

---

## 5. Event Engine Design

### 5.1 Event Envelope & Allowed Topics

All client-side reactive data bindings and extension subscriptions run on a typed, host-owned **Event Bus** inside `client-runtime`.

```rust
pub struct BusEventV2 {
    pub event_id: String,               // Monotonic or server SSE id
    pub topic: EventTopic,              // Strictly from allowlisted enum
    pub schema_version: u16,            // Currently 2
    pub payload: serde_json::Value,     // Validated against topic output_schema
    pub scope: RuntimeScope,            // tenant_id, workspace_id, channel_id?, task_id?
    pub causal_id: String,              // Root user/SSE trigger ID for loop tracing
    pub chain_id: String,               // Unique per causal cascade
    pub hop_count: u8,                  // 0 for host/SSE origin; incremented per extension re-emit
    pub origin: EventOrigin,            // Host | ServerSse | Extension { extension_id, release_digest }
    pub session_epoch: u64,
    pub revocation_epoch: u64,
    pub generation: u64,                // Monotonic per-topic/stream generation
    pub emitted_at_ms: u64,
}
```

#### Allowlisted Topics (Deny-by-Default)

| Topic Prefix | Allowed Topics | Source | Coalescible? | Required Read Permission |
| :--- | :--- | :--- | :--- | :--- |
| `chat.*` | `chat.message.created`, `chat.message.final`, `chat.channel.selected`, `chat.composer.changed` | Server SSE / Host | `composer.changed`: Yes | `chat.read` |
| `context.*` | `context.usage.updated`, `context.compaction.completed` | Backend Poll / Action | `usage.updated`: Yes | `context.read` |
| `agent.*` | `agent.task.state_changed`, `agent.run.progress`, `agent.activity.updated` | Server SSE (`/tasks/{id}/events/stream`) | `run.progress`: Yes | `agent.read` |
| `usage.*` | `usage.summary.updated`, `usage.task.updated` | Backend Poll / Action | Yes | `usage.read` |
| `workspace.*` | `workspace.spaces.updated`, `workspace.notes.updated`, `workspace.theme.changed` | Host / Sync | Yes | `workspace.read` / `ui.theme.read` |
| `ui.*` | `ui.slot.visibility_changed`, `ui.viewport.changed`, `ui.connectivity.changed` | Host | Yes | *(always allowed)* |
| `extension.local.*` | `extension.local.<ext_id>.<event_name>` | Extension (`EmitLocalEvent`) | Configurable | Scoped strictly to owning `ext_id` |

**Strictly Forbidden Topics**: Auth/session tokens, CSRF rotation, raw HTTP headers, credential/OAuth events, raw memory plaintext, raw `approval_records` private arguments, and cross-extension private `extension.local.*` events.

### 5.2 Governance: Caps, Rate Limits, Deduplication, Coalescing, Backpressure & Visibility

| Control | Concrete Limit / Mechanism | Failure / Overflow Behavior |
| :--- | :--- | :--- |
| **Subscription Caps** | Max **16** active subscriptions per extension; max **128** global subscriptions across all extensions. | Reject additional `subscribe` with `SUBSCRIPTION_CAP_EXCEEDED`. |
| **Rate Limits** | Extension-emitted `extension.local.*` events capped at **10 events/sec** (burst 20) per extension; global bus dispatch capped at **60 deliveries/sec** (aligning with `MAX_AGGREGATE_UPDATES_PER_SEC` in `client-ui-model`). | Drop excess extension emits, emit `EVENT_RATE_LIMITED`; repeated violations (>3 windows) auto-quarantine extension. |
| **Deduplication** | Per-subscriber bounded LRU ring buffer (**256 entries**) keyed by `(topic, event_id, generation)`. | Duplicate deliveries dropped O(1) before handler invocation. |
| **Coalescing** | Coalescible state topics (`context.usage.updated`, `agent.run.progress`, `usage.summary.updated`, `ui.viewport.changed`) coalesce within a **100 ms** window (latest-wins per `(topic, scope_key)`). | Intermediate snapshots collapsed; latest state delivered cleanly. |
| **Backpressure** | Bounded per-subscriber mailbox (**32 events**, matching `MAX_GLOBAL_QUEUED_UPDATES`). | For coalescible topics: drop-oldest. For ordered topics (`chat.message.*`, `agent.task.state_changed`): set `needs_resync = true`, pause delivery, trigger snapshot resync (mirroring `SurfaceStreamState` in `client-ui-model`). |
| **Visibility-Aware Suspension** | Host tracks slot/tab/window/app lifecycle (`ForegroundVisible`, `Occluded`, `Backgrounded`). When not visible, non-critical extension subscriptions suspend delivery and drop/coalesce updates; SSE/poll timers throttle or pause. | On return to `ForegroundVisible`, host issues a single fresh snapshot event per subscribed topic with incremented `generation`. |

### 5.3 Static Cycle Detection & Runtime Hop/Chain Budget

To guarantee termination and prevent infinite reactive cascades across extensions:

1. **Static Cycle Detection (Install / Activation Time)**:
   - Each extension manifest declares `subscribes: [EventTopic]` and `emits: [EventTopic]` (plus any write capability that triggers a host topic, via a static `capability -> host_topics` table).
   - At validation and activation time, the host constructs the directed dependency graph $G = (V, E)$ where edges connect `topic -> extension_handler -> emitted_or_induced_topics`.
   - Any cycle detected via Tarjan SCC / DFS fails validation with `EVENT_CYCLE_DETECTED` (rejecting activation before the release becomes `ACTIVE`).
2. **Runtime Hop & Chain Budget (Defense-in-Depth)**:
   - Every host/SSE event starts with `hop_count = 0`, `chain_id = uuid7()`, `chain_events = 1`, `visited_handlers = {}`.
   - Any event or action triggered by an extension handler increments `hop_count += 1` and `chain_events += 1`, and appends `(extension_id, handler_id)` to `visited_handlers`.
   - **Hard runtime limits**:
     - `hop_count > 3` -> **REJECT** (`EVENT_HOP_BUDGET_EXCEEDED`).
     - `chain_events > 16` -> **REJECT** (`EVENT_CHAIN_BUDGET_EXCEEDED`).
     - `(extension_id, handler_id) in visited_handlers` -> **REJECT** (`EVENT_REENTRANT_CYCLE`).
   - Exceeding runtime budgets immediately aborts the cascade, logs a redacted diagnostic, and increments the extension's fault counter (auto-quarantining after 3 faults via `/v1/ui/studio/releases/{id}/quarantine`).

---

## 6. Secret, Tenant, Workspace, Conversation & Memory Isolation

### 6.1 Zero-Leakage Boundary Matrix

| Surface | Threat Vector | Mandatory Enforcement Mechanism |
| :--- | :--- | :--- |
| **1. Data Bindings** | Extension binds to `$.session.token`, `$.memory.raw`, another channel's messages, or another workspace's data. | 1) **Allowlisted Projection Layer**: Data bindings can ONLY reference explicitly declared `output_schema` fields from approved `read` capabilities—never raw DTOs, DB rows, or `RuntimeCredentials`.<br>2) **Identifier & Keyword Denylist**: Preserve `FORBIDDEN_BINDING_KEYWORDS` (`__proto__`, `secret`, `token`, `password`, `apikey`, `cookie`, `credential`, `privatekey`) and `FORBIDDEN_AUTHORITY_KEYS` (`tenantId`, `userId`, `ownerUserId`, `workspaceId`, `approved`, `approvalGrant`).<br>3) **Strict Scope Binding**: Channel/conversation bindings are pinned to `active.channel_id` + `active.workspace_id` + `active.tenant_id`; cross-conversation reads fail closed unless explicitly scoped and user-visible.<br>4) **Memory Plaintext Isolation**: `memory.*` bindings return opaque metadata/projections only; encrypted raw memory artifacts are never decrypted into client extension data models. |
| **2. AI Studio Generation Prompts** | Secret keys, user private conversations, or cross-tenant memory leak into LLM prompts during `/v1/ui/studio/generate` or `/space-proposal`. | 1) **Context Minimization**: `/v1/ui/studio/generate` sends ONLY `_studio_artifact_system_prompt(kind)`, sanitized Capability Registry schemas, theme tokens, and the user's explicit Studio prompt—NEVER conversation history, memory records, connector credentials, env vars, or internal tenant/workspace UUIDs.<br>2) **Pre-Dispatch Secret Scanning**: Run `_SECRET_LIKE_PATTERNS` + `redact_secrets` on `prompt`, `title`, and any opt-in `messages` (in `/space-proposal`); reject prompts containing raw secret patterns (`422 SECRET_PATTERN_FORBIDDEN`) rather than forwarding them to external model providers.<br>3) **Server-Side Isolation**: Keep all Model Gateway calls strictly server-side via authenticated RPC (`model.studio_complete`); clients never receive provider keys. |
| **3. Logs & Telemetry** | Action traces, error messages, or `Debug` formatting expose bearer tokens, cookies, CSRF tokens, observe tickets, or private chat/memory content. | 1) **Dual-Layer Redaction**: Every error/log string passes through `aiagent_core.logging.redact` (Python) and `client_transport::redact_secret_text` (Rust).<br>2) **Structured Redacting `Debug`**: Extend `RuntimeCommand` / `RuntimeCredentials` manual `Debug` pattern to all `ActionPlanV2`, `ActionOutcome`, and `BusEventV2` structs so payload bodies are omitted or length-only in logs.<br>3) **Zero Private Content in Telemetry**: Event bus and action engine metrics record only `{extension_id, release_digest_prefix, capability_id, status_code, latency_ms, error_code}`—never prompt text, message text, or argument values. |
| **4. Exports & Sharing** | Exporting a Studio release (`/v1/ui/studio/releases/{id}/export`) or sharing an extension leaks tenant IDs, workspace IDs, user IDs, conversation snippets, or extension KV data. | 1) **Strict Key & Pattern Stripping**: Extend `_EXPORT_FORBIDDEN_NORMALIZED_KEYS` (`ui_customization.py:121-145`) to forbid `channelid`, `threadid`, `taskid`, `messageid`, `memoryid`, `artifactid`, `email`, `authorization`, `cookie`, `apikey`.<br>2) **Separation of Package vs. State**: Exports contain ONLY the immutable manifest, UI IR, theme tokens, and declared capability contracts—NEVER `storage.kv` data, cached bindings, or runtime receipts.<br>3) **Deterministic Verification**: Re-validate exported JSON with `validate_surface`/`validate_theme` + secret-pattern scan and verify `artifactSha256` before returning the export bundle. |

---

## 7. Concrete Implementation Recommendations (Priority Order)

1. **Fix `client-transport/src/routes.rs` Drift First**: Reconcile the 14 drifted `ROUTE_*` constants with actual mounted FastAPI routes in `aiagent_api` and add a CI contract test that extracts FastAPI routes from `create_app()` and asserts 100% parity with `routes.rs`.
2. **Implement the 4 Missing Backend Endpoints** (unlocking all 6 required sample extensions without mocks):
   - `GET /v1/ui/channels/{channel_id}/context` + `POST /v1/tasks/{task_id}/context/compact` (allowlisting `"api"` on `model.context_eligible` & `model.context_compact` RPCs).
   - `GET /v1/usage/summary` + `GET /v1/ui/channels/{channel_id}/usage` (aggregating `agent.model_attempts` + catalog rates with honest `usageQuality`).
   - `POST /v1/ui/messages/{message_id}/translate` (backed by a new non-agentic `model.utility_transform` RPC with strict token/rate bounds).
   - `GET/PUT/DELETE /v1/ui/extensions/{extension_id}/storage/{key}` (tenant/owner/workspace/extension RLS-scoped KV store, 64 KiB quota, secret-pattern rejection, auto-purge on revoke).
3. **Ship Shared Capability Registry & Contract Validator**: Define `CapabilityContractV2` in `aiagent_domain` (Python) and `client-ui-model` (Rust) with golden JSON test vectors; replace hardcoded `Capabilities` in `client-runtime/src/mapping.rs:278-288` with server-hydrated capability grants.
4. **Build Action Engine & Event Bus in `client-runtime`**: Implement `ActionPlanV2` executor with the 7-point per-step fence, immutable `intent_sha256` approval binding, `OutcomeUnknown` halt/reconcile flow, and the bounded `BusEventV2` event bus with static cycle detection + runtime hop/chain budgets.
