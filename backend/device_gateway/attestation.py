"""Canonical Docker Isolation Attestation verifier for standalone Device Gateway (HF-03).

Enforces full contract parity with `aiagent_core.docker_attestation` and
`aiagent_core.config.verify_isolation_attestation` without introducing heavy
runtime dependencies into the minimal `device-gateway` container image:

1. Deployment Identity (`deploymentIdentity` vs `AIAGENT_DEPLOYMENT_IDENTITY`)
2. Compose Project (`composeProject` vs `AIAGENT_COMPOSE_PROJECT`)
3. Engine Identity (`engineIdentity` vs `AIAGENT_ENGINE_IDENTITY`)
4. Effective Compose SHA256 (`effectiveComposeSha256` vs `AIAGENT_EFFECTIVE_COMPOSE_SHA256`)
5. Container / Image Binding (`containerIds`, `imageDigests`, `networkSecurityConfigSha256`,
   plus optional self-container ID check for `device-gateway`)
6. `FULL_RUNTIME_VERIFIED` canonical phase (rejects `BOOTSTRAP_PROBE`, `CONTROL_INITIALIZATION`,
   `REVOKED`, `EXPIRED`, or unknown phases)
7. Attestation Generation (`attestationGeneration >= 1`)
8. Anti-rollback Floor (signed `<att_dir>/attestation_floor.json` + monotonic in-memory HWM +
   `AIAGENT_MIN_ATTESTATION_GENERATION`; advances HWM on validly signed `REVOKED` records)
9. Cryptographic Signature (Ed25519 PEM public key or >=32-byte HMAC-SHA256)
10. Expiry & Timestamps (`verifier`, `verifiedAt`, `expiresAt > now`)
11. Revocation (`revoked == True` or `attestationPhase == REVOKED`)
12. Restore Incarnation (validates `AIAGENT_DEVICE_RESTORE_INCARNATION` and rejects rollback
    when attestation carries `restoreIncarnation`)
13. All 15 `REQUIRED_DOCKER_ATTESTATION` security invariants must be strictly `True`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .gates import is_truthy

ATTESTATION_FLOOR_FILENAME = "attestation_floor.json"

REQUIRED_DOCKER_ATTESTATION: tuple[str, ...] = (
    "docker_non_root_services",
    "docker_cap_drop_all",
    "docker_no_new_privileges",
    "docker_read_only_rootfs",
    "docker_no_docker_socket",
    "docker_secret_separation",
    "docker_internal_networks",
    "egress_only_via_sentinel",
    "docker_direct_egress_blocked",
    "docker_rpc_authenticated",
    "docker_sandbox_limits_enforced",
    "docker_sandbox_workspace_isolated",
    "docker_seccomp_enforced",
    "docker_landlock_enforced",
    "docker_cgroup_enforced",
)

_PHASE_ALIAS_MAP: dict[str, str] = {
    "bootstrap-probe": "BOOTSTRAP_PROBE",
    "bootstrap_probe": "BOOTSTRAP_PROBE",
    "control-initialization": "CONTROL_INITIALIZATION",
    "control_initialization": "CONTROL_INITIALIZATION",
    "full-runtime": "FULL_RUNTIME_VERIFIED",
    "full_runtime": "FULL_RUNTIME_VERIFIED",
    "full-runtime-verified": "FULL_RUNTIME_VERIFIED",
    "full_runtime_verified": "FULL_RUNTIME_VERIFIED",
    "revoked": "REVOKED",
    "expired": "EXPIRED",
}


def normalize_attestation_phase(phase: Any) -> str | None:
    if not isinstance(phase, str) or not phase.strip():
        return None
    return _PHASE_ALIAS_MAP.get(phase.strip().lower())


def _canonical_payload_bytes(att: Mapping[str, Any]) -> bytes:
    filtered = {k: v for k, v in att.items() if k != "signature"}
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _is_pem_key(key_bytes: bytes) -> bool:
    return key_bytes.lstrip().startswith(b"-----BEGIN ")


def _read_key_file(path: str) -> bytes | None:
    if not path:
        return None
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError:
        return None
    if _is_pem_key(raw_bytes):
        return raw_bytes
    raw = raw_bytes.decode("utf-8", errors="ignore").strip()
    if not raw:
        return None
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        key = raw.encode("utf-8")
    return key if len(key) >= 32 else None


def load_verify_key(env: Mapping[str, str] | None = None) -> bytes | None:
    e = env if env is not None else os.environ
    verify_path = e.get("AIAGENT_ATTESTATION_VERIFY_KEY_FILE", "").strip()
    if verify_path:
        return _read_key_file(verify_path)
    hmac_path = e.get("AIAGENT_ATTESTATION_HMAC_KEY_FILE", "").strip()
    return _read_key_file(hmac_path)


def verify_signature(att: Mapping[str, Any], verify_key: bytes) -> bool:
    raw_sig = att.get("signature")
    if not isinstance(raw_sig, str):
        return False
    payload = _canonical_payload_bytes(att)
    if raw_sig.startswith("ed25519:"):
        if not _is_pem_key(verify_key):
            return False
        try:
            from cryptography.exceptions import InvalidSignature
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import load_pem_public_key

            pub = load_pem_public_key(verify_key)
            if not isinstance(pub, Ed25519PublicKey):
                return False
            pub.verify(bytes.fromhex(raw_sig.removeprefix("ed25519:")), payload)
            return True
        except (ImportError, ValueError, InvalidSignature):
            return False

    if not raw_sig.startswith("hmac-sha256:"):
        return False
    if _is_pem_key(verify_key) or len(verify_key) < 32:
        return False
    expected = hmac.new(verify_key, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(raw_sig.removeprefix("hmac-sha256:"), expected)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def _detect_self_container_id(env: Mapping[str, str]) -> str | None:
    explicit = env.get("AIAGENT_SELF_CONTAINER_ID", "").strip()
    if explicit:
        return explicit
    try:
        hostname = Path("/etc/hostname").read_text(encoding="utf-8").strip()
        if len(hostname) >= 12 and all(ch in "0123456789abcdef" for ch in hostname.lower()):
            return hostname.lower()
    except OSError:
        pass
    return None


def read_generation_floor(
    att_dir: Path,
    *,
    verify_key: bytes | None,
    expected_deployment_identity: str | None = None,
) -> tuple[bool, int | None, tuple[str, ...]]:
    floor_path = att_dir / ATTESTATION_FLOOR_FILENAME
    if not floor_path.exists():
        return True, None, ()
    try:
        loaded = json.loads(floor_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None, ("attestation_floor_corrupted",)
    if not isinstance(loaded, dict) or not loaded:
        return False, None, ("attestation_floor_corrupted",)
    raw_gen = loaded.get("minAttestationGeneration")
    if isinstance(raw_gen, bool) or not isinstance(raw_gen, int) or raw_gen < 1:
        return False, None, ("attestation_floor_corrupted",)
    if verify_key is None:
        return False, None, ("attestation_floor_verify_key_missing",)
    if not verify_signature(loaded, verify_key):
        return False, None, ("attestation_floor_signature_invalid",)
    floor_dep = str(loaded.get("deploymentIdentity") or "").strip()
    if expected_deployment_identity and floor_dep and floor_dep != expected_deployment_identity:
        return False, None, ("attestation_floor_deployment_identity_mismatch",)
    return True, raw_gen, ()


@dataclass(frozen=True, slots=True)
class AttestationCheckResult:
    ok: bool
    reason: str
    failures: tuple[str, ...] = ()
    generation: int | None = None
    phase: str | None = None


class DeviceGatewayAttestationGuard:
    """Stateful fail-closed runtime guard with monotonic anti-rollback HWM (HF-03)."""

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        expected_restore_incarnation: int | None = None,
    ) -> None:
        self._env: Mapping[str, str] | None = env
        self._expected_restore_incarnation = expected_restore_incarnation
        self._lock = threading.Lock()
        self._max_seen_generation: int = 0
        self._last_result: AttestationCheckResult | None = None

    @property
    def max_seen_generation(self) -> int:
        with self._lock:
            return self._max_seen_generation

    def check(self, *, now: datetime | None = None) -> AttestationCheckResult:
        e = self._env if self._env is not None else os.environ
        if not is_truthy(e.get("AIAGENT_DOCKER_ISOLATION_REQUIRED", "0")):
            res = AttestationCheckResult(ok=True, reason="not_required")
            self._last_result = res
            return res

        att_file = e.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
        if not att_file:
            res = AttestationCheckResult(ok=False, reason="attestation_missing", failures=("attestation_missing",))
            self._last_result = res
            return res

        att_path = Path(att_file)
        try:
            att = json.loads(att_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            res = AttestationCheckResult(
                ok=False, reason="attestation_unreadable", failures=("attestation_unreadable",)
            )
            self._last_result = res
            return res

        if not isinstance(att, dict) or not att:
            res = AttestationCheckResult(ok=False, reason="attestation_missing", failures=("attestation_missing",))
            self._last_result = res
            return res

        if att.get("mode") != "docker":
            res = AttestationCheckResult(ok=False, reason="mode_not_docker", failures=("mode_not_docker",))
            self._last_result = res
            return res

        verify_key = load_verify_key(e)
        expected_identity = e.get("AIAGENT_DEPLOYMENT_IDENTITY", "").strip() or None
        expected_project = e.get("AIAGENT_COMPOSE_PROJECT", "").strip() or None
        expected_compose_sha = e.get("AIAGENT_EFFECTIVE_COMPOSE_SHA256", "").strip() or None
        expected_engine = e.get("AIAGENT_ENGINE_IDENTITY", "").strip() or None
        raw_min_gen = e.get("AIAGENT_MIN_ATTESTATION_GENERATION", "").strip()
        env_min_gen = int(raw_min_gen) if raw_min_gen.isdigit() and int(raw_min_gen) > 0 else None

        # Validate signed anti-rollback floor file if present
        floor_ok, floor_gen, floor_failures = read_generation_floor(
            att_path.parent,
            verify_key=verify_key,
            expected_deployment_identity=expected_identity,
        )
        if not floor_ok:
            res = AttestationCheckResult(
                ok=False,
                reason=floor_failures[0] if floor_failures else "attestation_floor_corrupted",
                failures=floor_failures,
            )
            self._last_result = res
            return res

        with self._lock:
            seen_hwm = self._max_seen_generation

        raw_phase = att.get("attestationPhase")
        canonical_phase = normalize_attestation_phase(raw_phase)
        att_gen = att.get("attestationGeneration")
        att_gen_int = att_gen if (isinstance(att_gen, int) and not isinstance(att_gen, bool) and att_gen >= 1) else None

        # Terminal revocation / expiration checks
        if canonical_phase == "REVOKED" or att.get("revoked") is True:
            if att_gen_int is not None and verify_key is not None and verify_signature(att, verify_key):
                with self._lock:
                    self._max_seen_generation = max(self._max_seen_generation, att_gen_int)
            reason_suffix = str(att.get("revokedReason") or "").strip()
            fails = (
                ("attestation_revoked", f"revoked_reason:{reason_suffix}")
                if reason_suffix
                else ("attestation_revoked",)
            )
            res = AttestationCheckResult(
                ok=False,
                reason="attestation_revoked",
                failures=fails,
                generation=att_gen_int,
                phase="REVOKED",
            )
            self._last_result = res
            return res

        if canonical_phase == "EXPIRED":
            res = AttestationCheckResult(
                ok=False,
                reason="attestation_expired",
                failures=("attestation_expired",),
                generation=att_gen_int,
                phase="EXPIRED",
            )
            self._last_result = res
            return res

        failures: list[str] = []

        # Require FULL_RUNTIME_VERIFIED phase for production device-gateway runtime admission
        if raw_phase is None or not isinstance(raw_phase, str) or not raw_phase.strip():
            failures.append("attestation_phase_missing")
        elif canonical_phase is None:
            failures.append("attestation_phase_invalid")
        elif canonical_phase != "FULL_RUNTIME_VERIFIED":
            failures.append("attestation_phase_insufficient_for_untrusted")

        # All 15 canonical Docker security booleans MUST be True
        for key in REQUIRED_DOCKER_ATTESTATION:
            if att.get(key) is not True:
                failures.append(key)

        verifier = att.get("verifier")
        if not isinstance(verifier, str) or not verifier.strip():
            failures.append("verifier_missing")

        verified_at = _parse_iso_utc(att.get("verifiedAt") or att.get("verified_at"))
        if verified_at is None:
            failures.append("verified_at_invalid")

        expires_at = _parse_iso_utc(att.get("expiresAt") or att.get("expires_at"))
        now_dt = now or datetime.now(UTC)
        if expires_at is None:
            failures.append("expires_at_missing")
        elif expires_at <= now_dt:
            failures.append("attestation_expired")

        container_ids = att.get("containerIds")
        image_digests = att.get("imageDigests")
        identities = att.get("containerIdentities")
        digests = att.get("containerDigests")
        if (
            (not isinstance(digests, dict) or not digests)
            and (not isinstance(identities, dict) or not identities)
            and (not isinstance(container_ids, dict) or not container_ids)
        ):
            failures.append("container_digests_missing")

        # Strict production Docker bindings (parity with docker_attestation.validate_docker_attestation(require_bindings=True))
        if not isinstance(att.get("deploymentIdentity"), str) or not str(att.get("deploymentIdentity")).strip():
            failures.append("deployment_identity_missing")
        if not isinstance(att.get("composeProject"), str) or not str(att.get("composeProject")).strip():
            failures.append("compose_project_missing")
        if not isinstance(att.get("effectiveComposeSha256"), str) or not str(att.get("effectiveComposeSha256")).strip():
            failures.append("effective_compose_sha256_missing")
        if not isinstance(att.get("engineIdentity"), str) or not str(att.get("engineIdentity")).strip():
            failures.append("engine_identity_missing")
        if (
            not isinstance(att.get("networkSecurityConfigSha256"), str)
            or not str(att.get("networkSecurityConfigSha256")).strip()
        ):
            failures.append("network_security_config_sha256_missing")
        if not isinstance(container_ids, dict) or not container_ids:
            failures.append("container_ids_missing")
        if not isinstance(image_digests, dict) or not image_digests:
            failures.append("image_digests_missing")
        if att_gen_int is None:
            failures.append("attestation_generation_missing")

        if not expected_identity:
            failures.append("expected_deployment_identity_unset")
        elif att.get("deploymentIdentity") != expected_identity:
            failures.append("deployment_identity_mismatch")

        if not expected_project:
            failures.append("expected_compose_project_unset")
        elif att.get("composeProject") != expected_project:
            failures.append("compose_project_mismatch")

        if not expected_engine:
            failures.append("expected_engine_identity_unset")
        elif att.get("engineIdentity") != expected_engine:
            failures.append("engine_identity_mismatch")

        if not expected_compose_sha:
            failures.append("expected_effective_compose_sha256_unset")
        elif att.get("effectiveComposeSha256") != expected_compose_sha:
            failures.append("effective_compose_sha256_mismatch")

        # Anti-rollback monotonic floor check
        floor_candidates = [g for g in (env_min_gen, seen_hwm, floor_gen) if g is not None and g > 0]
        eff_min_gen = max(floor_candidates) if floor_candidates else None
        if eff_min_gen is not None and (att_gen_int is None or att_gen_int < eff_min_gen):
            failures.append("attestation_generation_rollback")

        # Self container / image binding verification when device-gateway is recorded in containerIds
        svc_name = e.get("AIAGENT_ATTESTATION_SERVICE_NAME", "device-gateway").strip() or "device-gateway"
        self_cid = _detect_self_container_id(e)
        if isinstance(container_ids, dict) and svc_name in container_ids and self_cid:
            act_self_cid = str(container_ids.get(svc_name) or "").strip().lower()
            if not act_self_cid or not (
                act_self_cid == self_cid
                or act_self_cid.startswith(self_cid[:12])
                or self_cid.startswith(act_self_cid[:12])
            ):
                failures.append(f"container_id_mismatch:{svc_name}")

        # Restore incarnation check (HF-03)
        exp_restore = self._expected_restore_incarnation
        if exp_restore is None:
            raw_ri = e.get("AIAGENT_DEVICE_RESTORE_INCARNATION", "").strip()
            if raw_ri:
                try:
                    exp_restore = int(raw_ri)
                except ValueError:
                    failures.append("restore_incarnation_invalid")
        if exp_restore is not None and exp_restore < 0:
            failures.append("restore_incarnation_invalid")
        if "restoreIncarnation" in att:
            att_ri = att.get("restoreIncarnation")
            if isinstance(att_ri, bool) or not isinstance(att_ri, int) or att_ri < 0:
                failures.append("attestation_restore_incarnation_invalid")
            elif exp_restore is not None and att_ri < exp_restore:
                failures.append("restore_incarnation_rollback")

        # Cryptographic signature verification
        if verify_key is None:
            failures.append("attestation_verify_key_missing")
        elif not verify_signature(att, verify_key):
            failures.append("signature_invalid")

        if failures:
            res = AttestationCheckResult(
                ok=False,
                reason=failures[0],
                failures=tuple(failures),
                generation=att_gen_int,
                phase=canonical_phase,
            )
            self._last_result = res
            return res

        if att_gen_int is not None:
            with self._lock:
                self._max_seen_generation = max(self._max_seen_generation, att_gen_int)

        res = AttestationCheckResult(
            ok=True,
            reason="ok",
            failures=(),
            generation=att_gen_int,
            phase=canonical_phase,
        )
        self._last_result = res
        return res


def verify_production_isolation_attestation(
    env: Mapping[str, str] | None = None,
    *,
    now: datetime | None = None,
    expected_restore_incarnation: int | None = None,
) -> tuple[bool, str]:
    """Stateless wrapper enforcing full 12-invariant canonical Docker attestation parity."""
    guard = DeviceGatewayAttestationGuard(env, expected_restore_incarnation=expected_restore_incarnation)
    res = guard.check(now=now)
    return res.ok, res.reason
