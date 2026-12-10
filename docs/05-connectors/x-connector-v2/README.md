# X Connector 2.0 — Dual Provider Integration & Productization

**Branch**: `integration/x-connector-v2`  
**Draft PR**: [#172](https://github.com/choko510/aiagent-md/pull/172)  
**Base HEAD (`main`)**: `9bf0036d8b773752c3c511004e8341acfdc53393`  
**Final Code HEAD**: `0ea5051c7859aafa4c53c8d1bd66dc2a675ff8e8`  
**Status**: `X_CONNECTOR_CODE_ACCEPTED_WITH_EXTERNAL_GATES`

## Architecture Summary

X Connector 2.0 integrates two pinned upstream OSS libraries alongside the existing official X API v2 adapter behind a single `XProviderPort` / `XProviderRegistry` / `XProviderRouter` architecture, with zero forks and full backward compatibility:

- **TwiFork (`twifork==2.5.0`, MIT, tag `version2.5.0`, SHA `fca7cc4fe37a6058405057862c42e510e3f8d3bb`)**: Primary authenticated user-session provider for broad read/research capabilities (search, user profile/timeline, tweet detail/replies/thread, trends, bookmarks, lists, followers/following) and default-disabled controlled write capabilities.
- **twscrape (`twscrape==0.21.1`, MIT, tag `v0.21.1`, SHA `840a475944e19d3bfccff1d4a5ec0e3a723b0c61`)**: Secondary read-only search/timeline/detail/trend provider with async streaming and lower per-request memory/latency footprint in offline parity benchmarks.
- **Official X API v2 (`OfficialXApiV2Provider`)**: Preserved and wrapped over `XResearchReadonlyAdapter` for existing bearer-token read-only workflows.

## Key Security & Reliability Guarantees

- **Sentinel-Bound Egress**: Every outbound HTTP request from TwiFork and twscrape routes through `SentinelHttpxTransport` (allowlisted HTTPS port 443 hosts, no URL userinfo, chunked streaming byte cap, redirect re-validation, no `CurlClient` bypass).
- **Non-Bypassable Failover Policy**: `401`/`403`/`429`/`AUTH_EXPIRED`/`NEEDS_REAUTH`/`CHALLENGE_OR_CAPTCHA`/`FORBIDDEN`/`RATE_LIMITED`/`BUDGET_EXCEEDED`/`BLOCKED_POLICY` never trigger provider failover, CAPTCHA bypass, or multi-account rotation.
- **Zero-Raw-Secret Auth Lifecycle**: Unified Human Browser Handoff -> Credential Broker Vault (`session_ref`) encryption, per-account single-flight lease serialization (`shared_serialized` / `isolated`), secret redaction, and instant revocation.
- **Polling-Only Autonomous Monitoring**: `x_twifork_poll` / `x_twscrape_poll` / `x_official_poll` with explicit rejection of `x_filtered_stream`, single-worker lease, 6-tuple idempotent deduplication, and JSON snapshot restart durability.
- **Default-Disabled Controlled Writes**: Preview + SHA-256 hash-bound approval + Idempotency + Effect Ledger + `UNKNOWN` reconciliation (no automatic resend on ambiguous outcomes).
- **Authenticated Rust-First UI API**: `/v1/connectors/x/*` routes enforce `Scope` authentication, fail-closed tenant/owner isolation (HTTP 401/403), and per-tenant circuit breaker health with zero edits to `web/` or database migrations (`APP_SCHEMA_VERSION == 62`).

## Document Index

- [baseline-audit.md](./baseline-audit.md) — R0 repository, dependency, and open PR audit
- [upstream-comparison.md](./upstream-comparison.md) — TwiFork 2.5.0 vs twscrape 0.21.1 comparison
- [capability-matrix.md](./capability-matrix.md) — Provider capability matrix across all 3 providers
- [dependency-and-license-audit.md](./dependency-and-license-audit.md) — Pinned dependency and MIT license audit
- [integration-conflict-matrix.md](./integration-conflict-matrix.md) — Conflict analysis against Open PRs #168–#171
- [architecture.md](./architecture.md) — Dual-provider architecture, Sentinel transport, and auth lifecycle
- [benchmark-results.md](./benchmark-results.md) — Offline head-to-head parity & performance benchmark
- [maintenance-runbook.md](./maintenance-runbook.md) — Upstream drift detection, canary gate, and upgrade runbook
- [security-review.md](./security-review.md) — Independent security review findings & verified remediations
- [test-evidence.json](./test-evidence.json) — Machine-readable test, PG 15.20, lint, typecheck, and CI evidence
- [external-gates.md](./external-gates.md) — External live X & physical device verification gates (not claimed verified)
- [final-acceptance.md](./final-acceptance.md) — Final acceptance report & verdict
- [requirements-traceability.json](./requirements-traceability.json) — Full R0–R10 requirements traceability matrix
