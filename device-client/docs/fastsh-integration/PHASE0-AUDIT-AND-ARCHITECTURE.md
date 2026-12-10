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

## 9. R1–R6 Final Security & Product Integration Remediation Record (PR #170)

Following Phase 0–5 initial completion (`c750c86`, 10/10 CI green), targeted security hardening and product-path integration remediation (R1–R6) were completed and independently audited on Draft PR #170.

### 9.1 Remediation Summary (R1–R5)

- **R1 (File & Process Execution Safety — TOCTOU & Binary Pinning)**:
  - Anchored workspace file/metadata/directory access in `WorkspacePathFence` (`device-exec/src/security.rs`):
    - **Unix**: Root directory FD (`O_RDONLY | O_DIRECTORY | O_CLOEXEC`) + component-by-component `openat(O_NOFOLLOW | O_NONBLOCK)` + `fstat`/`fstatat(AT_SYMLINK_NOFOLLOW)` + `fdopendir`/`readdir` using an independent root FD (`openat(".", O_DIRECTORY)`).
    - **Windows**: Pinned root handle (`FILE_FLAG_BACKUP_SEMANTICS`, without `FILE_SHARE_DELETE`) + `open_dir_handle_no_reparse` + `GetFinalPathNameByHandleW` (`verify_final_path_within_workspace`) enforcing both workspace containment and sensitive-component denial on every resolved path segment; `metadata_in_workspace` uses `FILE_READ_ATTRIBUTES`.
    - **Search/Walk**: `WalkBuilder::filter_entry` prunes reparse points/symlinks before descending, and `execute_find_files` re-verifies entries via `metadata_in_workspace`.
  - Binary-swap TOCTOU prevention (`open_pinned_binary_file` / `VerifiedExecutableHandle`):
    - **Unix**: Opens binary with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, verifies `fstat` regular file & SHA-256 on the open FD, and spawns via `/proc/self/fd/<fd>` (with `O_CLOEXEC` preserved safely across `pre_exec` / fallback verification).
    - **Windows**: Opens binary with `FILE_SHARE_READ` (no write/delete sharing), verifies SHA-256 on the locked handle, verifies normalized `GetFinalPathNameByHandleW` matches the expected canonical path, and holds the locked handle open across `CreateProcessW`.
  - Expanded `reject_shell_executable` to deny both Windows (`cmd`, `powershell`, `pwsh`, `wscript`, `cscript`, `mshta`) and Unix shells (`sh`, `bash`, `zsh`, `dash`, `ksh`, `fish`, `ash`).
- **R2 (Cache Hardening)**:
  - Added per-entry monotonic `cache_epoch` & pre/post-read `FileIdentity` (`dev`/`ino`/`len`/`mtime` on Unix; `volume_serial`/`file_index`/`len`/`mtime` on Windows) verification so stale reads after invalidation cannot re-insert.
  - Added `InflightKey` keyed by `(scope, path, FileIdentity, cache_epoch)` with single-flight deduplication and cancellable waiter (`wait_cancellable`, 10 ms poll on `CancelToken`) so concurrent readers coalesce safely without leaking cross-version reads or stalling on cancellation.
  - Synchronized Windows `DirWatcher::start_win32` via `mpsc::sync_channel::<bool>(1)` to confirm the first `ReadDirectoryChangesW` arm before marking active; watcher error/overflow/drop fails closed and invalidates the scoped cache.
- **R3 (Parallel Execution & Cancellation)**:
  - Propagated per-operation `CancelToken` through `NativeExecContext`, `FileContentProvider::read_file_bounded_cancellable`, `builtins/diff.rs` (Myers-Hirschberg recursion & `d`-loop checkpoints), `builtins/text_ops.rs` (`SortLines`), `builtins/fs_ops.rs` (`CountLines` byte cap + cancel), and `builtins/search.rs`.
  - Fixed `BatchExecutor` (`device-exec/src/batch.rs`) so `Semaphore` permits stay held until `spawn_blocking` actually finishes (preventing orphaned tasks from exceeding concurrency caps), `fail_fast_notify` wakes waiting tasks immediately, and `batch_output_used` uses a `compare_exchange_weak` loop so rejected oversized outputs do not consume batch budget.
  - Enforced batch-wide ceilings (max items, max concurrency, total output bytes, total timeout) and mandatory per-item authorization hook before every item.
- **R4 (Authorization & Execution Contract)**:
  - Bound signed `DriverActionIntent` (`intent_id`, `action`, canonical `params`) directly to `NativeOperation` / `BatchRequest` construction inside `device-drivers/src/runtime.rs` and `gateway_dispatch.rs`; execution targets are built exclusively from verified canonical parameters.
  - Narrowed `execute_admitted_native_intent` visibility from `pub fn` to `pub(crate) fn` to eliminate external bypass paths around `AuthorityGate` / `enforce_and_execute`.
  - Aligned wire contract tests (`backend/tests/test_device_native_exec_integration.py`) with exact camelCase Rust schemas (`after`, `maxConcurrency`, `failFast`).
