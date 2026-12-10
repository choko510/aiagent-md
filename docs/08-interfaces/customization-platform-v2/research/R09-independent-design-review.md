# R09 Independent Design Review — Phase 0 (AI Customization Platform 2.0)

- **Reviewer Role**: R09 (Independent Design Reviewer)
- **Campaign**: AI Customization Platform 2.0
- **Repository**: `choko510/aiagent-md` (`/working_dir/c_8c4a41c3318841fd/repo`)
- **Branch / Base**: `integration/customization-platform-v2` @ `1bf7e4a6d750230467c01ba49348218b3cf7d34b` (PR `#168` HEAD)
- **Review Date**: 2026-12-10
- **Scope Audited (15 Phase 0 Documents + Primary Repo Verification)**:
  - `baseline.md`, `campaign.md`, `campaign.json`
  - `architecture.md`, `adr/ADR-044-customization-platform-v2.md`, `threat-model.md`, `compatibility-matrix.md`, `migration-plan.md`, `feature-parity.md`
  - `research/R01-ui-ir-and-oss.md` through `research/R07-studio-marketplace-migration-sync.md`
  - Primary repo verification against `client-ui-rs/Cargo.toml`, `client-ui-rs/crates/client-ui-model/src/types.rs`, `backend/migrations/0064_ui_customization_releases.up.sql`, `backend/migrations/0065_ui_chat_runtime_and_cursor.up.sql`, `backend/packages/core/src/aiagent_core/migrate.py`, and `git diff origin/main..origin/integration/docker-first-selfhosting` (PR `#169`).

---

## 1. Executive Verdict & Finding Summary

| Severity | Count | Gate Impact (`campaign.md` Phase 0 Gate: 0 P0 / 0 P1) |
| --- | ---: | --- |
| **P0 (Blocker)** | **4** | **BLOCKS Phase 1** — wire-breaking schema types, migration `0065` collision, conflicting security/resource budgets, and unaligned capability/approval contracts |
| **P1 (High)** | **11** | **BLOCKS Phase 1** — security edge cases (CSP, Protected Shell, `concat` bypass, revocation tombstones, utility RPCs), missing 4-platform Tier 1 HTML renderer architecture, `0064` backfill/v1-write sync, `routes.rs` drift, and PR `#169` admission/merge hotspots |
| **P2 (Medium/Low)** | **3** | Non-blocking polish (doc tracking of `R08`, WASM size cap, active-extension cap alignment, `POST /patch` CAS contract) |
| **Total** | **18** | **Verdict: NO-GO FOR PHASE 1 UNTIL P0 & P1 ARE REMEDIATED** |

**Overall Assessment**: The individual research reports (`R01`–`R07`) are unusually thorough, grounded in line-level code audits, and architecturally sound on core principles (CUI-T18 fail-closed declarative execution, single-row workspace CAS fencing, whole-config content-addressed LKG, Bisect + bounded `ddmin`, and honest reachability tracking). However, the **synthesis documents** (`architecture.md`, `ADR-044`, `threat-model.md`, `compatibility-matrix.md`, `migration-plan.md`) were not reconciled against `R01`–`R07` or against the live codebase (`client-ui-model`, `0064`/`0065`, PR `#169`), creating **4 P0 blockers** and **11 P1 gaps** that would cause Rust/Python parity drift, v1 regressions, or security holes if Phase 1 started today. All 15 P0/P1 findings are pure specification reconciliations that can be closed cleanly in a single Phase 0-D remediation pass.

---

## 2. P0 Findings (Blockers — Must Resolve Before Phase 1)

### [P0-01] Wire-Type Contradiction on `schemaVersion` (String `"1.0"`/`"2.0"` vs Actual Integer `1`/`2`)
- **Category**: Backward Compatibility (`client-ui-model` UI IR v1)
- **Locations**:
  - `architecture.md` (§2.1, L19): `schemaVersion: "2.0"` alongside v1 `"1.0"`
  - `compatibility-matrix.md` (§3, L30–32): `schemaVersion: "1.0"`, `schemaVersion: "2.0"`
  - *Contradicts*: `client-ui-rs/crates/client-ui-model/src/types.rs` (`L6: pub const SCHEMA_VERSION: i64 = 1;`, `L346/L541: pub schema_version: i64`), `R01` (§1, §4.1), `R02` (§5.1), `R03` (§3.1), `R04` (§4.1), `R05` (§4.1).
- **Risk**: Implementing `architecture.md` / `compatibility-matrix.md` literally will break 100% of existing UI IR v1 surfaces (`INVALID_SCHEMA_VERSION`) and cause Rust (`i64`) vs Python (`str`) deserialization divergence.
- **Concrete Remediation**:
  1. Update `architecture.md` (§2.1) and `compatibility-matrix.md` (§3) to specify **integer** `schemaVersion: 1` (v1) and `schemaVersion: 2` (v2).
  2. Explicitly document that string values (`"1.0"`, `"2.0"`) and unknown integers (`0`, `3`) fail closed with `INVALID_SCHEMA_VERSION`.

