# Implementation Orchestrator — BACKEND-COMPLETION

## Execution Model
- **Sequential Waves:** BE Wave 0 through BE Wave 9 (`integration/be-wave0-audit` -> `integration/be-wave9-final`).
- **Max Concurrent Subagents:** 3.
- **No Direct Main Push / No Unauthorized Main Merge / No Force-Push.**
- **Zero-Bypass Security Invariants:** All external actions traverse Tool Gateway -> Policy -> Budget -> Approval -> Effect Ledger -> Sentinel -> Trusted Egress. Never weaken assertions, skip existing tests, or disable production hard-offs without meeting technical and owner gates.

## Wave Sequence & Scope
| Wave | Name | Backlog IDs | Primary Target Packages |
|---|---|---|---|
| Wave 0 | Full Spec Audit & Ledger | BE0-A..C | `docs/17-backend-completion/` |
| Wave 1 | Agent Runtime Completion | BE-01..07, BE-61 | `aiagent_runtime`, `aiagent_gateways`, `aiagent_context`, `aiagent_sandbox` |
| Wave 2 | Learning & Adaptive Experience | BE-08..15 | `aiagent_memory`, `aiagent_browser`, `aiagent_skills`, `aiagent_runtime` |
| Wave 3 | Persistent Autonomy | BE-16..22 | `aiagent_automation`, `aiagent_intelligence`, `aiagent_event_ingestion`, `aiagent_core` |
| Wave 4 | Web & Browser Completion | BE-23..29 | `aiagent_browser`, `aiagent_web_extraction`, `aiagent_gateways`, `aiagent_api` |
| Wave 5 | External Integrations & Artifacts | BE-30..42 | `aiagent_connectors`, `aiagent_mcp_adapter`, `aiagent_skills`, `aiagent_artifact_generation`, `aiagent_multimodal` |
| Wave 6 | Autonomous Software Factory | BE-43..51 | `aiagent_development`, `aiagent_sandbox`, `aiagent_gateways` |
| Wave 7 | Local Device Backend | BE-52..54 | `backend/device_gateway`, `aiagent_gateways`, `aiagent_api` |
| Wave 8 | Security, Reliability & Infra | BE-55..59 | `aiagent_sentinel`, `aiagent_core`, `aiagent_sandbox`, `deploy/` |
| Wave 9 | Final Integration & Acceptance | BE-60, BE-62 | `backend/tests/`, `docs/17-backend-completion/`, `README.md` |
