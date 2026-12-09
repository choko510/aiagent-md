# Third-Party Notices

This crate (`aiagent-device-exec`) selectively incorporates and adapts source code from the following open-source project:

## fastsh

- **Upstream Repository**: https://github.com/QwinkleTee/fastsh
- **Pinned Upstream Commit**: `ed05f34362725afe932bfbaa76f1fa270ec9512e` (post-`v1.4.0`, 2026-12-09)
- **Initial Reference Tag**: `v1.4.0` (`6f3da347f3e68db4c14910b545f7466863e8b466`)
- **License**: MIT License (full text in `LICENSES/fastsh-MIT.txt`)
- **Copyright**: `Copyright (c) 2026 fastsh contributors`
- **Selectively Adapted Components**:
  - `src/windows/runner.rs` — adapted from `fastsh/src/runner_win.rs` (Win32 `CreateProcessW` + `CREATE_SUSPENDED` + `AssignProcessToJobObject` + `ResumeThread`, `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`, `OwnedHandle`, IOCP overlapped pipes, helper reaping; hardened with allowlist env and pinned binary verification, without PATH search or `cmd.exe` fallback).
  - `src/encoding.rs` — adapted from `fastsh/src/encoding.rs` (UTF-8/BOM/CP932/UTF-16 decoding and Windows codepage mapping).
  - `src/builtins/diff.rs` — ported from `fastsh/src/diff.rs` (Myers-Hirschberg linear-space line diff).
  - `src/cache/mod.rs` and `src/cache/watcher.rs` — adapted from `fastsh/src/workspace_cache.rs` (16-way sharded saturating CLOCK LRU, binary negative-cache, singleflight tree cache, and `ReadDirectoryChangesW` watcher; re-scoped to `CacheScopeKey` trust boundaries).
  - `src/batch.rs` — adapted from `fastsh/src/shell/batch.rs` (Tokio Semaphore concurrency, DAG cycle validation, and cooperative cancellation; re-typed with mandatory per-item authorization).

Explicitly excluded from `fastsh`: generic shell parser (`deno_task_shell`), MCP server (`rmcp`), web search/distiller (`reqwest`/`htmd`), Smart Digest / context compression, metrics/dashboard UI, CLI, and auto-installers.
