"""Static Manifest Discovery & Scoped Lifecycle Registry (AI-05).

Control plane invariants:
- Discovery performs ZERO network I/O and ZERO arbitrary code execution.
- Only administrator-approved static manifests (<= 256 KiB JSON/model) are accepted.
- Duplicate provider IDs and duplicate operation IDs (case-insensitive) are rejected.
- Staging, review, activation, and publication are distinct explicit operations scoped by
  `(tenant_id, owner_user_id, workspace_id)`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .contracts import (
    HARD_MAX_MANIFEST_BYTES,
    ConnectorError,
    ConnectorManifest,
    ConnectorOperationSpec,
    ConnectorScope,
    EligibilityStatus,
    ManifestLifecycleRecord,
    ManifestValidationError,
    parse_iso_datetime,
)
from .store import ConnectorStore


def validate_manifest_payload(
    raw: bytes | str | Mapping[str, Any] | ConnectorManifest,
    *,
    allow_insecure_for_tests: bool = False,
) -> ConnectorManifest:
    """Parse and strictly validate a static connector manifest without network or code execution."""
    if isinstance(raw, ConnectorManifest):
        if raw.allow_insecure_for_tests and not allow_insecure_for_tests:
            raise ManifestValidationError("INSECURE_TEST_ORIGIN_NOT_ALLOWED", "allow_insecure_for_tests is disabled")
        return raw
    if isinstance(raw, bytes):
        if len(raw) > HARD_MAX_MANIFEST_BYTES:
            raise ManifestValidationError("MANIFEST_TOO_LARGE", f"manifest exceeds {HARD_MAX_MANIFEST_BYTES} bytes")
        try:
            text = raw.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise ManifestValidationError("MANIFEST_INVALID_UTF8", "manifest must be UTF-8") from exc
        raw_obj: Any = _loads_json_object(text)
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > HARD_MAX_MANIFEST_BYTES:
            raise ManifestValidationError("MANIFEST_TOO_LARGE", f"manifest exceeds {HARD_MAX_MANIFEST_BYTES} bytes")
        raw_obj = _loads_json_object(raw)
    elif isinstance(raw, Mapping):
        raw_dict = dict(raw)
        encoded = json.dumps(raw_dict, ensure_ascii=False).encode("utf-8")
        if len(encoded) > HARD_MAX_MANIFEST_BYTES:
            raise ManifestValidationError("MANIFEST_TOO_LARGE", f"manifest exceeds {HARD_MAX_MANIFEST_BYTES} bytes")
        raw_obj = raw_dict
    else:
        raise ManifestValidationError("INVALID_MANIFEST_TYPE", "unsupported manifest payload")

    if not isinstance(raw_obj, dict):
        raise ManifestValidationError("INVALID_MANIFEST_TYPE", "manifest root must be a JSON object")
    if raw_obj.get("allow_insecure_for_tests") and not allow_insecure_for_tests:
        raise ManifestValidationError("INSECURE_TEST_ORIGIN_NOT_ALLOWED", "allow_insecure_for_tests is disabled")
    try:
        return ConnectorManifest.model_validate(raw_obj)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {"msg": "validation failed"}
        msg = str(first.get("msg", "validation failed"))
        if "schema" in msg.lower():
            raise ManifestValidationError("UNKNOWN_OR_INVALID_SCHEMA", msg) from exc
        if "origin" in msg.lower() or "wildcard" in msg.lower() or "https" in msg.lower():
            raise ManifestValidationError("INVALID_ORIGIN", msg) from exc
        if "duplicate" in msg.lower():
            raise ManifestValidationError("DUPLICATE_OPERATION_ID", msg) from exc
        raise ManifestValidationError("INVALID_MANIFEST", msg) from exc


def _loads_json_object(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ManifestValidationError("MANIFEST_INVALID_JSON", "manifest is not valid JSON") from exc


def discover_static_manifests(
    sources: Iterable[Path | bytes | str | Mapping[str, Any] | ConnectorManifest],
    *,
    allow_insecure_for_tests: bool = False,
) -> dict[str, ConnectorManifest]:
    """Offline static manifest discovery (zero network I/O, zero code execution).

    Accepts local `.json` files/directories (rejecting symlinks and non-JSON files) or static manifest
    mappings/models. Rejects duplicate provider IDs (case-insensitive).
    """
    catalog: dict[str, ConnectorManifest] = {}
    seen_casefold: set[str] = set()

    def _add(m: ConnectorManifest) -> None:
        cf = m.provider_id.casefold()
        if cf in seen_casefold:
            raise ManifestValidationError("DUPLICATE_PROVIDER_ID", f"duplicate provider_id: {m.provider_id}")
        seen_casefold.add(cf)
        catalog[m.provider_id] = m

    for src in sources:
        if isinstance(src, Path):
            if src.is_symlink():
                raise ManifestValidationError("MANIFEST_SYMLINK_FORBIDDEN", "manifest path must not be a symlink")
            if src.is_dir():
                for child in sorted(src.iterdir()):
                    if child.is_symlink():
                        raise ManifestValidationError(
                            "MANIFEST_SYMLINK_FORBIDDEN", "manifest file must not be a symlink"
                        )
                    if not child.is_file():
                        continue
                    if child.suffix.lower() != ".json":
                        raise ManifestValidationError(
                            "NON_STATIC_MANIFEST_FORBIDDEN",
                            f"only .json static manifests are permitted, found {child.name}",
                        )
                    _add(
                        validate_manifest_payload(
                            child.read_bytes(),
                            allow_insecure_for_tests=allow_insecure_for_tests,
                        )
                    )
            elif src.is_file():
                if src.suffix.lower() != ".json":
                    raise ManifestValidationError(
                        "NON_STATIC_MANIFEST_FORBIDDEN",
                        f"only .json static manifests are permitted, found {src.name}",
                    )
                _add(
                    validate_manifest_payload(
                        src.read_bytes(),
                        allow_insecure_for_tests=allow_insecure_for_tests,
                    )
                )
            else:
                raise ManifestValidationError("MANIFEST_NOT_FOUND", f"manifest path not found: {src.name}")
        else:
            _add(validate_manifest_payload(src, allow_insecure_for_tests=allow_insecure_for_tests))
    return catalog


class ConnectorRegistry:
    """Manages static manifests + per-owner/workspace staged/reviewed/activated/published lifecycle."""

    def __init__(
        self,
        store: ConnectorStore,
        static_manifests: Mapping[str, ConnectorManifest] | Iterable[ConnectorManifest] | None = None,
        *,
        allow_insecure_for_tests: bool = False,
    ) -> None:
        self.store = store
        self.allow_insecure_for_tests = allow_insecure_for_tests
        self._static: dict[str, ConnectorManifest] = {}
        if static_manifests:
            items = static_manifests.values() if isinstance(static_manifests, Mapping) else static_manifests
            validated = discover_static_manifests(
                items,
                allow_insecure_for_tests=allow_insecure_for_tests,
            )
            self._static.update(validated)

    def register_static_manifest(self, manifest: ConnectorManifest | Mapping[str, Any]) -> ConnectorManifest:
        validated = validate_manifest_payload(manifest, allow_insecure_for_tests=self.allow_insecure_for_tests)
        cf = validated.provider_id.casefold()
        for existing_id in self._static:
            if existing_id.casefold() == cf:
                raise ManifestValidationError(
                    "DUPLICATE_PROVIDER_ID", f"duplicate provider_id: {validated.provider_id}"
                )
        self._static[validated.provider_id] = validated
        return validated

    def static_catalog(self) -> dict[str, ConnectorManifest]:
        return dict(self._static)

    def get_static_manifest(self, provider_id: str) -> ConnectorManifest | None:
        return self._static.get(provider_id)

    def stage(
        self,
        scope: ConnectorScope,
        provider_or_manifest: str | ConnectorManifest | Mapping[str, Any],
        *,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        if isinstance(provider_or_manifest, str):
            manifest = self._static.get(provider_or_manifest)
            if manifest is None:
                raise ConnectorError(
                    "PROVIDER_NOT_FOUND", f"unknown static provider {provider_or_manifest}", http_status=404
                )
        else:
            manifest = validate_manifest_payload(
                provider_or_manifest, allow_insecure_for_tests=self.allow_insecure_for_tests
            )
        return self.store.upsert_staged_manifest(scope, manifest, now_iso=now_iso)

    def review(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        approved: bool,
        reviewer_id: str,
        expected_digest: str,
        tos_approved: bool = True,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        if not reviewer_id.strip():
            raise ConnectorError("REVIEWER_REQUIRED", http_status=422)
        return self.store.transition_manifest_stage(
            scope,
            provider_id,
            version,
            from_stages=frozenset({"staged", "reviewed"}),
            to_stage="reviewed" if approved else "quarantined",
            expected_digest=expected_digest,
            tos_approved=tos_approved,
            reviewed_by=reviewer_id.strip(),
            now_iso=now_iso,
        )

    def activate(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        expected_digest: str,
        expected_revision: int,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        return self.store.transition_manifest_stage(
            scope,
            provider_id,
            version,
            from_stages=frozenset({"reviewed", "disabled"}),
            to_stage="activated",
            expected_digest=expected_digest,
            expected_revision=expected_revision,
            now_iso=now_iso,
        )

    def publish(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        expected_digest: str,
        expected_revision: int,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        return self.store.transition_manifest_stage(
            scope,
            provider_id,
            version,
            from_stages=frozenset({"activated"}),
            to_stage="published",
            expected_digest=expected_digest,
            expected_revision=expected_revision,
            now_iso=now_iso,
        )

    def disable(
        self,
        scope: ConnectorScope,
        provider_id: str,
        version: str,
        *,
        expected_digest: str,
        expected_revision: int,
        now_iso: str | None = None,
    ) -> ManifestLifecycleRecord:
        return self.store.transition_manifest_stage(
            scope,
            provider_id,
            version,
            from_stages=frozenset({"activated", "published", "reviewed"}),
            to_stage="disabled",
            expected_digest=expected_digest,
            expected_revision=expected_revision,
            now_iso=now_iso,
        )

    def revoke(
        self,
        scope: ConnectorScope,
        provider_id: str,
        *,
        version: str | None = None,
        quarantine: bool = False,
        now_iso: str | None = None,
    ) -> int:
        return self.store.revoke_manifest(
            scope,
            provider_id,
            version=version,
            quarantine=quarantine,
            now_iso=now_iso,
        )

    def list_providers(self, scope: ConnectorScope) -> list[dict[str, Any]]:
        """Offline provider listing for UI/catalog (zero network I/O)."""
        records = {rec.provider_id: (m, rec) for m, rec in self.store.list_manifest_records(scope)}
        conns = {c.provider_id: c for c in self.store.list_connections(scope)}
        out: list[dict[str, Any]] = []
        all_ids = sorted(set(self._static) | set(records))
        for pid in all_ids:
            pair = records.get(pid)
            manifest = pair[0] if pair is not None else self._static[pid]
            rec = pair[1] if pair is not None else None
            conn = conns.get(pid)
            eligibility = self._compute_eligibility(manifest, rec, conn)
            published_ops = [
                {
                    "operationId": op.operation_id,
                    "method": op.method,
                    "pathPattern": op.path_pattern,
                    "scope": op.scope,
                    "riskClass": op.risk_class,
                    "readOnly": op.read_only,
                    "enabledByDefault": op.enabled_by_default,
                    "credentialType": op.credential_type,
                    "maxPages": op.max_pages,
                    "maxItems": op.max_items,
                    "maxBytes": op.max_bytes,
                    "deadlineS": op.deadline_s,
                }
                for op in manifest.operations
                if op.read_only and op.risk_class == "read" and op.enabled_by_default
            ]
            out.append(
                {
                    "providerId": manifest.provider_id,
                    "displayName": manifest.display_name,
                    "version": manifest.version,
                    "adapterKind": manifest.adapter_kind,
                    "origin": manifest.origin,
                    "manifestDigest": manifest.release_digest,
                    "stage": rec.stage if rec is not None else "not_staged",
                    "activationRevision": rec.activation_revision if rec is not None else 0,
                    "revocationEpoch": rec.revocation_epoch if rec is not None else 0,
                    "tosApproved": rec.tos_approved if rec is not None else manifest.compliance.tos_approved,
                    "complianceBasis": manifest.compliance.basis,
                    "complianceExpiresAt": rec.compliance_expires_at
                    if rec is not None
                    else manifest.compliance.expires_at,
                    "eligibility": eligibility,
                    "oauthSupported": manifest.oauth_config is not None,
                    "allowedScopes": sorted(
                        {op.scope for op in manifest.operations if op.read_only and op.enabled_by_default}
                        | (set(manifest.oauth_config.allowed_scopes) if manifest.oauth_config is not None else set())
                    ),
                    "allowedRedirectUris": (
                        list(manifest.oauth_config.allowed_redirect_uris) if manifest.oauth_config is not None else []
                    ),
                    "operations": published_ops,
                    "connection": (
                        {
                            "status": conn.status,
                            "enabled": conn.enabled,
                            "credentialType": conn.credential_type,
                            "credentialRef": conn.credential_ref,
                            "grantedScopes": list(conn.granted_scopes),
                            "lastErrorCode": conn.last_error_code,
                            "lastHealthAt": conn.last_health_at,
                            "lastObservedAt": conn.last_observed_at,
                            "version": conn.version,
                        }
                        if conn is not None
                        else {
                            "status": "disconnected",
                            "enabled": False,
                            "credentialType": manifest.operations[0].credential_type,
                            "credentialRef": None,
                            "grantedScopes": [],
                            "lastErrorCode": None,
                            "lastHealthAt": None,
                            "lastObservedAt": None,
                            "version": 0,
                        }
                    ),
                }
            )
        return out

    @staticmethod
    def _compute_eligibility(
        manifest: ConnectorManifest,
        rec: ManifestLifecycleRecord | None,
        conn: Any,
        *,
        now: datetime | None = None,
    ) -> EligibilityStatus:
        moment = now or datetime.now(UTC)
        if rec is None or rec.stage in ("staged", "reviewed", "disabled"):
            return "disabled"
        if rec.stage in ("revoked", "quarantined"):
            return "auth_revoked"
        if not rec.tos_approved:
            return "tos_unknown"
        if parse_iso_datetime(rec.compliance_expires_at, field_name="compliance_expires_at") <= moment:
            return "tos_unknown"
        if rec.stage != "published":
            return "disabled"
        if conn is not None and conn.status == "revoked":
            return "auth_revoked"
        if conn is not None and not conn.enabled:
            return "disabled"
        needs_cred = any(op.credential_type != "none" for op in manifest.operations if op.read_only)
        if needs_cred and (conn is None or not conn.credential_ref or conn.status in ("disconnected", "auth_required")):
            return "auth_required"
        if conn is not None and conn.status == "unhealthy":
            return "unhealthy"
        return "ready"

    def resolve_for_execution(
        self,
        scope: ConnectorScope,
        provider_id: str,
        operation_id: str,
        *,
        expected_version: str | None = None,
        expected_digest: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ConnectorManifest, ConnectorOperationSpec, ManifestLifecycleRecord]:
        pair = self.store.get_manifest_record(scope, provider_id, version=expected_version)
        if pair is None:
            raise ConnectorError("CAPABILITY_UNAVAILABLE", f"provider {provider_id} is not published", http_status=404)
        manifest, rec = pair
        if expected_digest is not None and rec.manifest_digest != expected_digest:
            raise ConnectorError("MANIFEST_DIGEST_MISMATCH", "pinned manifest digest changed", http_status=409)
        if rec.stage in ("revoked", "quarantined"):
            raise ConnectorError("PROVIDER_REVOKED", f"provider {provider_id} is {rec.stage}", http_status=403)
        if rec.stage != "published":
            raise ConnectorError(
                "PROVIDER_NOT_PUBLISHED", f"provider {provider_id} stage is {rec.stage}", http_status=403
            )
        if not rec.tos_approved:
            raise ConnectorError("TOU_NOT_APPROVED", "provider compliance ToS not approved", http_status=403)
        moment = now or datetime.now(UTC)
        if parse_iso_datetime(rec.compliance_expires_at, field_name="compliance_expires_at") <= moment:
            raise ConnectorError("TOU_EXPIRED", "provider compliance review expired", http_status=403)

        op = manifest.operation(operation_id)
        if op is None:
            raise ConnectorError("OPERATION_NOT_FOUND", f"unknown operation {operation_id}", http_status=404)
        if not op.read_only or op.risk_class != "read" or not op.enabled_by_default:
            raise ConnectorError(
                "WRITE_OPERATIONS_DISABLED",
                "external write or unapproved non-read-only operations are disabled by default",
                http_status=403,
            )
        return manifest, op, rec
