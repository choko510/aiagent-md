# Repository Path & Crate Reference Inventory (R0-C)

- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Date**: `2026-12-11`
- **Summary**: `{"total_unique_files": 245, "active_files": 179, "historical_files": 66}`

## Active References Requiring Migration in R3/R7/R8

| File | Classification | Patterns |
|---|---|---|
| `.dockerignore` | `ACTIVE` | client-ui-rs |
| `.gitattributes` | `ACTIVE` | device-client |
| `.github/workflows/ai06-device-windows.yml` | `ACTIVE` | Cargo.lock, aiagent-device-core, aiagent-device-desktop, aiagent-device-exec, cross_gateway_fixture, device-client |
| `.github/workflows/rust-mobile-client-ci.yml` | `ACTIVE` | Cargo.lock, client-app-android, client-app-desktop, client-app-ios, client-app-web, client-mobile-shell |
| `.github/workflows/ui-spaces-v8.yml` | `ACTIVE` | client-app-desktop, client-app-web, client-mobile-shell, client-ui-rs |
| `.gitignore` | `ACTIVE` | client-ui-rs |
| `audit/cross-contract/check_no_react_product.py` | `ACTIVE` | client-ui-rs |
| `backend/device_gateway/README.md` | `ACTIVE` | aiagent-device-core, cross_gateway_fixture, device-client |
| `backend/device_gateway/schemas/__init__.py` | `ACTIVE` | device-client |
| `backend/device_gateway/schemas/device-connection-v1.schema.json` | `ACTIVE` | device-client |
| `backend/device_gateway/schemas/device-pairing-v3.schema.json` | `ACTIVE` | device-client |
| `backend/device_gateway/tests/test_pairing_pg.py` | `ACTIVE` | device-client |
| `backend/device_gateway/tests/test_r8_rust_gateway_e2e.py` | `ACTIVE` | aiagent-device-exec, device-client, device_wss_client |
| `backend/device_gateway/tests/test_w4_device_cross_process.py` | `ACTIVE` | device-client |
| `backend/migrations/0064_ui_customization_releases.up.sql` | `ACTIVE` | client-theme |
| `backend/migrations/0066_ui_customization_platform_v2.up.sql` | `ACTIVE` | client-theme |
| `backend/packages/api/src/aiagent_api/app.py` | `ACTIVE` | client-ui-rs |
| `backend/packages/api/src/aiagent_api/system_status.py` | `ACTIVE` | client-ui-rs |
| `backend/packages/api/src/aiagent_api/ui_customization_routes.py` | `ACTIVE` | client-theme |
| `backend/packages/core/src/aiagent_core/ops.py` | `ACTIVE` | client-ui-rs |
| `backend/packages/core/src/aiagent_core/ui_customization.py` | `ACTIVE` | client-theme |
| `backend/packages/core/src/aiagent_core/ui_customization_v2.py` | `ACTIVE` | client-theme |
| `backend/packages/development/src/aiagent_development/code_intelligence/inventory.py` | `ACTIVE` | Cargo.lock |
| `backend/packages/domain/src/aiagent_domain/semver.py` | `ACTIVE` | client-ui-model |
| `backend/packages/domain/src/aiagent_domain/ui_ir_v2.py` | `ACTIVE` | client-ui-model |
| `backend/packages/gateways/src/aiagent_gateways/device_dispatch.py` | `ACTIVE` | device-client |
| `backend/packages/gateways/src/aiagent_gateways/providers.py` | `ACTIVE` | client-theme |
| `backend/tests/test_r11_final_api_contracts.py` | `ACTIVE` | client-app-web, client-ui-rs |
| `backend/tests/test_r11_idempotency_lock_e2e.py` | `ACTIVE` | client-app-web, client-core, client-ui-rs |
| `backend/tests/test_r11_legacy_regression_recovery_pg_e2e.py` | `ACTIVE` | client-app-web, client-ui-rs |
| `backend/tests/test_r11_product_parity_pg_e2e.py` | `ACTIVE` | client-ui-rs |
| `backend/tests/test_r12_final_unified_safety_e2e.py` | `ACTIVE` | client-ui-rs |
| `backend/tests/test_rust_android_contract_pg_e2e.py` | `ACTIVE` | client-app-android, client-ui-rs |
| `backend/tests/test_rust_desktop_bridge_pg_e2e.py` | `ACTIVE` | client-app-desktop, client-runtime, client-ui-rs |
| `backend/tests/test_rust_ios_transport_contract_pg_e2e.py` | `ACTIVE` | client-app-ios, client-ui-rs |
| `backend/tests/test_rust_native_runtime_pg_e2e.py` | `ACTIVE` | client-runtime, client-transport, client-ui-rs |
| `backend/tests/test_rust_web_pg_e2e.py` | `ACTIVE` | client-app-web, client-ui-rs |
| `backend/tests/test_rust_web_scale_and_soak_pg.py` | `ACTIVE` | client-app-web, client-ui-rs |
| `backend/tests/test_rust_web_v2_pg_e2e.py` | `ACTIVE` | client-ui-rs |
| `backend/tests/test_ui_customization_api.py` | `ACTIVE` | client-theme |
| `backend/tests/test_ui_customization_pg.py` | `ACTIVE` | client-theme |
| `backend/tests/test_ui_customization_v2_api.py` | `ACTIVE` | client-theme |
| `backend/tests/test_ui_customization_v2_migration_pg.py` | `ACTIVE` | client-theme |
| `backend/tests/test_ui_wave4_mobile_and_policy_e2e.py` | `ACTIVE` | Cargo.lock, client-app-desktop, client-app-web, client-ui-rs |
| `client-ui-rs/Cargo.lock` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `client-ui-rs/Cargo.toml` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `client-ui-rs/android/app/build.gradle.kts` | `ACTIVE` | com.aiagent |
| `client-ui-rs/android/app/proguard-rules.pro` | `ACTIVE` | com.aiagent |
| `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/KeystoreSecretStore.kt` | `ACTIVE` | com.aiagent |
| `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/MainActivity.kt` | `ACTIVE` | client-app-android, com.aiagent |
| `client-ui-rs/android/app/src/main/java/com/aiagent/spaces/RustBridge.kt` | `ACTIVE` | client-app-android, com.aiagent |
| `client-ui-rs/crates/client-app-android/Cargo.toml` | `ACTIVE` | client-app-android, client-core, client-mobile-shell, client-theme, client-transport, client-ui-model |
| `client-ui-rs/crates/client-app-android/examples/android_product_contract_harness.rs` | `ACTIVE` | client-app-android |
| `client-ui-rs/crates/client-app-android/src/bridge_contract.rs` | `ACTIVE` | client-app-android, client-ui-rs |
| `client-ui-rs/crates/client-app-android/src/jni_bridge.rs` | `ACTIVE` | com.aiagent |
| `client-ui-rs/crates/client-app-android/src/lib.rs` | `ACTIVE` | client-app-android, client-core, client-theme, client-transport, client-ui-model, client-view-model |
| `client-ui-rs/crates/client-app-android/src/render.rs` | `ACTIVE` | client-view-model |
| `client-ui-rs/crates/client-app-android/tests/android_bridge_tests.rs` | `ACTIVE` | client-mobile-shell |
| `client-ui-rs/crates/client-app-desktop/Cargo.toml` | `ACTIVE` | client-app-desktop, client-core, client-render-egui, client-runtime, client-theme, client-transport |
| `client-ui-rs/crates/client-app-desktop/examples/desktop_product_bridge_harness.rs` | `ACTIVE` | client-app-desktop, client-runtime |
| `client-ui-rs/crates/client-app-desktop/src/sample_data.rs` | `ACTIVE` | client-theme, client-transport |
| `client-ui-rs/crates/client-app-desktop/src/studio_panel.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-app-desktop/tests/desktop_tests.rs` | `ACTIVE` | client-app-desktop |
| `client-ui-rs/crates/client-app-desktop/tests/platform_v2_desktop_tests.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-app-desktop/tests/product_desktop_tests.rs` | `ACTIVE` | Cargo.lock, client-ui-rs |
| `client-ui-rs/crates/client-app-ios/Cargo.toml` | `ACTIVE` | client-app-ios, client-core, client-mobile-shell, client-theme, client-transport, client-ui-model |
| `client-ui-rs/crates/client-app-ios/examples/ios_transport_contract_harness.rs` | `ACTIVE` | client-app-ios |
| `client-ui-rs/crates/client-app-ios/src/lib.rs` | `ACTIVE` | client-app-ios, client-core, client-theme, client-ui-model, client-view-model |
| `client-ui-rs/crates/client-app-ios/src/parity.rs` | `ACTIVE` | client-app-ios, client-theme |
| `client-ui-rs/crates/client-app-ios/src/routes.rs` | `ACTIVE` | client-app-ios |
| `client-ui-rs/crates/client-app-ios/src/session.rs` | `ACTIVE` | client-core, client-theme, client-ui-model, client-view-model |
| `client-ui-rs/crates/client-app-ios/src/shell_html.rs` | `ACTIVE` | client-theme, client-view-model |
| `client-ui-rs/crates/client-app-ios/src/worker.rs` | `ACTIVE` | client-transport |
| `client-ui-rs/crates/client-app-ios/tests/ios_session_isolation_tests.rs` | `ACTIVE` | client-app-ios |
| `client-ui-rs/crates/client-app-web/Cargo.toml` | `ACTIVE` | client-app-web, client-core, client-theme, client-transport, client-view-model |
| `client-ui-rs/crates/client-app-web/src/browser_adapter.rs` | `ACTIVE` | client-app-web |
| `client-ui-rs/crates/client-app-web/src/cui_t18_guard.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-app-web/src/lib.rs` | `ACTIVE` | client-app-web, client-core, client-theme, client-transport, client-ui-model, client-view-model |
| `client-ui-rs/crates/client-app-web/tests/web_app_tests.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-app-web/tests/web_v2_tests.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-app-web/web-shell/bootstrap.mjs` | `ACTIVE` | client-app-web |
| `client-ui-rs/crates/client-core/Cargo.toml` | `ACTIVE` | client-core, client-theme, client-ui-model |
| `client-ui-rs/crates/client-core/src/reducer.rs` | `ACTIVE` | client-core |
| `client-ui-rs/crates/client-mobile-shell/Cargo.toml` | `ACTIVE` | client-core, client-mobile-shell, client-theme, client-view-model |
| `client-ui-rs/crates/client-mobile-shell/src/lifecycle.rs` | `ACTIVE` | client-core |
| `client-ui-rs/crates/client-mobile-shell/src/navigation.rs` | `ACTIVE` | client-view-model |
| `client-ui-rs/crates/client-mobile-shell/src/parity.rs` | `ACTIVE` | client-mobile-shell, client-theme, client-transport |
| `client-ui-rs/crates/client-mobile-shell/tests/mobile_shell_tests.rs` | `ACTIVE` | client-core |
| `client-ui-rs/crates/client-mobile-shell/tests/mobile_v2_tests.rs` | `ACTIVE` | client-mobile-shell |
| `client-ui-rs/crates/client-render-egui/Cargo.toml` | `ACTIVE` | client-render-egui, client-theme, client-ui-model |
| `client-ui-rs/crates/client-runtime/Cargo.toml` | `ACTIVE` | client-core, client-runtime, client-transport, client-ui-model |
| `client-ui-rs/crates/client-runtime/examples/native_backend_harness.rs` | `ACTIVE` | client-runtime, client-transport |
| `client-ui-rs/crates/client-runtime/src/lib.rs` | `ACTIVE` | client-runtime |
| `client-ui-rs/crates/client-runtime/src/mapping.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-runtime/src/observe.rs` | `ACTIVE` | client-core |
| `client-ui-rs/crates/client-runtime/tests/runtime_executor_tests.rs` | `ACTIVE` | client-core, client-theme |
| `client-ui-rs/crates/client-theme/Cargo.toml` | `ACTIVE` | client-theme, client-ui-model |
| `client-ui-rs/crates/client-transport/Cargo.toml` | `ACTIVE` | client-transport, client-ui-model |
| `client-ui-rs/crates/client-ui-model/Cargo.toml` | `ACTIVE` | client-ui-model |
| `client-ui-rs/crates/client-ui-model/src/v2.rs` | `ACTIVE` | client-theme |
| `client-ui-rs/crates/client-view-model/Cargo.toml` | `ACTIVE` | client-theme, client-ui-model, client-view-model |
| `client-ui-rs/crates/client-view-model/src/surface.rs` | `ACTIVE` | client-ui-model |
| `client-ui-rs/ios/AiAgentSpaces.xcodeproj/project.pbxproj` | `ACTIVE` | client-app-ios, com.aiagent |
| `client-ui-rs/ios/AiAgentSpaces/AiAgentSpacesApp.swift` | `ACTIVE` | client-app-ios |
| `client-ui-rs/ios/AiAgentSpaces/IosTransportAdapter.swift` | `ACTIVE` | client-app-ios, com.aiagent |
| `client-ui-rs/ios/AiAgentSpaces/LocalSchemeHandler.swift` | `ACTIVE` | com.aiagent |
| `client-ui-rs/ios/AiAgentSpaces/RustBridge.swift` | `ACTIVE` | com.aiagent |
| `client-ui-rs/scripts/build-android-apk.sh` | `ACTIVE` | client-app-android |
| `client-ui-rs/scripts/build-ios-xcframework.sh` | `ACTIVE` | client-app-ios |
| `client-ui-rs/scripts/build-web-wasm.sh` | `ACTIVE` | Cargo.lock, client-app-web, client-ui-rs |
| `client-ui-rs/scripts/package-windows.ps1` | `ACTIVE` | Cargo.lock, client-app-desktop, client-ui-rs |
| `client-ui-rs/scripts/run_r11_soak.py` | `ACTIVE` | client-ui-rs |
| `contracts/ui_ir_v2_golden_fixtures.json` | `ACTIVE` | client-ui-model |
| `deploy/README.md` | `ACTIVE` | client-ui-rs |
| `deploy/compose/compose.dev.yaml` | `ACTIVE` | client-ui-rs |
| `deploy/docker/Dockerfile.rust-web` | `ACTIVE` | client-ui-rs |
| `device-client/.gitignore` | `ACTIVE` | tauri |
| `device-client/Cargo.lock` | `ACTIVE` | aiagent-device-core, aiagent-device-desktop, aiagent-device-drivers, aiagent-device-exec, aiagent-device-transport, tauri |
| `device-client/Cargo.toml` | `ACTIVE` | tauri |
| `device-client/IMPLEMENTATION-AUDIT.md` | `ACTIVE` | Cargo.lock |
| `device-client/README.md` | `ACTIVE` | Cargo.lock, aiagent-device-desktop, device-client |
| `device-client/REVIEW-127-TRACKING.md` | `ACTIVE` | device-client, tauri |
| `device-client/ci/package-dev.ps1` | `ACTIVE` | aiagent-device-desktop |
| `device-client/ci/verify.sh` | `ACTIVE` | aiagent-device-core, aiagent-device-drivers, aiagent-device-exec, aiagent-device-transport, device_wss_client |
| `device-client/contracts/device-authority-v1.schema.json` | `ACTIVE` | device-client |
| `device-client/contracts/device-connection-v1.schema.json` | `ACTIVE` | device-client |
| `device-client/contracts/device-pairing-v3.schema.json` | `ACTIVE` | device-client |
| `device-client/crates/device-core/Cargo.toml` | `ACTIVE` | aiagent-device-core, aiagent-device-transport, cross_gateway_fixture |
| `device-client/crates/device-core/src/discovery.rs` | `ACTIVE` | tauri |
| `device-client/crates/device-drivers/Cargo.toml` | `ACTIVE` | aiagent-device-core, aiagent-device-drivers, aiagent-device-exec, aiagent-device-transport, device_wss_client |
| `device-client/crates/device-drivers/examples/device_wss_client.rs` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-drivers/src/cua_driver.rs` | `ACTIVE` | aiagent-device-drivers |
| `device-client/crates/device-drivers/src/gateway_dispatch.rs` | `ACTIVE` | tauri |
| `device-client/crates/device-drivers/tests/native_product_path_e2e.rs` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-exec/Cargo.toml` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-exec/THIRD_PARTY.md` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-exec/examples/bench_native_exec.rs` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-exec/src/lib.rs` | `ACTIVE` | aiagent-device-core, aiagent-device-drivers, aiagent-device-exec |
| `device-client/crates/device-exec/src/security.rs` | `ACTIVE` | aiagent-device-drivers |
| `device-client/crates/device-exec/src/windows/runner.rs` | `ACTIVE` | aiagent-device-exec |
| `device-client/crates/device-transport/Cargo.toml` | `ACTIVE` | aiagent-device-transport |
| `device-client/docs/fastsh-integration/PHASE0-AUDIT-AND-ARCHITECTURE.md` | `ACTIVE` | Cargo.lock, aiagent-device-core, aiagent-device-desktop, aiagent-device-drivers, aiagent-device-exec, aiagent-device-transport |
| `device-client/src-tauri/Cargo.toml` | `ACTIVE` | aiagent-device-core, aiagent-device-desktop, aiagent-device-drivers, tauri |
| `device-client/src-tauri/build.rs` | `ACTIVE` | tauri |
| `device-client/src-tauri/src/lib.rs` | `ACTIVE` | aiagent-device-core, aiagent-device-drivers, aiagent-device-exec, tauri |
| `device-client/src-tauri/tauri.conf.json` | `ACTIVE` | tauri |
| `docs/08-interfaces/cross-platform-generative-ui-research.md` | `ACTIVE` | client-app-desktop, client-render-egui, client-theme, client-transport, client-ui-model, device-client |
| `docs/08-interfaces/customization-platform-v2/acceptance-ledger.json` | `ACTIVE` | Cargo.lock, client-app-web, client-ui-rs |
| `docs/08-interfaces/customization-platform-v2/adr/ADR-044-customization-platform-v2.md` | `ACTIVE` | client-ui-model, client-ui-rs, client-view-model |
| `docs/08-interfaces/customization-platform-v2/architecture.md` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `docs/08-interfaces/customization-platform-v2/baseline.md` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `docs/08-interfaces/customization-platform-v2/external-acceptance-runbook.md` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios |
| `docs/08-interfaces/customization-platform-v2/integration-audit.md` | `ACTIVE` | Cargo.lock, client-ui-rs |
| `docs/08-interfaces/customization-platform-v2/migration-plan.md` | `ACTIVE` | client-theme |
| `docs/08-interfaces/customization-platform-v2/phase-09.md` | `ACTIVE` | Cargo.lock |
| `docs/08-interfaces/customization-platform-v2/research/R01-ui-ir-and-oss.md` | `ACTIVE` | client-app-desktop, client-render-egui, client-ui-model, client-ui-rs |
| `docs/08-interfaces/customization-platform-v2/research/R02-extension-host-and-slots.md` | `ACTIVE` | client-app-android, client-app-ios, client-app-web, client-core, client-mobile-shell, client-render-egui |
| `docs/08-interfaces/customization-platform-v2/research/R03-platforms-tokens-and-policies.md` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `docs/08-interfaces/customization-platform-v2/research/R04-compatibility-and-composition.md` | `ACTIVE` | client-core, client-theme, client-ui-model |
| `docs/08-interfaces/customization-platform-v2/research/R05-recovery-bisect-and-performance.md` | `ACTIVE` | client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell, client-render-egui |
| `docs/08-interfaces/customization-platform-v2/research/R06-data-action-event-security.md` | `ACTIVE` | client-core, client-runtime, client-transport, client-ui-model, client-ui-rs |
| `docs/08-interfaces/customization-platform-v2/research/R07-studio-marketplace-migration-sync.md` | `ACTIVE` | client-theme |
| `docs/08-interfaces/customization-platform-v2/research/R09-independent-design-review.md` | `ACTIVE` | client-app-android, client-app-ios, client-app-web, client-mobile-shell, client-render-egui, client-runtime |
| `docs/08-interfaces/customization-platform-v2/research/R09-remediation-closure.md` | `ACTIVE` | client-ui-model, client-view-model |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-a-backend-security.md` | `ACTIVE` | client-theme |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-a-round2.md` | `ACTIVE` | client-theme |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-b-round2.md` | `ACTIVE` | Cargo.lock, client-app-android, client-app-desktop, client-app-ios, client-app-web, client-mobile-shell |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-b-rust-renderers.md` | `ACTIVE` | Cargo.lock, client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-c-round2.md` | `ACTIVE` | client-app-android, client-app-desktop, client-app-ios, client-app-web, client-core, client-mobile-shell |
| `docs/08-interfaces/customization-platform-v2/reviews/reviewer-c-studio-ux-perf.md` | `ACTIVE` | client-app-desktop, client-app-web, client-core, client-mobile-shell, client-theme, client-transport |
| `docs/08-interfaces/customization-platform-v2/threat-model.md` | `ACTIVE` | client-ui-model, client-view-model |
| `docs/08-interfaces/ui-reference/IMPLEMENTATION_ORCHESTRATOR.md` | `ACTIVE` | device-client |
| `docs/08-interfaces/ui-reference/V8_MOCK_CORRESPONDENCE.md` | `ACTIVE` | client-app-desktop, client-app-web, client-core, client-mobile-shell, client-theme, client-ui-model |
| `docs/10-infrastructure/docker-first/file-ownership.md` | `ACTIVE` | client-ui-rs |
| `docs/10-infrastructure/docker-first/open-pr-conflict-ledger.md` | `ACTIVE` | client-ui-rs |
| `docs/10-infrastructure/docker-first/r2-integration-report.md` | `ACTIVE` | client-ui-rs |
| `docs/11-qa/step4-codex-host-handoff.md` | `ACTIVE` | aiagent-device-desktop, device-client |
| `docs/16-app-development/local-device-rust-client.md` | `ACTIVE` | Cargo.lock, tauri |
| `scripts/verify_pr169_docker_integration.sh` | `ACTIVE` | client-ui-rs |

Total ACTIVE files listed: 179
