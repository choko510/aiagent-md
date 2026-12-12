# CAMP-K / R16-09: Evidence & `UNCONFIRMED` Closure Integrity Audit

- **Auditor Role**: K2-C (`CAMP-K` / `R16-09`)
- **Branch**: `integration/privacy-lifecycle-k2`
- **Audited Commits**:
  - K1 `HEAD` (R16-06 / R16-07 / R16-10): `760be4f957df074732374013177b5a48e53de6f1`
  - K2 `HEAD` (merged K1 + K2): `be663926eff046b1965a262951eb61bbd06bdca5`
  - K2 Review Remediation (`K2-REV-001`..`005`): `22889c826195cb6295db82d4af04d6a04fdf76a1`
- **Assigned Artifacts Updated**:
  - `docs/19-production-foundation-camp-k/unconfirmed-requirement-closure.json`
  - `docs/19-production-foundation-camp-k/spec-audit-delta-ledger.json`
  - `docs/19-production-foundation-camp-k/validate_camp_k_artifacts.py`
  - `docs/19-production-foundation-camp-k/r16-unconfirmed-closure-audit.md`

## 1. Pre-R16 vs. Post-R16 Closure Counts (387 CAMP-K + 604 Out-of-Scope = 991)

| Category | Pre-R16 (Header Claim) | Pre-R16 (Actual Items) | Post-R16 (Audited) | Delta vs. Pre-R16 Items | `execution_result` |
|---|---:|---:|---:|---:|---|
| `CLOSED_VERIFIED_K1` | 273 | 273 | **172** | `-101` | `PASS` |
| `RECONCILED_CONTRACT_BASELINE_K1` | 78 | 78 | **97** | `+19` | `CONTRACT_ONLY` |
| `CLOSED_VERIFIED_K2` | 16 *(stale)* | 36 | **36** | `0` | `PASS` |
| `UNCONFIRMED` (Downgraded) | 0 | 0 | **82** | `+82` | `UNCONFIRMED` |
| **CAMP-K Total** | **367 *(drift)*** | **387** | **387** | **0** | — |
| Out-of-Scope Handoff (`CAMP-A`..`CAMP-J`) | 604 | 604 | **604** | `0` | Handoff |
| **Reconciled Grand Total** | **971 *(drift)*** | **991** | **991** | **0** | **0 unaccounted** |

### Integrity Defects Found & Corrected from R15
1. **Stale Summary Count Drift**: `unconfirmed-requirement-closure.json` declared `"CLOSED_VERIFIED_K2": 16` in `camp_k_counts_by_closure_status` while 36 records carried `CLOSED_VERIFIED_K2` (summing to 367 instead of 387). Similarly, `spec-audit-delta-ledger.json` declared `"CLOSED_IN_CODE_AND_TESTS": 6` and `"IMPLEMENTED_PENDING_K2_REVIEW_REMEDIATION": 1` while 7 findings carried `CLOSED_IN_CODE_AND_TESTS` (after `SPEC-GAP-0105` was remediated in `22889c82`). Both summary tables are now reconciled and enforced by `validate_camp_k_artifacts.py`.
2. **Conflation of Static Docs / Contract Reconciliation with Runtime Verification**: 101 K1 requirements lacked either a verifiable runtime symbol or a dedicated executed test ID in `backend/tests/` and were downgraded honestly (19 to `RECONCILED_CONTRACT_BASELINE_K1`, 82 to `UNCONFIRMED`).
3. **Structured Evidence Enrichment**: All 208 runtime-verified records (`172` `CLOSED_VERIFIED_K1` + `36` `CLOSED_VERIFIED_K2`) now carry explicit, programmatically verified `symbol`, `caller`, `callee`, `pinned_sha`, `test_id`, and `execution_result == "PASS"` fields.

## 2. Downgraded Requirements (101 Total)

### A. Downgraded `CLOSED_VERIFIED_K1` → `RECONCILED_CONTRACT_BASELINE_K1` (19 Requirements)