### [P0-02] Migration `0065` Collision & Unreconciled `0066` Table Topology (Missing Single-Row Workspace CAS Mutex)
- **Category**: Migration `0001`–`0065` Immutability & TOCTOU/CAS Activation
- **Locations**:
  - `research/R04-compatibility-and-composition.md` (§6.1 L336, §7 L62): proposes **`0065_ui_customization_composition_snapshots.up.sql`** with 3 tables (`ui_customization_workspace_state`, `ui_customization_snapshots`, `ui_customization_release_dependencies`).
  - *Contradicts*: `backend/migrations/0065_ui_chat_runtime_and_cursor.{up,down}.sql` (already exists on `#168` HEAD; `APP_SCHEMA_VERSION = 65` in `migrate.py:27`), `baseline.md` (L14), `campaign.md` (L9), `migration-plan.md` (§1–2), and `R07` (§2.1), which reserve `0066` and define 5 *different* tables (`ui_extension_installations`, `ui_config_snapshots`, `ui_device_sync_state`, `ui_extension_storage`, `ui_extension_marketplace_packages`) **without** a single-row workspace mutex table or dependency-edge table.
- **Risk**:
  1. Creating `0065_*` violates the hard immutability rule for `0001`–`0065` and collides with `#168`.
  2. Omitting `R04`'s single-row workspace mutex table (`ui_customization_workspace_state`) from `0066` leaves `ui_config_snapshots` vulnerable to cold-start phantom-insert races and `40P01` lock-order deadlocks with `0064`'s `ui_customization_installs` / `ui_customization_releases`.
  3. Omitting a normalized dependency table forces full JSONB scans across all releases during `revoke`/`quarantine` cascade-disable.
- **Concrete Remediation**:
  1. Re-number `R04` §6.1 and §7 to `0066_ui_customization_platform_v2.{up,down}.sql` (`APP_SCHEMA_VERSION = 66`).
  2. Unify `migration-plan.md`, `R07`, and `R04` onto one canonical 7-table `0066` schema (all with FORCED RLS + `aiagent_api`/`aiagent_ops` policies matching `0064`):
     - `agent.ui_workspace_config_head` (single-row per-workspace CAS/revocation mutex — **always locked first via `SELECT ... FOR UPDATE`** by every mutating v1/v2 transaction)
     - `agent.ui_extension_installations`
     - `agent.ui_config_snapshots`
     - `agent.ui_release_dependencies` (with reverse lookup index on `(tenant_id, owner_user_id, workspace_id, depends_on_extension_id)`)
     - `agent.ui_device_sync_state`
     - `agent.ui_extension_storage`
     - `agent.ui_extension_marketplace_packages`

### [P0-03] Cross-Document Contradictions on Hard Security & Resource Budgets (Including a v1-Breaking `250` Node Cap & Unbounded Expression Ops)
- **Category**: Backward Compatibility, Security (DoS), & Determinism
- **Locations**: `ADR-044` (§2.3, §2.5), `architecture.md` (§2.1), `threat-model.md` (T-02, T-07, T-08), `compatibility-matrix.md` (CAT-10), `migration-plan.md` (§2.4), `R01` (§4.4, §4.7), `R02` (§1, §5.2), `R03` (§3.3), `R04` (CAT-05, CAT-07, CAT-10), `R05` (§4.3, §5.2), `R06` (§5.2, §5.3), `R07` (§2.1).
- **Verified Discrepancies**:
  | Budget / Invariant | Synthesis Docs (`ADR-044` / `threat-model` / `compat-matrix` / `migration-plan`) | Research Docs (`R01`–`R07`) | Conflict / Hazard |
  | --- | --- | --- | --- |
  | Per-surface template nodes | `250` (`ADR-044`, `compat-matrix`) | `256` (`R01`, v1 `client-ui-model`) | **Breaks valid v1 surfaces with 251–256 nodes!** |
  | Global active nodes | `2000` (`ADR-044`, `compat-matrix`) | `2048` (`R04`), `4096` (`R05`) | 2x mismatch across engines |
  | Expression AST limits | depth `8`, nodes `64`, ops `256`, str `4096` (`ADR-044`, `threat-model`) | depth `4`, nodes `16`, ops `2048`/render, str `8192` (`R01`, `R04`, `R05`) | 2x–8x mismatch; `architecture.md` also adds `arithmetic`/`filter`/`sort`/`aggregate` which `R01` rejects as DoS vectors |
  | Event hop & rate caps | `max_hops = 4`, `20/sec` (`threat-model`) | `max_hops = 2` (`R04`), `max_hops = 3` (`R06`); `128` (`R06`) vs `256` (`R05`) global subs | Inconsistent cycle/flood termination |
  | Extension KV storage quota | `<= 64 KiB` **per key** × 64 keys = `4 MiB`/ext (`migration-plan`, `R07`) | `64 KiB` **total per ext** (`R02`, `R04`, `R06`), `1 MiB`/ext (`R05`) | **64x storage amplification** discrepancy |
  | Theme asset caps | *(not pinned in ADR-044)* | `16` assets / `256 KiB` / `16 MiB` decoded (`R03`) vs `32` assets (`R04`) vs `512 KiB` (`R05`) | Divergent validator rejections |
  | Boot crash threshold -> Safe Mode | `2` failed boots (`threat-model` T-08) | `3` consecutive failures (`R02`, `R04`, `R05`, existing `product_workspace.rs`) | Contradicts existing `MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3` |
