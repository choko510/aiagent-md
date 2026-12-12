# Rust Client Privacy Lifecycle Transport & ViewModel Verification (`SPEC-GAP-0105`, R13)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Commit**: `264d51fc99badf6867713efaedf0fc7dc6fafe72`
- **Modified / Added Files** (strictly additive, zero modifications to existing desktop/mobile/WASM renderers):
  - `client/crates/client-transport/src/privacy.rs` (342 lines)
  - `client/crates/client-transport/src/routes.rs` (+29 lines)
  - `client/crates/client-transport/src/product_http.rs` (+130 lines)
  - `client/crates/client-transport/src/lib.rs` (+15 lines)
  - `client/crates/client-transport/tests/privacy_transport_tests.rs` (395 lines)
  - `client/crates/client-view-model/src/privacy.rs` (655 lines)
  - `client/crates/client-view-model/src/lib.rs` (+8 lines)
  - `client/crates/client-view-model/tests/privacy_viewmodel_tests.rs` (248 lines)

## 1. PR #173 Compatibility & Legacy Architecture Guardrails

- **Strictly Additive**: Zero existing public types, routes, or `ProductClient` methods from PR #173 (`integration/unified-rust-client`) or PR #177 (`integration/universal-connectivity`) were altered or removed.
- **Zero React / Legacy Tauri Revival**: Confirmed zero files added or touched under legacy React web apps or `src-tauri/`. All DTOs and ViewModel state machines are pure `serde`/`std` Rust compatible with `x86_64`, `wasm32-unknown-unknown`, `aarch64-apple-ios`, and Android.
- **Secret Redaction in `Debug`**: Manual `fmt::Debug` implementations on `ErasurePreviewResponse`, `ErasureConfirmRequest`, `ErasureWorkflowState`, and `PrivacyActionIntent` redact `confirm_token` as `"<REDACTED>"` so one-time erasure tokens cannot leak into logs or crash dumps.

## 2. Two-Step Erasure Enforcement in `client-view-model`

`PrivacyViewModelState` enforces an irreversible two-step confirmation state machine:
1. `request_erasure_preview()` transitions `Idle -> PreviewLoading` and emits `PrivacyActionIntent::PreviewErasure`.
2. `apply_erasure_preview()` transitions to `PreviewBlockedByLegalHold` if `blocked_by_legal_hold || !blocking_hold_ids.is_empty()`, or to `AwaitingExplicitConfirmation { acknowledged_irreversible: false, .. }` only when a non-empty `confirm_token` is supplied.
3. `confirm_erasure()` **rejects** one-click confirmation with:
   - `PrivacyWorkflowError::PreviewRequiredBeforeConfirm` if no preview exists,
   - `PrivacyWorkflowError::ExplicitAcknowledgmentRequired` until `set_erasure_irreversible_acknowledged(true)` is called,
   - `PrivacyWorkflowError::BlockedByActiveLegalHold` if a matching user/workspace/tenant hold is active in local state.
4. `ProductClient::confirm_privacy_erasure()` additionally rejects invalid `job_id` path segments and empty `confirm_token` fail-closed before issuing any HTTP request.

## 3. Verified Rust Test Results

- `cargo test -p client-transport --test privacy_transport_tests`: **4 passed, 0 failed** (`0.04s`)
  - `erasure_preview_and_confirm_redact_confirm_token_in_debug`
  - `privacy_dtos_roundtrip_camel_and_snake_case_payloads`
  - `privacy_routes_match_v1_contract_and_reject_traversal`
  - `product_client_executes_privacy_lifecycle_endpoints_and_fail_closes_invalid_writes`
- `cargo test -p client-view-model --test privacy_viewmodel_tests`: **3 passed, 0 failed** (`0.00s`)
  - `erasure_preview_blocked_by_legal_hold_cannot_be_confirmed`
  - `privacy_view_model_projects_jobs_active_holds_dsar_and_retention_updates`
  - `two_step_erasure_forbids_one_click_confirm_and_requires_explicit_acknowledgment`

## 4. Independent Review Findings (Blocking Before K2 Draft PR)

- **`K2-REV-001` (P1 — Blocking)**: `client-transport` DTOs do not match the live FastAPI `/v1/privacy/*` JSON envelopes:
  - `POST /v1/privacy/dsar/export` returns `{jobId, job, receipt, bundle, bundleSha256}` (no top-level `status`/`subjectType`/`subjectId`), whereas `DsarExportResponse` requires top-level `status`, `subject_type`, `subject_id`.
  - `POST /v1/privacy/erasure/preview` nests `subjectType`/`subjectId`/`matchingCounts` under `preview` and returns `activeLegalHolds` objects, whereas `ErasurePreviewResponse` requires top-level `subject_type`/`subject_id` and expects `blockingHoldIds`/`estimatedCounts`.
  - `POST /v1/privacy/legal-holds` wraps the object in `{"legalHold": {...}}`, whereas `create_privacy_legal_hold()` deserializes directly into `LegalHoldSummary`.
  - `PUT /v1/privacy/retention-policies` wraps the object in `{"retentionPolicy": {...}}`, whereas `update_privacy_retention_policy()` deserializes directly into `RetentionPolicySummary`.
  - `GET /v1/privacy/inventory` returns `{"tenantId": ..., "inventory": [...]}`, whereas `PrivacyInventoryResponse` expects `categories`.
- **`K2-REV-006` (P3 — Non-blocking)**: `ProductClient` omits helper methods for `POST /v1/privacy/legal-holds/{hold_id}/release` and `POST /v1/privacy/retention-gc/run`.
