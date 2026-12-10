# R05: Recovery, Extension Bisect, Delta Debugging, Watchdog & Performance

- **Campaign:** AI Customization Platform 2.0 (`integration/customization-platform-v2`)
- **Base Commit:** `1bf7e4a6d750230467c01ba49348218b3cf7d34b` (PR #168 HEAD)
- **Date:** 2026-12-10
- **Author Role:** R05 (Research & Audit: Recovery, Extension Bisect, Delta Debugging, Watchdog & Performance)
- **Alignment:** Harmonized with `R01-ui-ir-and-oss.md` (UI IR v2 budgets & `RejectCode`s), `R02-extension-host-and-slots.md` (16 canonical slots, Protected Shell invariants, Manifest v2), and `R03-platforms-tokens-and-policies.md` (4-platform parity & verified assets).

---

## 1. Executive Summary

Platform 2.0 transitions `client-ui-rs` from a single-theme customization model to a multi-extension, multi-slot UI customization architecture spanning Desktop (`egui`), Web (`wasm32` DOM), Android, and iOS. While the current repository already enforces strong single-theme Safe-Start primitives (`client-theme`), strict security fencing (`client-runtime`), and honest 60 Hz performance verdict gating (`r8_final_perf_verdict.py`), auditing the codebase reveals **seven structural recovery and performance gaps** that must be closed before enabling third-party extensions at scale:

1. **Theme-only LKG & split Safe-Start implementations:** Desktop persists a single theme in `lkg.json`, Web maintains an unrelated in-memory `SafeStartState` in `client-core`, and Mobile (`client-app-ios`, `client-mobile-shell`) tracks only a boolean `safe_start_active` flag.
2. **Premature LKG promotion:** Desktop calls `mark_startup_succeeded()` on the very first painted frame (`state.rs:341-346`) and immediately on `switch_builtin_theme()` (`state.rs:353`), allowing post-paint crashes to poison LKG.
3. **Storage & crash-marker races:** `FsThemeStorage::write_atomic` uses a PID-only temp filename (thread race) without parent-directory `fsync`; `begin_startup()` deletes `startup_attempt.json` before persisting quarantine and hardcodes `attempt_count: 1`.
4. **No restore-time revocation/permission/dependency verification & sync un-quarantine risk:** Local LKG restore checks only theme schema validity and SHA-256; it does not check `revocation_epoch`, local revocation tombstones, capability downgrades, or extension dependencies, nor does `sync.rs` prevent server state from silently un-quarantining locally crashed artifacts.
5. **No multi-extension fault isolation or diagnostics:** No Extension Bisect (for single-fault isolation) and no bounded Delta Debugging (`ddmin`) for 2-extension or theme+extension interaction faults.
6. **No per-extension error boundary, watchdog, or global fairness scheduler:** Existing `SurfaceUpdateQueue` caps (16 surfaces, 30 updates/s) are global only; a single misbehaving extension can starve siblings or exhaust frame budgets.
7. **Incomplete benchmark coverage for 100+ extensions:** `bench.rs` lacks `p50`/`p99`, Desktop RSS tracking, installed-vs-enabled scaling profiles, slot composition latency, and watchdog overhead verification.

This report delivers: (a) a line-referenced audit of the existing codebase, (b) an upstream OSS/academic design audit (VS Code Extension Bisect, Firefox Troubleshoot Mode, Zeller's `ddmin` / `ProbDD`), and (c) concrete, implementable specifications for Whole-Configuration Content-Addressed LKG, Watchdog & Resource Budgets, Safe Mode, Fault Isolation (Bisect + Bounded `ddmin`), and Performance Measurement & Budgets.

---

## 2. Audit of Existing Codebase

### 2.1 Safe-Start, Snapshot & Storage (`client-theme`, `client-core`, Platform Shells)

| File | Current Capability | Verified Gaps for Platform 2.0 |
|---|---|---|
| `client-ui-rs/crates/client-theme/src/safe_start.rs` (342 lines) | `SafeStartController` over `ThemeStorage` (`lkg.json`, `startup_attempt.json`, `quarantine.json`); SHA-256 integrity check on `LkgPointer`; fallback chain `Requested -> LastKnownGood -> BuiltinSafeStart` (`builtin_dark()`). | 1. **Theme-only `LkgPointer`** (`lines 18-22`): cannot snapshot enabled extensions, versions, slot bindings, or settings.<br>2. **Hardcoded `attempt_count: 1`** (`line 174`): no consecutive crash-loop counter across restarts.<br>3. **Crash-marker loss window** (`lines 210 vs 224/315`): removes `startup_attempt.json` *before* writing updated `quarantine.json`; a crash between those lines erases crash evidence.<br>4. **No revocation/scope/capability check on LKG restore** (`lines 257-312`): only calls `parse_and_validate_theme()`. |
| `client-ui-rs/crates/client-theme/src/snapshot.rs` (341 lines) | Compile-time `ProtectedPalette::BUILTIN` (WCAG $\ge 4.5:1$ verified) and `ProtectedShellInvariants` (`allow_hide_approval_or_stop = false`, `allow_mutate_layout_shell = false`, `protected_button_opacity = 1.0`). | Strong invariant foundation; needs to be embedded into a whole-configuration `ConfigSnapshotV2` where Protected Shell remains strictly host-owned independent of themes and extensions. |
| `client-ui-rs/crates/client-theme/src/storage.rs` (201 lines) | Platform-agnostic `ThemeStorage` trait (`read`, `write_atomic`, `remove`), `MemoryThemeStorage`, and `FsThemeStorage` (key traversal validation, temp-file + `sync_all` + `rename`). | 1. **Same-process temp file collision** (`line 178`): `.{file_name}.tmp.{pid}` lacks thread ID / monotonic nonce.<br>2. **Missing directory `fsync`** (`line 188`): `std::fs::rename` is not followed by parent-directory `fsync`, risking lost pointer updates on power loss (ext4/XFS/APFS).<br>3. **No content-addressed blob store or multi-generation LKG ring.** |
| `client-ui-rs/crates/client-app-desktop/src/state.rs` (`lines 122-137`, `333-359`) | Wires `SafeStartController::new(theme_dir)`, calls `begin_startup()` on launch, and `mark_first_frame_succeeded()` on first frame. | **Premature LKG promotion:** `mark_startup_succeeded()` runs on frame 1 (`line 343`) and synchronously inside `switch_builtin_theme()` (`line 353`) before stability is proven. A delayed crash (SSE burst, first interaction) poisons LKG. |
| `client-ui-rs/crates/client-core/src/product_workspace.rs` (`lines 246-280`) & `client-app-web/src/lib.rs` (`lines 6230-6259`) | Separate `SafeStartState` with `MAX_STARTUP_ATTEMPTS_BEFORE_SAFE_MODE = 3`, `?safe_mode=1`, `emergency_stopped`, and secret-stripping legacy `localStorage` migration. | **Architectural split:** Web does not use `SafeStartController` or SHA-256 verified atomic LKG snapshots; `quarantined_ids` are raw strings without digest/reason/timestamp metadata. |
| `client-app-ios/src/parity.rs` (`line 160`) & `client-mobile-shell/src/parity.rs` (`line 208`) | Boolean `safe_start_active: bool` toggled by `StudioEnterSafeStart` action. | No persistent boot attempt marker, no LKG snapshot storage adapter (Keychain/AppGroup/Android AppDir), and no automatic crash-loop detection on mobile. |

### 2.2 Runtime Security Fencing, Studio Lifecycle & Sync (`client-runtime`)

| File | Current Capability | Verified Gaps for Platform 2.0 |
|---|---|---|
| `client-ui-rs/crates/client-runtime/src/scope.rs` (230 lines) | `RuntimeScopeEnvelope` enforces `session_epoch`, `revocation_epoch` (`response.revocation_epoch < self.revocation_epoch`), `principal`, `RuntimeScope` (`account_id`, `tenant_id`, `workspace_id`, `channel_id`, `task_id`), and `TransportIdentityEnvelope` (`A -> B -> A` origin switch protection). Redacts `RuntimeCredentials` in `Debug`. | Fencing is applied to live async responses, **not** yet bound into persisted local LKG snapshots or local quarantine/revocation ledgers. Switching tenant/account/origin must never restore another principal's LKG. |
| `client-ui-rs/crates/client-runtime/src/studio.rs` (194 lines) | `StudioRuntimeCommand` (`RefreshState`, `Generate`, `Preview`, `Approve`, `Install`, `Activate`, `Revoke`, `Rollback`) enforces `confirm_reauth=true` on rollback and `expected_artifact_sha256` digest verification. | 1. No `Quarantine` command in `StudioRuntimeCommand` (even though backend exposes `POST /v1/ui/studio/releases/{id}/quarantine`).<br>2. `Rollback` targets a single `target_release_id` rather than a whole-configuration snapshot.<br>3. No commands for Bisect or Delta Debugging sessions. |
| `client-ui-rs/crates/client-runtime/src/sync.rs` (168 lines) | `perform_full_sync()` fetches auth session, chats, spaces, channels, messages, activity, and `StudioStateDto`; `ModelCatalogDto` fails closed when `gateway_connected == false`. | No reconciliation rules between server `StudioStateDto` and local `QuarantineRecord`s or local LKG: a full sync could overwrite local active state and **un-quarantine** a device-crashing extension unless monotonic merge + local quarantine precedence are enforced. |

### 2.3 Benchmarks, Soak & Fault Tests (`bench.rs`, `backend/tests/`)

| File | Current Capability | Verified Gaps for Platform 2.0 |
|---|---|---|
| `client-ui-rs/crates/client-app-desktop/src/bench.rs` (193 lines) & `main.rs` (`lines 1-120`) | `ProductFrameTelemetry<128>` (O(1) stack ring buffer, zero heap allocation in normal mode); `BenchTracker` (only allocated when `--bench-*` active, cleanly halted via `stop()`); `DesktopBenchReport` JSON with `first_interactive_ms`, `update_cpu_{mean,p95,max}_ms`, `frame_interval_{mean,p95,max}_ms`, `scroll_anchor_preserved`, `safe_start_source`. | Missing: (1) `p50` and `p99` percentiles, (2) Desktop RSS / memory delta measurement, (3) installed vs enabled extension counts, (4) slot composition & expression evaluation latency, (5) watchdog throttle/quarantine counters, (6) cold vs warm start breakdown, (7) SSE & input latency. |
| `backend/tests/r8_final_perf_verdict.py` (130 lines) | Strict 5-tier verdict classifier (`FORMAL_PASS`, `PROVISIONAL_PASS`, `REGRESSION_GUARD_PASS`, `DEGRADED`, `NOT_RUN`), separating formal 60 Hz (`<= 16.7ms` p95), jitter-aware (`<= 18.0ms`), and CI regression guard (`<= 50.0ms`), plus `read_chromium_rss_bytes()`. | Excellent gating pattern to **preserve and extend** with extension composition, RSS ceiling, and watchdog enforcement sub-checks. |
| `backend/tests/test_rust_web_scale_and_soak_pg.py` (2,054 lines) | F3-01 (10k PG15 history + virtualized scroll + p50/p95/p99 + input latency + RSS), F3-02 (50Hz/100Hz synthetic SSE + IME), F3-03 (E2E production runtime SSE), F3-05 (configurable continuous mixed-traffic soak, 3,600s formal target, honest partial reporting, injected 503 drops). | Zero multi-extension soak or 100-installed / N-enabled scale profiles yet; must add extension-host composition, overflow, and faulty-extension watchdog stress scenarios. |
| `backend/tests/test_ui_customization_api.py` (`lines 553-626`) | `test_rollback_reauth_quarantine_lkg_and_revocation_epoch_fence` verifies `403 REAUTH_REQUIRED`, quarantine -> atomic LKG restore, `409 RELEASE_QUARANTINED`, revoke -> `revocationEpoch` increment + clearing active/LKG + `410 RELEASE_REVOKED`. | Backend single-release semantics are solid; must extend to whole-configuration snapshots, client revocation tombstone sync, and multi-extension rollback. |
| `backend/tests/test_runtime_faults.py` & `test_runtime_pause_revocation.py` | Comprehensive worker-kill, checkpoint-corruption, stale-claim, and revocation-before-claim tests. | Sets the fail-closed reliability bar for the platform; Extension Host recovery tests should mirror this exact fault-injection rigor. |

---

## 3. Upstream OSS & Reference Design Audit

### 3.1 Summary Matrix

| Reference System | Source URL | Version / Tag Audited | License | Adoption Decision | Integration Mode | Primary Risks |
|---|---|---|---|---|---|---|
| **VS Code Extension Bisect** | [microsoft/vscode](https://github.com/microsoft/vscode) (`src/vs/workbench/contrib/extensions/browser/extensionBisect.ts`), [Blog](https://code.visualstudio.com/blogs/2021/02/16/extension-bisect) | Introduced v1.53–v1.54 (Feb 2021); active through `main` (2026) | **MIT** | **Adopt (Tier-1 single-fault isolation)** | **Design-borrowing** (clean Rust state machine; zero upstream JS code ported) | Fails to isolate multi-extension (2+) or theme+extension interaction bugs; user misreporting on flaky faults. |
| **Firefox Troubleshoot Mode / Safe Mode** | [Mozilla Support](https://support.mozilla.org/en-US/kb/troubleshoot-extensions-themes-to-fix-problems), [Crash Reporter Docs](https://firefox-source-docs.mozilla.org/toolkit/crashreporter/crashreporter/index.html), [Bugzilla #745154](https://bugzilla.mozilla.org/show_bug.cgi?id=745154), [Bugzilla #1440573](https://bugzilla.mozilla.org/show_bug.cgi?id=1440573) (`nsAppRunner.cpp`, `nsAppStartup.cpp`) | Firefox 88+ Troubleshoot Mode; Gecko `mozilla-central` (FF 129–149) | **MPL-2.0** | **Adopt (startup markers, stability window, crash-loop threshold, out-of-band triggers)** | **Design-borrowing** (MPL-2.0 is file-level copyleft; zero C++ code ported) | False positives if clean user quit within stability window increments crash counter (cf. Zotero/Gecko `recent_crashes` bug); enterprise policy bypass if triggers aren't gated cleanly. |
| **Zeller's Delta Debugging (`ddmin`)** | [Zeller & Hildebrandt, IEEE TSE 28(2), 2002](https://www.st.cs.uni-saarland.de/papers/tse2002/), [uds-se/debuggingbook](https://github.com/uds-se/debuggingbook/blob/master/LICENSE.md) | TSE 2002 algorithm; Debugging Book `master` | **MIT** (code) / **CC BY-NC-SA 4.0** (book text) | **Adopt (Tier-2 bounded multi-fault isolation)** | **Design-borrowing** (clean Rust implementation from paper specification) | Worst-case $O(N^2)$ tests; non-monotonic or non-deterministic (flaky) faults can mis-converge without explicit retry/inconclusive guards. |
| **Probabilistic Delta Debugging (`ProbDD`)** | [Wang et al., ESEC/FSE 2021](https://doi.org/10.1145/3468264.3468625) | ESEC/FSE 2021 paper | Academic paper (algorithmic) | **Defer / Reject for v2.0 interactive UI** | N/A (future CI-only candidate) | Non-intuitive test ordering for human-in-the-loop prompts; marginal gain for small $N \le 50$ extension sets compared to classic `ddmin`. |

### 3.2 Detailed Audit: VS Code Extension Bisect

- **How it works:** Persists a `BisectState` (`extensions: string[]`, `low`, `high`, `mid`) in workbench storage. On start, it disables half of the enabled extensions via a transient bisect overlay (`EnablementState.DisabledByEnvironment` / `isDisabledByBisect`), leaving the user's true enablement preferences intact. After each reload/step, the user reports `"Good"` (bug gone -> culprit is in the disabled half), `"Bad"` (bug still present -> culprit is in the active half), or `"Stop"`. Converges in $\lceil \log_2 N \rceil$ steps (e.g., $\le 6$ steps for 50 enabled extensions, $\le 7$ for 100). If the bug persists even with all extensions disabled, it immediately concludes the fault is in the core host rather than an extension.
- **What we borrow:**
  1. **Non-destructive transient overlay:** Bisect never permanently mutates the user's LKG or normal enablement list until the culprit is identified and the user clicks *Disable & Quarantine*.
  2. **Pre-flight baseline check:** First verify the issue disappears with all third-party extensions disabled (Safe Mode check); if it still reproduces, abort bisect immediately and label as `HOST_CORE_ISSUE`.
  3. **Hot-swap + cold-restart duality:** Because Platform 2.0 extensions are declarative UI IR v2 + theme tokens (no arbitrary native code), interactive UI/layout faults can bisect via **in-process Extension Host snapshot swaps** (~50 ms) without restarting the app, while startup/boot crashes use persisted `BisectSession` across cold restarts.
- **What we reject:** Relying solely on binary search. If Extension A + Extension B jointly cause a slot overflow or interaction fault (neither fails alone), binary search will observe `"Good"` on both halves and either stall or blame an innocent extension. We therefore pair Bisect (Tier-1) with bounded `ddmin` (Tier-2).

### 3.3 Detailed Audit: Firefox Troubleshoot Mode / Safe Mode

- **How it works:** Gecko's `nsAppStartup.cpp` tracks `toolkit.startup.recent_crashes` via `TrackStartupCrashBegin()` at boot and clears it only after a stability dwell period (~30 seconds of healthy operation) rather than on first paint. When `recent_crashes > toolkit.startup.max_resumed_crashes` (default `3`), `mIsSafeModeNecessary` forces Troubleshoot Mode (`nsAppRunner.cpp`). Users can also invoke it out-of-band via `-safe-mode`, `MOZ_SAFE_MODE_RESTART`, or holding Shift (Windows/Linux) / Option (macOS) at launch. Troubleshoot Mode disables all extensions, switches to the default theme, and ignores custom stylesheets (`userChrome.css`) and layout persistence (`xulstore.json`).
- **What we borrow:**
  1. **Stability-window promotion:** Never clear the boot marker or promote LKG on frame 1; require *both* `FirstFramePainted` and a stability dwell window (15 seconds of healthy uptime) or a clean user-initiated shutdown after first paint.
  2. **Clean-exit guard:** Explicitly record `clean_shutdown = true` during graceful exit (`Ctrl+Q`, window close, OS lifecycle stop) so a user who opens and immediately closes the app within 15s does **not** increment the crash counter (avoiding the known Gecko/Zotero false-positive pitfall).
  3. **Multi-channel out-of-band Safe Mode entry:** CLI `--safe-mode` & Shift/Option launch on Desktop, `?safe_mode=1` on Web, recovery launch intent on Mobile, plus automatic crash-loop escalation.
- **What we reject:** Disabling hardware acceleration or JIT (not applicable to our declarative UI IR architecture) and requiring a modal blocking dialog before rendering the recovery UI.

### 3.4 Detailed Audit: Zeller's Delta Debugging (`ddmin`)

- **How it works:** Given a failing configuration set $C = \{e_1, \dots, e_k, \text{theme}\}$ and a test oracle $\text{test}(S) \in \{\text{PASS}, \text{FAIL}, \text{UNRESOLVED}\}$, `ddmin` starts with granularity $n = 2$ and partitions $C$ into $n$ disjoint subsets $\Delta_1, \dots, \Delta_n$ with complements $\nabla_i = C \setminus \Delta_i$:
  1. **Reduce to subset:** If $\exists i$ such that $\text{test}(\Delta_i) = \text{FAIL}$, set $C \leftarrow \Delta_i, n \leftarrow 2$ and repeat.
  2. **Reduce to complement:** Else if $\exists i$ such that $\text{test}(\nabla_i) = \text{FAIL}$, set $C \leftarrow \nabla_i, n \leftarrow \max(n - 1, 2)$ and repeat.
  3. **Increase granularity:** Else if $n < |C|$, set $n \leftarrow \min(|C|, 2n)$ and repeat.
  4. **Terminate:** Otherwise $C$ is **1-minimal** (removing any single item makes the fault disappear).
- **Complexity & Bounds:** Best case $O(\log |C|)$ (single fault); worst case $O(|C|^2)$ (e.g., if $|C| = 50$ and all 50 interact). Without hard bounds, interactive `ddmin` would exhaust user patience or device battery.
- **What we borrow & adapt:**
  1. **Tier-2 escalation:** Run `ddmin` only when Tier-1 Extension Bisect detects a non-single-fault interaction (e.g., both halves pass, meaning the fault requires $\ge 2$ items such as `theme + ext_A` or `ext_A + ext_B`).
  2. **Explicit resource & step bounds:** Hard caps on candidate set size, step count, wall-clock duration, and per-step timeout, plus subset memoization.
  3. **Honest non-determinism handling:** Explicit pre-flight reproducibility check, bounded flaky retry (`2-of-3`), and terminal `INCONCLUSIVE_NON_DETERMINISTIC` / `BUDGET_EXHAUSTED` verdicts instead of falsely accusing an extension.

---

## 4. Whole-Configuration Content-Addressed LKG Snapshot Specification

### 4.1 Canonical Schema (`ConfigSnapshotV2`)

Replace the theme-only `LkgPointer` across all four platforms with a unified, content-addressed `ConfigSnapshotV2` managed by a shared `RecoveryController` (living in `client-theme` or a new `client-recovery` crate backed by `RecoveryStorage`):

```json
{
  "schemaVersion": 2,
  "snapshotSha256": "<sha256 of canonical JCS JSON excluding this field>",
  "createdAtMs": 1796830500000,
  "scope": {
    "principal": "usr_01...",
    "tenantId": "ten_01...",
    "workspaceId": "wks_01...",
    "canonicalOrigin": "https://app.example.com"
  },
  "revocationEpoch": 7,
  "theme": {
    "themeId": "studio.ocean.v2",
    "releaseId": "rel_01...",
    "artifactSha256": "<64-hex>",
    "manifestSha256": "<64-hex>"
  },
  "extensions": [
    {
      "extensionId": "acme.sprint-board",
      "version": "1.4.2",
      "releaseId": "rel_02...",
      "artifactSha256": "<64-hex>",
      "manifestSha256": "<64-hex>",
      "grantedCapabilities": ["ui.slot.workspace_panels", "workspace.read"],
      "settingsSha256": "<64-hex>",
      "dependencies": ["acme.shared-icons@1.0.0"]
    }
  ],
  "exclusiveSlots": {
    "home.layout": "builtin.home_layout",
    "workspace.dashboard": "acme.sprint-board"
  },
  "slotOrderOverrides": {
    "navigation.items": ["builtin.nav:home", "acme.sprint-board:board"]
  }
}
```

### 4.2 Content-Addressed Storage & Atomic Write Protocol

- **Storage Layout (scoped per `(canonical_origin, principal, tenant_id, workspace_id)` hash prefix):**
  - `snapshots/<snapshot_sha256>.json` — Immutable content-addressed snapshot blobs (garbage-collected beyond the active snapshot + LKG ring of depth `K = 3`).
  - `lkg_ring.json` — Ordered ring of up to 3 validated LKG pointers (`[newest, prev_1, prev_2]`), each carrying `{ snapshot_sha256, promoted_at_ms, revocation_epoch }`. Retaining 3 generations ensures that if `LKG[0]` is later revoked by security policy, the host can cleanly fall back to `LKG[1]` before dropping to `SafeMode`.
  - `boot_attempt.json` — Crash-loop & boot-stage marker.
  - `quarantine.json` — Monotonic local quarantine ledger keyed by `artifact_sha256`.
  - `revocation_tombstones.json` — Monotonic local revocation ledger (`min_revocation_epoch` + revoked `release_id` / `artifact_sha256` set), persisted **independently** of LKG snapshots.
- **Atomic Write Contract (fixing `FsThemeStorage` gaps):**
  1. **Desktop (POSIX/Windows):** Write to `.{key}.tmp.{pid}.{tid}.{monotonic_nonce}`, `write_all()`, `file.sync_all()`, `std::fs::rename(&tmp, &target)`, followed by `File::open(&state_dir)?.sync_all()` on POSIX so directory entry updates survive power loss.
  2. **Web (WASM):** Single read-write IndexedDB transaction (with `localStorage` fallback strictly for small pointer/boot marker keys if IndexedDB is unavailable), never storing secrets.
  3. **iOS / Android:** Atomic file write (`NSData.write(..., options: .atomic)` / `AtomicFile` in AppDir) bridged into `RecoveryStorage`.

### 4.3 Boot Attempt Marker & Promote-Only-After-Healthy State Machine

```rust
pub enum BootStage {
    LoadingConfig,       // Written BEFORE parsing/mounting theme + extensions
    FirstFramePainted,   // Updated after first interactive frame renders
    HealthyPromoted,     // Marker cleared & snapshot promoted to LKG[0]
}

pub struct BootAttemptMarker {
    pub attempt_id: String,
    pub target_snapshot_sha256: String,
    pub source: RecoverySource, // Requested | LkgRing(usize) | SafeMode
    pub consecutive_failures: u32,
    pub stage: BootStage,
    pub clean_shutdown: bool,
    pub started_at_ms: u64,
}
```

**Startup & Promotion Rules:**
1. **Before mounting any customization:** Read `boot_attempt.json`. If present and `clean_shutdown == false` and `stage != HealthyPromoted`, classify the previous boot as an **unfinished crash**:
   - Increment `consecutive_failures`.
   - Record a local `QuarantineRecord` for the diff between `target_snapshot_sha256` and `LKG[0]` (or the whole `target_snapshot_sha256` if no LKG diff exists) and **persist `quarantine.json` atomically BEFORE removing or overwriting `boot_attempt.json`** (closes the `safe_start.rs:210` crash-window gap).
2. **Escalation threshold:**
   - `consecutive_failures == 1`: Fall back from `Requested` to the first valid entry in `LKG[0..3]`.
   - `consecutive_failures == 2`: Try next older valid `LKG[i]` if distinct, otherwise enter `SafeMode`.
   - `consecutive_failures >= 3`: Mandatory **Safe Mode** (all third-party extensions disabled, `builtin.dark`, `builtin.shell`, zero Extension Host initialization).
3. **Promote-Only-After-Healthy Gate:** A boot promotes `target_snapshot_sha256` to `LKG[0]` and resets `consecutive_failures = 0` **only when ALL of the following hold**:
   - `source` is `Requested` (never overwrite LKG with `SafeMode`!).
   - All enabled extensions passed Manifest v2 validation and initial mount without a fatal boundary crash.
   - `FirstFramePainted` succeeded AND **either** (a) `15_000 ms` of healthy active runtime has elapsed with 0 host panics, 0 fatal watchdog quarantines, and 0 Emergency Stops, **or** (b) the user performs a clean graceful shutdown (`clean_shutdown = true`) after `FirstFramePainted`.
   - Clean shutdown *before* `15_000 ms` sets `clean_shutdown = true` so the next launch does **not** count it as a crash, while withholding LKG promotion until a full 15s healthy session completes.

### 4.4 Restore-Time Re-Verification & Anti-Failure-Mode Guarantees

Before activating any `ConfigSnapshotV2` (requested or LKG), the host runs a **5-step fail-closed restore verifier**:
1. **Digest Integrity:** Recompute canonical SHA-256 of snapshot JSON and every referenced theme/extension manifest; mismatch -> quarantine corrupted snapshot and step to `LKG[i+1]`.
2. **Scope Fence (`RuntimeScopeEnvelope`):** Verify `snapshot.scope` matches active `(principal, tenant_id, workspace_id, canonical_origin)`; mismatch -> refuse restore (zero cross-tenant/account bleed).
3. **Revocation Check:** Compare against `revocation_tombstones.json` and live `revocation_epoch`. Any theme or extension whose `release_id` or `artifact_sha256` is revoked (or whose `revocation_epoch` predates a mandatory security floor without re-attestation) is **stripped** (for non-essential extensions -> partial degraded restore with banner) or **rejected** (for revoked theme -> revert to `builtin.dark`; for revoked exclusive layout -> revert to `builtin.shell`).
4. **Capability & Policy Re-Check:** Re-validate each extension's `grantedCapabilities` against current tenant/platform policy (e.g., if an admin disabled `exclusive_layout` or `network_proxy`, disable that extension rather than restoring stale grants).
5. **Dependency Graph Closure:** Verify every enabled extension's `dependencies` are present, non-revoked, non-quarantined, and semver-compatible. If dependency $B$ is stripped/quarantined, cascade-disable dependent $A$ cleanly and surface a recovery notice.

| Failure Mode | Concrete Prevention Mechanism |
|---|---|
| **Crash-loop** | Persistent `boot_attempt.json` written *before* mount, `consecutive_failures` counter, automatic escalation `Requested -> LKG[0..2] -> SafeMode` at $\ge 3$ failures, and 15s stability dwell before LKG promotion. |
| **Corrupted LKG** | Content-addressed `snapshots/<sha256>.json`, atomic temp+fsync+rename+dir-fsync writes, SHA-256 verification on read, 3-generation `lkg_ring.json`, guaranteed compile-time `builtin.dark` + `builtin.shell` floor. |
| **Sync un-quarantine** | Local `quarantine.json` is **device-authoritative and monotonically merged** during `perform_full_sync()`. Server `StudioStateDto` can *add* quarantines/revocations, never silently clear a local `CrashOnPreviousStartup` or `WatchdogQuarantined` record. Clearing local quarantine requires an explicit local user action (with warning) or a strictly newer `artifact_sha256` (patched version). |
| **Revoked LKG resurrection** | `revocation_tombstones.json` is stored separately from `lkg_ring.json` and checked on **every** boot/restore (including offline boots). Upon reconnect, `sync.rs` immediately applies any server `revocation_epoch` increase and strips newly revoked artifacts from active runtime and `lkg_ring.json` in place. |

---

## 5. Error Boundaries, Resource Budgets, Fairness & Watchdog Escalation

### 5.1 Per-Extension Error Boundary

Every extension contribution mounted into any of the 16 canonical slots (`R02 §4.3`) is wrapped in an isolated **Extension Error Boundary**:
- **Failure domains isolated:** Schema/IR validation failure, `ExprAst` runtime error/fuel exhaustion, repeat-expansion overflow, missing/corrupt asset, render panic (`std::panic::catch_unwind` at the slot mount boundary on Desktop/Mobile; error-trapped DOM patcher on Web), and watchdog budget breach.
- **Blast-radius guarantee:** A fault in extension $E$ replaces **only** $E$'s contribution(s) with a compact, host-rendered `SAFE FALLBACK` placeholder (showing extension name, fault code, and `Disable` / `Retry` buttons). Sibling extensions in the same `Shared` slot, core chat/composer, and `TrustedShell` remain 100% interactive.
- **Exclusive slot rule:** If the owner of an `Exclusive` slot (`home.layout` or `workspace.dashboard`) trips its error boundary, the host atomically reverts that slot to `builtin.home_layout` / `builtin.shell` and surfaces a `TrustedShell` recovery banner.

### 5.2 Per-Extension & Global Resource Budgets

All budgets below strictly preserve `R01 §4.7` UI IR v2 limits and `R02 §4.3` slot caps while adding runtime CPU/RAM/subscription/asset enforcement:

| Resource Dimension | Per-Extension Hard Budget | Global Extension Host Budget | Enforcement Point |
|---|---:|---:|---|
| **Template / Expanded Nodes** | $\le 256$ template / $\le 512$ expanded per surface; $\le 1,024$ expanded across all slots | $\le 4,096$ expanded nodes across all enabled extensions | UI IR v2 validator & `SurfaceRenderer` |
| **Expression Evaluations** | Depth $\le 4$; AST nodes $\le 16$; $\le 128$ exprs/surface; $\le 2,048$ fuel ops/render; $\le 1.5\text{ ms}$ eval wall-time/frame | $\le 16,384$ fuel ops/frame; $\le 3.0\text{ ms}$ total eval wall-time/frame | `ExprAst` fuel-metered evaluator |
| **Update Frequency & Queue** | $\le 10\text{ Hz}$ per surface (`100 ms` min interval); $\le 32$ queued patches; $\le 64$ ops/patch | $\le 30\text{ updates/s}$ across all extensions; $\le 16$ active mounted surfaces | `SurfaceUpdateQueue` (preserves v1 caps) |
| **State / Event Subscriptions** | $\le 16$ active subscriptions; coalesced to 1 delivery/frame | $\le 256$ total active subscriptions | Extension Host event broker |
| **Action Dispatches** | $\le 64$ declared actions/surface; $\le 10\text{ dispatches/s}$ interactive, $\le 2\text{ dispatches/s}$ automated; depth 1 (no re-entrant loops) | $\le 30\text{ dispatches/s}$ global | Action dispatcher & capability gate |
| **Storage (State & Prefs)** | Local state $\le 64\text{ KiB}$; Settings $\le 16\text{ KiB}$ ($\le 32$ keys); Extension KV $\le 1\text{ MiB}$ | $\le 32\text{ MiB}$ total Extension KV | State broker & `RecoveryStorage` |
| **Verified Static Assets** | $\le 16$ assets; $\le 512\text{ KiB}$/asset; $\le 4\text{ MiB}$ decoded cache | $\le 32\text{ MiB}$ decoded asset cache (LRU eviction) | Asset loader (`R03 §3.3`) |
| **Render Time (Layout + Paint)** | Target $\le 2.0\text{ ms}$/frame p95; soft strike $> 4.0\text{ ms}$; hard strike $> 8.0\text{ ms}$ | $\le 6.0\text{ ms}$/frame total (reserving $\ge 10.7\text{ ms}$ of $16.7\text{ ms}$ 60 Hz frame for core UI + SSE) | Per-slot frame profiler in renderer |
| **CPU Share & Accounted RAM** | $\le 5\%$ sustained main-thread CPU over 5s window; $\le 8\text{ MiB}$ accounted state/IR/cache footprint | $\le 25\%$ sustained Extension Host CPU share; $\le 64\text{ MiB}$ total Extension Host RSS delta | Watchdog sampler (5s sliding window) |

### 5.3 Global Fairness & Background Suspension

- **Deficit Round-Robin (DRR) Frame Scheduler:** Each frame allocates a `6.0 ms` global Extension Host quantum divided fairly across dirty enabled extensions (minimum `0.5 ms` base quantum per active visible extension). If an extension exhausts its quantum or the global `6.0 ms` ceiling is reached, remaining dirty extensions are deferred to the next frame in round-robin order so **no single extension can starve siblings, core chat, IME input, or SSE streaming**.
- **Background Suspension:**
  - Triggered when: (a) an extension's target slot/tab/route is off-screen or collapsed, (b) the browser tab is hidden (`document.visibilityState === "hidden"`), (c) Desktop window is minimized/unfocused for $> 10\text{ s}$, or (d) Mobile app enters background lifecycle.
  - Behavior: Transition extension to `Suspended` — pause subscription fan-out (retain only a single `dirty: bool` bit per subscription), halt periodic update ticks, and allow LRU eviction of decoded asset textures under memory pressure. On resume, perform a single coalesced state reconciliation capped by the DRR frame quantum.

### 5.4 Watchdog Escalation Ladder

```text
[Healthy]
   │  (3 soft strikes in 10s: >4ms frame, >10Hz updates, or >5% CPU)
   ▼
[Throttled]  ──► Update rate capped to 2 Hz; non-critical animations disabled;
   │             non-blocking warning badge in TrustedShell.permission_badges.
   │             (30s clean behavior -> auto-recovers to [Healthy])
   │
   │  (3 hard strikes in 30s: >8ms frame, fuel exhaustion, RAM >8MiB,
   │   or 2 boundary panics/errors in 60s)
   ▼
[Quarantined] ──► Extension suspended & unmounted; artifact_sha256 persisted
   │              to local quarantine.json; slot shows [SafeFallback] card
   │              (or Exclusive slot reverts to builtin).
   │
   │  (>= 3 distinct extensions quarantined in one session, OR
   │   uncontained host error / >= 2 consecutive boot crashes)
   ▼
[FullConfigRestore (LKG[0..2])] ──► Re-verified atomic restore of whole config.
   │
   │  (LKG restore fails verification or crashes -> >= 3 consecutive failures)
   ▼
[SafeMode] ──► Zero third-party extensions, builtin.dark, builtin.shell.
```

---

## 6. Safe Mode Specification

Safe Mode is the **guaranteed unbrickable floor** across Desktop, Web, Android, and iOS:

1. **Complete Extension Host Independence:** When Safe Mode is active, the `ExtensionHost` subsystem is **never initialized**. Zero third-party manifests, zero custom themes, zero extension assets, and zero extension state blobs are parsed or mounted.
2. **Visual & Structural Floor:** Forces compile-time `builtin.dark` (or `builtin.high_contrast` when OS high-contrast accessibility mode is enabled), `builtin.shell`, and `builtin.home_layout`, preserving all `ProtectedShellInvariants` (`z_index = 10_000`, WCAG $\ge 4.5:1$, `EMERGENCY STOP` always visible).
3. **Out-of-Band Entry Points:**
   - **Desktop:** CLI `--safe-mode`, holding `Shift` (Windows/Linux) or `Option` (macOS) at launch, `TrustedShell -> Recovery -> Restart in Safe Mode`, or auto-trigger at `consecutive_failures >= 3`.
   - **Web:** URL query `?safe_mode=1` (parsed before any extension boot in `client-app-web`), `TrustedShell -> Recovery`, or auto-trigger at `consecutive_failures >= 3`.
   - **Android / iOS:** OS app shortcut / deep-link recovery intent, Settings -> Recovery, or auto-trigger at `consecutive_failures >= 3`.
4. **Core Capabilities Guaranteed in Safe Mode:**
   - Full standard chat, Spaces/Channels, SSE streaming, Auth/Re-Auth, Tool Approval dialogs, and **Emergency Stop**.
   - **Recovery Console** (inside `TrustedShell`): inspect crash & quarantine records, restore any verified `LKG[0..2]` snapshot (with `confirm_reauth=true` when syncing server rollback), disable/uninstall extensions, launch **Extension Bisect** or **Delta Debugging**, export a secret-redacted diagnostic bundle, or **Exit Safe Mode** (which writes a fresh `boot_attempt.json` and attempts normal boot).

---

## 7. Fault Isolation: Extension Bisect & Bounded Delta Debugging (`ddmin`)

### 7.1 Two-Tier Isolation Workflow

When a user experiences a bug (visual glitch, slowness, crash, or broken workflow) that disappears in Safe Mode, the Recovery Console runs a **two-tier isolation workflow**:

1. **Pre-Flight Check (Step 0):** Confirm the fault reproduces with current config $C$ (`test(C) == FAIL`) and disappears in Safe Mode (`test(∅) == PASS`).
   - If `test(∅) == FAIL` -> immediately terminate with `HOST_CORE_ISSUE` (not caused by extensions/themes).
   - If `test(C) == PASS` -> mark `NOT_REPRODUCIBLE_AT_START` (do not run bisect).
2. **Tier-1: Extension Bisect (Binary Search, $O(\log_2 N)$):**
   - Candidate set $E$ = all enabled extensions (plus active custom theme as an optional candidate).
   - Each step disables half of the remaining suspect range via a non-destructive `BisectOverlay` (hot-swapping `ExtensionHost` in ~50 ms for runtime faults, or persisting `BisectSession` across restarts for boot crashes).
   - User (or automated crash oracle) answers: `Still Broken (Bad)` / `Fixed (Good)` / `Unsure / Flaky` / `Cancel`.
   - For $N = 50$ enabled extensions, isolates a single culprit in $\le 6$ steps ($\le 7$ for $N = 100$).
   - **Escalation trigger:** If bisect tests both halves $E_1$ and $E_2$ and **both** return `Good` (fault vanishes when split), a single culprit cannot explain the failure — automatically offer **Tier-2: Multi-Extension Interaction Isolation (`ddmin`)**.
3. **Tier-2: Bounded Delta Debugging (`ddmin`):**
   - Candidate set $C$ includes enabled extensions **and** the active custom theme token pack (so `theme + extension` interactions are first-class).
   - Runs Zeller's `ddmin` (subset reduction -> complement reduction -> granularity doubling $n \leftarrow \min(|C|, 2n)$) with an in-memory/persisted memoization map `HashMap<BitSet, OracleResult>` so no subset is ever tested twice.
   - Outputs a **1-minimal** interaction set $C^*$ (e.g., `{theme.neon-v2, ext.custom-header}`) where removing any single member resolves the fault.

### 7.2 Hard Bounds & Honest Non-Determinism Handling

| Parameter | Interactive (Human Oracle) | Automated (Crash / Watchdog Oracle) | Rationale |
|---|---:|---:|---|
| **Max candidate set size $\|C\|$** | 64 (auto-grouped by slot if $> 64$) | 100 | Keeps worst-case granularity tractable. |
| **Max total steps $K_{\max}$** | 24 steps | 48 steps | Prevents user fatigue and infinite loops under $O(N^2)$ worst case. |
| **Max wall-clock duration $T_{\max}$** | 10 minutes | 90 seconds | Hard deadline; persists partial reduction on expiry. |
| **Per-step timeout** | User-driven (session resumable) | 3,000 ms per test boot/mount | Prevents hung extensions from blocking automated minimization. |
| **Flaky / `UNRESOLVED` retry budget** | Max 2 retries per ambiguous step; max 3 total `Unsure` answers | `2-of-3` majority vote on non-deterministic oracle; max 4 retries total | Prevents false attribution on race conditions or network-dependent glitches. |

**Honest Terminal Verdicts (never falsely blame an innocent extension):**
- `ISOLATED_SINGLE(ext_or_theme)` — Verified single culprit (bisect or 1-minimal $|C^*| = 1$).
- `ISOLATED_INTERACTION(set)` — Verified 1-minimal multi-item interaction ($|C^*| \ge 2$).
- `HOST_CORE_ISSUE` — Reproduces with all extensions disabled and `builtin.dark`.
- `INCONCLUSIVE_NON_DETERMINISTIC` — Pre-flight failed to reproduce or exceeded flaky/unsure retry budget; returns best-effort suspect subset marked **unverified**.
- `BUDGET_EXHAUSTED(reduced_subset)` — Hit $K_{\max}$ or $T_{\max}$; returns the smallest *verified-failing* subset found so far (still strictly smaller than $C$ and actionable for bug reports) without claiming 1-minimality.

---

## 8. Performance Measurement Methodology & Budgets (100 Installed / Many Enabled)

### 8.1 Installed vs. Enabled Distinction

A core architectural invariant of Platform 2.0 is separating **Installed** extensions (registry metadata on disk/IndexedDB) from **Enabled** extensions (parsed, validated, and mounted in `ExtensionHost`):
- **Installed-only (`enabled = false`):** Must incur **$0.0\text{ ms}$ per-frame CPU**, **$0$ subscriptions**, and **$\le 2\text{ KiB}$ RAM per extension** (lazy manifest index only: `id`, `version`, `sha256`, `display_name`, `enabled: false`). Installing 100 disabled extensions must be indistinguishable from 0 extensions during chat/streaming.
- **Enabled (`enabled = true`):** Active in slot resolution, 6-key deterministic sorting (`R02 §4.4`), overflow collapsing, expression evaluation, and patch dispatch — governed by the budgets below.

### 8.2 Standardized Benchmark Profiles

Extend `client-app-desktop/src/bench.rs` and `backend/tests/test_rust_web_scale_and_soak_pg.py` with five reproducible profiles (using deterministic seeded manifests + 10k-message PG15 history + 50 Hz SSE):

| Profile | Installed | Enabled | Workload Description |
|---|---:|---:|---|
| **`P0` Baseline** | 0 | 0 | Control run (matches existing R8-Final F3 baseline). |
| **`P1` Installed-Scale** | 100 | 0 | 100 installed disabled extensions; tests lazy registry indexing, cold start, and RSS floor. |
| **`P2` Power-User** | 100 | 20 | 20 enabled extensions distributed across all 16 slots + 2 active `Exclusive` slots + Theme v2. |
| **`P3` Heavy Overflow** | 100 | 50 | 50 enabled extensions deliberately exceeding every `Shared` slot `item_cap` to stress 6-key sorting, overflow collapsing, DRR fairness, and background suspension. |
| **`P4` Adversarial Mix** | 100 | 20 + 3 faulty | `P2` plus 3 misbehaving extensions (100 Hz patch spammer, expression fuel bomb, panic-throwing widget) to verify watchdog throttling/quarantine protects Core Chat & SSE. |

### 8.3 Target Performance Budgets (Desktop `egui` & Web WASM)

All frame budgets preserve `r8_final_perf_verdict.py`'s strict 5-tier verdict separation (**Formal 60 Hz $\le 16.7\text{ ms}$**, **Jitter-aware $\le 18.0\text{ ms}$**, **CI Regression Guard $\le 50.0\text{ ms}$** — never relaxing formal targets to CI guards):

| Metric | `P1` (100 inst / 0 en) | `P2` (100 inst / 20 en) | `P3` (100 inst / 50 en) | `P4` (Adversarial) | Measurement Source |
|---|---:|---:|---:|---:|---|
| **Slot Composition Latency** (resolve + 6-key sort + overflow) | p50 $\le 0.05\text{ ms}$<br>p95 $\le 0.1\text{ ms}$<br>p99 $\le 0.2\text{ ms}$ | p50 $\le 0.5\text{ ms}$<br>p95 $\le 1.2\text{ ms}$<br>p99 $\le 2.0\text{ ms}$ | p50 $\le 1.5\text{ ms}$<br>p95 $\le 3.0\text{ ms}$<br>p99 $\le 4.5\text{ ms}$ | p95 $\le 2.5\text{ ms}$ (post-quarantine) | `ExtensionHost` span timer |
| **Total Frame Time** (10k scroll + 50 Hz SSE) | p50 $\le 6.0\text{ ms}$<br>p95 $\le 14.0\text{ ms}$<br>p99 $\le 16.7\text{ ms}$ | p50 $\le 8.5\text{ ms}$<br>p95 $\le 16.7\text{ ms}$ (formal)<br>p99 $\le 22.0\text{ ms}$ | p50 $\le 11.0\text{ ms}$<br>p95 $\le 16.7\text{ ms}$ (D) / $18.0\text{ ms}$ (W)<br>p99 $\le 28.0\text{ ms}$ | p95 $\le 16.7\text{ ms}$ within 5s of fault injection | `BenchTracker` / `r8_final_perf_verdict.py` |
| **Cold Start (`first_interactive_ms`)** | Desktop $\le 450\text{ ms}$<br>Web $\le 1,200\text{ ms}$ | Desktop $\le 600\text{ ms}$<br>Web $\le 1,500\text{ ms}$ | Desktop $\le 800\text{ ms}$<br>Web $\le 1,900\text{ ms}$ | Safe fallback $\le 800\text{ ms}$ | `process_start` / Navigation Timing |
| **Warm Start (`first_interactive_ms`)** | Desktop $\le 250\text{ ms}$<br>Web $\le 600\text{ ms}$ | Desktop $\le 350\text{ ms}$<br>Web $\le 800\text{ ms}$ | Desktop $\le 450\text{ ms}$<br>Web $\le 1,000\text{ ms}$ | N/A | Cached snapshot + compiled IR |
| **RSS Delta over `P0` Baseline** | $\le +4\text{ MiB}$ | $\le +24\text{ MiB}$ (D)<br>$\le +36\text{ MiB}$ (W) | $\le +48\text{ MiB}$ (D)<br>$\le +64\text{ MiB}$ (W) | $\le +36\text{ MiB}$ (leaks reclaimed on quarantine) | `/proc/self/status` `VmRSS` & `read_chromium_rss_bytes()` |
| **60-Min Soak RSS Slope** (F3-05) | $\le 1.0\text{ MiB/hr}$ | $\le 2.0\text{ MiB/hr}$ | $\le 3.0\text{ MiB/hr}$ | $\le 2.0\text{ MiB/hr}$ | Linear regression on 60s RSS samples |
| **SSE Delta-to-Paint Latency** (50 Hz) | p50 $\le 8\text{ ms}$<br>p95 $\le 16\text{ ms}$<br>p99 $\le 25\text{ ms}$ | p50 $\le 10\text{ ms}$<br>p95 $\le 20\text{ ms}$<br>p99 $\le 32\text{ ms}$ | p50 $\le 12\text{ ms}$<br>p95 $\le 24\text{ ms}$<br>p99 $\le 40\text{ ms}$ | p95 $\le 24\text{ ms}$ | SSE event timestamp -> paint |
| **Input / IME Key-to-Paint Latency** | p50 $\le 8\text{ ms}$<br>p95 $\le 16\text{ ms}$<br>p99 $\le 25\text{ ms}$ | p50 $\le 10\text{ ms}$<br>p95 $\le 20\text{ ms}$<br>p99 $\le 30\text{ ms}$ | p50 $\le 12\text{ ms}$<br>p95 $\le 25\text{ ms}$<br>p99 $\le 35\text{ ms}$ | p95 $\le 25\text{ ms}$ | `keydown`/`compositionupdate` -> paint |
| **Watchdog Enforcement Latency** | N/A | N/A | Overflow deterministic in 1 frame | Throttle $\le 500\text{ ms}$; Quarantine $\le 2,000\text{ ms}$ | Watchdog audit log timestamps |

*(Mobile iOS/Android guidance: enforce the same `P1`/`P2` composition budgets with tighter memory ceiling $\le +24\text{ MiB}$ RSS delta, `P2` active cap $\le 12$ enabled extensions visible simultaneously due to smaller mobile `item_cap`s in `R02 §4.3`, and immediate background suspension on `AppLifecycle::Paused`.)*

### 8.4 Measurement Harness Upgrades

1. **Extend `client-app-desktop/src/bench.rs`:**
   - Add `percentile(samples, p)` helper emitting `p50`, `p95`, `p99` for `update_cpu_ms`, `frame_interval_ms`, `composition_ms`, `expr_eval_ms`, and `input_latency_ms`.
   - Add Linux/macOS/Windows RSS sampler (`rss_bytes_start`, `rss_bytes_peak`, `rss_bytes_end`) and `installed_extensions`, `enabled_extensions`, `overflow_items_count`, `watchdog_throttles`, `watchdog_quarantines` to `DesktopBenchReport`.
   - Keep `ProductFrameTelemetry<128>` strictly O(1) stack-allocated in normal product runs (zero benchmark heap allocations when `--bench-*` is off).
2. **Extend `backend/tests/test_rust_web_scale_and_soak_pg.py` & `r8_final_perf_verdict.py`:**
   - Add `F3-06` (Extension Scale & Overflow: `P1`, `P2`, `P3`) and `F3-07` (Adversarial Extension Watchdog & Recovery Soak: `P4` + crash-loop -> LKG -> Safe Mode -> Bisect/ddmin verification).
   - Emit machine-readable JSON evidence using `classify_frame_verdict()` with honest `FORMAL_PASS` / `PROVISIONAL_PASS` / `REGRESSION_GUARD_PASS` / `DEGRADED` / `NOT_RUN` classification and explicit `actualDurationSeconds` reporting (never claiming a 60-minute soak unless `actual_duration_seconds >= 3600`).

---

## 9. Recommended Implementation Sequence

1. **Phase 1 — Unified Recovery Core (`client-recovery` / `client-theme`):** Implement `ConfigSnapshotV2`, content-addressed `RecoveryStorage` (fixing temp-file nonce + dir `fsync`), 3-generation `lkg_ring.json`, `BootAttemptMarker` with 15s stability dwell + clean-shutdown guard, `revocation_tombstones.json`, and the 5-step restore verifier. Unify Desktop, Web, and Mobile onto this single state machine.
2. **Phase 2 — Sync & Revocation Fencing (`client-runtime`):** Bind `RuntimeScopeEnvelope` to local snapshots, add `Quarantine` to `StudioRuntimeCommand`, and enforce monotonic local quarantine merge + immediate revocation stripping in `sync.rs`.
3. **Phase 3 — Error Boundaries, DRR Fairness & Watchdog (`client-render-egui` / `client-app-web` / `client-mobile-shell`):** Wrap all 16 slots in per-extension error boundaries, enforce per-extension & global budgets (`6.0 ms` DRR frame quantum), implement background suspension, and wire the `Healthy -> Throttled -> Quarantined -> LKG -> SafeMode` escalation ladder.
4. **Phase 4 — Fault Isolation (`Bisect` + Bounded `ddmin`):** Implement the persisted non-destructive `BisectSession` and bounded `DdminSession` ($K_{\max}=24/48$, memoized, flaky-aware) accessible directly from `TrustedShell` Safe Mode.
5. **Phase 5 — Benchmark & Soak Gate (`bench.rs`, `test_rust_web_scale_and_soak_pg.py`):** Land `P0`–`P4` profiles, `p50`/`p95`/`p99` + RSS reporting, and adversarial fault-injection soak tests gated by `r8_final_perf_verdict.py`.
