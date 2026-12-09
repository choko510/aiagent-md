# Phase 0 — Upstream Audit Report, Adoption Matrix, Architecture, Threat Model & Traceability Ledger

- **Product Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Upstream Repository**: `https://github.com/QwinkleTee/fastsh`
- **Upstream Initial Reference Tag**: `v1.4.0` (`6f3da347f3e68db4c14910b545f7466863e8b466`, published 2026-12-08)
- **Upstream Pinned Commit SHA**: `ed05f34362725afe932bfbaa76f1fa270ec9512e` (`main`, 2026-12-09, 27 commits ahead of `v1.4.0`)
- **Upstream License**: MIT (`Copyright (c) 2026 fastsh contributors`) — preserved in `crates/device-exec/LICENSES/fastsh-MIT.txt` and `crates/device-exec/THIRD_PARTY.md`
- **Active Open PR Conflict Check**:
  - PR #168 (`integration/rust-mobile-r5-final`): touches `client-ui-rs/`, `backend/` (0 overlap with `device-client/`).
  - PR #169 (`integration/docker-first-selfhosting`): touches Docker/deploy/core/browser (0 overlap with `device-client/` or `device_executor.py`/`device_routes.py`).

## 1. Upstream Pin Justification (`v1.4.0` vs `ed05f34362`)

Comparing `v1.4.0` (`6f3da347f3`) against `main` HEAD (`ed05f34362`, +27 commits), `main` contains high-value correctness, safety, and performance fixes in our exact target modules:
- `dbb812e35f`: Saturating CLOCK eviction and 16-way content cache sharding in `workspace_cache.rs`.
- `109cd1fe2f`: Singleflight cold tree walk and binary negative-cache in `workspace_cache.rs`.
- `d22514df86`: RAII directory watcher guards, synchronous cache invalidation, and bounded reads.
- `c25be813f4` / `1bd159e8c4` / `427a562314`: Zero-syscall watched cache hits & batch commit with hardened read-only retention.
- `977189e268`: Non-UTF-8 / Windows codepage (CP932, GBK, etc.) decoding fixes in `encoding.rs`.

Therefore, `ed05f34362725afe932bfbaa76f1fa270ec9512e` is pinned as the authoritative upstream reference.

## 2. Source Code Adoption / Rejection Matrix

