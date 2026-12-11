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

## Standalone vs. Packaged Distribution Boundary (`device_gates.py` Mirror Contract)

`backend/device_gateway/gates.py` (standalone canonical source) and `backend/packages/gateways/src/aiagent_gateways/device_gates.py` (packaged mirror) are intentionally maintained as byte-for-byte identical copies across two independent distribution boundaries:

1. **Standalone Device Gateway (`backend/device_gateway/`)**: Executed in isolation via `uv run --isolated --no-project --with-requirements backend/device_gateway/requirements-test.lock` (`ai06-device-windows.yml`) without installing `aiagent-gateways` (which depends on 16 workspace/heavy packages including Playwright and FastAPI).
2. **Packaged Backend & Docker Images (`backend/packages/gateways/`)**: Built via `deploy/docker/Dockerfile` (`COPY backend/packages ./packages` + `uv export --locked --no-dev`), where `backend/device_gateway/` is outside the Docker build context and wheel.
3. **Windows Compatibility**: Git symlinks are incompatible with Windows CI runners (`core.symlinks=false`).

To eliminate silent drift, **mechanical byte-for-byte SHA-256 identity verification** (`backend/tools/verify_device_gates_sync.py`) is enforced in:
- `.github/workflows/backend.yml` (`Static checks and change scope`)
- `.github/workflows/ai06-device-windows.yml` (`linux-core`)
- `backend/tests/test_universal_connectivity_r10_authority.py::test_r10_device_gates_canonical_mirror_identical`
- `backend/device_gateway/tests/test_dispatch_wss_unit.py::test_r10_device_gates_canonical_mirror_identical`
