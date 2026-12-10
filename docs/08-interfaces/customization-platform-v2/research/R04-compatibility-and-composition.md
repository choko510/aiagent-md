# R04 Research & Audit: Compatibility Engine, SemVer Dependency Resolution, Deterministic Composition & Concurrency

- **Campaign:** AI Customization Platform 2.0
- **Workstream:** R04 (Research & Audit: Compatibility Engine, SemVer Dependency Resolution, Deterministic Composition & Concurrency)
- **Repository:** `choko510/aiagent-md` (`/working_dir/c_8c4a41c3318841fd/repo`)
- **Branch / Base:** `integration/customization-platform-v2` @ `1bf7e4a6d750230467c01ba49348218b3cf7d34b` (PR #168 HEAD)
- **Audit Date:** 2026-12-10
- **Status:** Complete (Research & Specification Deliverable — No production code or migrations modified)

---

## 1. Executive Summary

A codebase audit of the existing Customization Studio persistence layer (`backend/migrations/0064_ui_customization_releases.up.sql`), FastAPI lifecycle routes (`backend/packages/api/src/aiagent_api/ui_customization_routes.py`), and `PostgresUiCustomizationStore` (`backend/packages/core/src/aiagent_core/ui_customization.py`), cross-referenced against R01 (UI IR v1/v2), R02 (Extension Host & 16 Canonical Slots), and R03 (4-Platform Theme Engine v2 & Mobile Policies), shows that the current single-package lifecycle cannot safely govern **multi-extension composition**:

1. **Single-Slot Install Model:** `agent.ui_customization_installs` keys on `(tenant_id, owner_user_id, workspace_id, package_kind)` with a single `active_release_id`. While suitable for one active `client-theme`, it cannot represent a set of concurrently active `client-ui` extensions, shared vs. exclusive slot ownership, or an atomic workspace-wide **Activation Snapshot**.
2. **TOCTOU & Missing CAS Fencing:** `activate_release`, `approve_release`, `disable_release`, and `rollback` accept `expectedArtifactSha256` for one release, but do **not** fence on workspace `snapshot_revision`, `revocation_epoch`, `policy_version`, or a full-configuration `candidate_snapshot_sha256`. Concurrent tabs, background revocations, or policy updates between preview/approval and activation can silently compose an unvalidated combination.
3. **No Dependency Graph or Cascading Disable:** `version` is validated only by a loose regex (`^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$`), not SemVer 2.0.0. Revoking or disabling a release leaves any dependent extensions orphaned and potentially broken.
4. **No Cross-Extension Conflict Detection:** Nothing currently checks cross-extension route/command/shortcut collisions, Theme + Extension WCAG 2.2 contrast regressions, event cycles, narrow-mobile/IME/font-scale failures, or aggregate CPU/RAM/node budgets.

To close these gaps with **1:1 Rust/Python parity** and zero license or supply-chain regressions, this report:
- Audits upstream OSS and academic standards (**PubGrub**, **Cargo SemVer**, **ResolveLib**, **NIST ACTS/IPOG**, **Microsoft PICT**, **RFC 8785 JCS**, **PostgreSQL MVCC/Locking**, and **Kleppmann Fencing Tokens**) and recommends a **design-borrowing-first** strategy (with selective Rust crate adoption for `dtolnay/semver`).
- Specifies the **Extension Compatibility Engine v2**: full-configuration `CompositionPlanInput`, a **11-category conflict detection matrix**, a **5-level machine-readable diagnostic taxonomy** (`INFO`, `AUTO_RESOLVED`, `WARNING`, `USER_DECISION`, `BLOCKED`) with structured evidence and repair candidates, and an **IPO/ACTS-style pairwise combinatorial CI verification plan**.
- Specifies **Candidate Snapshot Digest Binding** (RFC 8785 JCS + SHA-256) and a **PostgreSQL CAS Activation Transaction** with monotonic fencing tokens, atomic client snapshot swap, and safe cascading disable on dependency removal or revocation.

---

## 2. Audit of Existing Backend Schema, Routes & Concurrency

### 2.1 Database Schema Audit (`0064_ui_customization_releases.up.sql`)

| Table | Current Keys & Columns | Verified Strengths | Gaps for Customization Platform 2.0 |
|---|---|---|---|
| `agent.ui_customization_drafts` | PK `id`; scoped `(tenant_id, owner_user_id, workspace_id)` with FK to `agent.workspaces` (`ON DELETE RESTRICT`); `repair_attempts <= 3`; `artifact_sha256` (64 hex). | Strict FORCED RLS (`ui_customization_tenant_isolation`) + `aiagent_ops` read-only policy; bounded repair attempts. | No `manifest_schema_version`, no `plan_input_sha256`, no pre-flight compatibility report storage. |
| `agent.ui_customization_releases` | PK `id`; `package_kind IN ('client-theme','client-ui')`; `extension_id`, `version`, `status` (10 states); `artifact_json`, `artifact_sha256`, `requested_capabilities_json`, `approved_capabilities_json`, `is_lkg`, `crash_count`, `revocation_epoch`. | Full lifecycle state machine; explicit `approved_capabilities_json` vs `requested_capabilities_json`; `revocation_epoch` column. | `version` has no SemVer 2.0.0 constraint; no `manifest_version`, `min_host_version`, `platforms`, `dependencies_json`, or `slot_contributions_json`; no unique constraint on `(tenant_id, owner_user_id, workspace_id, extension_id, version)` (allows duplicate version rows). |
| `agent.ui_customization_installs` | PK `(tenant_id, owner_user_id, workspace_id, package_kind)`; single `active_release_id`, `lkg_release_id`, `previous_release_id`, `revocation_epoch`, `revision`. | Monotonic `revision` and `revocation_epoch` counters already exist. | **Structural bottleneck:** One `active_release_id` per `package_kind` cannot track $N$ concurrently active `client-ui` extensions, per-exclusive-slot owners (`home.layout`, `workspace.dashboard`), or an immutable composed snapshot digest. |
| `agent.ui_customization_revocations` | PK `id`; `release_id`, `revocation_epoch`, `reason`. | Immutable audit log of revocations bound to workspace epoch. | Does not record cascaded dependent release IDs disabled alongside the revoked release. |

### 2.2 API Routes & Store Concurrency Audit (`ui_customization_routes.py` & `ui_customization.py`)

Auditing `backend/packages/api/src/aiagent_api/ui_customization_routes.py` (L1–426) and `PostgresUiCustomizationStore` in `backend/packages/core/src/aiagent_core/ui_customization.py` (L2612–3040) reveals six concrete concurrency and compatibility gaps:

1. **Loose Version Validation (`ui_customization_routes.py:42, 196`):** `_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")` accepts non-SemVer strings like `"v1"` or `"2026.12.10.alpha"`, breaking deterministic SemVer range comparison.
2. **Release-Only SHA Binding, Zero Workspace CAS (`ui_customization_routes.py:303–355`, `ui_customization.py:2700–2790`):** `/approve`, `/install`, `/activate`, and `/rollback` only verify `expectedArtifactSha256` for the target release. They accept no `expectedSnapshotRevision`, `expectedRevocationEpoch`, or `expectedCandidateSnapshotSha256`.
   - *Concrete TOCTOU Scenario:* User previews Extension B alongside Theme T1 (`revision = 5`, `revocation_epoch = 2`). Before the user clicks Activate, another session activates Theme T2 (light theme with failing contrast against B's tokens) or revokes Extension A (a dependency of B). `activate_release` locks only B's release row (`ui_customization.py:2709`), increments `revision` unconditionally (`revision = revision + 1`, L2776), and activates B against the drifted state.
3. **Inconsistent Lock Ordering & Missing Workspace Mutex (`ui_customization.py:2709–2713, 2890–2907`):**
   - `activate_release` acquires `FOR UPDATE` on `ui_customization_releases` (L2709) *before* touching `ui_customization_installs` (L2713).
   - `rollback` reads/updates `ui_customization_installs` (L2957) *before* acquiring `FOR UPDATE` on `ui_customization_releases` (L2992).
   - Opposite lock acquisition order under concurrent `activate_release` and `rollback` creates a classic PostgreSQL deadlock vector (`40P01`).
   - `revoke_release` computes `MAX(revocation_epoch)` across `ui_customization_installs` (L2895) without `FOR UPDATE` on all workspace install rows, permitting lost-update epoch races if two revocations run concurrently.
4. **No Multi-Extension Activation Semantics (`ui_customization.py:2725–2732`):** For `client-ui`, `activate_release` disables prior versions of the *same* `extension_id` (good), yet overwrites the single `ui_customization_installs.active_release_id` with the most recently activated release (L2775). Consequently, `installs.active_release_id` and `lkg_release_id` cannot represent the full active extension set.
5. **No Cascading Disable on Disable/Quarantine/Revoke (`ui_customization.py:2792–2939`):** `disable_release`, `quarantine_release`, and `revoke_release` mutate only the target release. Any active extension depending on that release remains `ACTIVE` in an inconsistent state.
6. **No Pre-Flight Compatibility Plan Endpoint:** There is no read-only planning endpoint (`POST /v1/ui/studio/compatibility/plan`) that evaluates the full workspace configuration and returns machine-readable diagnostics + a signed/hashed `candidateSnapshotSha256` prior to approval/activation.

---

## 3. Upstream OSS & Academic Standards Audit (as of 2026-12-10)

### 3.1 Summary Evaluation Matrix

| Standard / Project | Exact URL | Verified Version / Tag / Date | License | Decision | Mode | Primary Risk & Mitigation |
|---|---|---|---|---|---|---|
| **PubGrub Specification (`dart-lang/pub`)** | `https://github.com/dart-lang/pub/blob/master/doc/solver.md` | Spec 2018–present (Natalie Weizenbaum) | **BSD-3-Clause** | **Adopt (core algorithm & explanation tree)** | **Design-borrowing** | Exponential worst-case on pathological SAT graphs → cap solver iterations (`MAX_SOLVER_STEPS = 2048`) and dependency depth (`MAX_DEP_DEPTH = 8`). |
| **`pubgrub-rs/pubgrub`** | `https://github.com/pubgrub-rs/pubgrub` | `v0.4.0` (2026-04-10) | **MPL-2.0** | **Reject direct dependency; borrow patterns** | **Design-borrowing** | MPL-2.0 file-level copyleft + Rust-only (would diverge from Python backend unless bridged via FFI/PyO3). Clean-room dual Rust/Python solver guarantees 0-diff parity and permissive licensing. |
| **Astral `uv` / `astral-pubgrub`** | `https://github.com/astral-sh/uv` (`astral-pubgrub` on crates.io) | `astral-pubgrub v0.7.1` (Nov 2026) | **Apache-2.0 OR MIT** | **Adopt selectively (forking/prioritization ideas)** | **Design-borrowing** | Tightly coupled to Python PEP 440/508 markers; we only need SemVer 2.0.0 + platform/host constraints. |
| **Cargo Resolver & `dtolnay/semver`** | `https://github.com/rust-lang/cargo`, `https://github.com/dtolnay/semver` | `semver v1.0.28` (Apr 2026) | **MIT OR Apache-2.0** | **Adopt `dtolnay/semver` in Rust; mirror grammar in Python** | **Library adoption (Rust) + Design-borrowing (Python)** | Cargo allows multi-major coexistence (`1.x` + `2.x` in one graph); for UI extensions, **reject** multi-version coexistence of the same `extension_id` (enforce single active version per `extension_id`). |
| **SemVer 2.0.0 Specification** | `https://semver.org/` (`https://github.com/semver/semver`) | `v2.0.0` (2013-06-18) | **CC-BY-3.0** | **Adopt strictly** | **Specification standard** | Pre-release ordering & build metadata (`+build`) ignored in precedence; enforce strict SemVer 2.0.0 and forbid pre-release auto-selection unless explicitly opted in. |
| **`sarugaku/resolvelib`** | `https://github.com/sarugaku/resolvelib` | `v1.2.1` (PyPI, 2025/2026) | **ISC** | **Reject** | **N/A** | Backtracking without CDCL incompatibility learning produces weak conflict explanations compared to PubGrub derivation trees. |
| **NIST ACTS & IPOG/IPOG-D** | `https://csrc.nist.gov/projects/automated-combinatorial-testing-for-software` & `https://doi.org/10.1002/stvr.381` | `ACTS v3.3`; IPOG/IPOG-D (Lei et al., 2007/2008) | **Public Domain** (US Gov) | **Adopt (IPOG pairwise/3-way covering array algorithm)** | **Design-borrowing** | ACTS binary is Java/GUI-distributed via email request; implement deterministic ~150-LOC IPOG generator in CI test harness (zero external binary dependency). |
| **Microsoft PICT** | `https://github.com/microsoft/pict` | `v3.7.4` (2026) | **MIT** | **Reject as runtime/CI binary; borrow constraint syntax** | **Design-borrowing** | C++ native build adds CI toolchain weight; pairwise alone misses 3-way bugs (e.g. `Theme × Mobile × FontScale=200%`), so supplement with targeted $t=3$ risk slices. |
| **`allpairspy`** | `https://pypi.org/project/allpairspy/2.4.0/` | `v2.4.0` | **MIT** | **Reject** | **N/A** | Unmaintained (last major upstream activity >5 years ago); lacks deterministic seeded IPOG-D and 3-way support. |
| **RFC 8785 (JCS)** | `https://www.rfc-editor.org/rfc/rfc8785.html` | RFC 8785 (Jun 2020) | **IETF Informational** | **Adopt strictly** | **Specification standard** | Floating-point representation drift between Rust `f64` and Python `float` → enforce integer/string representations for canonical plan inputs and standard IEEE-754 ECMAScript serialization. |
| **PostgreSQL Concurrency Control (MVCC / SSI / Locking)** | `https://www.postgresql.org/docs/current/mvcc.html` & `explicit-locking.html` | PostgreSQL 15–19 (PG 19 Nov 2026) | **PostgreSQL License** | **Adopt (`READ COMMITTED` + single-row `FOR UPDATE` fence + CAS predicates)** | **Platform standard** | `SERIALIZABLE` (SSI) causes spurious `40001` retries under concurrent reads; deterministic single-row workspace mutex (`FOR UPDATE`) + explicit CAS predicates gives linearizable writes with zero deadlock. |
| **Kleppmann Fencing Tokens** | `https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html` | 2016 (DDIA Ch. 8–9) | **Published article** | **Adopt (`(revocation_epoch, snapshot_revision)` monotonic fence)** | **Design-borrowing** | Out-of-order SSE/HTTP responses can overwrite newer client state → clients MUST reject any snapshot with `(revocation_epoch, snapshot_revision)` lexicographically $\le$ local applied fence. |

### 3.2 Deep Dive: Dependency Resolution & Conflict Explanation

#### PubGrub (CDCL Version Solving) vs. Cargo Resolver vs. ResolveLib
- **Why PubGrub wins for Customization Platform 2.0:** Traditional backtracking solvers (`resolvelib`, Cargo's legacy resolver) fail with opaque *"could not satisfy constraints"* errors. PubGrub models dependency resolution as **Conflict-Driven Clause Learning (CDCL)** over **incompatibilities** (sets of `(package, version_range)` terms that cannot simultaneously be true). When resolution fails, PubGrub walks the learned incompatibility derivation tree to emit a minimal, human-readable root-cause explanation (e.g., *"Extension `acme.kanban@2.1.0` requires `acme.core >=2.0.0`, but active `beta.notes@1.4.0` requires `acme.core <2.0.0`"*).
- **Single-Version-Per-Extension Invariant (Divergence from Cargo):** Cargo permits two incompatible SemVer majors of a library crate (`1.x` and `2.x`) to coexist in one binary. UI extensions share global slots, routes, commands, and user-facing settings; running two major versions of `acme.core` simultaneously would break UI determinism and namespace uniqueness. Therefore, our solver enforces **at most one active version per `extension_id`** (matching Dart Pub and Python `uv`).
- **Rust/Python 0-Diff Parity Decision:** Rather than pulling in MPL-2.0 `pubgrub-rs/pubgrub` (Rust-only) and maintaining a separate Python solver, we implement a **bounded, clean-room PubGrub solver (~400 LOC)** using `dtolnay/semver` (`v1.0.28`, MIT/Apache-2.0) in `client-ui-model` and a 1:1 mirrored SemVer 2.0.0 + PubGrub module in `backend/packages/domain/src/aiagent_domain/compatibility.py`, locked together by shared JSON parity fixtures (`ui-shared/fixtures/compatibility-v2/`). Hard caps (`MAX_ACTIVE_EXTENSIONS = 32`, `MAX_DEP_DEPTH = 8`, `MAX_SOLVER_STEPS = 2048`) guarantee sub-millisecond deterministic termination even on adversarial graphs.

### 3.3 Deep Dive: Deterministic Composition & Combinatorial Testing (IPO/ACTS)

- **Empirical Basis:** Kuhn, Wallace & Gallo (IEEE TSE 2004, `DOI: 10.1109/TSE.2004.24`) demonstrated across industrial systems that **67–97% of software interaction faults are triggered by 2-way (pairwise) or 3-way parameter combinations**, rather than isolated single parameters.
- **IPOG Algorithm (Lei et al., 2007/2008, `DOI: 10.1002/stvr.381`):** In-Parameter-Order-General (IPOG) deterministically constructs a $t$-way covering array via **horizontal growth** (extending existing test rows for parameter $P_k$ to greedily maximize newly covered $t$-tuples) followed by **vertical growth** (appending minimal new rows for remaining uncovered $t$-tuples). Unlike stochastic metaheuristics, IPOG with canonical lexicographical tie-breaking is **100% deterministic**, producing identical CI test matrices across runs and machines.
- **Application to Compatibility Engine:** We apply IPOG at **CI verification time** (Section 5.2) to guarantee full 2-way coverage across `(Platform × Viewport/IME × ThemeBase × FontScale/A11y × ExtensionArchetype × MutationOp)` plus targeted 3-way slices for high-risk mobile contrast/layout interactions, while the runtime Compatibility Engine evaluates the **exact** workspace configuration deterministically in $O(E \cdot S + E^2)$ time (where $E \le 32$ active extensions and $S = 16$ slots).

### 3.4 Deep Dive: PostgreSQL CAS & Activation Snapshot Fencing

- **Why `READ COMMITTED` + Single-Row Workspace Mutex Beats `SERIALIZABLE` (SSI) Here:** PostgreSQL's Serializable Snapshot Isolation (`SERIALIZABLE`) detects rw-antidependency cycles across read/write sets and aborts transactions with `40001 serialization_failure`, requiring application retry loops even when unrelated queries read the table. For workspace extension activation, all mutations are naturally partitioned by `(tenant_id, owner_user_id, workspace_id)`. Locking a single dedicated row in `agent.ui_customization_workspace_state` via `SELECT ... FOR UPDATE` as the **very first statement** of every mutating transaction:
  1. Guarantees strict **linearizability** per workspace with zero cross-workspace contention.
  2. Eliminates lock-order deadlocks (`40P01`) because every mutation acquires the workspace fence row first, followed by releases sorted in ascending UUID order.
  3. Enables exact **Compare-And-Swap (CAS)** precondition checks (`expected_snapshot_revision`, `expected_revocation_epoch`, `expected_policy_version`, `expected_candidate_snapshot_sha256`) inside the locked transaction.
- **End-to-End Client Fencing (Kleppmann Pattern):** Every committed snapshot carries a strictly monotonic pair `(revocation_epoch, snapshot_revision)` plus `snapshot_sha256`. Clients persist this tuple alongside their LKG snapshot and silently drop any stale HTTP/SSE payload whose `(revocation_epoch, snapshot_revision)` is $\le$ the currently applied fence (except during an explicit re-authenticated `rollback`, which still *increments* `snapshot_revision` on the server so forward monotonicity is never violated).

---

## 4. Extension Compatibility Engine Specification (v2)

### 4.1 Full-Configuration Composition Plan Inputs

Every compatibility check (`POST /v1/ui/studio/compatibility/plan` and pre-commit verification inside `activate` / `disable` / `revoke` / `rollback`) operates on a **complete, self-contained workspace configuration**, never on an isolated single extension.

```json
{
  "$schema": "https://aiagent.local/schemas/composition-plan-input-v2.json",
  "schemaVersion": 2,
  "workspaceScope": {
    "tenantId": "01900000-0000-7000-8000-000000000001",
    "workspaceId": "01900000-0000-7000-8000-000000000002"
  },
  "fence": {
    "snapshotRevision": 14,
    "revocationEpoch": 3,
    "hostPolicyVersion": "2026.12.1",
    "catalogVersion": "aiagent.rich.v2"
  },
  "host": {
    "hostVersion": "2.0.0",
    "platform": "android",
    "viewport": {
      "formFactor": "compact",
      "widthPx": 390,
      "heightPx": 844,
      "imeActive": true,
      "safeAreaBottomPx": 34,
      "fontScale": 1.5,
      "prefersReducedMotion": false,
      "prefersHighContrast": false
    }
  },
  "activeTheme": {
    "releaseId": "0193a100-0000-7000-8000-000000000010",
    "extensionId": "builtin.dark",
    "version": "2.0.0",
    "artifactSha256": "<64-hex>",
    "resolvedTokens": {
      "color.bg": "#0F1117",
      "color.surface": "#181B24",
      "color.elevated": "#222634",
      "color.text": "#F3F4F6",
      "color.muted": "#9CA3AF",
      "color.accentSolid": "#4F46E5",
      "color.onAccent": "#FFFFFF",
      "color.border": "#374151"
    }
  },
  "enabledExtensions": [
    {
      "releaseId": "0193a100-0000-7000-8000-000000000021",
      "extensionId": "acme-labs.sprint-companion",
      "version": "1.2.0",
      "artifactSha256": "<64-hex>",
      "status": "ACTIVE",
      "approvedCapabilities": [
        "ui.slot.workspace_panels",
        "ui.slot.chat_header",
        "ui.slot.command_palette",
        "chat.read_meta",
        "storage.extension_prefs"
      ],
      "manifest": { "...": "ExtensionManifestV2" }
    }
  ],
  "userPreferences": {
    "slotOrderOverrides": {
      "workspace.panels": ["acme-labs.sprint-companion:board-panel"]
    },
    "exclusiveSlotOwners": {
      "home.layout": "builtin.home_layout",
      "workspace.dashboard": "builtin.workspace_hub"
    },
    "shortcutRemappings": {},
    "acknowledgedWarnings": [],
    "explicitDecisions": []
  },
  "proposedMutation": {
    "op": "activate",
    "targetReleaseId": "0193a100-0000-7000-8000-000000000099",
    "targetExtensionId": "acme-labs.release-tracker",
    "targetVersion": "1.0.0",
    "cascadeDisableConfirmed": false
  }
}
```

**Input Normalization Rules (Fail-Closed):**
- `enabledExtensions` is canonically sorted by `(extensionId, version, releaseId)` before hashing or evaluation.
- `activeTheme` is ALWAYS populated (defaulting to the active `builtin.*` theme if no custom Tier 0 theme is installed).
- Any `host.viewport` omission defaults to a **multi-profile sweep** across all 4 platforms (`desktop_egui`, `web_wasm_dom`, `android`, `ios`) and worst-case mobile constraints (`compact` 360px width, `imeActive = true`, `fontScale = 2.0`) so server-side activation catches mobile regressions even when triggered from Desktop!

---

### 4.2 Conflict Detection Matrix (All 11 Required Categories)

Every composition plan executes all 11 deterministic checkers in fixed order (`CAT-01` through `CAT-11`). Each checker is pure, side-effect-free, and produces zero or more `CompatibilityDiagnosticV2` records.

| Cat # | Category | Concrete Detection Rules & Invariants | Diagnostic Codes | Default Severity | Resolution / Repair Strategy |
|---|---|---|---|---|---|
| **01** | **ID / Route / Command Collisions** | 1. Duplicate `extension_id` across two distinct active releases.<br>2. Unprefixed or reserved prefix (`builtin.`, `core.`, `trusted.`, `host.`, `system.`, `aiagent.`) on third-party node, command, route, state, storage, or event IDs (R02 §5.2).<br>3. Exact route path collision (`/ext/<ext>/<path>`) or attempt to shadow core routes (`/`, `/chat`, `/space`, `/console`, `/settings`, `/marketplace`, `/studio`, `/auth`, `/recovery`).<br>4. Exact `commandId` collision across manifests. | `COMPAT_EXT_DUPLICATE_ACTIVE`<br>`COMPAT_NAMESPACE_RESERVED`<br>`COMPAT_ROUTE_COLLISION`<br>`COMPAT_COMMAND_COLLISION`<br>`COMPAT_NODE_ID_COLLISION` | `BLOCKED` (reserved/core shadow/duplicate active); `AUTO_RESOLVED` (same-extension version upgrade replaces older active release) | Upgrade automatically disables prior version of same `extension_id`; any cross-extension or core collision fails closed with `disable_extension` or `reject_manifest`. |
| **02** | **Slot Placement / Exclusive Conflicts** | 1. Unknown `slotId` (outside R02's 16 canonical slots) or forbidden mutation verb (`replace` on `Shared`, `append` on `Exclusive`).<br>2. Two active extensions claiming the same `Exclusive` slot (`home.layout` or `workspace.dashboard`) without an explicit `userPreferences.exclusiveSlotOwners` decision.<br>3. `Shared` slot aggregate item count exceeds platform cap (e.g., `mobile.bottom_navigation > 5` total or `> 2` ext; `chat.header.actions > 4` D/W or `> 2` Mobile).<br>4. `insert` referencing an absent/hidden `anchorId`.<br>5. `home.layout` omitting required `HomeComposerMount`. | `COMPAT_SLOT_UNKNOWN`<br>`COMPAT_SLOT_EXCLUSIVE_CONFLICT`<br>`COMPAT_SLOT_CAP_OVERFLOW`<br>`COMPAT_SLOT_ANCHOR_MISSING`<br>`COMPAT_SLOT_REQUIRED_MOUNT_MISSING` | `BLOCKED` (unknown slot, missing `HomeComposerMount`); `USER_DECISION` (exclusive slot conflict); `AUTO_RESOLVED` (shared cap overflow → overflow menu/drawer; missing anchor → fallback to `append`) | Deterministic 6-key `SlotSortKey` (R02 §4.4) partitions visible vs. overflow items; Exclusive conflict prompts `switch_exclusive_owner` vs. `keep_current_owner`. |
| **03** | **Theme + Extension Contrast / Visibility / Layout** | 1. Evaluate every extension surface's semantic color tokens (`fg`, `bg`, `badge`, `accent`, `border`) against the active Tier 0 Theme's resolved DTCG palette (R03 §3.1) using WCAG 2.2 sRGB luminance.<br>2. Normal text `< 4.5:1` (`< 7.0:1` when `prefersHighContrast` or `builtin.high_contrast`), UI/border/muted `< 3.0:1`, focus outline `< 2.0px`.<br>3. Unresolved DTCG token alias or hardcoded hex override that breaks contrast on Light/Dark/OLED theme switch.<br>4. Extension `z_index > 1000` or overlap with `TrustedShell` reserved top bar (`44px`). | `COMPAT_THEME_CONTRAST_FAIL`<br>`COMPAT_THEME_TOKEN_UNRESOLVED`<br>`COMPAT_THEME_HARDCODED_COLOR`<br>`COMPAT_THEME_ZINDEX_VIOLATION` | `BLOCKED` (Protected Shell overlap or unfixable contrast `< 3.0:1`); `AUTO_RESOLVED` (clamped semantic fallback token restores $\ge 4.5:1$); `WARNING` (muted/secondary contrast borderline `3.0..4.49:1`) | Remap offending extension surface token to host's high-contrast semantic fallback (`apply_contrast_fallback`) or prompt `switch_theme` / `disable_extension`. |
| **04** | **Shortcut Conflicts** | 1. Keybinding collides with immutable host/safety shortcuts (`Ctrl+Alt+Shift+R` Safe-Start, `Esc` Emergency Stop/Cancel, OS/IME reserved chords).<br>2. Two active extensions bind the identical key chord under overlapping `when` predicates (checked via boolean SAT on the $\le 8$-node `when` AST).<br>3. Two extensions register the identical `/trigger` in `composer.shortcuts`. | `COMPAT_SHORTCUT_PROTECTED`<br>`COMPAT_SHORTCUT_COLLISION`<br>`COMPAT_SLASH_TRIGGER_COLLISION` | `BLOCKED` (protected/safety shortcut override); `USER_DECISION` (overlapping key chord between two extensions); `AUTO_RESOLVED` (slash `/trigger` auto-disambiguated to `/<ext>:<cmd>` per R02 §4.3) | Offer `remap_shortcut` or `unbind_secondary_shortcut`; auto-namespace duplicate slash triggers with `AUTO_RESOLVED` diagnostic. |
| **05** | **State / Storage Write Conflicts** | 1. Extension writes to a state/storage key outside `state:<extension_id>:*` or `storage:<tenant>:<workspace>:<extension_id>:*` (R02 §5.2).<br>2. Two extensions attempt to write the same shared workspace preference or host setting key.<br>3. Storage key/value triggers `json_contains_secret_key` (`token`, `secret`, `password`, `cookie`, `apikey`, `authorization`, `credential`, `bearer`, `\u`-escaped variants).<br>4. Declared or observed persistent storage exceeds `64 KiB` per extension or `1 MiB` workspace aggregate. | `COMPAT_STATE_NAMESPACE_VIOLATION`<br>`COMPAT_STORAGE_WRITE_CONFLICT`<br>`COMPAT_STORAGE_SECRET_FORBIDDEN`<br>`COMPAT_STORAGE_QUOTA_EXCEEDED` | `BLOCKED` (namespace violation, secret key, quota exceeded); `USER_DECISION` (declared shared-preference conflict) | Fail closed on secret/namespace violations; offer `clear_extension_storage` or `disable_extension` on quota exhaustion. |
| **06** | **Dependency / SemVer / Cycle / Missing Conflicts** | 1. Run PubGrub CDCL solver over all `enabledExtensions` + `proposedMutation` dependencies (`dependencies: { "<ext_id>": "<semver_req>" }`).<br>2. Missing required dependency not installed/enabled in workspace.<br>3. SemVer 2.0.0 range unsatisfiable across two active extensions (e.g., `A` requires `C ^1.0.0`, `B` requires `C ^2.0.0`).<br>4. Cyclic dependency graph (`A -> B -> A`, detected via Tarjan SCC / DFS).<br>5. Dependency points to a `REVOKED`, `QUARANTINED`, or unapproved (`PREVIEW_READY`/`DRAFT`) release.<br>6. Disabling/revoking a release that still has active reverse dependents. | `COMPAT_DEP_MISSING`<br>`COMPAT_DEP_SEMVER_CONFLICT`<br>`COMPAT_DEP_CYCLE`<br>`COMPAT_DEP_REVOKED`<br>`COMPAT_DEP_UNAPPROVED`<br>`COMPAT_DEP_CASCADE_DISABLE_REQUIRED` | `BLOCKED` (cycle, revoked dependency, unsatisfiable SemVer); `USER_DECISION` (missing optional/installable dep, unapproved transitive dep, or manual disable requiring cascade disable) | Emit PubGrub derivation tree as `evidence`; propose `install_and_approve_dependency`, `upgrade_extension`, `pin_compatible_version`, or `cascade_disable_dependents`. |
| **07** | **Event Cycle / Amplification** | 1. Build static directed **Event Flow Graph** from manifest `contributes.events.emits` and `contributes.events.subscribes` (`evt:<ext>:<name>` and host events).<br>2. Detect any directed cycle (`E1 -> E2 -> E1`) that can trigger unbounded cascading re-renders or action loops.<br>3. Detect fan-out amplification factor $> 4$ (single event triggering $> 4$ downstream subscriptions or $> 16$ total surface patches per user gesture).<br>4. Subscription to another extension's private `evt:<other>:*` without explicit `event.subscribe.<other>` permission grant. | `COMPAT_EVENT_CYCLE`<br>`COMPAT_EVENT_AMPLIFICATION`<br>`COMPAT_EVENT_UNAUTHORIZED_SUB` | `BLOCKED` (event cycle, unauthorized cross-extension subscription); `WARNING` (high fan-out near cap, rate-limited at runtime to 30 updates/sec globally per R01 `SurfaceUpdateQueue`) | Break cycle by disabling one subscriber (`disable_extension`) or stripping non-essential event subscription; runtime enforces hard `MAX_EVENT_HOPS = 2`. |
| **08** | **Permission / Protected-UI / Scope Violations** | 1. Manifest requests capability not present in `approved_capabilities_json` or disallowed by `host_policy_version`.<br>2. Any attempt to mutate, hide, recolor, or overlap `trusted_shell.*` (`auth_status`, `emergency_stop`, `approval_banner`, `safe_start_banner`, `permission_badges`) or spoof protected actions (`ApproveToolIntent`, `DisableEmergencyStop`, etc.).<br>3. CUI-T18 violation (`wasmAllowed: true`, `scriptAllowed: true`, `<script>`, `<iframe>`, `eval`, inline `style=`, external CDN URL).<br>4. Cross-tenant / cross-workspace authority claim (`tenantId`, `userId`, `approvalGrant`). | `COMPAT_PERMISSION_UNAPPROVED`<br>`COMPAT_POLICY_DENIED`<br>`COMPAT_PROTECTED_UI_VIOLATION`<br>`COMPAT_CUI_T18_VIOLATION`<br>`COMPAT_AUTHORITY_CLAIM_FORBIDDEN` | `BLOCKED` (Protected UI, CUI-T18, Policy denied, Authority claim); `USER_DECISION` (unapproved capability escalation requiring explicit re-approval) | Trigger explicit capability re-approval modal (`request_capability_approval`) for valid escalations; fail closed permanently for Protected UI / CUI-T18 violations. |
| **09** | **Narrow Mobile / IME / Font-Scaling** | 1. Interactive control hit target below platform floor: `< 48dp` Android, `< 44pt` iOS, `< 44px` Mobile Web (R03 §2.3).<br>2. Fixed-width container or non-wrapping row/table exceeding `320px` compact viewport or overflowing at `200%` font scale (WCAG 2.2 SC 1.4.4) with CJK line-height `< 1.5`.<br>3. Composer/bottom-slot contribution occluding `#v8-composer` or ignoring `bottom_offset = max(keyboard_height, safe_area_bottom)` during CJK IME composition.<br>4. Attempt to convert `SpaceRailOrientation::LeftVertical` (`>= 64px`) to top-horizontal rail.<br>5. Essential action exposed only on `:hover` (no touch/tap affordance). | `COMPAT_MOBILE_TOUCH_TARGET`<br>`COMPAT_MOBILE_FONT_SCALE_OVERFLOW`<br>`COMPAT_MOBILE_IME_OCCLUSION`<br>`COMPAT_MOBILE_RAIL_INVARIANT`<br>`COMPAT_MOBILE_HOVER_ONLY_ACTION` | `BLOCKED` (IME occlusion, Discord rail violation); `AUTO_RESOLVED` (touch target padded to floor, toolbar collapsed to overflow sheet, hover action promoted to visible icon/long-press sheet); `WARNING` (dense table requires horizontal scroll on `compact`) | Apply platform adaptive projection (`collapse_to_overflow_sheet`, `enforce_touch_target_floor`) or exclude extension from `compact` viewport (`restrict_to_expanded_viewport`). |
| **10** | **CPU / RAM / Render / Net Budgets** | Aggregate across **all** active extensions + active theme:<br>1. **UI IR Nodes:** Single surface `<= 256` (v1) / `<= 512` post-repeat expansion (v2, R01); global active surfaces `<= 16`; global aggregate rendered nodes `<= 2048`.<br>2. **Memory / Payload:** Single manifest+bundle `<= 256 KiB` UTF-8; aggregate active workspace bundle payload `<= 2 MiB`; theme `assetRefs <= 32` (decoded image RAM cap `<= 16 MiB` desktop / `<= 8 MiB` mobile).<br>3. **Render / Update Rate:** Static expression AST depth `<= 4` (R01); total subscribed stream surfaces `<= 16`; global patch budget `<= 30/sec` (`100 ms` per-surface throttle).<br>4. **Network Egress:** Direct external URLs in IR/themes = `0` (strictly `artifact:` / `builtin:` / host-mediated tool intents only); `notifications.items <= 3/min/ext`. | `COMPAT_BUDGET_NODES_EXCEEDED`<br>`COMPAT_BUDGET_MEMORY_EXCEEDED`<br>`COMPAT_BUDGET_RENDER_RATE_EXCEEDED`<br>`COMPAT_BUDGET_NET_EGRESS_FORBIDDEN` | `BLOCKED` (net egress violation, hard global memory/surface cap exceeded); `WARNING` (`>= 80%` of global node/memory budget consumed) | Suggest disabling lowest-priority or unused extensions (`disable_extension`) or deferring panel activation via lazy `activationEvents`. |
| **11** | **Platform / API Incompatibility** | 1. Active `host.platform` not in manifest `platforms` list.<br>2. `host.hostVersion` fails manifest `minHostVersion` (or optional `maxHostVersion`) SemVer requirement.<br>3. Manifest `integrity.catalogId` (`aiagent.basic.v1` / `aiagent.rich.v2`) unsupported by `fence.catalogVersion`.<br>4. Manifest references a deprecated or removed slot/component/action kind for the target platform. | `COMPAT_PLATFORM_UNSUPPORTED`<br>`COMPAT_HOST_VERSION_MISMATCH`<br>`COMPAT_CATALOG_UNSUPPORTED`<br>`COMPAT_API_DEPRECATED` | `BLOCKED` (host version or catalog unsupported); `INFO` (extension cleanly skipped on unsupported platform when workspace spans multi-platform devices); `WARNING` (deprecated API used, scheduled for removal) | On multi-device workspaces, mark extension `INACTIVE_ON_PLATFORM` on unsupported devices without blocking activation on supported devices, unless the user is actively installing from that unsupported platform (`BLOCKED`). |

---

### 4.3 Machine-Readable Diagnostic Taxonomy & Schema

Every diagnostic emitted by the Compatibility Engine conforms to `CompatibilityDiagnosticV2` with exactly **5 ordered severities**:

| Severity | Numeric Rank | Activation Gate Behavior | Client UX Treatment |
|---|---|---|---|
| `INFO` | `0` | **Proceeds automatically** | Logged in Compatibility Inspector; hidden from blocking UI. |
| `AUTO_RESOLVED` | `1` | **Proceeds automatically** | Displayed as a collapsible summary badge (*"2 items auto-adjusted: 1 slash command namespaced, 1 header action moved to overflow"*). |
| `WARNING` | `2` | **Proceeds with non-blocking acknowledgment** (or auto-proceeds if previously acknowledged) | Amber banner in Preview/Activate dialog with explicit evidence and optional one-click repair. |
| `USER_DECISION` | `3` | **Paused — requires explicit structured user choice** before CAS activation can commit | Interactive resolution card presenting mutually exclusive `repairCandidates` (e.g., Choose Exclusive Owner, Approve Capabilities, Confirm Cascade Disable, Remap Shortcut). |
| `BLOCKED` | `4` | **Fail-closed — activation forbidden** (HTTP `409 COMPATIBILITY_BLOCKED`) | Red diagnostic card with exact offending extension/release, target, PubGrub/WCAG/budget evidence, and actionable repair candidates (e.g., Disable conflicting extension, Upgrade version). |

#### Canonical Diagnostic Schema (`CompatibilityDiagnosticV2`)

```json
{
  "diagnosticId": "diag_0193a100_cat06_001",
  "category": "CAT-06_DEPENDENCY_SEMVER",
  "code": "COMPAT_DEP_SEMVER_CONFLICT",
  "severity": "BLOCKED",
  "offendingExtensions": [
    {
      "extensionId": "acme-labs.release-tracker",
      "releaseId": "0193a100-0000-7000-8000-000000000099",
      "version": "1.0.0",
      "artifactSha256": "<64-hex>"
    },
    {
      "extensionId": "beta.notes",
      "releaseId": "0193a100-0000-7000-8000-000000000042",
      "version": "1.4.0",
      "artifactSha256": "<64-hex>"
    }
  ],
  "target": {
    "kind": "dependency",
    "id": "acme-labs.core",
    "pointer": "/dependencies/acme-labs.core"
  },
  "evidence": {
    "requiredRanges": {
      "acme-labs.release-tracker@1.0.0": "^2.0.0",
      "beta.notes@1.4.0": "^1.0.0"
    },
    "derivationChain": [
      "Because acme-labs.release-tracker 1.0.0 depends on acme-labs.core >=2.0.0 <3.0.0",
      "and beta.notes 1.4.0 depends on acme-labs.core >=1.0.0 <2.0.0,",
      "acme-labs.release-tracker 1.0.0 is incompatible with beta.notes 1.4.0."
    ],
    "availableVersions": ["1.3.0", "2.1.0"]
  },
  "repairCandidates": [
    {
      "repairId": "rep_upgrade_beta_notes",
      "action": "upgrade_extension",
      "label": "Upgrade beta.notes to 2.0.0 (compatible with acme-labs.core ^2.0.0)",
      "params": {
        "extensionId": "beta.notes",
        "targetReleaseId": "0193a100-0000-7000-8000-000000000088",
        "targetVersion": "2.0.0"
      },
      "resolvesDiagnosticIds": ["diag_0193a100_cat06_001"]
    },
    {
      "repairId": "rep_disable_beta_notes",
      "action": "disable_extension",
      "label": "Disable beta.notes 1.4.0",
      "params": {
        "extensionId": "beta.notes",
        "releaseId": "0193a100-0000-7000-8000-000000000042"
      },
      "resolvesDiagnosticIds": ["diag_0193a100_cat06_001"]
    }
  ],
  "explanationHuman": "Cannot activate acme-labs.release-tracker 1.0.0 because it requires acme-labs.core ^2.0.0, which conflicts with active beta.notes 1.4.0 (requires ^1.0.0)."
}
```

---

## 5. Deterministic Composition Pipeline & Pairwise Combinatorial Testing

### 5.1 6-Stage Deterministic Composition Pipeline

Given identical `CompositionPlanInput`, both the Python backend (`aiagent_domain.compatibility`) and native client (`client_core::extension_host`) MUST produce byte-identical `ResolvedCompositionPlan` JSON and identical `candidateSnapshotSha256`:

1. **Stage 1 — Canonical Input Ingestion & Pre-Parse Guard:** Validate strict JSON (no duplicate keys, no `NaN`/`Infinity`, UTF-8 byte cap), sort `enabledExtensions` by `(extensionId, version, releaseId)`, and compute `planInputSha256 = SHA256(JCS(normalized_input))`.
2. **Stage 2 — PubGrub SemVer 2.0.0 Resolution & Reverse-Dependency Check:** Resolve exact active version set (max 1 version per `extensionId`), detect cycles/missing/revoked/incompatible dependencies, and compute transitive reverse dependents if `op` is `disable` or `revoke`.
3. **Stage 3 — 11-Category Conflict Audit:** Run `CAT-01` through `CAT-11` in fixed numerical order; sort emitted diagnostics deterministically by `(severity_desc, category_asc, code_asc, target.id_asc, offending_ext_ids_asc)`.
4. **Stage 4 — Deterministic Resolution & Projection:**
   - Resolve `Exclusive` slots (`home.layout`, `workspace.dashboard`) to their single approved owner (or `builtin.*` fallback).
   - Sort every `Shared` slot using R02's total-order 6-key `SlotSortKey`: `(pin_tier, priority_group, order_weight, builtin_first, extension_id, contribution_id)`.
   - Partition visible vs. overflow items per platform cap; auto-disambiguate duplicate `/trigger` slash commands to `/<extension_id>:<command>`.
   - Apply contrast fallback tokens where `AUTO_RESOLVED` is permitted.
5. **Stage 5 — Aggregate Budget Verification:** Sum post-expansion IR nodes, surface count, bundle bytes, storage quotas, and event fan-out; emit `CAT-10` diagnostics if thresholds are exceeded.
6. **Stage 6 — Candidate Snapshot Digest Binding:** Serialize the resolved composition (`activeTheme`, `activeExtensions`, `slotAssignments`, `routeTable`, `commandTable`, `shortcutTable`, `effectivePermissions`, `fence`) using **RFC 8785 (JCS)** and compute `candidateSnapshotSha256 = SHA256(jcs_bytes)`.

### 5.2 Pairwise & High-Risk Combinatorial Verification Strategy (IPO/ACTS-Style)

Testing every combination of platforms, viewports, themes, accessibility modes, extension archetypes, and lifecycle operations via Cartesian product yields $4 \times 3 \times 4 \times 4 \times 6 \times 5 = 5,760$ scenarios—too slow for PR CI. Borrowing NIST ACTS / IPOG (`Lei et al., 2007`):

| Parameter Axis | Discrete Values (Equivalence Classes) |
|---|---|
| `P1: Platform` | `desktop_egui`, `web_wasm_dom`, `android`, `ios` |
| `P2: Viewport / Input` | `expanded_pointer`, `medium_touch`, `compact_touch_ime_active` |
| `P3: Active Theme` | `builtin.dark`, `builtin.light`, `builtin.oled`, `builtin.high_contrast` |
| `P4: Font Scale & A11y` | `scale_100_default`, `scale_200_cjk`, `reduced_motion`, `high_contrast_os` |
| `P5: Extension Archetype` | `shared_slot_panel`, `exclusive_home_layout`, `slash_and_shortcut`, `event_subscriber`, `dep_chain_leaf`, `budget_heavy_surface` |
| `P6: Lifecycle / Fault Op` | `activate_clean`, `upgrade_semver`, `conflict_exclusive`, `disable_cascade`, `revoke_epoch_bump`, `stale_cas_drift` |

- **2-Way (Pairwise) IPOG Covering Array:** Covers **100% of all pairwise interactions** across `P1..P6` in **~36 deterministic test vectors** (with forbidden-combination constraints, e.g., `desktop_egui` excludes `compact_touch_ime_active` unless explicitly testing narrow window resize).
- **Targeted 3-Way Risk Slices ($t = 3$):** Add **18 high-risk 3-way vectors** specifically covering:
  1. `(Platform={android, ios} × Viewport=compact_touch_ime_active × FontScale=scale_200_cjk)` with composer/bottom-nav extensions (`CAT-09`).
  2. `(ActiveTheme={light, high_contrast} × ExtensionArchetype=shared_slot_panel × FontScale=high_contrast_os)` (`CAT-03`).
  3. `(ExtensionArchetype=dep_chain_leaf × Lifecycle={disable_cascade, revoke_epoch_bump, stale_cas_drift})` (`CAT-06` + CAS fencing).
- **Dual-Engine Parity Gate:** All ~54 generated vectors are committed as deterministic JSON fixtures in `ui-shared/fixtures/compatibility-v2/ipog_matrix.json` and executed identically by both `pytest` (Python backend) and `cargo test` (`client-ui-model` / `client-core`), asserting **0-diff** on `candidateSnapshotSha256`, `highestSeverity`, and sorted `diagnostics[].code`.

---

## 6. Candidate Snapshot Digest Binding & PostgreSQL CAS Activation

### 6.1 Additive Database Schema Proposal (`0065_ui_customization_composition_snapshots.up.sql` — Design Only)

To preserve 100% backward compatibility with `0064_ui_customization_releases.up.sql` while closing the single-slot and TOCTOU gaps, we propose three additive tables (all scoped by `(tenant_id, owner_user_id, workspace_id)` with FORCED RLS matching `0064`):

```sql
-- 1. Single-row workspace concurrency fence & snapshot pointer (eliminates deadlocks)
CREATE TABLE agent.ui_customization_workspace_state (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  active_snapshot_id uuid,
  lkg_snapshot_id uuid,
  previous_snapshot_id uuid,
  snapshot_revision bigint NOT NULL DEFAULT 1 CHECK (snapshot_revision >= 1),
  revocation_epoch bigint NOT NULL DEFAULT 1 CHECK (revocation_epoch >= 1),
  host_policy_version text NOT NULL DEFAULT '2026.12.1',
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, owner_user_id, workspace_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

-- 2. Immutable content-addressed composition snapshots
CREATE TABLE agent.ui_customization_snapshots (
  id uuid PRIMARY KEY,
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  snapshot_revision bigint NOT NULL CHECK (snapshot_revision >= 1),
  revocation_epoch bigint NOT NULL CHECK (revocation_epoch >= 1),
  snapshot_sha256 text NOT NULL CHECK (length(snapshot_sha256) = 64),
  plan_input_sha256 text NOT NULL CHECK (length(plan_input_sha256) = 64),
  active_theme_release_id uuid REFERENCES agent.ui_customization_releases(id) ON DELETE RESTRICT,
  active_extension_release_ids_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  resolved_composition_json jsonb NOT NULL,
  diagnostics_json jsonb NOT NULL DEFAULT '[]'::jsonb,
  mutation_op text NOT NULL CHECK (mutation_op IN ('activate','upgrade','disable','revoke','quarantine','rollback','theme_switch')),
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, owner_user_id, workspace_id, snapshot_revision),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);

-- 3. Normalized dependency edges for O(E) reverse-dependency lookup on disable/revoke
CREATE TABLE agent.ui_customization_release_dependencies (
  tenant_id uuid NOT NULL,
  owner_user_id uuid NOT NULL,
  workspace_id uuid NOT NULL,
  release_id uuid NOT NULL REFERENCES agent.ui_customization_releases(id) ON DELETE CASCADE,
  depends_on_extension_id text NOT NULL CHECK (length(depends_on_extension_id) BETWEEN 1 AND 128),
  semver_req text NOT NULL CHECK (length(semver_req) BETWEEN 1 AND 128),
  optional boolean NOT NULL DEFAULT false,
  PRIMARY KEY (release_id, depends_on_extension_id),
  FOREIGN KEY (tenant_id, owner_user_id, workspace_id)
    REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT
);
CREATE INDEX ui_customization_release_deps_reverse_idx
  ON agent.ui_customization_release_dependencies (tenant_id, owner_user_id, workspace_id, depends_on_extension_id);
```

### 6.2 CAS Activation Transaction Protocol (TOCTOU Prevention)

Every mutating lifecycle request (`POST /v1/ui/studio/snapshots/commit` or upgraded `/activate`, `/disable`, `/rollback`) MUST carry the client's CAS fence obtained from `POST /v1/ui/studio/compatibility/plan`:
- `expectedSnapshotRevision: int`
- `expectedRevocationEpoch: int`
- `expectedPolicyVersion: str`
- `expectedCandidateSnapshotSha256: str` (64-hex RFC 8785 JCS SHA-256)
- `explicitDecisions: list[UserDecisionResolution]` (only when plan had `USER_DECISION`)

**Server Transaction Steps (`READ COMMITTED`):**

1. **Acquire Single-Row Workspace Mutex First:**
   ```sql
   -- Cold-start safe upsert then row lock:
   INSERT INTO agent.ui_customization_workspace_state (tenant_id, owner_user_id, workspace_id)
   VALUES (%s, %s, %s) ON CONFLICT DO NOTHING;

   SELECT * FROM agent.ui_customization_workspace_state
   WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
   FOR UPDATE;
   ```
   *(All lifecycle mutations — `activate`, `disable`, `quarantine`, `revoke`, `rollback` — acquire this exact row first, completely eliminating lock-order deadlocks.)*
2. **Verify CAS Fence (Fail-Closed on Any Drift):**
   - If `row.snapshot_revision != expectedSnapshotRevision` OR `row.revocation_epoch != expectedRevocationEpoch` OR `row.host_policy_version != expectedPolicyVersion`:
     - Rollback transaction immediately and return `HTTP 409 SNAPSHOT_DRIFT_REVALIDATE_REQUIRED` with `{ currentSnapshotRevision, currentRevocationEpoch, currentHostPolicyVersion }`.
     - The client MUST re-run `/compatibility/plan` against the fresh state and re-present any changed diagnostics or capability prompts before retrying.
3. **Lock Participating Releases in Canonical UUID Order:**
   - `SELECT * FROM agent.ui_customization_releases WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND (status='ACTIVE' OR id = ANY(%s)) ORDER BY id ASC FOR UPDATE;`
   - Verify no participating release is `REVOKED` or `QUARANTINED`, every release's `artifact_sha256` matches stored `artifact_json`, and `requested_capabilities_json <= approved_capabilities_json`.
4. **Re-Run Compatibility Engine Inside the Locked Transaction:**
   - Execute the 6-stage deterministic pipeline over the locked live rows + `explicitDecisions`.
   - Assert `highestSeverity NOT IN ('BLOCKED', 'USER_DECISION')`.
   - Assert `computed.candidateSnapshotSha256 == expectedCandidateSnapshotSha256`. Any mismatch returns `HTTP 409 CANDIDATE_DIGEST_MISMATCH` (proving state drifted or payload was tampered between plan and commit).
5. **Atomic Snapshot Commit & Fence Increment:**
   - `new_revision = row.snapshot_revision + 1`
   - Insert immutable row into `agent.ui_customization_snapshots`.
   - Update `agent.ui_customization_releases` statuses (`ACTIVE` / `DISABLED`) to match the resolved set.
   - Update `agent.ui_customization_workspace_state` setting `previous_snapshot_id = active_snapshot_id`, `lkg_snapshot_id = active_snapshot_id` (if prior snapshot was healthy), `active_snapshot_id = new_snapshot_id`, `snapshot_revision = new_revision`, `updated_at = now()`.
   - Mirror `active_release_id` / `revision` into legacy `agent.ui_customization_installs` for v1 client backward compatibility.
6. **Commit & Broadcast:** Emit SSE event `ui.customization.snapshot_committed` with `{ snapshotId, snapshotRevision, revocationEpoch, snapshotSha256 }`.

### 6.3 Atomic Client Snapshot Swap & LKG Recovery

On Desktop (`egui`), Web (WASM DOM), Android (WebView/JNI), and iOS (`WKWebView`/FFI):
1. **Monotonic Fence Check:** Reject any incoming snapshot where `(incoming.revocation_epoch, incoming.snapshot_revision) <= (local.revocation_epoch, local.snapshot_revision)`.
2. **Integrity & Policy Verification:** Recompute `SHA256(JCS(incoming.resolved_composition))` and assert equality with `incoming.snapshot_sha256`; verify CUI-T18 (`wasmAllowed == false`, `scriptAllowed == false`) and `TrustedShellViewModel::verify_invariants()`.
3. **Off-State Staging:** Construct `next_theme: ThemeSnapshot` and `next_extension_host: ExtensionHostState` (including all 16 projected `SlotRegistry` views) without mutating live `AppState`.
4. **Single-Tick Atomic Swap:** Dispatch `Action::ApplyCompositionSnapshot { next_theme, next_extension_host, fence }` so theme tokens, slot assignments, routes, commands, and shortcuts swap in **one frame**—never rendering half-old/half-new state.
5. **Safe-Start & Fault Rollback:** Persist verified snapshot atomically via `SafeStartController` (`temp + sync_all + rename` on Desktop/Mobile; atomic IndexedDB tx on Web). If rendering throws a fault or crashes `>= 3` times (`MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`), automatically revert to `lkg_snapshot` (or `builtin_only` Safe Mode) and report quarantine to the backend.

### 6.4 Safe Cascading Disable on Dependency Removal & Revocation

Let $G_{\text{active}}$ be the directed dependency graph among currently `ACTIVE` releases in the workspace (where edge $u \to v$ means active release $u$ depends on extension $v$).

| Trigger | Graph Traversal | Consistency & UX Guarantee |
|---|---|---|
| **Manual Disable (`op = disable` of `X`)** | Compute reverse-reachable set $R(X) = \{ u \in G_{\text{active}} \mid u \leadsto X, u \neq X \}$ in reverse topological order (leaves first). | - If $R(X) = \emptyset$: disable `X` directly in CAS snapshot.<br>- If $R(X) \neq \emptyset$ and `cascadeDisableConfirmed == false`: `/plan` emits `USER_DECISION` (`COMPAT_DEP_CASCADE_DISABLE_REQUIRED`) listing every affected extension in $R(X)$ with repair candidate `cascade_disable_dependents`.<br>- If `cascadeDisableConfirmed == true`: disable $R(X) \cup \{X\}$ atomically in **one** CAS snapshot (`snapshot_revision + 1`). |
| **Revocation (`op = revoke` of `X`) or Crash Quarantine (`op = quarantine` of `X`)** | Compute $R(X)$ inside the `FOR UPDATE` workspace transaction. | **Security & stability override user confirmation (Fail-Closed):**<br>1. Increment `revocation_epoch = revocation_epoch + 1` (on revoke) AND `snapshot_revision = snapshot_revision + 1`.<br>2. Mark `X` as `REVOKED` (or `QUARANTINED`) and **immediately cascade-disable every $u \in R(X)$** (`status = 'DISABLED'`, reason `dependency_revoked:<X>` or `dependency_quarantined:<X>`) in the **same atomic transaction**.<br>3. If `X` owned an `Exclusive` slot (`home.layout` or `workspace.dashboard`), revert that slot to LKG or `builtin.*` in the same snapshot.<br>4. Record all cascaded release IDs in the snapshot diagnostics and `ui_customization_revocations` audit trail so clients display a clear post-action notice without ever executing an orphaned dependent. |

---

## 7. Implementation Roadmap & Parity Checklist (For Downstream Implementation Waves)

1. **Backend Migration (`0065`):** Add `ui_customization_workspace_state`, `ui_customization_snapshots`, and `ui_customization_release_dependencies` with FORCED RLS and strict SemVer 2.0.0 validation on new v2 releases.
2. **Shared Parity Core (`aiagent_domain/compatibility.py` + `client-ui-model/src/compatibility.rs`):** Implement strict SemVer 2.0.0, bounded PubGrub CDCL resolver, all 11 conflict checkers, 5-level `CompatibilityDiagnosticV2`, and RFC 8785 JCS canonical hashing.
3. **API Endpoints (`ui_customization_routes.py`):** Add `POST /v1/ui/studio/compatibility/plan` and CAS-fenced `POST /v1/ui/studio/snapshots/commit`; upgrade existing `/activate`, `/disable`, `/quarantine`, `/revoke`, `/rollback` to acquire the single-row workspace fence first and execute cascading disables atomically.
4. **CI Combinatorial Harness:** Commit the ~54 IPOG 2-way + 3-way vectors in `ui-shared/fixtures/compatibility-v2/ipog_matrix.json` and enforce 0-diff parity between `pytest` and `cargo test`.
