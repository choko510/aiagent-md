# Ownership & Conflict Policy

## Parallel UI Campaign Separation
- **Protected Open UI PRs:** #149 (`docs/cross-platform-generative-ui-research`), #158 (`docs/ui-v8-reference`), #160 (`integration/ui-wave0-feasibility`), plus remote branch `integration/ui-wave1-ui-engine`.
- **Excluded PR:** PR #159 is explicitly out of scope and must never be referenced as a dependency.

## Exclusive UI-Owned Paths (DO NOT MODIFY)
- `web/`
- `ui-shared/`
- `ui-experiments/`
- `docs/08-interfaces/ui-reference/`
- `docs/08-interfaces/ui-implementation-progress/`
- `docs/08-interfaces/cross-platform-generative-ui-research.md`
- Shared index files touched by PR #149 (`docs/00-foundation/spec-index.md`, `docs/00-foundation/architecture-decisions.md`, `audit/muse/spec-provenance.json`) remain untouched unless explicitly coordinated.

## Backend-Owned Paths
- `backend/packages/`
- `backend/device_gateway/`
- `backend/marketplace/`
- `backend/tests/`
- `deploy/`
- `conformance/`
- `docs/17-backend-completion/`

## Shared Coordinated Paths & Migration Policy
- Coordinated paths: `contracts/domain/`, `backend/migrations/`, `backend/packages/domain/`, `backend/packages/api/`, `.github/workflows/`, `.github/ci/`.
- Existing migrations `0001`..`0052` are **strictly immutable**.
- Audit of PRs #149, #158, #160 and `integration/ui-wave1-ui-engine` confirms **zero unmerged UI migrations** at Wave 0 start.
- Any new backend API endpoints MUST be strictly additive and backward-compatible with existing Task / Run / Approval / Effect / SSE contracts.
