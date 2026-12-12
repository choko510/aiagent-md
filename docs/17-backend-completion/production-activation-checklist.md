# Production Activation Checklist, Runbooks & UI Handoff

## 1. Final Campaign Verdict
- **Development Completion Verdict:** `BACKEND_CODE_ACCEPTED_WITH_EXTERNAL_GATES`
- **Merge Recommendation:** `MERGE_READY_WITH_EXPLICIT_GATES` (Draft PR submitted; no automatic `main` merge performed)

## 2. Production Hard-Offs Preserved (Fail-Closed)
All production safety guards remain intact and fail-closed:
- `AIAGENT_JEV_ADAPTER_ENABLED=0` (opt-in feature flag)
- `AIAGENT_LIGHTPANDA_ENABLED=0` (opt-in read-only adapter; binary absent in container)
- `AIAGENT_SCRAPLING_ENABLED=0` (opt-in extraction adapter)
- `AIAGENT_DEVICE_REAL_DRIVERS_ENABLED` (requires real host drivers & signed permits)
- `AIAGENT_ISOLATION_ATTESTATION_FILE` (required for `profile=production` via `evaluate_production_preflight`)
- Existing `0001`..`0052` PostgreSQL migrations remain untouched and immutable.

## 3. Remaining External Gates (`PARKED_EXTERNAL`)
| ID | Status | Missing Prerequisite | Required Owner Action |
|---|---|---|---|
| `BE-24` (Lightpanda) | `PARKED_EXTERNAL` | `lightpanda` binary in host/container image | Install pinned Lightpanda binary and run Chromium vs Lightpanda benchmark |
| `BE-30..32,36` (Live External APIs) | `PARKED_EXTERNAL` | Commercial API keys / Telegram bot credentials | Provision sandbox/staging credentials and run live contract smoke tests |
| `BE-54` (Real-Device Drivers) | `PARKED_EXTERNAL` | Physical Windows/Android/USB devices | Execute Cua/Win32/ADB host verification on real target hardware |
| `BE-55` (KVM Two-VM Topology) | `PARKED_EXTERNAL` | `/dev/kvm` hardware virtualization host | Run `deploy/kvm` attestation & two-VM isolation acceptance on bare-metal/nested-KVM host |
| `BE-60` (24h/72h Soak) | `PARKED_EXTERNAL` | Long-lived staging host | Run 24h/72h continuous soak test with Prometheus/RSS tracking |

## 4. Deployment & Backup/Restore Runbook Summary
1. Verify `aiagent_core.capability_gate.capability_matrix(profile="production")` and `aiagent_core.fault_injection.validate_fault_injection_config()` pass with fail-closed profile defaults, Sentinel reachability, PostgreSQL RLS, and intact hard-off guards.
2. Apply migrations sequentially (`0001`..`0070`+; current `APP_SCHEMA_VERSION = 70` on `main`); never mutate applied migrations.
3. Perform encrypted backups via `aiagent_core.ops.backup()` (AES-256-GCM + `manifest.hmac`) and restore via `aiagent_core.ops.restore()` into an isolated target DB; `OutboxRelay` terminally retires pre-restore `RESTORE_STALE` rows without re-polling.
4. Monitor `aiagent_core.resources.ResourceGovernor` admission rejections, worker RSS, OpenTelemetry traces (`aiagent_core.telemetry`), and Prometheus `/metrics` (`aiagent_core.metrics`).

## 5. Parallel UI Campaign Handoff
- Zero files modified under `web/`, `ui-shared/`, `ui-experiments/`, `docs/08-interfaces/ui-reference/`, `docs/08-interfaces/ui-implementation-progress/`, or PR #149 files.
- Additive backend contracts available for UI integration:
  - `BrowserSessionControl.to_api_projection()` (`sessionId`, `mode`, `agentPaused`, `revoked`, `frameCacheGeneration`)
  - `ScreenshotRoiRequest` typed ROI contract
  - `FeedbackLearningStore`, `PersistentGoal.to_snapshot()`, `ObservabilityCostTracer.summary()`