- **Concrete Remediation**:
  1. Add a single **Authoritative Budget & Invariant Ledger** table in `ADR-044` and update all other docs to reference it verbatim:
     - `MAX_NODES = 256` (v1-preserving), `MAX_EXPANDED_NODES_PER_SURFACE = 512`, `MAX_GLOBAL_EXPANDED_NODES = 2048`.
     - `ExprAst`: adopt `R01`'s pure non-collection ops (reject `filter`/`sort`/`aggregate` lambdas; if simple arithmetic is needed, allow only finite-checked `add`/`sub`/`mul`/`div` with div-by-zero -> `null`), `MAX_EXPR_DEPTH = 4` (or `6`), `MAX_EXPR_NODES = 16` (or `32`), `MAX_EXPRS_PER_SURFACE = 128`, `MAX_EXPR_OPS_PER_RENDER = 2048`, `MAX_STRING_BYTES_UTF8 = 8192` (matching v1).
     - Event Bus: `MAX_EVENT_HOPS = 3`, `MAX_CHAIN_EVENTS = 16`, `16` subs/ext, `128` global subs, `10 events/sec` per ext, `30 updates/sec` global surface queue.
     - Extension KV: `64 KiB` **total per extension** (max `32` keys, max `16 KiB`/key, enforced in API + SQL check/trigger).
     - Theme Assets: `R03` strict limits (`<= 16` assets, `<= 256 KiB`/asset, `<= 1 MiB` total, `<= 2048x2048`, `<= 16 MiB` decoded RGBA desktop / `<= 8 MiB` mobile).
     - Safe Mode Boot Threshold: `MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3` (`failure 1 -> LKG[0]`, `failure 2 -> LKG[1]`, `failure >= 3 -> SafeMode`).

### [P0-04] Unreconciled Capability Taxonomy & Unfenced `invoke_tool` Bypass in Manifest v2
- **Category**: Security (Least Privilege & Approval Authority)
- **Locations**:
  - `architecture.md` (§3): informal capability IDs (`context.read`, `context.compact`, `usage.read`, `chat.translate`, `chat.send`, `storage.read`, `storage.write`, `agent.status.read`, `ui.navigate`).
  - `R02` (§4.3, §5.1): slot-scoped IDs (`chat.read_meta`, `composer.draft_write`, `storage.extension_prefs`) AND example command `"actionKind": "invoke_tool", "toolKey": "mcp.acme-labs.jira.link_issue"` (L318–320).
  - `R06` (§3.1–3.3): strict 3-segment `CapabilityContractV2` IDs (`context.usage.read`, `context.compact.run`, `usage.summary.read`, `chat.message.translate`, `chat.messages.send`, `storage.kv.get`, `storage.kv.set`, `agent.task.read`, `ui.navigation.open`, `ui.composer.insert`).
- **Risk**:
  1. Three incompatible capability naming schemes will break static permission checks between Rust and Python.
  2. Allowing `"actionKind": "invoke_tool"` directly in Manifest v2 bypasses `R06`'s Typed Capability Registry and could allow an extension to trigger arbitrary MCP tools outside the `ProposeToolIntent` -> `agent.approval_records` authority boundary.
  3. Neither `architecture.md` nor `threat-model.md` pins the `requires_approval` tier (`never` | `user_confirm` | `host_approval_record`) for write capabilities used by the 6 reference extensions (`context.compact.run`, `chat.messages.send`, `chat.message.translate`).
- **Concrete Remediation**:
  1. Standardize all docs (`architecture.md`, `R02`) on `R06`'s canonical `CapabilityContractV2` IDs plus explicit `ui.slot.*` mount permissions.
  2. Remove `"actionKind": "invoke_tool"` from `R02` §5.1; external tool invocations MUST use `ProposeToolIntent` routed exclusively through backend `approval_records` (`host_approval_record`).
  3. Define the **Slot -> Allowed Capabilities** least-privilege matrix and pin `requires_approval` for all 6 reference extensions (`context.compact.run`: `user_confirm`; `chat.messages.send`: `user_confirm`; `chat.message.translate`: `never` with strict rate/token cap; `storage.kv.set`: `never` scoped to own extension).

