# MCP Adapter — Implementation Note (03-05 implementation)

> Status: **IMPLEMENTED_PARTIAL / CODE_READY (vertical slice)**. This document records what is in the
> repository, what was executed, and which integration gates remain. It does **not** promote the canonical
> Draft `docs/03-tools/mcp-adapter.md` to Locked and does not claim production verification.
>
> Base: `main` at `53ac14c5376509cef0293ed236bd417a6c8d2f6e` (2026-11-26). Branch:
> `feat/mcp-adapter-foundation`. Dependency: PyPI `mcp 2.3.0` (MIT, requires Python >=3.10; this workspace
> runs CPython 3.13).

## 1. What was built

The package `backend/packages/mcp_adapter` (`aiagent-mcp-adapter`) implements the bounded MCP
client/catalog half of the canonical adapter:

| Area | Modules | Behaviour |
|---|---|---|
| Admin configuration | `config.py` | HTTPS-only endpoint validation, loopback only in `AIAGENT_PROFILE=test`, hard ceilings, `MCP_ADAPTER_ENABLED` feature flag |
| Canonical identity | `canonical.py`, `contracts.py` | RFC 8785-style canonical JSON, SHA-256 digests, immutable `ToolRef` / `ToolEntry` / `RegistrySnapshot` |
| Strict schema | `schema_validation.py` | strict UTF-8/JSON, JSON Schema 2020-12 only, no external/dynamic refs, depth/property/regex bounds, output validation |
| Discovery | `discovery.py` | opaque-cursor pagination, page/tool/byte/time limits, duplicate/cursor-loop detection, `list_changed` invalidation, one atomic publish |
| Egress | `egress.py` | absolute-form HTTP through the existing forward proxy, `Proxy-Authorization: Aiagent tool_gateway:{permit}`, no redirect following in the adapter, HMAC denial proof check |
| SDK transport | `sdk_transport.py` | pinned `mcp 2.3.0` streamable HTTP client, explicit `ListToolsRequest` / `CallToolRequest`, bounded timeouts, session-loss and transport-error classification |
| Normalization | `normalization.py` | strips control characters, caps text, hashes binary content instead of inlining it, keeps resource links inert, validates `structuredContent` against the pinned output schema |
| Snapshot store | `registry_snapshot.py` | compare-and-swap publish, monotonic generation high-watermark, TTL, invalidation epoch, current-snapshot-only run pin, live-descriptor + endpoint recheck, surface-change pin revocation, tombstoned pins, revoke, strict `ToolRef` resolution (provider, schema digest, risk class, policy revision, credential version, endpoint fingerprint) |
| Credentials | `credentials.py` | broker Protocol; production default refuses; static broker is explicitly test-only |
| Sessions | `session_manager.py` | fail-closed feature flag, provider enable/revoke, credential presence check, bounded sessions and admitted-call slots, one SDK session per operation; the overall deadline covers broker resolution and the call-slot wait |
| Telemetry | `telemetry.py` | bounded, secret-free event sink |

The Gateway-side adapter is `backend/packages/gateways/src/aiagent_gateways/mcp_executor.py`:
`McpToolExecutor` re-checks the pinned `ToolRef`, copies and hashes the exact arguments, validates them
against the pinned input schema, checks the current endpoint/policy/credential revision, and runs a
last-moment fence immediately before the single `tools/call` POST. Read failures return `ExecutorFailed`;
an `isError`, unsupported, truncated, empty or otherwise incomplete write response becomes
`ExecutorUnknown` so the existing side-effect ledger records UNKNOWN and never auto-retries. A write is
never CONFIRMED from presentation text alone: it needs a non-empty structured result.

## 2. Trust flow

```text
Admin config (endpoint, tenant/owner, credential binding ref)
  -> provider enable + feature flag + Credential Broker
  -> initialize / capability negotiation (tools required)
  -> bounded tools/list (all pages)
  -> strict schema + admin policy/risk assignment
  -> atomic Registry snapshot (generation, TTL)
  -> model sees only safe alias/description/schema (never credentials)
  -> Tool Gateway admission / approval / budget / intent / ledger
  -> McpToolExecutor resolves the pinned snapshot entry
  -> purpose-scoped permits for initialize/list/stream/close; the admitted permit only for the one call
  -> pre-send fence (deadline, revocation, pin, endpoint/policy/credential revision)
  -> MCP tools/call (single attempt)
  -> normalized result or FAILED/UNKNOWN (no provider-supplied receipt is trusted)
```

