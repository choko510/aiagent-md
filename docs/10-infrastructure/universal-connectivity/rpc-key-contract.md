# Device Gateway RPC Authentication Contract (R10-03)

## 1. Single Canonical Resolver
All RPC HMAC key parsing and per-caller lookup route exclusively through `backend/device_gateway/gates.py`:
- `resolve_rpc_keys(env=..., required=...)`
- `resolve_rpc_key_for_caller(caller, env=..., required=...)`

### Supported Formats & Fail-Closed Rules
- **Plural (recommended)**: `AIAGENT_DEVICE_GATEWAY_RPC_KEYS_FILE` or `AIAGENT_DEVICE_GATEWAY_RPC_KEYS` (`caller=hex,...` CSV or newline-delimited). Allowed callers: `{"tool_gateway", "api", "ops"}`. Rejects unknown callers, duplicate callers, invalid hex, and keys `< 32` bytes.
- **Singular**: `AIAGENT_DEVICE_GATEWAY_RPC_KEY_FILE` or `AIAGENT_DEVICE_GATEWAY_RPC_KEY` (single `>= 32`-byte hex key applied to all allowed callers).
- **Conflict Rejection**: Setting both singular and plural sources simultaneously fails closed (`RPC_KEY_ENV_CONFLICT`).
- **Strict Per-Caller Lookup**: `resolve_rpc_key_for_caller("api")` never falls back to `tool_gateway`'s key and vice versa.
- **Production Gate Completeness**: `evaluate_device_production_gates()` requires `{"tool_gateway", "api"}.issubset(resolved_rpc.keys())` so both live dispatch (`tool_gateway`) and live emergency-stop/revoke disconnect (`api`) are guaranteed operational before `READY_PRODUCTION`.

## 2. Unified Adoption Across All Callers
1. `backend/device_gateway/server.py` (RPC server verifier)
2. `backend/packages/gateways/src/aiagent_gateways/executors.py` (`tool_gateway` client)
3. `backend/packages/gateways/src/aiagent_gateways/device_executor.py` (gate check + `tool_gateway` client)
4. `backend/packages/api/src/aiagent_api/device_routes.py` (`api` client for `/emergency-stop` & `/revoke`)
5. `deploy/compose/compose.device-gateway.yaml` (dedicated `device_gateway_rpc_keys` secret at `/run/secrets/device_gateway_rpc_keys`, isolated from `tool_gateway_rpc_keys`).

## 3. Explicit Emergency-Stop & Revoke Disconnect Reporting
`/v1/devices/{device_id}/emergency-stop` and `/v1/devices/{device_id}/revoke` commit the stopped/revoked state to PostgreSQL first, then invoke `device.disconnect` over HMAC-authenticated RPC and return an explicit `gatewayDisconnect` object (`DISCONNECTED`, `DEVICE_NOT_CONNECTED`, `NOT_CONFIGURED`, `CONFIG_ERROR`, or `FAILED` with error detail) in both the HTTP response and audit record.