- **R5 (Product Integration Completion)**:
  - Completed `src-tauri` (`device-client/src-tauri/src/lib.rs`) integration for `workspace_read_native` capability reporting, active permissions, cache settings (`enabled`, `max_bytes`, `max_file_bytes`), runtime toggle, and live `Local Stop` / `Revoke` cancellation of in-flight native executions; gated `workspace_read_native` capability & active permissions on `!stopped && !revoked`.
  - Added full product-path E2E tests in `device-client/crates/device-drivers/tests/native_product_path_e2e.rs` (authority gate -> dispatch -> `device-exec` -> mid-flight `Local Stop` cancellation on 100k-line files) and `backend/tests/test_device_native_exec_integration.py` (including real `RpcDeviceDispatcher` fail-closed `DEVICE_RECEIPT_KEY_MISSING` verification).

### 9.2 Independent Code & Security Audit Results (R6)

Two independent subagent audits reviewed all R1–R5 changes:
- **R1–R3 Security & Concurrency Audit**: Found **2 P0, 5 P1, 7 P2, 4 P3**; Non-Goals check **CLEAN**.
  - Resolved **2/2 P0**: Windows `open_pinned_binary_file` final-path verification; `WalkBuilder::filter_entry` reparse pruning + `execute_find_files` re-verification.
  - Resolved **5/5 P1**: Handle-anchored `read_dir_in_workspace` (Unix `openat`/`fdopendir`/`fstatat`, Windows `open_dir_handle_no_reparse`); Windows resolved-path sensitive-component check; Unix `O_NONBLOCK` FIFO DoS guard; `InflightKey` keyed by `(FileIdentity, cache_epoch)`; Windows `DirWatcher::start_win32` arm synchronization.
  - Resolved **7/7 P2**: Unix shells in `reject_shell_executable`; omit `FILE_SHARE_DELETE` on Windows root dir; `FILE_READ_ATTRIBUTES` for Windows `metadata_in_workspace`; cancellable single-flight waiters; `fail_fast_notify` + post-permit recheck; `compare_exchange_weak` batch output budget; `diff.rs`/`text_ops.rs` abort checkpoints. (Plus 1 P3 bonus: `MAX_COUNT_BYTES` enforced inside `execute_count_lines` read loop.)
- **R4–R5 Auth Contract & Integration Audit**: Found **0 P0, 2 P1, 3 P2, 3 P3**; LLM/UI `fastsh` non-exposure **CLEAN**.
  - Resolved **2/2 P1**: `execute_admitted_native_intent` narrowed to `pub(crate)`; Python `native_batch_readonly` payload fixed to exact Rust camelCase contract.
  - Resolved **3/3 P2**: `src-tauri` unused import removed + `workspace_read_native` gated on `!stopped && !revoked`; `native_product_path_e2e.rs` scaled to 100k lines with strict mid-flight cancel assertion; real `RpcDeviceDispatcher` fail-closed receipt-key test added. (Plus 1 P3 bonus: redundant `#[cfg(windows)]` removed in `gateway_dispatch.rs`.)

### 9.3 Verification & Post-Remediation Performance Record (2026-12-09)

- **Local Rust Workspace Tests (`--locked --workspace --exclude aiagent-device-desktop`)**: **122 passed, 0 failed** (`aiagent-device-core` 43, `guardrails` 30, `aiagent-device-drivers` 14, `native_product_path_e2e` 2, `aiagent-device-exec` 26, `aiagent-device-transport` 7).
- **Local Rust Static Checks**: `cargo fmt --all -- --check` PASS; Linux `cargo clippy --all-targets -- -D warnings` PASS; Windows cross-clippy `cargo clippy -p aiagent-device-exec --target x86_64-pc-windows-msvc -- -D warnings` PASS.
- **Local Python Tests & Static Checks (`backend/tests/test_device_native_exec_integration.py`)**: **7/7 passed**, `ruff check` PASS, `ruff format --check` PASS, `mypy` PASS.
- **Post-Remediation Preliminary Release Benchmark (`cargo run --release -p aiagent-device-exec --example bench_native_exec --locked`, Linux)**:
  - `cold_read_100x16KiB_ms = 3.11`
  - `warm_read_100x16KiB_ms = 1.02` (**3.05x** speedup with handle-anchored open + `FileIdentity` + epoch + single-flight)
  - `cache_entries = 100`, `cache_used_bytes = 1,632,520`, `hits = 100`, `misses = 100`
  - `search_100_files_ms = 1.23`
  - `batch_16x_seq_ms = 19.68` vs `batch_16x_par4_ms = 14.07` (**1.40x** parallel speedup)
  - `process_runner_echo_avg_ms = 5.97`
- **External Gate (Physical Windows Host)**: `BLOCKED_HOST_UNAVAILABLE` — GitHub Actions `windows-2022` CI verifies compilation, clippy, and automated Windows tests, while physical Windows 11 host validation (real NTFS junction stress, live Tauri desktop UI, Defender/antivirus interaction, and physical CP932/UTF-16 console/process verification) remains an explicit external pre-merge gate.

## 10. R7 — Final Product Integration & Acceptance (PR #170)

### 10.1 R7 Remediation Summary