| Upstream File | Decision | Target in `device-exec` | Rationale & Modifications |
| :--- | :--- | :--- | :--- |
| `src/runner_win.rs` | **Partial Extract + Hardening** | `src/windows/runner.rs` | Adopt `OwnedHandle`, `AttrListBuf` (`PROC_THREAD_ATTRIBUTE_HANDLE_LIST`), `CreateProcessW` + `CREATE_SUSPENDED` + `AssignProcessToJobObject` + `ResumeThread`, `KILL_ON_JOB_CLOSE`, IOCP overlapped named pipes, helper reaping, timeout/cancel. **Strip**: `PATH` resolution (`resolve_executable`), `cmd.exe`/`.bat`/`.cmd` fallback (`resolve_comspec`, `spawn_cmd_raw`), ambient process env caching (`ENV_CACHE`). Enforce explicit allowlist env and `PinnedExecutable` SHA-256 verification. |
| `src/workspace_cache.rs` | **Partial Extract + Re-scoping** | `src/cache/mod.rs`, `src/cache/watcher.rs` | Adopt 16-way sharded saturating CLOCK LRU (`ContentLru`), binary negative-cache (`is_binary_sample`), singleflight tree cache (`TreeBuildGuard`), `ReadDirectoryChangesW` overlapped watcher + RAII guard + overflow fail-closed invalidation. **Strip**: global singleton `WorkspaceCache::global()`. **Add**: `CacheScopeKey` (`device_id`, `owner_user_id`, `tenant_id`, `workspace_id`, `workspace_root_identity`, `policy_generation`) and explicit revocation/Local Stop invalidation. |
| `src/encoding.rs` | **Partial Extract** | `src/encoding.rs` | Adopt `EncodingMode`, WHATWG + Windows codepage aliases (`cp932`/`sjis`/`gbk`/`utf-16le`/`utf-16be`), `GetConsoleOutputCP`/`GetOEMCP`/`GetACP` detection, BOM sniffing, lossy UTF-8 replacement counting. **Strip**: `deno_task_shell` pipe adapters, `iconv` CLI command, `FASTSH_FALLBACK_ENCODING` ambient env reads. |
| `src/diff.rs` | **Direct Port (Clean)** | `src/builtins/diff.rs` | Port Myers-Hirschberg linear-space diff (`compute_diff_ops`, `normalize_diff_line`, `DiffOp`) with bounded line/size guards. Zero external shell dependencies. |
| `src/shell/search.rs` | **Partial Extract (Typed)** | `src/builtins/search.rs` | Extract `grep-regex` + `grep-searcher` + `ignore` workspace walk and search logic into typed `SearchText` and `FindFiles` operations using `WorkspacePathFence` and `ScopedWorkspaceCache`. Strip CLI flags & `ShellCommand`. |
| `src/shell/fs_ops.rs` | **Partial Extract (Typed)** | `src/builtins/fs_ops.rs` | Extract read-only `ListDirectory`, `ReadFile`, `ReadFileRange` (head/tail/line-range), `FileMetadata` (stat), `CountLines` (wc), `DiskUsage` (du) into typed APIs with strict workspace fencing and output byte caps. Strip write ops (`rm`, `cp`, `mv`, `mkdir`, `touch`). |
| `src/shell/text_ops.rs` | **Partial Extract (Typed)** | `src/builtins/text_ops.rs` | Extract read-only `SortLines` and `UniqueLines` helpers. **Reject**: `sed` in-place mutation, `awk` script interpreter. |
| `src/shell/batch.rs` | **Partial Extract (Typed)** | `src/batch.rs` | Extract Tokio `Semaphore`-bounded concurrency, Kahn's cycle-checked DAG scheduler, `CancelHandle`, and stable result ordering into typed `BatchExecutor`. **Add**: per-item authorization callback, same-target write serialization, Local Stop integration, partial-failure reporting. |
| `src/shell/fence.rs` | **Reuse Existing Product + Enhance** | `src/security.rs` | Reuse `aiagent-device-drivers::project_adb` ancestor reparse/symlink/junction verification & sensitive path denial (`.ssh`, `.aws`, `.azure`, `.gnupg`, browser profiles, `credentials`), combined with canonical root containment checks. |
| `src/builtins_code.rs` (`jq`) | **Rejected** | N/A | High parser complexity (2,420 LOC) with low necessity for initial read-only native engine; deferred unless explicitly needed. |
| `src/builtins_text.rs` (`cut`, `tr`, `tee`, `xargs`) | **Rejected** | N/A | Shell pipeline utilities (`xargs` spawns arbitrary commands; `tee` writes files). Not needed for typed native ops. |
| `src/args.rs` | **Rejected** | N/A | POSIX CLI argument parser; unnecessary because `device-exec` exposes typed Rust structs, not CLI strings. |
| `src/atomic_fs.rs` | **Rejected (Phase 2 read-only)** | N/A | Write-path atomic replacement; Phase 2 native builtins are strictly read-only. |
| `src/session.rs` | **Rejected** | N/A | Unbounded background process session manager; `device-client` uses scoped `CuaMcpSession` / `ChromeNativeHost` / `ChildJobGuard`. |
| `src/output.rs`, `src/digest.rs` | **Rejected** | N/A | Context compression, Smart Digest, signal classification, overflow temp-file spilling. Output caps remain enforced without summarizing or spilling to disk. |
| `src/shell/mod.rs`, `exec.rs`, `preprocess.rs` | **Rejected** | N/A | Generic shell parser/interpreter (`deno_task_shell`). Strictly forbidden. |
| `src/web.rs`, `src/main.rs`, `src/install.rs`, `src/agents.rs`, `src/metrics.rs`, `src/ui.rs`, `src/ui.html` | **Rejected** | N/A | Web search/fetch, MCP server, CLI, agent installer, metrics, dashboard UI. Strictly forbidden. |

