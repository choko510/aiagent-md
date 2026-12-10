# R12-HF Independent Code & Stability Review — HF-01 (Web SSE E2E Stability)

- **Target Commit (`HEAD`)**: `86de1cbf3f3a96d732361adb2a5dc9af3290474b`
- **Review Mode**: Read-only code audit (no source/test edits, no build/git mutations)
- **Findings Count**: **P0 = 0 | P1 = 0 | P2 = 0 | P3 = 1**
- **Verdict**: **`APPROVE`**

---

## 1. Scope & Diff Integrity

Verified via `git rev-parse HEAD` and `git show --stat 86de1cbf3f3a96d732361adb2a5dc9af3290474b`:

- `HEAD` matches `86de1cbf3f3a96d732361adb2a5dc9af3290474b` exactly.
- Modified files in commit:
  - `client-ui-rs/crates/client-app-web/src/browser_executor.rs` (+286 / -26)
  - `backend/tests/test_rust_web_pg_e2e.py` (+11 / -6)
  - HF-02 files (out of HF-01 scope): `ui_customization_v2_routes.py`, `ui_customization_v2.py`, `test_r12_consent_receipt_and_unresolved_ops.py`
- **Zero changes** to `Cargo.toml`, `Cargo.lock`, or `backend/migrations/`.

---

## 2. Verification Matrix

### 2.1 Stale `Effect::ConnectSseStream` & Post-Message `spawn_sse_stream` Isolation — **PASS**
- **Helper**: `should_spawn_sse_for_channel` (`browser_executor.rs:1983–1995`) enforces all three invariants:
  1. `matches!(ctrl.state.session.status, AuthStatus::Authenticated)`
  2. `ctrl.state.session.scope.matches_session_epoch(session_epoch)`
  3. `ctrl.state.chat.channel_id.as_deref() == Some(channel_id)`
- **Entry Guard**: `wasm_net::spawn_sse_stream` (`browser_executor.rs:4998–5004`) checks `should_spawn_sse_for_channel` **before** inspecting `ACTIVE_SSE.channel_id` (`5006`), resetting `c.sse` (`5008–5011`), or calling `h.cancel()` (`5015`).
- **Call Sites Covered**: All three `spawn_sse_stream` callers—`Effect::CreatePersonalChatAndPostMessage` (`4613`), `Effect::PostMessage` (`4731`), and `Effect::ConnectSseStream` (`4769`)—route through this guard. A trailing `ConnectSseStream` (e.g., after `FetchChannelMessages` resolves for a previously selected channel) or delayed post-message callback can no longer cancel `ACTIVE_SSE`, wipe `c.sse`'s `Last-Event-ID` cursor, or hijack the active channel stream.

### 2.2 Async Boundary Fencing in `spawn_sse_stream` (Including 410 Resync) — **PASS**
- **Helper**: `is_sse_response_current` (`browser_executor.rs:2001–2009`) composes `should_spawn_sse_for_channel` with `ctrl.state.chat.stream_epoch == expected_stream_epoch`.
- **Outer Loop Entry (`5023–5038`)**: Verifies `should_spawn_sse_for_channel` and `ACTIVE_SSE.generation == generation` before capturing `expected_stream_epoch = c.state.chat.stream_epoch` and building the request plan.
- **`execute_fetch_raw` (`5043–5099`)**:
  - `Err` path (`5044–5047`): checks `ACTIVE_SSE.generation == generation` before backoff sleep and re-checks full channel/session/generation invariants at loop top (`5024–5031`).
  - `Ok(resp)` path (`5065–5099`): checks `ACTIVE_SSE.generation == generation` (`5065–5074`), then checks `is_sse_response_current` (`5080–5090`) **before** mutating `c.sse_last_status` or invoking `c.sse.on_http_status(status, generation)`. Stale responses cancel `resp.body()` reader and return immediately without corrupting `c.sse` state or triggering spurious 401 logout / 410 resync.
- **`BrowserSseAction::FullResyncRequired` (410 Gone, `5102–5180`)**:
  - Calls `c.state.chat.begin_full_snapshot_resync()` (`5107`), which increments `stream_epoch`.
  - After `fetch_initial_workspace_data(...).await` (`5109–5110`) and `execute_api_json::<MessagePageDto>(&req).await` (`5126–5128`), guards at `5111–5120`, `5130–5139`, and `5144` intentionally use `should_spawn_sse_for_channel` + `ACTIVE_SSE.generation == generation` rather than `is_sse_response_current`. This prevents false rejection from the intentional `stream_epoch` bump while still rejecting channel switches, session epoch changes, or logout.
  - After the 250ms delay (`5178`), `continue` re-enters the outer loop and refreshes `expected_stream_epoch` (`5036`).