- **R7-1 (Product Execution Path — P1)**:
  - Added lock-free `GatewayControlHandle` and `DispatchIdentity` trait in `device-client/crates/device-drivers/src/gateway_dispatch.rs`, enabling immediate out-of-band cancellation (`trigger_local_stop`, `trigger_revoke`, `trigger_disconnect`, `set_paused`) and atomic locked resume (`try_resume_with_token`) without blocking on the dispatch handler mutex.
  - Wired `AppState` (`ui: Mutex<UiState>` + independent `live_control: RwLock<Option<GatewayControlHandle>>`) and `GatewayRuntimeBinding` (`RealDriverContext` + shared SQLite `LocalJournalFence` + `GatewayDispatchHandler`) into `device-client/src-tauri/src/lib.rs`, exposing `attach_gateway_runtime`, `dispatch_gateway_envelope`, `query_gateway_receipt`, and `live_control_handle`.
  - Unified `LocalJournal` onto a single SQLite file (`self.journal_path`) under the active `Scope` (eliminating split journals), added rollback on `persist_control()` error and disconnect of any prior runtime on re-attach, and switched `configure_native_exec` / `resume_local` to non-blocking `try_lock()` (`DISPATCH_IN_FLIGHT_RETRY`) while emergency `stop_local`/`revoke_local`/`disconnect_local`/`pause_local` signal `live_control` before acquiring `ui`.
- **R7-2 (Dynamic Capability Management — P1)**:
  - Gated `workspace_read_native`, `Build Recipe`, and `Android ADB` dynamically in both `UiState::capabilities()` / `active_permissions()` and `GatewayDispatchHandler::advertised_capabilities()` on live authenticated connection, non-stopped/non-revoked/non-paused state, zero unresolved `UNKNOWN` effects, active `RealDriverContext`, permitted workspace/driver readiness, and uncancelled `CancelToken`.
  - Added monotonic `capability_revision` tracking in `UiSnapshot` initialized to initial `capabilities()` and synchronized across every state transition (`attach_gateway_runtime`, `configure_native_exec`, `configure_local_policy`, `pause_local`, `resume_local`, `stop_local_emergency`, `revoke_local_device`, `disconnect_local`, `unpair_local`, `confirm_unknown_intent`, `snapshot`).
- **R7-3 (Real Product-Path E2E Verification — P1)**:
  - `device-client/crates/device-drivers/tests/native_product_path_e2e.rs`: Full `GatewayDispatchHandler::handle_dispatch_json_str()` & `handle_receipt_query_json_str()` wire E2E covering `native_read_file`, Ed25519 receipt verification (`verify_dispatch_receipt`), cached `RECEIPT_QUERY`, tampered arguments (`ARGS_DIGEST_MISMATCH`), forged grant signature, expired `START_PERMIT`, disallowed workspace, concurrent lock-free `trigger_revoke()` mid-batch, and `trigger_disconnect()`.
  - `device-client/src-tauri/src/lib.rs`: `r7_tauri_gateway_runtime_concurrent_stop_revoke_and_capability_updates` verifying `AppState` attachment, real native execution, non-blocking `DISPATCH_IN_FLIGHT_RETRY` on concurrent `configure_native_exec`/`resume_local`, immediate `stop_local_emergency`/`disconnect_local`/`revoke_local_device`, and `capability_revision` updates.
  - `backend/tests/test_device_native_exec_integration.py`: `test_r7_full_product_path_hmac_rpc_signed_dispatch_replay_auth_stop_disconnect` exercising a real HMAC-authenticated TCP `RpcServer` (`aiagent_core.rpc.RpcServer`) <-> `RpcDeviceDispatcher` <-> `DeviceExecutor` with real Ed25519 `CLOUD_GRANT`/`START_PERMIT`/receipt verification, replay rejection (`DISPATCH_REPLAY_REJECTED`), workspace denial (`WORKSPACE_NOT_PERMITTED`), forged receipt rejection, invalid HMAC key rejection, in-flight Local Stop (`FAILED`), in-flight Disconnect (`UNKNOWN`), and revoked device rejection.
- **R7-4 (Unix Binary Safety & External Gate — P2)**:
  - Linux (`device-client/crates/device-exec/src/security.rs`, `windows/unix_runner.rs`): Added `copy_and_seal_verified_binary_linux` using `memfd_create(MFD_CLOEXEC | MFD_ALLOW_SEALING)`, bounded streaming + `EINTR`-safe SHA-256 copy, `F_ADD_SEALS` (`F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL`), read-only `/proc/self/fd/<memfd>` re-open, and dropping the writable fd before `execve` (eliminating both same-inode write races and `ETXTBSY`). Verified by `linux_sealed_memfd_blocks_same_inode_overwrite_after_verification`.
  - Non-Linux Unix (macOS/BSD): Fail-closed with `NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE` in both `security.rs` and `unix_runner.rs` (split cleanly with `#[cfg(target_os = "linux")]` / `#[cfg(not(target_os = "linux"))]`), with `reject_shell_executable` checked before opening/sealing and dedicated fail-closed unit tests.

### 10.2 Independent Code & Security Audit Results (R7-5)

