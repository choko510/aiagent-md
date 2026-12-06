# Acceptance Criteria & Benchmarks

## Quantitative Targets (Initial)
| Metric | Target |
|---|---|
| Idle Heartbeat LLM Calls | `0` |
| Unauthorized External Effects | `0` |
| Cross-tenant Data Leakage | `0` |
| Duplicate Logical Dispatch | `0` |
| Required Notification Loss | `0` |
| Post-revocation Execution | `0` |
| Post-stop Unauthorized Dispatch | `0` |
| Repeated Browser LLM Calls | >= 50% reduction (provisional target) |
| Repeated Task Cost | >= 30% reduction (provisional target) |
| Learned Path Quality | Non-inferior to baseline reasoning path |
| Regression Tests | 100% pass |
| Resource Growth | Bounded under load |

## E2E Suite (Wave 9 Gate)
- `E2E-01` General Web Research
- `E2E-02` Experience Learning & Undo
- `E2E-03` Browser Replay & DOM-drift Fallback
- `E2E-04` Skill Improvement Lifecycle
- `E2E-05` Persistent Personal Agent (Goal + Heartbeat + Event + Notification)
- `E2E-06` Opportunity Discovery & Risk Evaluation
- `E2E-07` Artifact Generation, Verification & Incremental Edit
- `E2E-08` Multimodal Research & Grounded Citation
- `E2E-09` Autonomous Software Development (Real Git)
- `E2E-10` Multi-Repository Development (DEV-16)
- `E2E-11` Local Device Collaboration & Signed Receipt
- `E2E-12` Crash & Checkpoint Recovery
- `E2E-13` Isolation, Revocation & Tenant Separation
- `E2E-14` Resource Pressure & Bounded Queue
- `E2E-15` Combined Learning + Persistent Autonomy
