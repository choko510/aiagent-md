# CAMP-A Downstream Handoff & Merge Coordination

## 1. CAMP-B Extension Contract (Hooks & Recipes)

CAMP-A provides the runtime lifecycle extension boundary without implementing CAMP-B's self-learning engine:
- **Contract Location**: `backend/packages/runtime/src/aiagent_runtime/middleware.py`
  - `RuntimeHookExtension` / `HookRegistration`
  - `MiddlewarePhase`: `ON_RESUME`, `BEFORE_PLAN`, `AFTER_PLAN`, `BEFORE_MODEL`, `BEFORE_TOOL`, `AFTER_TOOL`, `BEFORE_FINALIZATION`
- **Security Invariants Enforced by CAMP-A**:
  - Mandatory guards (`BudgetGuardMiddleware`, `PolicyGuardMiddleware`, `ResourceGovernorMiddleware`, `ToolGateway`) execute in fixed order and cannot be skipped or replaced by registered hooks (`MWL-003`).
  - `MiddlewareContext` exposes typed, redacted metadata only (no raw secrets/cookies) and preserves immutable owner, `goal_revision`, and approval scope (`MWL-004`, `MWL-009`).
  - Audit logging is bounded (`deque(maxlen=1000)`) to prevent runaway memory usage (`MWL-011`).

## 2. CAMP-D & CAMP-G Tool Integration Contract

- **Contract Location**: `backend/packages/domain/src/aiagent_domain/tool_registry.py` & `tools.py`
  - `get_tool_registry()` returns the cached runtime `ToolRegistry` (with `reset_tool_registry()` for test isolation).
  - CAMP-D (Web / Search / Browser tools, PR #183) and CAMP-G (Artifact / Visual / Multimodal tools, PR #182) register tools with explicit `ToolRegistryEntry` metadata (permissions, side-effect class, approval requirements) without overriding builtin core tools (`MWL-010`).
  - Revoked tools fail closed and require explicit `unrevoke()` rather than silent re-registration.
- **Model Capability Routing**:
  - CAMP-G multimodal routes can opt into `require_verified_capability=True` via `ModelGateway` / `router.py`, relying on `observed_at` provenance and fail-closed `PRICE_UNKNOWN` / `CAPABILITY_UNVERIFIED` checks.

## 3. Parallel PR Merge Coordination (Migration 0072)

- **Important**: Draft PR #182 (`integration/artifact-multimodal-product-closure`, CAMP-G) also tentatively introduces Migration `0072`.
- Whichever PR (#182 or CAMP-A) merges into `main` second must renumber its migration to `0073` and bump `APP_SCHEMA_VERSION` from `72` to `73` before merging.
- CAMP-A intentionally did not modify any historical migrations (`0001..0071`), `Cargo.lock`, or UI-owned paths.

## 4. Transferred Requirements Summary (11 of 91)

- **CAMP-D (PR #183)**: `RHOST-007`, `AUD-FND-013`, `PRD-039` (shared with CAMP-G)
- **CAMP-G / CAMP-E (PR #182 / UI)**: `PRD-030`, `PRD-031`, `PRD-038`
- **CAMP-B (Skill/Recipe Packaging)**: `AUD-FND-008.a`, `AUD-FND-008.b`, `AUD-FND-008.c`
- **CAMP-F (Rust/Tauri Device Client)**: `AUD-FND-010`
- **Governance (Contract Ratification)**: `AUD-FND-011`