The MCP server's `serverInfo.name`, descriptions, annotations, `_meta`, resources and prompts are treated as
untrusted data. `annotations.readOnlyHint` never grants authority; risk class and approval are admin-assigned.

## 3. Implemented security properties

- **Feature flag is fail-closed.** `MCP_ADAPTER_ENABLED` must be `1`. `SessionManager` checks it on every
  session; a disabled provider, revoked provider, or missing credential never opens a socket.
- **Admin-owned destinations.** `ProviderConfig` is validated before use and is never derived from model
  input or MCP metadata. Plain HTTP and loopback are refused outside `AIAGENT_PROFILE=test`.
- **No direct SDK egress.** The httpx transport is replaced by `EgressHttpTransport`, which sends every
  request through `McpEgress` with a Sentinel-issued permit. The environment proxy is ignored and redirects
  are not followed by the adapter (a redirected request would need a new permit).
- **HTTPS deployment caveat.** The current forward-proxy contract is absolute-form HTTP and explicitly
  forbids `CONNECT`. The adapter itself does not terminate TLS, but the Sentinel/proxy egress path can
  terminate TLS through a reviewed connector. Remote HTTPS is therefore **unimplemented/unexecuted**, not
  inherently impossible. The connector must preserve the Sentinel permit and destination checks. It is not
  included here; do not point this adapter at a remote HTTPS provider until it exists and is exercised.
- **No stdio.** Only `streamable_http` is accepted. There is no command, shell, Docker socket, SSH, or
  arbitrary local executable path in the provider model or call request.
- **No stale execution or historical resurrection.** `SnapshotStore.resolve_pinned` checks generation,
  schema digest, policy revision, credential version, risk class and endpoint fingerprint against the run
  pin, then requires the live current snapshot to still contain the same descriptor and endpoint. Publishing
  any different surface revokes every pin for that provider, so a tool that disappears and later reappears
  with an identical descriptor cannot revive the old pin. Invalidation removes the current surface and bumps
  a per-provider epoch, so a stale scan cannot publish and an old pin cannot execute a deleted/changed tool.
  A pin may only be created from the currently committed, unexpired snapshot; expired/revoked pins remain
  tombstoned and cannot be re-pinned. The executor re-checks the current provider config and pinned endpoint before opening a
  session and again at the actual-send fence. `tools/list_changed` is awaited and invalidates every pin
  for that provider, so an old ref cannot be dispatched after the notification.
- **No blind retry.** A 404/session loss or timeout after a write produces `ExecutorUnknown` for non-read
  tools. `query()` returns `None` because MCP has no generic receipt lookup; operators must reconcile.
- **No secret exposure.** Credentials exist only in `Credential` (repr suppressed) and are injected into the
  outbound HTTP header by the SDK transport. They are not placed in `ToolRef`, snapshots, telemetry, tool
  results, or model-visible metadata.
- **Metadata cannot grant approval.** MCP arguments are validated against the admin-approved schema, then
  admitted by the existing Gateway. An MCP `_meta` approval field is not read.
- **Bounded resources.** Pages, tools, listing bytes, schema bytes, regex length, argument bytes/depth/
  nodes/string/integer size, response bytes, text bytes, content blocks, sessions, concurrent admitted
  calls, timeouts and SSE event size all have hard ceilings.
- **Policy records are integrity-bound.** A policy record carries its own revision and a canonical
  record digest, and must still match the record name/provider/tenant/owner. A tampered, renamed, future-
  revision or transplanted record is rejected before publication. This local digest is not a cryptographic
  authority; real approval provenance remains a Sentinel/PostgreSQL gate.
- **One run can pin several providers.** Pins are keyed by `(run_id, tenant, owner, provider)`; a run
  using MCP tools from multiple providers keeps one immutable pin per provider, and `revoke_run` fences
  all of them together.
