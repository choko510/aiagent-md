# Product Reachability Matrix (R8 Baseline -> Final)

- **Branch**: `integration/rust-mobile-r5-final`
- **Phase 0 Baseline HEAD**: `5d92fc87464a52663b447e62f4bb7d98b18d8a9b`
- **Status Legend**:
  - `REACHABLE_VERIFIED`: UI -> Action -> Effect -> Transport -> Real Backend -> State -> UI confirmed with executable evidence
  - `REACHABLE_HARNESS`: Non-GUI bridge / transport contract harness verified against real PG15 Backend; GUI/device E2E remains external
  - `GAP_R8_TARGET`: Known gap targeted for closure in R8-A / R8-B / R8-C
  - `EXTERNAL_ONLY`: Requires macOS Xcode / iOS Simulator / Android Emulator / Windows GUI host

## Platform Reachability Overview (Phase 0 Inventory)

| Feature / Operation | Windows (`client-app-desktop`) | Web (`client-app-web`) | Android (`client-app-android`) | iOS (`client-app-ios`) |
| --- | --- | --- | --- | --- |
| Login / Session / Logout / Origin Switch | `GAP_R8_TARGET` (B-04 bridge harness) | `REACHABLE_VERIFIED` (C-01 auth revoke ext.) | `REACHABLE_HARNESS` (B-01/B-02 audit) | `GAP_R8_TARGET` (A-01/A-02/A-08) |
| Personal Chat Create / Send / List | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-04) |
| Space Create / Rename / Delete / Switch | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05) |
| Channel Create / Rename / Delete / Switch | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05) |
| Message Send / History / Pagination | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` (C-02 10k) | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05/A-07) |
| SSE Streaming / Reconnect / Last-Event-ID | `GAP_R8_TARGET` (B-04) | `GAP_R8_TARGET` (C-01/C-03) | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-01/A-05) |
| Thread Create / Post / List | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05) |
| Note CRUD | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05) |
| Watch CRUD + Pause / Resume / Delete | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05) |
| Activity + Approval Decision | `GAP_R8_TARGET` (B-04) | `GAP_R8_TARGET` (C-01) | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05/A-06) |
| Attachment Upload (3-step / Streaming) | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-03) | `GAP_R8_TARGET` (A-03) |
| Artifact Download / Safe Preview | `GAP_R8_TARGET` (B-04) | `GAP_R8_TARGET` (C-01) | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05/A-06) |
| Studio State / Generate / Lifecycle | `GAP_R8_TARGET` (B-04) | `GAP_R8_TARGET` (C-01) | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05/A-06) |
| Models List (`/v1/models`) | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05 fix `/v1/ui/models`) |
| Task Control (Stop / Emergency Stop) | `GAP_R8_TARGET` (B-04) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-01) | `GAP_R8_TARGET` (A-05/A-06) |
| Theme / IME Incremental DOM Patch | `EXTERNAL_ONLY` (Windows GUI) | `REACHABLE_VERIFIED` | `REACHABLE_HARNESS` (B-06) | `GAP_R8_TARGET` (A-07) |

*This matrix is updated in R8-D after R8-A, R8-B, and R8-C complete with verified UI triggers, Effect mappings, canonical API routes, and exact evidence file paths.*