Two parallel independent subagent audits reviewed all R7 changes:
- **R7-1/R7-2/R7-3 Product Path & E2E Audit**: Found **1 P0, 5 P1, 6 P2, 4 P3** — **ALL resolved**:
  - **P0-1** (split `journal.db` vs `dispatch.db`): Unified onto single `self.journal_path` under `core_scope`.
  - **P1-1..P1-5**: Introduced `AppState` with independent `RwLock<Option<GatewayControlHandle>>` + non-blocking `try_lock()` in `configure_native_exec`/`resume_local`; exposed public host runtime API (`attach_gateway_runtime`, `dispatch_gateway_envelope`, `query_gateway_receipt`, `live_control_handle`) removing `#[allow(dead_code)]`; added rollback on `persist_control()` error and prior-runtime disconnect on re-attach; upgraded `native_product_path_e2e.rs` to drive full `handle_dispatch_json_str()`/`handle_receipt_query_json_str()` wire flows with Ed25519 receipt verification, tamper/expiry/workspace denial, revoke, and disconnect.
  - **P2-1..P2-6 & P3-1..P3-4**: Gated `Build Recipe`/`Android ADB` on full fail-closed preconditions + driver readiness; fixed `last_advertised_capabilities` init & missing `sync_capabilities()` calls; added atomic `try_resume_with_token` + `status.paused = true` in `sync_live_status()`; added forged receipt & wrong-HMAC negative E2E tests in Python; expanded `src-tauri` concurrency E2E test.
- **R7-4 Unix Security & Non-Goals Audit**: Found **1 P0, 1 P1, 1 P2, 1 P3**; Non-Goals check **CLEAN** — **ALL resolved**:
  - **P0**: Split `run_pinned_unix` into mutually exclusive `#[cfg(target_os = "linux")]` and `#[cfg(not(target_os = "linux"))]` functions and gated Linux-only imports/helpers.
  - **P1**: Checked `reject_shell_executable(&spec.executable.path)` prior to `verify_and_pin()`; gated execution tests with `#[cfg(any(windows, target_os = "linux"))]` and added non-Linux Unix fail-closed unit tests.
  - **P2/P3**: Added `src.rewind()` + `EINTR` retry in `copy_and_seal_verified_binary_linux` and updated doc comments.

### 10.3 R7 Verification Record & External Gates (2026-12-09)