- **Deadlines cover waiting, not just I/O.** The overall call deadline is checked before and after the
  credential broker, the admitted-call semaphore wait is bounded by the same deadline, and the session
  deadline is recomputed after each wait. A timeout while queued cannot be misreported as an in-flight write.
- **Purpose-scoped permits.** The transport never reuses the admitted Gateway permit for initialization,
  notifications, list, GET stream or DELETE. Those requests receive a control permit with an explicit
  purpose; the admitted permit is accepted only for one exact `tools/call` whose tool name and canonical
  argument digest match the admitted binding.

## 4. Gateway integration status

`McpToolExecutor` is implemented and unit-tested, but it is **not yet registered into the production
Gateway execution path**. Two existing Gateway facts block a safe drop-in:

1. `ToolGateway.submit` resolves tools from the static `aiagent_domain.tools.TOOLS` registry and profile
   sets. MCP entries are tenant/owner-scoped and discovered at runtime; adding them to that global dict
   would expose one tenant's tool names to another tenant's model surface.
2. `ToolGateway._dispatch` calls `executor.destination_for_tool(tool, args, bound_form)` **before** it puts
   the admitted identity into `executor.context`. `McpToolExecutor` therefore cannot resolve the
   tenant-scoped entry/destination from the current callback. It deliberately raises
   `ExecutorFailed("mcp_destination_requires_admitted_identity")` instead of guessing an origin.

The explicit C-slice entry point is now `ToolGateway.submit_mcp(claim, call_id, alias, args, admission=...,
snapshot=..., entry=...)`. It verifies the claim/admission/task/workspace binding, pins through the durable
authority when configured, installs the admitted `McpCallContext` before dispatch, resolves the destination
from the pinned entry, and then uses the ordinary proposal/approval/budget/ledger path with a dynamic
`ToolSpec`. The old `destination_for_tool` path remains **intentionally fail-closed**.

An approval continuation is supported: when `submit_mcp` returns `PENDING_APPROVAL`, the Gateway retains the
dynamic spec/context in-process so the ordinary approval `submit` path can complete it. That retained binding
is not restart-durable and must move into the same migration as the authority before production use.

What is still missing is the model-visible surface: the Runtime/Model Gateway still exposes only the static
`TOOLS`/`PROFILE_TOOLS` catalog, so a dynamic MCP alias is not yet advertised to a model. Do not solve that by
mutating global `TOOLS` or by calling the adapter directly from the model/runtime.

## 5. Persistence status

`SnapshotStore` is an in-memory, process-local reference implementation with CAS/TTL/pin/revoke semantics.
It is adequate for the tested vertical slice but is **not** the production source of truth.

A standalone PostgreSQL authority now exists in
`packages/gateways/src/aiagent_gateways/mcp_authority.{py,sql}`. It implements durable run admission and
run-wide revoke tombstones (including revoke before the first pin), provider/snapshot generations, monotonic
config epochs, run pins, append-only policy records with CAS, and tenant RLS. `test_authority_pg.py` executes
it against PostgreSQL, including a real `ToolGateway.submit_mcp` call and a real `McpToolExecutor`
pin/send/revoke path.

Formal migration integration is still **BLOCKED_ON_PR_122**:

- `origin/main` currently owns schema version 28; PR #122 owns migration `0029_autonomous_development`.
- This change must not add `0029`/`0030` to `backend/migrations` or edit shared migration numbering.
  The root `uv.lock` was regenerated only to add the new workspace package; resolve any conflict with
  PR #122 by regenerating, not by hand-editing dependency entries.
- The standalone DDL is applied explicitly by the fixture/bootstrap; it is not a numbered migration and is not
  yet part of the production process bootstrap. Local execution used PostgreSQL 14; CI uses PostgreSQL 16.
  This is not production verification.

A follow-up must move the DDL into the shared migration runner after PR #122 lands and wire the authority as
the production owner of pins/tombstones/epochs.

## 6. Failure semantics