| Target Round | Specification Source | Count | Requirement IDs | Downgrade Reason |
|---|---|---:|---|---|
| `K1-R2` | `docs/01-contracts/error-taxonomy.md` | 17 | `ERR-001`..`ERR-017` | Full 17-item error taxonomy is a contract surface reconciled against baseline (`CapabilityDeniedError` is tested in `test_r2_capability_gate.py`, but no dedicated E2E runtime suite verifies all 17 error taxonomy clauses). |
| `K1-R9` | `conformance/agent_runtime/README.md` | 1 | `AUD-QA-002` | Conformance README reconciliation without a dedicated runtime symbol or executed test. |
| `K1-R9` | `docs/08-interfaces/rest-api.md` | 1 | `AUD-QA-003` | REST API specification reconciliation without a dedicated per-clause runtime test. |

### B. Downgraded `CLOSED_VERIFIED_K1` → `UNCONFIRMED` (82 Requirements)

| Target Round | Specification Source | Count | Requirement IDs | Downgrade Reason |
|---|---|---:|---|---|
| `K1-R8` | `docs/11-qa/benchmark-and-release-gates.md` | 19 | `QA-BENCH-001`..`QA-BENCH-019` | R15 cited only static markdown/JSON docs (`k1-independent-review.json`, `k1-acceptance-report.md`, `resource-benchmark.md`); no verifiable runtime symbol and no automated benchmark/soak release-gate test ID in `backend/tests/`. |
| `K1-R8` | `docs/09-security/prompt-injection-defense.md` | 14 | `INJ-001`..`INJ-014` | R15 cited only static review/benchmark reports; no CAMP-K runtime prompt-injection defense symbol or executed test ID in `backend/tests/`. |
| `K1-R9` | `docs/11-qa/test-harness-and-fixtures.md` | 27 | `QA-FIX-001`..`QA-FIX-027` | Blanket QA harness reconciliation lacked dedicated per-requirement runtime symbols and executed harness conformance tests. |
| `K1-R9` | `docs/11-qa/end-to-end-acceptance.md` | 22 | `QA-E2E-001`..`QA-E2E-022` | Full-stack E2E acceptance criteria span multi-campaign flows and CI Docker Compose E2E; lacked per-requirement runtime verification. |

## 3. Runtime-Verified Evidence Matrix (208 Requirements: 172 K1 + 36 K2)

Every runtime-verified entry was programmatically verified via Python `importlib` symbol resolution, on-disk test file & test function lookup, and `git cat-file -e` commit verification:

