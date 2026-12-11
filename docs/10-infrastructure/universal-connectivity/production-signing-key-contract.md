# Production Control Signing Authority Contract (R10-02)

## 1. Single Canonical Resolver
All production signing key resolution routes exclusively through `backend/device_gateway/gates.py::resolve_control_signing_key()`:

- **Authorized Sources**: `AIAGENT_DEVICE_CONTROL_SIGNING_KEY_FILE` (preferred secret file) or `AIAGENT_DEVICE_CONTROL_SIGNING_KEY` (env). Setting both simultaneously with different values fails closed (`SIGNING_KEY_ENV_CONFLICT`).
- **Legacy Env Removed**: `AIAGENT_DEVICE_AUTHORITY_SIGNING_KEY` is completely removed from production code paths and cannot bypass production gates.
- **No Ephemeral Fallback**: In `AIAGENT_PROFILE=production`, missing, empty, unreadable, or malformed keys fail closed (`SigningKeyConfigError`); ephemeral `DeviceAuthoritySigner.generate()` is strictly forbidden in production.
- **Format & Public-Key Integrity Validation**: Supports 32-byte raw hex/base64 seed, 64-byte NaCl keypair (verifying embedded 32-byte public key matches seed-derived public key in constant time), and PKCS#8 Ed25519 PEM.
- **Zero Secret Leakage**: `ResolvedControlSigningKey.seed` is marked `repr=False`; error messages report only error codes and file/env names, never key material.

## 2. Enumerated Production Construction Paths
1. `backend/packages/gateways/src/aiagent_gateways/executors.py::from_env()` -> calls `resolve_control_signing_key(required=(dev_profile == "production"))`.
2. `backend/packages/gateways/src/aiagent_gateways/device_executor.py::DeviceExecutor.__init__()` -> in production, ALWAYS calls `resolve_control_signing_key(required=True)` and, when a `signer` is externally injected, verifies `isinstance(signer, DeviceAuthoritySigner)` and `hmac.compare_digest(signer.public_key_bytes(), resolved.public_key_bytes)`.
3. `backend/device_gateway/gates.py::evaluate_device_production_gates()` -> verifies `resolve_control_signing_key(env=e, required=True)` before reporting `allowed=True`.
4. `deploy/compose/compose.device-gateway.yaml` -> wires `device_control_signing_key` Docker secret to `/run/secrets/device_control_signing_key` (default OFF via `profiles: [device]`, `AIAGENT_DEVICE_ENABLED=0`).