---

## 3. P1 Findings (High — Must Resolve Before Phase 1 / Contract Freeze)

### [P1-01] `0064` Backfill Edge Cases & Legacy v1 Route Bypass of `0066` CAS Fencing
- **Category**: Migration `0064` Backward Compatibility & TOCTOU
- **Locations**: `migration-plan.md` (§3), `R07` (§2.1), `architecture.md` (§2.2 L49).
- **Issue**:
  1. `0066.up.sql` backfill joining `ui_customization_installs` to `ui_customization_releases` on `active_release_id` will drop rows where `active_release_id IS NULL` but `lkg_release_id` or `previous_release_id` is populated (e.g., disabled/quarantined releases).
  2. `architecture.md` preserves legacy `/v1/ui/studio/*` endpoints alongside `/v1/ui/v2/*`, but does not require legacy mutating endpoints (`activate`, `disable`, `quarantine`, `revoke`, `rollback`) to lock `ui_workspace_config_head` (`FOR UPDATE`) and emit a `ui_config_snapshots` row. A v1 client mutating `0064` tables directly would desynchronize `0066` snapshots and bypass CAS fencing.
  3. Existing `0064` rows may carry non-SemVer versions (`_VERSION_RE`), which must not fail `0066` migration or crash the SemVer 2.0.0 solver on read.
- **Concrete Remediation**:
  1. Backfill `ui_extension_installations` using `COALESCE(active_release_id, lkg_release_id, previous_release_id)` and seed `ui_workspace_config_head` with `MAX(revocation_epoch)` and `MAX(revision)` from `0064`.
  2. Route all legacy `/v1/ui/studio/*` mutations through the same `ui_workspace_config_head` `FOR UPDATE` mutex + snapshot writer.
  3. Mark legacy non-SemVer `0064` versions as `legacy_v1_compat` on read while enforcing strict SemVer 2.0.0 on all newly ingested v2 releases.

### [P1-02] Protected Shell Spoofing Gaps (`protected.*` vs `trusted_shell.*`, Android CSS Bug, & Notification/Callout Phishing)
- **Category**: Security (Protected Shell Spoofing)
- **Locations**: `threat-model.md` (T-03), `architecture.md` (§2.1), `compatibility-matrix.md` (CAT-08), `R02` (§4.2, §4.3), `R03` (§1.2).
- **Issue**:
  1. **Namespace Split**: `R02` names protected regions `trusted_shell.*`, while `architecture.md`, `threat-model.md`, and `compatibility-matrix.md` name them `protected.*`. A validator checking only one prefix leaves the other exposed.
  2. **Live Android Vulnerability**: `R03` (§1.2) found `android/app/src/main/assets/mobile.css:45` styles `.trusted-shell-bar` using `--v8-color-surface` instead of immutable `--aiagent-protected-bg`.
  3. **In-Slot Social Engineering**: `notifications.items` (toasts with `ActionButton`s) and `Callout` (`danger`/`warning`) lack mandatory host-rendered provenance labels and reserved security-phrase checks, allowing an extension to spoof "Approval Required" or "Re-enter Password" UI inside a permitted slot.
- **Concrete Remediation**:
  1. Reserve **both** `protected.*` and `trusted_shell.*` (alongside `builtin.*`, `core.*`, `host.*`, `system.*`, `aiagent.*`) in `client-ui-model` and `aiagent_domain`.
  2. Pin the Android `mobile.css` `.trusted-shell-bar` fix (`--aiagent-protected-*`) as a mandatory Phase 2/5 security gate.
  3. Mandate non-removable host-rendered provenance chrome (`[Extension: <displayName>]`) on `notifications.items` and forbid secret/password input collection in extension `Form`/`TextInput` components.

### [P1-03] Expression AST & `when`-Clause Security Gaps (String Parser, Runtime `concat` Bypass, Arithmetic Edge Cases)
- **Category**: Security (Expression DoS & CUI-T18 Bypass)
- **Locations**: `R01` (§4.4), `R02` (§5.1 L286, L353), `architecture.md` (§2.1 L20).
- **Issue**:
  1. `R02` uses a **string-parsed** `when` expression (`"section == 'space' || section == 'personal_chat'"`), contradicting `R01`'s zero-string-parser security invariant.
  2. `R01`'s `concat` operator can assemble strings at runtime (e.g., `"java" + "script:..."` or `"<scr" + "ipt>"`) that evade static `HTML_INJECTION_FORBIDDEN` validation if bound to `RichText` or link/image props.
  3. If arithmetic ops (`architecture.md` L20) are included, `NaN`, `±Infinity`, and division-by-zero behavior is unspecified between Rust `f64` and Python `float`.