- **Local Rust Workspace Tests (`--locked --workspace --exclude aiagent-device-desktop`)**: **124 passed, 0 failed** (`aiagent-device-core` 43, `guardrails` 30, `aiagent-device-drivers` 14, `native_product_path_e2e` 3, `aiagent-device-exec` 27, `aiagent-device-transport` 7).
- **Local Rust Static Checks**: `cargo fmt --all -- --check` PASS; Linux `cargo clippy --all-targets -- -D warnings` PASS; Windows cross-clippy `cargo clippy -p aiagent-device-exec --target x86_64-pc-windows-msvc -- -D warnings` PASS.
- **Local Python Tests & Static Checks (`backend/tests/test_device_native_exec_integration.py`)**: **8/8 passed**, `ruff check` PASS, `ruff format --check` PASS, `mypy` PASS.
- **External Gates (Explicitly Unverified / Fail-Closed)**:
  1. **Physical Windows Host (`BLOCKED_HOST_UNAVAILABLE`)**: GitHub Actions `windows-2022` CI verifies compilation, clippy, and automated Windows tests (including `src-tauri`), while physical Windows 11 host validation (real NTFS junction/reparse stress, live Tauri WebView desktop UI, antivirus/Defender interaction, and physical CP932/UTF-16 process execution) remains an explicit external pre-merge gate.
  2. **Non-Linux Unix Pinned Binary Execution (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`)**: macOS/BSD lacks Linux `memfd_create` + `F_ADD_SEALS` immutable fd sealing; pinned binary execution fails closed on non-Linux Unix until an OS-specific immutable execution mechanism is designed and validated on real macOS hardware.

---

## 11. R8 — Production Connection Finalization

### 11.1 Summary of R8 Changes

- **Resident Authenticated WSS Loop (`device-client/crates/device-transport`, `device-core`, `device-drivers/src/wss_runtime.rs`)**:
  - `ServerVerifiedSocket::receive_text_with_timeout`: Cancel-safe idle-timeout receive (borrows `self.stream.as_mut()`, preserving the live socket across `tokio::select!` and idle ticks while still dropping fail-closed on protocol error or close).
  - `DeviceSession` (`device-core/src/session.rs`): Added `receive_inbound_with_timeout`, `send_capability_update`, `send_control`, `InboundSessionMessage::CapabilityAck`, `InboundSessionMessage::Control`, and aligned `MAX_DISPATCH_FRAME = 64 * 1024` with transport/Gateway limits.
  - `GatewayWssRuntime` (`device-drivers/src/wss_runtime.rs`): Resident authenticated WSS loop reusing `DeviceSession::connect` / `PairingSession` (`WssPairingClient`) and existing Windows DPAPI `IdentityStore` (`DpapiIdentityProvider`, with debug-only `integration-fixture` provider gated off in release builds). Handles `DISPATCH`, `RECEIPT_QUERY`, live `CAPABILITY_UPDATE` / `CAPABILITY_ACK`, `CONTROL` (`STOP`/`REVOKE`/`PAUSE`), heartbeat liveness independent of inbound traffic, bounded exponential reconnect backoff, user-pause preservation across reconnects, and clean shutdown/abort on exit.
- **Tauri Startup, Pairing & Lifecycle Integration (`device-client/src-tauri/src/lib.rs`)**:
  - Added non-secret `PersistedEnrollment` metadata (private keys remain strictly in DPAPI `IdentityStore`), `AppState` WSS lifecycle (`start_wss_connection_with_provider`, `connect_enrolled_dpapi`, `try_autostart_enrolled_wss`, `shutdown_wss_runtime`), monotonic `active_wss_epoch` stale-event fencing, async Tauri commands `start_device_pairing` / `complete_device_pairing` / `connect_gateway`, live capability push on state transitions, bounded `CONTROL` flush before shutdown, and exit cleanup (`RunEvent::ExitRequested | RunEvent::Exit` and `Drop`).
- **Device Gateway WSS & RPC Extensions (`backend/device_gateway/{wss,server,relay_rpc}.py`)**:
  - Added strict validation for `CAPABILITY_UPDATE` and `CONTROL` frames (exact key sets, `MAX_BYTES` size bound, canonical ASCII revision integer, allowlisted capabilities/actions).
  - Hardened `GatewayDeviceRegistry`: `register()` closes superseded prior channels and resets capabilities; `update_capabilities()` and `handle_device_control()` verify active `sender` identity under lock; `send_control()` reports actual delivery status and unregisters dead channels; bounded `_last_control` LRU map and full cleanup in `close_all()`.
  - Added HMAC-authenticated RPC methods `device.capabilities` (`tool_gateway`, `api`, `ops`) and `device.control` (`api`, `ops`).
- **Real Cross-Process Python ↔ Rust E2E (`device-drivers/examples/device_wss_client.rs`, `backend/device_gateway/tests/test_r8_rust_gateway_e2e.py`, `device-client/ci/verify.sh`)**:
  - `device_wss_client` runs the production Rust stack (`WssPairingClient` → `GatewayWssRuntime` → `DeviceSession` → `GatewayDispatchHandler` → `RealDriverContext` → `LocalJournalFence` → `aiagent-device-exec`) against real Python `DeviceGatewayServer` (TLS 1.2+ WSS + HMAC RPC).
  - Covers pairing, authenticated connect/heartbeat, live capability updates (initial, local pause/resume), `native_read_file` with Ed25519 receipt verification, live WSS `RECEIPT_QUERY`, 4 rejection paths (`INTENT_CONFLICT`, `ARGS_DIGEST_MISMATCH`, `BAD_AUTHORITY_SIGNATURE`, `WORKSPACE_ID_MISMATCH`), disconnect + auto-reconnect (generation 2) + stale generation 1 rejection (`CONNECTION_GENERATION_MISMATCH`), local `STOP`, and remote `REVOKE` clean exit (`rc=0`).
  - `device-client/ci/verify.sh` builds `device_wss_client` with `--features integration-fixture --locked` so `linux-core` CI executes cross-process E2E with zero skips.

### 11.2 Independent Code & Security Audit Results (R8)

Two parallel independent audits reviewed all R8 changes (**0 P0 findings**; all P1 & P2 findings resolved):
- **Rust Production WSS & Tauri Audit (0 P0, 4 P1, 7 P2 — ALL resolved)**:
  - **P1**: Enforced `authorize_ipc` before `live_control` mutations in `pause_local`/`stop_local`/`revoke_local`/`disconnect_local`/`unpair_local`; deferred `online` transition until `WssRuntimeEvent::Connected`; tracked `user_paused` separately from transient disconnect and synced `driver_ctx.cancel_token` on reconnect; gated `IdentityProvider` import in `device_wss_client.rs` for Windows clippy `-D warnings`.
  - **P2**: Verified `active_wss_epoch` under `wss_runtime` lock before storing handle; added 300ms `shutdown_after_control` flush grace window; aborted timed-out task in `WssConnectionHandle::shutdown`; moved heartbeat deadline check to top of inner loop; converted `start_device_pairing`/`complete_device_pairing` to `async fn`; aligned `MAX_DISPATCH_FRAME = 64 * 1024`; restricted `DpapiIdentityProvider::load_or_create_for_pairing` fallback to `IDENTITY_NOT_FOUND`.
- **Python Gateway & E2E Audit (0 P0, 2 P1, 3 P2 — ALL resolved)**:
  - **P1**: Enforced active `sender` check in `update_capabilities`/`handle_device_control` (blocking superseded connections from overwriting active state); made `send_control` return actual delivery `bool` and unregister dead channels on failure.
  - **P2**: Enforced exact key sets, `MAX_BYTES` bound, and canonical ASCII digit validation on `CAPABILITY_UPDATE`/`CONTROL`; bounded `_last_control` as LRU `OrderedDict` and cleared `_capabilities` in `close_all()`; asserted distinct error codes on all E2E rejection paths and added HMAC RBAC (`FORBIDDEN_METHOD` / `BAD_REQUEST`) and stale-sender unit tests.

### 11.3 Remaining External Gates

- **Physical Windows Host (`BLOCKED_HOST_UNAVAILABLE`)**: GitHub Actions `windows-2022` CI verifies full workspace compilation (including `src-tauri`), `clippy --all-targets -- -D warnings`, and Windows automated tests; physical Windows 11 host validation (live DPAPI key protection on user profile, Tauri WebView desktop UI, NTFS junction/reparse stress, Defender interaction) remains an explicit external pre-merge gate.
- **Non-Linux Unix Pinned Binary Execution (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`)**: Remains fail-closed on macOS/BSD.

---

## 12. R9 — Final WSS Safety Hotfix & Fastsh v1.4.2 Selective Upstream Sync