- **`reader.read()` Loop (`5249–5342`)**:
  - Pre-read checks `ACTIVE_SSE.generation == generation` (`5250–5254`).
  - Post-read (`5258–5271`) checks both `ACTIVE_SSE.generation == generation` and `is_sse_response_current(c, session_epoch, &channel_id, expected_stream_epoch)`, cancelling the reader and breaking on staleness.
  - Authoritative snapshot resync (`5316–5340`) checks `is_sse_response_current` and `!c.state.chat.authoritative_resync_pending`.
- **EOF Reload (`5343–5415`)**:
  - Pre-fetch (`5343–5348`), post-fetch (`5358–5367`), mutation block (`5371–5382`, now keeping `apply_messages_page_response` inside the guard), and pre-sleep (`5390–5397`) all check `ACTIVE_SSE.generation == generation` and `should_spawn_sse_for_channel`.
- **Host Unit Tests (`browser_executor.rs:14972–15100`)**:
  - `hf01_should_spawn_sse_rejects_stale_channel_after_channel_switch`
  - `hf01_is_sse_response_current_fences_stream_epoch_bump`
  - `hf01_sse_fencing_rejects_session_epoch_mismatch_and_logout`

### 2.3 `browser_adapter.rs` HTTP Status & `Last-Event-ID` Cursor Handling — **PASS**
- `build_stream_request` (`browser_adapter.rs:356–373`): attaches `Last-Event-ID` header whenever `self.state.last_event_id()` is present.
- `on_http_status` (`browser_adapter.rs:376–388`):
  - `200` → `Connected`
  - `410` → resets `DurableSseState` (clears stale cursor, preserves `revocation_epoch` and `policy`) → `FullResyncRequired`
  - `401 | 403` → `NeedsReauth` (executor distinguishes `403` notice-only stop at `browser_executor.rs:5182–5189` vs `401` `LogoutAndPurge` at `5190–5205`)
  - `429 | 503` (and other transient codes) → `schedule_reconnect(jitter_seed)` preserving `last_event_id` for cursor resume.
- `seed_cursor_if_empty` (`browser_adapter.rs:424–439`) & `on_frame` (`391–401`): cursor restore from message page never overwrites an existing cursor, and incoming frames advance `last_event_id` while resetting backoff attempt count (`sse_client.rs:356`).

### 2.4 `backend/tests/test_rust_web_pg_e2e.py` Integrity & Fault Injection — **PASS**
- Diff (`lines 119–130`, `369–372`) **only** adds optional `AIAGENT_E2E_BIND_HOST` (default `"127.0.0.1"`) with IPv6 `AF_INET6` / bracketed URL support.
- **No timeouts extended, no assertions weakened or removed, no tests skipped.**
- Flow 14 Fault Injection (`lines 1187–1214`) opens the Space, waits for `r8-live`, reads its exact `data-channel-id`, registers `page.route(f"**/v1/ui/channels/{r8_live_channel_id}/stream*", _sse_fault_injector)`, and clicks `r8-live`. With HF-01's channel/epoch fencing, `r8-live` is isolated from any in-flight `first_ch` effect completion.

---

## 3. Findings

| Severity | Count | Details |
|---|---:|---|
| **P0** | 0 | None |
| **P1** | 0 | None |
| **P2** | 0 | None |
| **P3** | 1 | **Minor non-blocking observation (`browser_executor.rs:5044–5047`)**: On `execute_fetch_raw` transport `Err`, the guard checks `ACTIVE_SSE.generation == generation` before sleeping `err_delay_ms` without also checking `should_spawn_sse_for_channel`. Because no controller state is mutated and the loop top (`5024–5031`) checks both invariants before any subsequent fetch, this cannot cause stream hijacking or stale mutation; it could only delay task exit by one sleep interval if channel/auth state changed without invoking `close_sse_stream()`. |

---

## 4. Final Verdict

**`APPROVE`** (`P0=0, P1=0, P2=0, P3=1`). HF-01 cleanly closes the stale-channel SSE hijacking race and fences all async boundaries in `spawn_sse_stream` while preserving 410 full-snapshot resync and keeping E2E assertions/timeouts intact.