- **Concrete Remediation**:
  1. Replace string `when` in Manifest v2 with a structured JSON predicate AST (max 8 nodes, reusing `ExprAst` boolean/comparison ops).
  2. Forbid dynamic `$expr` / `$ref` on `Image.props.artifactRef` and `RichText` link targets, and guarantee that all `ExprAst` string outputs are rendered strictly as escaped plain text (never parsed as HTML or Markdown).
  3. Either keep `R01`'s arithmetic-free 15-op set or explicitly specify finite-only IEEE-754 arithmetic (`div` by `0` or non-finite result -> `null`) with cross-language golden tests.

### [P1-04] Post-Revocation / Logout Purge & Offline Revocation Tombstone Lifecycle Unspecified
- **Category**: Security (Post-Revocation & Logout Fencing)
- **Locations**: `threat-model.md` (T-06, T-08), `R05` (§4.2, §4.4), `R06` (§4.4, §5.2), `R07` (§3).
- **Issue**:
  1. `R05` introduces persistent `revocation_tombstones.json` alongside `lkg_ring.json`, while `R07` (§3) states all cached snapshots and extension storage caches are purged on logout/account switch. If `revocation_tombstones.json` is wiped on logout, an offline re-login could resurrect a previously revoked snapshot/extension; conversely, if `snapshots/` or `storage.kv` caches are *not* purged across Web IndexedDB/`localStorage`, Android `filesDir`, and iOS AppGroup, user/tenant data leaks across accounts on shared devices.
  2. `R06` (§5.2) Event Bus LRU dedup rings and coalescing buffers are not listed in the logout/workspace-switch purge checklist.
- **Concrete Remediation**:
  1. Add an explicit **Logout / Account-Switch / 401 Purge Matrix** to `threat-model.md`:
     - **MUST purge immediately on logout/401/switch**: ephemeral `/local` state, pending approval intents, Event Bus queues/LRU rings, `storage.kv` client caches, and active `ExtensionHostState` across Desktop, Web (IndexedDB + `localStorage`), Android (`filesDir`), and iOS (AppGroup).
     - **MUST retain (scoped by `(canonical_origin, principal_hash)`)**: `revocation_tombstones.json` (containing only opaque `release_id`/`artifact_sha256` hashes and `min_revocation_epoch` — zero PII/secrets) so offline re-login can never resurrect a revoked release.