### 12.1 R9 — WSS Receive Loop & DISPATCH Worker Separation

- **Three-Phase Dispatch Split (`device-client/crates/device-drivers/src/{authority_gate,runtime,gateway_dispatch}.rs`)**:
  - Split `enforce_and_execute` into `admit_and_begin` (short lock: signature/scope/nonce/journal admission → `EffectState::Started`) and `finish_admitted` (short lock: commit final state + signed receipt vs `UNKNOWN`).
  - Added lock-free `NativeExecSnapshot` / `DispatchExecSnapshot` and `PreparedDispatch` so `execute_prepared_dispatch` executes entirely off the `GatewayDispatchHandler` mutex on a worker thread.
  - Enforced `EffectState::Unknown` with **zero signed receipt** in `finalize_prepared_dispatch` whenever an admitted dispatch is cancelled, stopped, revoked, paused, offline, or superseded by a newer `connection_generation`.
  - Added `abandon_inflight_dispatch` (`EffectState::Started` → `EffectState::Unknown`) and hardened `handle_receipt_query` so `EffectState::Unknown | Started | CompletedLocal` (without a cached signed receipt) returns `sent: false, status: "UNKNOWN"`.
- **Bounded Worker Pool & Non-Blocking Receive Loop (`device-client/crates/device-drivers/src/wss_runtime.rs`)**:
  - Separated inbound WSS frame processing from DISPATCH execution using `tokio::task::spawn_blocking` bounded by `MAX_INFLIGHT_DISPATCHES = 4` (`Semaphore`) and bounded completion channel `mpsc::channel(8)`.
  - `tokio::select!` concurrently processes `cmd_rx`, `shutdown_rx`, `worker_done_rx`, and `session.receive_inbound_with_timeout(POLL_TICK)`, so remote `STOP` / `REVOKE` / `PAUSE`, `RECEIPT_QUERY`, `Heartbeat`, and disconnect are handled immediately even while DISPATCH workers are running.
  - Per-intent `CancelToken` map (`inflight_intents`) + generation fencing ensures stale-generation worker completions are abandoned (`abandon_inflight_dispatch`) and never sent on the wire.
  - Session exit cancels all in-flight workers, closes the socket, drains workers up to `WORKER_DRAIN_TIMEOUT = 2s`, and abandons any remaining `Started` intents to `EffectState::Unknown`.
- **Cross-Process E2E & CI Zero-Skip Enforcement (`backend/device_gateway/tests/test_r8_rust_gateway_e2e.py`, `.github/workflows/ai06-device-windows.yml`)**:
  - Added `test_r9_inflight_remote_stop_cancels_worker_and_marks_unknown` and `test_r9_inflight_disconnect_cancels_worker_and_preserves_unknown_on_reconnect` exercising real Python `DeviceGatewayServer` ↔ real Rust `device_wss_client` over TLS WSS.
  - Enforced `AIAGENT_REQUIRE_RUST_WSS_CLIENT: '1'` and explicit JUnit assertion (`tests >= 4, skipped == 0, failures == 0, errors == 0`) in `.github/workflows/ai06-device-windows.yml` (`linux-core`).

### 12.2 R9 Addendum — Fastsh v1.4.2 Selective Upstream Sync Ledger (`ed05f34362` → `v1.4.2`)

Audited all 15 upstream commits in `https://github.com/QwinkleTee/fastsh` between prior pin `ed05f34362725afe932bfbaa76f1fa270ec9512e` and tag `v1.4.2` (`f0e18ee702fe696f853b978f35dd1a65a85254b0` / tag commit `8d06c5d`):