## 3. Dependency Matrix (`device-exec`)

| Crate | Version | Purpose | Already in Workspace? | Status |
| :--- | :--- | :--- | :--- | :--- |
| `encoding_rs` | `0.8` | UTF-8, CP932, GBK, EUC-KR, UTF-16LE/BE decoding | No (new, MIT/Apache-2.0) | **Adopted** |
| `memchr` | `2.8` | SIMD NUL/newline scanning | Yes (`2.8.3`) | **Adopted** |
| `parking_lot` | `0.12` | Fast `RwLock`/`Mutex`/`Condvar` for sharded cache | Yes (`0.12.5`) | **Adopted** |
| `grep-matcher` / `grep-regex` / `grep-searcher` | `0.1` | Fast regex search with encoding & binary guards | No (new, Unlicense/MIT) | **Adopted** |
| `ignore` | `0.4` | `.gitignore`-aware directory traversal | No (new, Unlicense/MIT) | **Adopted** |
| `glob` | `0.3` | Path pattern filtering for `FindFiles` | Yes (`0.3.4`) | **Adopted** |
| `serde` / `serde_json` | `1` | Typed request/response serialization | Yes | **Adopted** |
| `sha2` | `0.10` | `PinnedExecutable` SHA-256 verification | Yes (`0.10.9`) | **Adopted** |
| `tokio` | `1` | Cooperative async batch execution & cancellation | Yes (`1.54.1`) | **Adopted** |
| `windows-sys` | `0.61` | Win32 Process, Job Object, IOCP, Pipes, `ReadDirectoryChangesW` | Yes (`0.61.2`, Windows-only) | **Adopted (`cfg(windows)`)** |
| `deno_task_shell`, `rmcp`, `reqwest`, `htmd`, `clap`, `which` | N/A | Shell parser, MCP server, HTTP/HTML, CLI, PATH search | N/A | **REJECTED** |

## 4. Existing Product Overlap & Consolidation Plan

| Responsibility | Existing Product Location | Overlap / Gap | Consolidation Action |
| :--- | :--- | :--- | :--- |
| Win32 Job Object & Child Process Containment | `device-drivers/src/job_object.rs` (`ChildJobGuard`) & `project_adb.rs` (`spawn_bounded_command`) | `Command::spawn()` then `AssignProcessToJobObject` has a post-spawn race window; pipe readers use 2 ad-hoc threads with 30s hardcoded deadline; no `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`; no `CREATE_SUSPENDED`. | Implement `device-exec::windows::ProcessRunner` with `CREATE_SUSPENDED` -> `AssignProcessToJobObject` -> `ResumeThread`, `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, IOCP overlapped pipes, explicit allowlist env, and cancellation. Route `project_adb::spawn_bounded_command` through `device-exec` while preserving `ChildJobGuard` for interactive stdio drivers (`CuaMcpSession`, `ChromeNativeHost`). |
| Path Reparse/Symlink & Sensitive Path Validation | `device-drivers/src/project_adb.rs` (`verify_no_reparse_ancestors`, `blocked_path_component`, `PinnedBinary`) | Logic lived only in `project_adb.rs`. | Provide reusable `WorkspacePathFence` and `PinnedExecutable` in `device-exec::security` with identical sensitive path denylist and ancestor reparse-point checks; keep `project_adb` public API 100% intact. |
| Typed Device Operations & Dispatch | `device-drivers/src/authority_gate.rs`, `runtime.rs`, `gateway_dispatch.rs`; `backend/.../device_executor.py`, `device_routes.py` | Only Desktop/Cua/Chrome/Build/ADB operations existed. | Add opt-in `workspace_read_native` capability (default OFF) and typed read-only operations routed through `AuthorityGate` -> `ExecutionRouter` -> `device-exec`, preserving all Grant/StartPermit/EffectFence/Journal/Receipt/UNKNOWN invariants. |

## 5. Architecture & Execution Path

```
Agent Runtime
    ↓
