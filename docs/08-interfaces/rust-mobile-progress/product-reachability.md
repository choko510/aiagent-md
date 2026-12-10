# Product Reachability Matrix (R8 Final)

- **Branch**: `integration/rust-mobile-r5-final`
- **Status Legend**:
  - `REACHABLE_VERIFIED`: Real UI -> Action -> Effect -> Transport -> Real PG15 Backend -> State -> UI verified in executable E2E (`r8-web-full-e2e.json`)
  - `REACHABLE_HARNESS`: Real client session/bridge/worker -> Canonical Backend Routes -> Real PG15 Backend verified on Linux (`r8-desktop-product-bridge.json`, `r8-android-product-contract.json`, `r8-ios-transport-contract.json`); target-OS GUI/Simulator/Emulator E2E remains `PARKED_EXTERNAL`
  - `EXTERNAL_GUI_ONLY`: Pure OS-native GUI/IME/Keychain/device rendering check covered in `external-acceptance-runbook.md`

## Cross-Platform Operation Reachability (All 16 Product Flows)

| Feature / Operation | Canonical Route (`client-transport::routes`) | Windows (`client-app-desktop`) | Web (`client-app-web`) | Android (`client-app-android`) | iOS (`client-app-ios`) |
| --- | --- | --- | --- | --- | --- |
| Login / Session / Logout / Origin Switch | `/v1/auth/session` | `REACHABLE_HARNESS` (`r8-desktop-product-bridge.json`) | `REACHABLE_VERIFIED` (`r8-web-full-e2e.json` #01/#02/#09/#10/#15) | `REACHABLE_HARNESS` (`r8-android-product-contract.json`) | `REACHABLE_HARNESS` (`r8-ios-transport-contract.json`, `r8-ios-session-isolation.json`) |
| Personal Chat Create / Send / List | `/v1/ui/chats` + `/v1/ui/channels/{id}/messages` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#03/#04) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` (A-04 split) |
| Space Create / Rename / Delete / Switch | `/v1/ui/spaces` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#06) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` |
| Channel Create / Rename / Delete / Switch | `/v1/ui/spaces/{id}/channels`, `/v1/ui/channels/{id}` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#06) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` |
| Message Send / History / Cursor Pagination | `/v1/ui/channels/{id}/messages` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#04/#05, `r8-web-large-history.json` 10k) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` |
| SSE Streaming / Reconnect / `Last-Event-ID` / `410` | `/v1/ui/channels/{id}/stream` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#04/#14, `r8-web-streaming-stress.json` 50Hz/100Hz) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` (15 SSE events) |
| Thread Create / Post / List | `/v1/ui/channels/{id}/threads`, `/v1/ui/threads/{id}/messages` | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (post reply routed; thread CRUD UI deferred) | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (deferred from iOS UI) |
| Note CRUD | `/v1/ui/notes`, `/v1/ui/notes/{id}` | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (deferred from Web WASM UI) | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (deferred from iOS UI) |
| Watch CRUD + Pause / Resume / Delete | `/v1/watches`, `/v1/watches/{id}/{action}` | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (deferred from Web WASM UI) | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (deferred from iOS UI) |
| Activity + Approval (`OutcomeUnknown` + Reconcile) | `/v1/ui/activity`, `/v1/approvals/{id}/decision` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#08/#11/#12) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` |
| Attachment 3-Step Upload (Streaming / Chunked) | `/v1/multimodal/uploads` + `/chunks/{i}` + `/complete` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#07) | `REACHABLE_HARNESS` (64 KiB SAF streaming) | `REACHABLE_HARNESS` (25 MiB file-slice FFI) |
| Artifact List / Download / HTML Reject / ObjectURL Purge | `/v1/artifacts/generated/{id}/download` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#08/#13) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` |
| Studio State / Generate / Release Lifecycle / Rollback | `/v1/ui/studio/*` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#08/#16) | `REACHABLE_HARNESS` | `PARTIAL_HARNESS` (state & rollback wired; generate/release deferred) |
| Models Catalog | `/v1/models` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` (#03) | `REACHABLE_HARNESS` | `REACHABLE_HARNESS` (fixed from `/v1/ui/models`) |
| Task Control (Stop / Emergency Stop) | `/v1/tasks/{id}/{action}` | `REACHABLE_HARNESS` | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` | `PARTIAL_CORE_ONLY` (local stop state; `/v1/tasks/{id}/{action}` deferred) |
| Incremental DOM Patch & IME Preservation | `client-mobile-shell::dom_patch` / `client-app-web::dom_patch` | `EXTERNAL_GUI_ONLY` (egui MS-IME on Windows) | `REACHABLE_VERIFIED` (`r8-web-performance.json`, `r8-web-streaming-stress.json`) | `REACHABLE_HARNESS` (`client-mobile-shell` single source) | `REACHABLE_HARNESS` (`window.aiagentApplyDomPatch` + WKWebView) |

## Exhaustive Effect Coverage Audit
- `client-runtime`: **15/15** `client_core::Effect` variants matched exhaustively (0 `_ => {}`).
- `client-app-web`: **15/15** `client_core::Effect` variants matched exhaustively (0 `_ => {}`).
- `client-app-android`: **15/15** `client_core::Effect` variants matched exhaustively (0 `_ => {}`).
- `client-app-ios`: **15/15** `client_core::Effect` variants matched exhaustively (0 `_ => {}`).
- `client-app-desktop`: Exhaustive `ActivityPanelAction` and `BridgeCommand` handling (0 `_ => {}`).