| Upstream Commit | Summary | Decision | Rationale / Target in `aiagent-md` |
|---|---|---|---|
| `6e71572` | Trim split trailing UTF-8 sequence when capped capture truncates | **ADOPT (refined in R10)** | Initial R9 Addendum wired `trim_truncated_utf8_tail` into raw byte capture/read layers; **R10 moved UTF-8 tail-trimming strictly to the decoding layer (`decode_bytes_truncated`)** aligned with `EncodingMode` + `truncated` so raw bytes, CP932 half-width katakana (`0xC2..=0xDF`), and UTF-16LE/BE never lose bytes while truncated UTF-8 still avoids CP932 mojibake. |
| `acfaffc` | Do not count already-exited PIDs or console hosts as surviving background helpers | **ADOPT (selective)** | Ported `is_ignored_or_exited_helper_pid` (`ERROR_INVALID_PARAMETER`, `[0u16; 1024]` `QueryFullProcessImageNameW` buffer, post-query `GetExitCodeProcess` recheck) and `count_non_console_helpers` into `device-exec/src/windows/runner.rs` with Windows unit test. |
| `99732d2` | Use system codepage fallback for `rg`/`grep` when fallback env is unset | **SKIP (already solved)** | `device-exec/src/encoding.rs` (`decode_bytes` in `EncodingMode::Auto`) already resolves `fallback.or_else(system_console_encoding)` and `builtins/search.rs` already uses `EncodingMode::Auto` (with `EncodingMode::None` disabling fallback). No ambient `FASTSH_FALLBACK_ENCODING` env var is adopted. |
| `d0cdc21` | WorkspaceCache coherence, `is_reparse_or_symlink`, shell/session/web fixes | **SKIP (already stronger / non-goal)** | Upstream had 0 diffs in `src/workspace_cache.rs`. `device-exec/src/security.rs` already enforces `FILE_ATTRIBUTE_REPARSE_POINT` + handle-anchored opens (`O_NOFOLLOW` / `FILE_FLAG_OPEN_REPARSE_POINT`), and `cache/mod.rs` already enforces monotonic `cache_epoch`, fail-closed watcher health, pre/post-read `FileIdentity`, and single-flight dedup. Shell/session/web/atomic_fs changes are Non-Goals. |
| `1614cbf` | Native Windows ARM64 (`aarch64-pc-windows-msvc`) build/release support | **VERIFIED COMPILE + CI (R10)** | Audited `device-client/` (zero `x86_64`/`amd64` hardcodes, `windows_aarch64_msvc` in `Cargo.lock`) and added `cargo clippy -p aiagent-device-exec --all-targets --locked --target aarch64-pc-windows-msvc -- -D warnings` to `.github/workflows/ai06-device-windows.yml` (`windows-build`). Full workspace linking for ARM64 (`ring`/`rusqlite` C toolchain) and physical Windows 11 ARM64/x64 host validation remain explicit external gates. |
| `7bd6d41`, `978263a`, `4f3b8ba`, `4fddc32`, `03b5b7c`, `ec018ba`, `7a17e8b`, `cb17b35`, `fe4c523`, `8d06c5d` | Shell/sed/jq/rg CLI DX, background shell jobs, web/UI/MCP/installer/doctor/version bumps | **SKIP (Non-Goals)** | Excluded per selective porting policy (no arbitrary shell, web, MCP, UI, installer, or context compression). |

### 12.3 Independent Code & Security Audit Results (R9 + R9 Addendum)

Two parallel independent audits reviewed all R9 WSS Safety Hotfix and R9 Addendum (`fastsh` v1.4.2) changes (**0 P0 findings**; all **3 P1** and **5 P2** findings resolved):
- **R9 WSS Safety Audit (0 P0, 2 P1, 3 P2 — ALL resolved)**:
  - **P1-1**: Wrapped worker execution in `std::panic::catch_unwind` in `wss_runtime.rs` so a panicking worker transitions to `GateError::DriverUnknown("DISPATCH_WORKER_PANICKED")` and never strands `EffectState::Started` or hangs caller RPCs.
  - **P1-2**: Added RAII `InflightCleanupGuard` in `wss_runtime.rs` so `handle.abort()` during `shutdown_after_control`/`shutdown_now`/`Drop` cancels all in-flight tokens and abandons remaining `EffectState::Started` intents to `EffectState::Unknown`, and triggered disconnect immediately for terminal `CONTROL` actions.
  - **P2-3**: Hoisted `worker_sem` (`MAX_INFLIGHT_DISPATCHES = 4`) above the outer reconnect loop to bound concurrent blocking workers across reconnect churn.
  - **P2-4**: Exhaustively matched `self.fence.state()` in `handle_receipt_query` so storage errors fail closed with `"status": "UNKNOWN"`.
  - **P2-5**: Split `AppState::dispatch_gateway_envelope` in `src-tauri/src/lib.rs` into the 3-phase flow (`prepare_dispatch` → unlocked `execute_prepared_dispatch` → `finalize_prepared_dispatch`) so host dispatches never block the WSS receive loop.
- **R9 Addendum Fastsh v1.4.2 Audit (0 P0, 1 P1, 2 P2 — ALL resolved)**:
  - **P1-1**: Applied `trim_truncated_utf8_tail` on `ScopedCacheProvider` cache-hit truncation slices (`cache/mod.rs`) with regression unit test `r9_cache_hit_truncation_trims_incomplete_utf8_tail`.
  - **P2-1**: Cleared inactive `reap_deadline` / `zero_fallback_deadline` on `live_helpers` transitions in `windows/runner.rs` to eliminate bounded 0ms IOCP busy-spin.
  - **P2-2**: Clamped `QueryFullProcessImageNameW` slice length to `(img_len as usize).min(img_buf.len())`.

### 12.4 Remaining External Gates (Unchanged)