| Phase / Round | Spec Source | Count | Verified Symbol | Verified Test ID (`PASS`) | Pinned SHA |
|---|---|---:|---|---|---|
| `K1-R1` | `fault-injection-and-concurrency.md` | 20 | `aiagent_core.fault_injection.maybe_fault` | `backend/tests/test_r1_fault_injection_isolation.py::test_validate_fault_injection_rejects_non_test_profiles` | `684191fc` |
| `K1-R2` | `authentication-and-user-isolation.md` | 19 | `aiagent_core.capability_gate.require_capability` | `backend/tests/test_r2_capability_gate.py::test_capabilities_endpoints_require_auth` | `760be4f9` |
| `K1-R2` | `network-egress-and-ssrf.md` | 17 | `aiagent_core.telemetry.validate_otlp_endpoint` | `backend/tests/test_r4_r5_observability.py::test_otlp_egress_policy_conformance` | `760be4f9` |
| `K1-R2` | `runtime-cell-isolation.md` | 16 | `aiagent_sandbox.supervisor._prepare_cgroup_v2_delegation` | `backend/tests/test_r7_backup_restore_outbox.py::test_prepare_cgroup_v2_delegation_recovers_from_transient_ebusy` | `760be4f9` |
| `K1-R2` | `sandbox-and-capabilities.md` | 16 | `aiagent_core.capability_gate.evaluate_capability` | `backend/tests/test_r2_capability_gate.py::test_production_capability_gate_never_blanket_unlocks_disabled_features` | `760be4f9` |
| `K1-R4` | `observability-and-cost-tracing.md` | 9 | `aiagent_core.telemetry.install_observability` | `backend/tests/test_r4_r5_observability.py::test_r16_07_real_end_to_end_otlp_receiver_and_prometheus_scrape` | `760be4f9` |
| `K1-R5` | `budget-and-limits.md` | 6 | `aiagent_core.resources.ResourceGovernor.admit` | `backend/tests/test_r3_resource_governor.py::test_admit_refreshes_stale_snapshot_without_readyz` | `53cc7422` |
| `K1-R6` | `docker-deployment.md` | 5 | `aiagent_core.ops.backup` | `backend/tests/test_r7_backup_restore_outbox.py::test_compose_egress_and_checklist_reconciled` | `760be4f9` |
| `K1-R6` | `job-queue-and-outbox.md` | 15 | `aiagent_core.relay.OutboxRelay.run_once` | `backend/tests/test_r7_backup_restore_outbox.py::test_outbox_relay_terminally_retires_restore_stale_without_repolling` | `7e98775d` |
| `K1-R6` | `checkpoint-and-recovery.md` | 2 | `aiagent_core.ops._decode_cell` | `backend/tests/test_r7_backup_restore_outbox.py::test_logical_backup_restore_preserves_jsonb_scalars` | `760be4f9` |
| `K1-R6` | `backup-upgrade-and-recovery.md` | 11 | `aiagent_core.ops.restore` | `backend/tests/test_r7_backup_restore_outbox.py::test_backup_restore_tamper_downgrade_and_temp_cleanup` | `760be4f9` |
| `K1-R8` | `sentinel-authority.md` | 19 | `aiagent_sentinel.main.build_server` | `backend/tests/test_sentinel_egress.py::test_permit_allows_bound_destination_once` | `760be4f9` |
| `K1-R8` | `secrets-and-credentials.md` | 17 | `aiagent_core.telemetry.redact_span_attributes` | `backend/tests/test_r4_r5_observability.py::test_redact_span_attributes_strips_secrets_prompts_and_pii` | `760be4f9` |
| `K2-R10` | `database-schema-and-migrations.md` | 20 | `aiagent_core.migrate.up` | `backend/tests/test_k2_privacy_lifecycle.py::test_migration_0071_schema_and_rls_cross_tenant_isolation` | `a33a697b` |
| `K2-R11` | `privacy-audit-and-retention.md` | 8 | `aiagent_core.privacy.PrivacyService.create_dsar_export` | `backend/tests/test_k2_privacy_lifecycle.py::test_privacy_api_routes_auth_and_end_to_end` | `22889c82` |
| `K2-R12` | `notification-outbox.md` | 8 | `aiagent_core.privacy.PrivacyService.run_retention_gc` | `backend/tests/test_k2_privacy_lifecycle.py::test_retention_gc_respects_legal_holds_batch_limit_and_resource_governor` | `22889c82` |

## 4. Validator Execution Output

Command: `/tmp/aiagent-venv/bin/python docs/19-production-foundation-camp-k/validate_camp_k_artifacts.py`

```text
CAMP-K ARTIFACT VALIDATION PASSED:
  - artifact_files: 30 (>= 25)
  - json_files_validated: 9
  - findings_verified: 12/12 (finding-rebaseline.json & spec-audit-delta-ledger.json)
  - unconfirmed_reconciled: 387 CAMP-K + 604 CAMP-A..J = 991/991 (0 unaccounted)
  - camp_k_strict_buckets: CLOSED_VERIFIED_K1=172, RECONCILED_CONTRACT_BASELINE_K1=97, CLOSED_VERIFIED_K2=36, UNCONFIRMED=82
  - verified_evidence_integrity: 16 live symbols & 16 test IDs verified on disk
  - capability_gate_matrix: 19/19 capabilities match live capability_matrix(profile='production')
  - privacy_data_inventory: 15/15 stores match live aiagent_core.privacy.PRIVACY_DATA_INVENTORY
```