Tool Gateway / Approval / Sentinel (`device_inspect_readonly`)
    ↓
Device Gateway (`device_executor.py` / `device_dispatch.py`)
    ↓
Authenticated Device Transport (TLS/WSS)
    ↓
Device Authority Gate (`authority_gate.rs` + `LocalJournal` / `EffectFencePort`)
    ↓
Execution Router (`gateway_dispatch.rs` + `runtime.rs`)
    ├─ Native Built-in Operations (`device-exec::builtins` + `ScopedWorkspaceCache`)
    ├─ Native Batch Read-Only (`device-exec::batch` — per-item fence & cancellation)
    ├─ Windows Native Process Runner (`device-exec::windows::ProcessRunner`)
    ├─ Existing Fixed Build Recipes (`project_adb.rs` -> `ProcessRunner`)
    ├─ Cua Driver (`cua_driver.rs` — unchanged contract)
    ├─ Chrome Adapter (`chrome_driver.rs` — unchanged contract)
    └─ ADB Adapter (`project_adb.rs` -> `ProcessRunner`, unchanged contract)
```

`device-exec` has **zero** authentication, authorization, network I/O, or LLM dependencies.

## 6. Threat Model

| Threat | Mitigation |
| :--- | :--- |
| **Arbitrary Command / Shell Injection** | No shell parser (`deno_task_shell` excluded), no `cmd.exe`/`PowerShell` fallback, no `PATH` lookup; structured `argv` only; `PinnedExecutable` SHA-256 verified with `FILE_FLAG_OPEN_REPARSE_POINT` before spawn. |
| **Orphan / Escaped Child Processes** | `CREATE_SUSPENDED` + `AssignProcessToJobObject` (`KILL_ON_JOB_CLOSE`) before `ResumeThread`; fail-closed `TerminateProcess` on any init/assign/resume error; helper process reaping on primary exit; Unix process-group `SIGKILL`. |
| **Handle & Secret Leakage to Children** | `PROC_THREAD_ATTRIBUTE_HANDLE_LIST` restricts inheritance strictly to stdin/stdout/stderr pipes; `env_clear` + explicit allowlist environment only (never inherits API keys or host tokens). |
| **Path Traversal / Symlink / Junction Escape** | Every path verified from root via `verify_no_reparse_ancestors` (symlink + `FILE_ATTRIBUTE_REPARSE_POINT`), canonicalized containment under `workspace_root`, and sensitive path denylist (`.ssh`, `.aws`, `.azure`, `.gnupg`, browser profiles, `credentials`). |
| **Cross-Tenant / Stale Cache Poisoning** | `ScopedWorkspaceCache` keys all entries by `(device_id, owner_user_id, tenant_id, workspace_id, workspace_root_identity, policy_generation)`. Watcher overflow/error triggers immediate fail-closed invalidation. Local Stop / revoke / workspace switch clears scoped cache. In-memory only (64 MiB default cap, zero disk persistence). |
| **Batch Authority Bypass / Partial Failure Masking** | `BatchExecutor` invokes a mandatory per-item authorization hook before every item; never expands permissions; serializes same-target/dependent ops; explicitly reports per-item status without marking partial failure as full success; honors Local Stop / cancellation immediately. |
| **Output Exhaustion / Pipe Deadlock** | Concurrent stdout/stderr reading with explicit byte caps (64 KiB default for build/ADB, configurable up to safe ceilings) and explicit `truncated: bool` + `timed_out: bool` flags. |

## 7. Upstream Traceability Ledger

| Upstream File | Upstream Symbols | Product Destination | Mode | Custom Changes | License | Re-evaluation Trigger |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `src/runner_win.rs` | `OwnedHandle`, `AttrListBuf`, `create_kill_on_close_job`, `create_overlapped_pipe_pair`, `spawn_into_job_with_stdio`, `ManagedChild`, `PipeReadSlot`, `AbortWaitGuard` | `crates/device-exec/src/windows/runner.rs` | Partial + Hardened | Removed `PATH`/`.cmd`/`.bat`/`cmd.exe` launch and ambient env cache; added explicit allowlist env, `PinnedExecutable` SHA-256 check, explicit `truncated`/`cancelled` reporting. | MIT | Upstream Win32 IOCP / Job Object / pipe EOF bugfixes |
| `src/encoding.rs` | `EncodingMode`, `resolve_encoding_mode`, `windows_codepage_to_encoding`, `detect_windows_codepage_encoding`, `DecodedText`, `decode_bytes` | `crates/device-exec/src/encoding.rs` | Partial | Removed `deno_task_shell` adapters, `iconv` CLI, and `FASTSH_FALLBACK_ENCODING` host env dependency; pure library API. | MIT | Upstream encoding / BOM / Windows codepage fixes |
| `src/diff.rs` | `DiffOp`, `normalize_diff_line`, `compute_diff_ops`, `myers_hirschberg`, `find_middle_snake` | `crates/device-exec/src/builtins/diff.rs` | Direct Port | Added bounded line-count/input-size checks and typed `CompareFilesResponse`. | MIT | Upstream Myers-Hirschberg edge-case fixes |
| `src/workspace_cache.rs` | `ContentLru`, `is_binary_sample`, `TreeBuildGuard`, `DirWatcher` (`ReadDirectoryChangesW`) | `crates/device-exec/src/cache/mod.rs`, `src/cache/watcher.rs` | Partial + Re-scoped | Replaced global singleton with `CacheScopeKey`-partitioned `ScopedWorkspaceCache`, added policy-generation fencing, Local Stop invalidation, and cross-platform stat verification. | MIT | Upstream CLOCK eviction / watcher overflow fixes |
| `src/shell/batch.rs` | `validate_batch_dag`, Semaphore concurrency, `CancelHandle` | `crates/device-exec/src/batch.rs` | Partial + Re-typed | Replaced shell string jobs with typed `BatchItem` + mandatory per-item authorization hook + same-target write serialization + explicit partial failure status. | MIT | Upstream DAG/cancellation bugfixes |

## 8. Phase 1–5 Acceptance Criteria

- **Phase 1**: `device-exec` builds on Linux (`x86_64-unknown-linux-gnu`) and type-checks on Windows (`x86_64-pc-windows-msvc`); regression tests cover normal exit, non-zero exit, timeout, cancel, large stdout/stderr truncation, descendant pipe holder reaping, Job Object/init failure fail-closed, pinned binary verification failure, handle leak/process residue, Unicode/Japanese paths & args; `project_adb` routed through `ProcessRunner`.
- **Phase 2**: Typed read-only native operations (`SearchText`, `FindFiles`, `ListDirectory`, `ReadFile`, `ReadFileRange`, `FileMetadata`, `CountLines`, `DiskUsage`, `SortLines`, `UniqueLines`, `CompareFiles`) enforce workspace fence, reparse/symlink/sensitive-path denial, binary/large-file limits, CP932/UTF-16/UTF-8 decoding, cancellation, and zero context compression.
- **Phase 3**: `ScopedWorkspaceCache` enforces multi-tenant/device/owner/workspace/policy-generation isolation, 64 MiB default cap, LRU/CLOCK eviction, binary negative-cache, file-mutation invalidation, watcher-overflow fail-closed invalidation, and disable flag; zero disk persistence.
- **Phase 4**: `BatchExecutor` enforces max concurrency, Tokio runtime reuse, per-item authorization hook, DAG validation (cycle rejection), same-target serialization, stable output ordering, explicit partial failure, cancellation, and Local Stop integration.
- **Phase 5**: `AuthorityGate` + `RealDriverContext` + `GatewayDispatchHandler` + Backend `device_routes.py`/`device_executor.py` wire `workspace_read_native` (default OFF) end-to-end; all existing Rust + Python tests pass with zero regression; benchmarks measured locally; independent review 0 P0/P1; CI green; Draft PR created.