- **Physical Windows Host (`BLOCKED_HOST_UNAVAILABLE`)**: GitHub Actions `windows-2022` CI verifies compilation, `clippy --all-targets -- -D warnings`, and automated Windows tests (including `src-tauri`, `CappedSink`, and `count_non_console_helpers`), while physical Windows 11 (x64 & ARM64) host validation (live DPAPI key protection, Tauri WebView UI, NTFS junction/reparse stress, Defender interaction, CP932/UTF-16 physical console) remains an explicit external pre-merge gate.
- **Non-Linux Unix Pinned Binary Execution (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`)**: Remains fail-closed on macOS/BSD.

---

## 13. R10 — Final Encoding & ARM64 Compatibility Hotfix

### 13.1 Decoding-Layer UTF-8 Tail-Trimming Alignment

- **Lossless Raw-Byte Capture & Caching (`windows/runner.rs`, `windows/unix_runner.rs`, `native/mod.rs`, `cache/mod.rs`)**:
  - Removed destructive in-place `trim_truncated_utf8_tail` calls from `CappedSink::into_bytes`, `spawn_bounded_reader`, `DirectFsProvider::read_file_bounded`, and `ScopedCacheProvider` (both miss and cache-hit slicing), preserving exact raw byte buffers across all I/O and cache layers.
- **Encoding-Aware Decoding (`device-exec/src/encoding.rs`, `device-exec/src/lib.rs`)**:
  - Added `trim_truncated_utf8_tail_slice` and `decode_bytes_truncated(bytes, mode, fallback, truncated)` (with `decode_bytes` delegating with `truncated = false`), plus `is_binary_sample_for_mode` so explicit BOM-less `utf-16le`/`utf-16be` files are not misclassified as binary.
  - Trims incomplete 1–3 byte UTF-8 tails **only** when `truncated == true` and decoding as UTF-8 (`EncodingMode::Explicit(UTF_8)`, UTF-8 BOM, or `EncodingMode::Auto` UTF-8 detection that excludes unambiguous single-byte legacy endings such as CP932 ASCII + half-width katakana `0xC2..=0xDF`). `EncodingMode::None`, explicit non-UTF-8 (`cp932`, `utf-16le`, `utf-16be`), and UTF-16 BOM buffers are never UTF-8 tail-trimmed.
- **Caller Wiring (`builtins/{mod,fs_ops,search,text_ops,diff}.rs`, `device-drivers/src/project_adb.rs`)**:
  - Wired `decode_bytes_truncated(..., truncated)` and `read_text_bytes_for_encoding` across all typed text builtins (`ReadFile`, `ReadFileRange`, `SearchText`, `SortLines`, `UniqueLines`, `CompareFiles`) and `project_adb.rs` (`ProcessOutput` stdout/stderr).
- **Regression Coverage**:
  - Added unit and end-to-end builtin regression tests covering UTF-8 (2/3/4-byte split, BOM), Japanese CP932 (kanji + ASCII + half-width katakana `0xC2..=0xDF`), UTF-16LE/BE (BOM and BOM-less explicit), explicit encoding vs `EncodingMode::None`, and both uncached (`DirectFsProvider`) and cached (`ScopedCacheProvider` miss & hit) paths.

### 13.2 Windows ARM64 (`aarch64-pc-windows-msvc`) Compilation Compatibility & CI

- Verified actual `aarch64-pc-windows-msvc` target compilation and lint (`cargo clippy -p aiagent-device-exec --all-targets --locked --target aarch64-pc-windows-msvc -- -D warnings`) for the entire pure-Rust Win32 FFI / native execution crate (`aiagent-device-exec`).
- Added `targets: aarch64-pc-windows-msvc` and the `Windows ARM64 (aarch64-pc-windows-msvc) compile & clippy check` step to `.github/workflows/ai06-device-windows.yml` (`windows-build`).
- Crates with bundled C dependencies (`ring` / `libsqlite3-sys` in `aiagent-device-core` / `device-transport` / `device-drivers` / `src-tauri`) require an MSVC ARM64 C/C++ cross-toolchain not preinstalled on standard `windows-2022` x64 runners, and physical Windows 11 ARM64/x64 runtime verification remains an explicit external gate (`BLOCKED_HOST_UNAVAILABLE`).

### 13.3 Independent Code & Security Audit Results (R10)

An independent audit reviewed all R10 changes (**0 P0 findings**; **1 P1**, **2 P2**, and **3 P3/NIT** findings — **all resolved**):
- **P1-1**: Replaced `decode_without_bom_handling` (`last = true`) with streaming `decode_with_encoding` (`last = !truncated`) in `encoding.rs` so CP932/Shift_JIS (and CJK) multi-byte kanji split at a byte ceiling decode cleanly without falling through to UTF-8 mojibake in `EncodingMode::Auto` or emitting spurious errors in `Explicit`.
- **P2-1**: Streaming `decode_with_encoding` (`last = !truncated`) also resolves odd-byte and split-surrogate UTF-16LE/UTF-16BE truncation without emitting spurious `\u{FFFD}` / `invalid_sequences = 1`; added regression tests.
- **P2-2**: Added `FileContentProvider::read_file_bounded_raw_cancellable` (overridden in `ScopedCacheProvider` to fall back to handle-anchored raw read on binary negative-cache hits instead of returning the `vec![0u8]` sentinel) so `read_text_bytes_for_encoding` never bypasses `ctx.provider`.
- **P3/NIT**: Consolidated `std::str::from_utf8` to a single pass in `Auto` mode, fixed doc-comment wording, and extended `builtins/mod.rs` regression tests to cover cache-miss, binary negative-cache → explicit UTF-16 recovery, and cache-hit slicing end-to-end.

### 13.4 Remaining External Gates (Unchanged)

- **Physical Windows Host (x64 & ARM64) (`BLOCKED_HOST_UNAVAILABLE`)**: CI verifies x64 workspace build/tests/DPAPI E2E and `aarch64-pc-windows-msvc` `aiagent-device-exec` compile/clippy; physical Windows 11 (x64 & ARM64) host verification (live DPAPI key protection, Tauri WebView UI, NTFS junction/reparse stress, Defender interaction, CP932/UTF-16 physical console, and ARM64 native binary runtime) remains an explicit pre-merge external gate.
- **Non-Linux Unix Pinned Binary Execution (`NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE`)**: Remains fail-closed on macOS/BSD.