### [P1-05] CUI-T18 CSP Conflict on Web/Mobile `<style id="rust-theme-tokens">` & CSS Font Token Validation
- **Category**: Security (CUI-T18 Enforcement)
- **Locations**: `R02` (§2.1 L39), `R03` (§3.1 L173, §4.3–4.5), `architecture.md` (§2.1 L36).
- **Issue**:
  1. `R03` proposes injecting Theme v2 CSS variables via `<style id="rust-theme-tokens">`, while `cui_t18_guard.rs` enforces strict CSP `style-src 'self'` (no `'unsafe-inline'`). Inserting raw inline `<style>` tags without CSP nonces or CSSOM APIs will either be blocked by Chromium/WebView CSP or tempt relaxing CSP to `'unsafe-inline'` (a CUI-T18 violation).
  2. `R03` (§3.1 L173) sanitizes `fontFamily` by denylisting `;`, `{`, `}`, `url(`, which misses `\`, `</style>`, `@import`, and CSS escape sequences.
- **Concrete Remediation**:
  1. Mandate CSP-safe CSS variable application on Web/WebView via CSSOM (`document.documentElement.style.setProperty("--aiagent-...", value)` or `CSSStyleSheet::replaceSync` + `adoptedStyleSheets` — zero inline `<style>`/`style=` relaxation).
  2. Replace font-name denylisting with a strict positive allowlist regex (`^[A-Za-z0-9 ,'"_-]{1,128}$`) and validate every emitted CSS token value against typed grammars (`#RRGGBB`, `#RRGGBBAA`, finite `<num>px|rem|ms`).
  3. Explicitly list updating `cui_t18_guard.rs::verify_studio_package_kind` (to allow declarative v2 manifests while keeping `wasm_guest_enabled = false`, `eval` / `<script>` / `<iframe>` / inline `on*=` banned) in Phase 2/5.

### [P1-06] Unmodeled Security Controls for New Model Gateway RPCs (`model.utility_transform`, `api`-Exposed `model.context_compact`)
- **Category**: Security (Gateway Authorization & Prompt Injection)
- **Locations**: `R06` (§2.2, §3.1, §3.2), `threat-model.md`.
- **Issue**: `R06` proposes expanding `servers.py` caller allowlists for `model.context_eligible` and `model.context_compact` from `{"runtime"}` to `{"runtime", "api"}` and adding a new `model.utility_transform` RPC for `ext.message-translator`. `threat-model.md` contains no threat entry for: (a) prompt injection via untrusted chat message text sent to `model.utility_transform`, (b) cost/DoS amplification via high-frequency translation/compaction calls, or (c) cross-task IDOR when `api` calls `model.context_compact`.
- **Concrete Remediation**:
  1. Add **T-11 (Utility Model RPC Abuse & Prompt Injection)** to `threat-model.md`:
     - `model.utility_transform` MUST run strictly non-agentic (zero tools, zero memory/context injection, isolated translation system prompt), capped at `16 KiB` input / `2048` output tokens, with per-user + per-extension rate limiting.
     - `POST /v1/tasks/{task_id}/context/compact` MUST verify `(tenant_id, owner_user_id, workspace_id)` ownership under FORCED RLS before invoking `model.context_compact`, enforce `Idempotency-Key`, and require `user_confirm`.

### [P1-07] Missing Shared Declarative HTML/DOM UI IR v2 Renderer Architecture for Web, Android, and iOS
- **Category**: Missing Requirements (4-Platform Reachability)
- **Locations**: `architecture.md` (§2.1), `R01` (§4.2, §5.4), `R03` (§1.2, §4.3), `feature-parity.md`.
- **Issue**: `R03` (§1.2) proved that **Web (`client-app-web`), Android (`client-app-android`), and iOS (`client-app-ios`) currently have ZERO Tier 1 surface renderers** (only Desktop `egui` has `SurfaceRenderer`). Yet `R01` designs all 29 UI IR v2 components exclusively around `client-render-egui` and `architecture.md` does not specify a shared HTML/DOM renderer module for the 3 Web/WebView platforms.
- **Concrete Remediation**:
  1. Add a shared, pure-Rust, CUI-T18-compliant declarative HTML/DOM UI IR v2 renderer module (e.g., `client-view-model::html_surface` or `client-mobile-shell::surface_html`) to `architecture.md` and `R01` so Web, Android, and iOS share **one** audited 29-component renderer (strict `escape_html`, zero inline `style=`/`on*=`, ARIA roles, `44pt`/`48dp`/`44px` touch targets, `data-action` dispatch) rather than building 3 divergent renderers in Phase 5.

### [P1-08] `R02` 16-Slot Allowlists Still Pin UI IR v1 (`aiagent.basic.v1`, 19 Components) Instead of UI IR v2 (`aiagent.rich.v2`, 29 Components)
- **Category**: Missing Requirements (16 Slots + UI IR v2 Alignment)
- **Locations**: `R02` (§4.3 Slots 8, 9, 14; §5.1 L342), `architecture.md` (§3 `ext.custom-home`).
- **Issue**: `R02` hardcodes `aiagent.basic.v1` (19 components) in Slots 8, 9, 14 and Manifest v2 `integrity.catalogId`, omitting all 10 new UI IR v2 components (`Metric`, `Callout`, `KeyValue`, `Accordion`, `List`, `Slider`, `NumberInput`, `DateTimeInput`, `ChoiceGroup`, `CodeBlock`)—including `Metric` (`StatCard`) required by `ext.custom-home` in `home.widgets`/`home.layout`.
- **Concrete Remediation**:
  1. Update `R02` §4.3 and §5.1 to allow `catalogId: "aiagent.basic.v1" | "aiagent.rich.v2"`.
  2. Explicitly assign each of the 10 new v2 components to allowed slots (e.g., `Metric`/`KeyValue`/`Callout`/`List` in `home.widgets`, `workspace.panels`, `workspace.dashboard`, `app.routes`; `Slider`/`NumberInput`/`DateTimeInput`/`ChoiceGroup` in `settings.sections` and full-surface slots; compact `Metric` only if height-bounded in `chat.header.widgets`).

### [P1-09] Dependency Policy Contradiction (`ADR-044` Zero New Crates vs `R04` Adopting `dtolnay/semver`, Plus `sha2` Inaccuracy)
- **Category**: Upstream/Workspace Consistency (`#168` `--locked` Build)
- **Locations**: `ADR-044` (§2.1 L12), `R04` (§1, §3.1, §3.2), `client-ui-rs/Cargo.toml`.
- **Issue**: `ADR-044` mandates zero new external crate dependencies for Core Platform 2.0 (preserving `--locked` builds and zero WASM bloat), whereas `R04` recommends adding `dtolnay/semver` (`v1.0.28`) to Rust. Additionally, `ADR-044` mentions `sha2` as an existing workspace dependency, but `client-ui-rs/Cargo.toml` only has `serde`, `serde_json`, and `egui` (`client-ui-model` uses its own pure-Rust `sha256.rs`).
- **Concrete Remediation**:
  1. Reconcile `R04` with `ADR-044`: implement a ~150-LOC pure-Rust SemVer 2.0.0 parser/comparator in `client-ui-model/src/semver.rs` mirrored 1:1 in `aiagent_domain/semver.py` (zero new crates, 0-diff parity).
  2. Correct `ADR-044` §2.1 to reference `client-ui-model::sha256` instead of `sha2`.

### [P1-10] `client-transport/src/routes.rs` 14-Route Drift, Hardcoded Login Capabilities, and 4 Missing Backend Endpoints Not Gated in `campaign.md`
- **Category**: Missing Requirements (6 Reference Extensions & 4-Platform Reachability)
- **Locations**: `R06` (§2.3, §3.1–3.2), `campaign.md` (§3 Phase 3), `feature-parity.md`.
- **Issue**: `R06` identified 14 drifted `ROUTE_*` constants in `routes.rs`, hardcoded `Capabilities` booleans in `client-runtime/src/mapping.rs:278-288`, and 4 missing backend endpoints required for 4 of the 6 reference extensions (`context/usage+compact`, `usage/summary`, `messages/{id}/translate`, `extensions/{id}/storage`), plus `R03` identified desktop's `"client_theme"` vs `"client-theme"` underscore bug and Android's `--v8-color-*` CSS variable bug. None of these concrete blockers are explicitly listed in `campaign.md` Phase 2/3/5 exit gates.
- **Concrete Remediation**:
  1. Add explicit gate checklist items to `campaign.md`:
     - Phase 2/5: fix Desktop `"client_theme"` string bug and Android `--v8-color-*` CSS bug.
     - Phase 3: ship the 4 missing backend endpoints, reconcile all 14 `routes.rs` drifts with an automated FastAPI-vs-Rust route parity test, and hydrate live `Capabilities` in `client-runtime/src/mapping.rs`.

### [P1-11] Upstream PR `#169` Merge Hotspots & Docker Admission Boundary Enforcement Under-Specified
- **Category**: Upstream Conflicts (`#168` & `#169`) and Security (Docker Admission Bypass)
- **Locations**: `baseline.md` (§4.7), `architecture.md` (§2.2 L49), `threat-model.md` (T-10), `R06` (§2.2).
- **Verified Repo Evidence**: `git diff` between `origin/main` and `origin/integration/docker-first-selfhosting` (PR `#169`) overlaps with `#168` on **8 files**, including `backend/packages/api/src/aiagent_api/app.py` (adds `@app.exception_handler(config.UntrustedAdmissionError)` and `status["attestation"]`), `backend/packages/core/src/aiagent_core/commands.py`, and `backend/packages/gateways/src/aiagent_gateways/model_gateway.py`.
- **Issue**:
  1. `threat-model.md` (T-10) does not explicitly require that new `/v1/ui/v2/*` routes and new/expanded Model Gateway RPCs (`model.utility_transform`, `api`-exposed `model.context_compact`) inherit `#169`'s `UntrustedAdmissionError` and Docker attestation checks without exemption.
  2. Broad edits to `app.py`, `commands.py`, or `model_gateway.py` will create unnecessary merge conflicts when `#169` and `#168` converge.
- **Concrete Remediation**:
  1. Constrain `app.py` changes to a minimal 2-line router mount (`app.include_router(ui_customization_v2_router)`) and isolate all Platform 2.0 logic in new modules (`ui_customization_v2.py`, `ui_customization_v2_routes.py`).
  2. Update `threat-model.md` (T-10) to mandate that all new v2 HTTP routes and Model Gateway RPCs remain subject to existing FastAPI exception handlers (`UntrustedAdmissionError`), RPC caller allowlists, and Gateway admission middleware.
  3. Record the 8 overlapping `#168`/`#169` files in `baseline.md` as explicit Phase 9 isolated-worktree merge verification targets.

---

## 4. P2 Findings (Medium / Low — Recommended Polish)

### [P2-01] `R08` Naming Gap in `campaign.md` & Missing WASM Binary Size Regression Cap in `ADR-044`
- **Locations**: `campaign.md` (§3 Phase 0 L17), `ADR-044` (§2.5 L23).
- **Issue**: `campaign.md` lists `research/R01..R09`, whereas `research/` contains `R01`–`R07` (and now `R09`) with no `R08` file (synthesis was written directly into `architecture.md`, `ADR-044`, etc.). Also, `ADR-044` quotes `#168` WASM baseline `2.70 MB` (`651 KB` gzip) without setting an explicit max regression threshold for Platform 2.0.
- **Concrete Remediation**: Note in `campaign.md` that `R08` = Phase 0 Architecture Synthesis (`architecture.md` + `ADR-044` + `threat-model.md` + `compatibility-matrix.md` + `migration-plan.md` + `feature-parity.md`), and add an explicit WASM size budget in `ADR-044` (e.g., `<= 750 KB` gzip / `<= +15%` over `651 KB`).

### [P2-02] Active Extension Ceiling Mismatch (`24`/`50` vs `32` vs `50` in `P3` Benchmark)
- **Locations**: `ADR-044` (§2.5), `compatibility-matrix.md` (CAT-10), `R04` (§3.2), `R05` (§8.2–8.3).
- **Issue**: `ADR-044` sets default cap `24` and hard safety cap `50`; `R04` sets `MAX_ACTIVE_EXTENSIONS = 32`; `R05` `P3` benchmarks `50` enabled extensions.
- **Concrete Remediation**: Harmonize all three docs to: soft warning threshold `24` enabled extensions (`WARNING`), hard safety ceiling `50` enabled extensions (`BLOCKED` at `51+`), mobile simultaneous visible cap `12` (excess deferred/overflowed), so `R05` `P3` (50 enabled) is cleanly testable within the hard cap.

### [P2-03] Studio 2.0 `POST /patch` CAS Precondition & Settings-Schema Migration Contract
- **Locations**: `architecture.md` (§2.2 L48), `R07` (§1.1 L21).
- **Issue**: `POST /patch` is required to preserve `extension_id`, user settings, and existing permissions, but does not specify a CAS precondition (`baseReleaseId` + `expectedBaseArtifactSha256`) or deterministic handling when a patched extension removes/changes keys in `settingsSchema`.
- **Concrete Remediation**: Require `baseReleaseId` + `expectedBaseArtifactSha256` on `POST /v1/ui/v2/studio/patch` (reject stale base with `409`), force explicit re-approval on any capability/permission addition, and define settings migration (retain matching typed keys, drop removed keys, reset type-changed keys to schema default with a `WARNING` diagnostic).

---

## 5. Verification Checklist Against All 4 Audit Axes

| Audit Axis | Status | Key Findings |
| --- | --- | --- |
| 1. UI IR v1 & Migration `0064` (`0001`–`0065` immutability) | **FAIL (2 P0, 1 P1)** | `P0-01` (`schemaVersion` type), `P0-02` (`R04` `0065` collision), `P0-03` (`250` vs `256` nodes), `P1-01` (`0064` backfill & v1 route sync) |
| 2. Security Gaps (CUI-T18, AST DoS, Protected Shell, Leakage, CAS, Revocation, Cycles, `#169`) | **FAIL (2 P0, 6 P1)** | `P0-03`, `P0-04`, `P1-02`, `P1-03`, `P1-04`, `P1-05`, `P1-06`, `P1-11` |
| 3. Campaign Goals (4 Platforms, 6 Extensions, 16 Slots, 11 Categories, Safe Mode/Bisect/ddmin, 100-ext Perf) | **FAIL (4 P1, 3 P2)** | `P1-07` (shared HTML/DOM IR v2 renderer), `P1-08` (16 slots v2 catalog), `P1-09` (deps), `P1-10` (`routes.rs` + 4 backend APIs), `P2-01`–`P2-03` |
| 4. Upstream Conflicts (`#168` & `#169`) | **FAIL (1 P0, 2 P1)** | `P0-02` (`#168` `0065`), `P1-09` (`#168` `--locked`), `P1-11` (`#169` 8-file overlap & admission) |

---

## 6. Recommended Phase 0-D Remediation Order (Fast Path to Phase 0 PASS)

1. **Freeze Single Source of Truth in `ADR-044`**: Add the canonical Budget & Invariant Ledger (`P0-03`, `P2-02`), WASM size cap (`P2-01`), and `client-ui-model::sha256` + pure-Rust SemVer decision (`P1-09`).
2. **Fix Schema & Migration Contracts**: Align `schemaVersion` to integer `1`/`2` (`P0-01`), re-number `R04` to `0066`, and unify the 7-table `0066` schema + `0064` backfill/v1-mutex rules in `migration-plan.md`, `R04`, and `R07` (`P0-02`, `P1-01`).
3. **Close Security & Capability Gaps**: Align capability IDs and ban direct `invoke_tool` (`P0-04`), update `threat-model.md` for `protected.*`/`trusted_shell.*` + Android CSS + provenance chrome (`P1-02`), JSON `when` + `concat` plain-text invariant (`P1-03`), Logout/Tombstone matrix (`P1-04`), CSP-safe CSSOM tokens (`P1-05`), T-11 utility RPC controls (`P1-06`), and `#169` admission preservation (`P1-11`).
4. **Align 4-Platform & Phase Gates**: Add shared HTML/DOM UI IR v2 renderer to `architecture.md` (`P1-07`), upgrade `R02` 16 slots to `aiagent.rich.v2` (`P1-08`), add `routes.rs` / 4-API / Desktop+Android bugfix gates + `R08` note to `campaign.md` (`P1-10`, `P2-01`), and specify `POST /patch` CAS (`P2-03`).