| Condition | Adapter result | Ledger effect for non-read |
|---|---|---|
| Feature flag/admin disabled, provider revoked | no connection; `ADAPTER_DISABLED` / `POLICY_DENIED` | no dispatch |
| Unsupported protocol revision, missing tools capability | fail closed before listing | no dispatch |
| Schema invalid / cursor loop / duplicate / page limit | quarantine or abort; no partial publish | no dispatch |
| Sentinel denies destination | `EGRESS_DENIED` | FAILED (no external send) |
| Connect/TLS/HTTP timeout before send | `CONNECT_FAILED` / `CONNECT_TIMEOUT` | FAILED |
| Timeout or reset after request bytes may have been sent | `TRANSPORT_TIMEOUT` / `TRANSPORT_RESET`, `effect_uncertain=true` | UNKNOWN |
| HTTP 404/session lost after call | `HTTP_SESSION_LOST`, `effect_uncertain=true` | UNKNOWN |
| Server returns `isError:true` on a read | `ExecutorFailed`; the failure is visible, not DONE | n/a |
| Server returns `isError:true`, empty, unsupported or truncated content on a write | `ExecutorUnknown`; no CONFIRMED settlement | UNKNOWN |
| Output schema mismatch | `OUTPUT_SCHEMA_MISMATCH`; no false business success | UNKNOWN when a write may have happened |
| Cancellation by the caller | propagate cancellation; do not convert a remote cancel into success | UNKNOWN if the write may have been sent |

## 7. How to run the slice

From `backend` on Windows (PowerShell):

```powershell
$env:PYTHONPATH='packages/mcp_adapter/src;packages/gateways/src;.'
.venv\Scripts\python.exe -m pytest tests/mcp_adapter -q
.venv\Scripts\python.exe -m ruff check packages/mcp_adapter/src tests/mcp_adapter
.venv\Scripts\python.exe -m mypy packages/mcp_adapter/src packages/gateways/src/aiagent_gateways/mcp_executor.py
```

The loopback SDK tests start a real `uvicorn` MCP server and a real absolute-form forward proxy on
`127.0.0.1`, then exercise initialize, paginated list, call, credential injection and stale-credential
refusal through the adapter transport. They do not contact an external service.

## 8. Test evidence

`115` adapter tests pass locally (Python 3.13, Windows; `105` pass and `10` PostgreSQL tests skip without `AIAGENT_TEST_PG_URL`). Detailed mapping is in
`docs/11-qa/mcp-adapter-verification.md`. This is local execution evidence only; it is not a production
verification or a remote-provider certification.

## 9. Known limitations / follow-ups

- Production migration numbering remains **BLOCKED_ON_PR_122** (`0029_autonomous_development`); the
  PostgreSQL authority (`mcp_authority.{py,sql}`) now also includes durable `agent.mcp_pending_intents`,
  automatic terminal/cancel synchronization from `agent.runs`, server-verified policy actor provenance, and
  explicit `aiagent_sentinel`/`aiagent_model_gateway` RLS read grants, applied by test/bootstrap DDL until
  the numbered migration is assigned.
- Real Sentinel permit issuance (`Sentinel.authorize`) and single-use `EgressProxy` consumption
  (`Sentinel.verify_and_consume`) are now wired and exercised end-to-end for `mcp_*` tools, enforcing run/pin/provider
  authority and call-deadline bounds at both permit issue and send time.
- Restart-durable approval continuation (`agent.mcp_pending_intents`), dynamic Model Gateway schema admission
  (`ModelGateway._resolve_mcp_specs`, main stream only), and Runtime dynamic stub registration
  (`tool.list_mcp_tools` + `make_mcp_tools`) are implemented; end-to-end LangGraph + remote provider certification
  against external production hosts remains follow-up rollout work.
- Real `tools/list_changed` SSE delivery through a streaming proxy is not yet exercised; the current
  notification path is unit-tested with a callback. `EgressHttpTransport` buffers a complete response, so
  it cannot hold a long-lived GET SSE stream; a streaming egress connector is required for real
  server-initiated notifications.
- The in-memory `SnapshotStore` remains process-local for unit tests without a DB; production relies on
  `PostgresMcpAuthority`.
- No real remote MCP/OAuth provider was contacted. The current egress path terminates at Sentinel's forward proxy;
  a reviewed TLS-terminating HTTPS proxy/connector, OAuth refresh/revocation, Web UI, and Marketplace API routes
  remain follow-up items outside this adapter foundation PR.
- No Kubernetes/KVM isolation test, load test, or cost benchmark.
- MCP resources/prompts/sampling/elicitation are intentionally not exposed.