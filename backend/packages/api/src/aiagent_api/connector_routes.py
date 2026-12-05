"""FastAPI routes for AI-05 Connector Framework control & status plane.

Security invariants:
- Owner identity `(tenant_id, user_id, workspace_id)` comes strictly from the authenticated API `Scope`
  dependency (Bearer token or Same-Origin Session + CSRF token); NEVER from request payloads.
- Default-off (`AIAGENT_CONNECTORS_ENABLED=1` required); production fails closed unless attested.
- Zero plaintext API keys, cookies, OAuth access/refresh tokens, or PKCE verifiers ever appear in responses or logs.
- Coexists cleanly alongside existing MCP (`/v1/mcp/...`) and Skill (`/v1/skills...`) surfaces.
"""

import hashlib
import json
import threading
import time
from collections.abc import Callable
from typing import Annotated, Any

from aiagent_connectors.adapters import BUILTIN_STATIC_MANIFESTS
from aiagent_connectors.contracts import (
    ConnectorError,
    ConnectorExecutionContext,
    ConnectorManifest,
    ConnectorScope,
    canonical_request_digest,
    redact_connector_text,
)
from aiagent_connectors.credentials import (
    CredentialVaultCrypto,
    SecretMaterial,
    load_oauth_client_configs_from_env,
)
from aiagent_connectors.dispatcher import ConnectorEgressTransport, ForwardProxyConnectorTransport, PermitIssuer
from aiagent_connectors.service import ConnectorService, connector_availability_decision
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_core import config
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_domain import uuid7
from fastapi import Depends, FastAPI, HTTPException, Request

_MAX_BODY_BYTES = 262_144


def _scope_from_api(s: Scope) -> ConnectorScope:
    if not s.workspace_id:
        raise HTTPException(400, detail={"error": "WORKSPACE_REQUIRED"})
    return ConnectorScope(tenant_id=s.tenant_id, owner_user_id=s.user_id, workspace_id=s.workspace_id)


async def _read_json_obj(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        raise HTTPException(413, detail={"error": "BODY_TOO_LARGE"})
    try:
        obj = json.loads(raw.decode("utf-8", "strict")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
    if not isinstance(obj, dict):
        raise HTTPException(422, detail={"error": "JSON_OBJECT_REQUIRED"})
    return obj


def _raise_connector_http(exc: ConnectorError) -> None:
    raise HTTPException(
        exc.http_status,
        detail={"error": exc.code, "detail": redact_connector_text(exc.detail) if exc.detail else ""},
    ) from None


def _bind_permit_issuer(
    issuer: Any,
    scope: ConnectorScope,
    provider_id: str,
    operation: str,
) -> PermitIssuer:
    bind_fn = getattr(issuer, "bind", None)
    if callable(bind_fn):
        return bind_fn(scope, provider_id, operation)  # type: ignore[no-any-return]
    return issuer  # type: ignore[no-any-return]


def register_connector_routes(
    app: FastAPI,
    *,
    get_db: Callable[[], Database],
    scope_dep: Callable[..., Any],
    egress_proxy: str | None = None,
    connector_service: ConnectorService | None = None,
    connector_transport: ConnectorEgressTransport | None = None,
    connector_permit_issuer: Any = None,
    static_manifests: tuple[ConnectorManifest, ...] = BUILTIN_STATIC_MANIFESTS,
) -> None:
    """Register `/v1/connectors/...` routes without disturbing MCP/Skills/Development routes."""
    lock = threading.Lock()
    holder: dict[str, ConnectorService] = {}

    def _service() -> ConnectorService:
        if connector_service is not None:
            return connector_service
        with lock:
            svc = holder.get("svc")
            if svc is None:
                crypto = CredentialVaultCrypto.from_env(allow_ephemeral_test_key=(config.profile() == "test"))
                transport = connector_transport or ForwardProxyConnectorTransport(proxy_url=egress_proxy)
                oauth_clients, allowed_redirect_uris = load_oauth_client_configs_from_env()
                svc = ConnectorService(
                    store=PostgresConnectorStore(get_db()),
                    crypto=crypto,
                    transport=transport,
                    static_manifests=static_manifests,
                    oauth_clients=oauth_clients,
                    allowed_redirect_uris=allowed_redirect_uris,
                    allow_insecure_for_tests=(config.profile() == "test"),
                )
                holder["svc"] = svc
            return svc

    def _require_enabled() -> ConnectorService:
        ok, reason = connector_availability_decision(profile=config.profile())
        if not ok:
            raise HTTPException(503, detail={"error": reason})
        return _service()

    ApiScope = Annotated[Scope, Depends(scope_dep)]

    @app.get("/v1/connectors/providers")
    async def list_connector_providers(s: ApiScope) -> dict[str, Any]:
        conn_scope = _scope_from_api(s)
        ok, reason = connector_availability_decision(profile=config.profile())
        oauth_enabled = connector_permit_issuer is not None
        oauth_reason = None if oauth_enabled else "PERMIT_ISSUER_UNWIRED"
        if not ok:
            return {
                "enabled": False,
                "reason": reason,
                "vaultConfigured": False,
                "vaultDisabledReason": reason,
                "oauthEnabled": oauth_enabled,
                "oauthDisabledReason": oauth_reason,
                "providers": [],
            }
        svc = _service()
        vault_configured = svc.crypto is not None
        vault_reason = None if vault_configured else "CONNECTOR_VAULT_KEY_MISSING"
        if oauth_enabled and svc.oauth is None:
            oauth_enabled = False
            oauth_reason = getattr(svc, "_oauth_disabled_reason", None) or vault_reason or "OAUTH_UNAVAILABLE"
        try:
            items = svc.list_providers(conn_scope)
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {
            "enabled": True,
            "vaultConfigured": vault_configured,
            "vaultDisabledReason": vault_reason,
            "oauthEnabled": oauth_enabled,
            "oauthDisabledReason": oauth_reason,
            "providers": items,
        }

    @app.get("/v1/connectors/providers/{provider_id}")
    async def get_connector_provider(provider_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        try:
            item = svc.get_connection_status(conn_scope, provider_id)
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"provider": item}

    @app.post("/v1/connectors/manifests/stage", status_code=201)
    async def stage_connector_manifest(request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        target: Any = body.get("manifest") if "manifest" in body else body.get("providerId")
        if not target:
            raise HTTPException(422, detail={"error": "MANIFEST_OR_PROVIDER_ID_REQUIRED"})
        try:
            rec = svc.stage_manifest(conn_scope, target)
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"lifecycle": rec.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/review")
    async def review_connector_manifest(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        try:
            rec = svc.review_manifest(
                conn_scope,
                provider_id,
                str(body.get("version") or "1.0.0"),
                approved=bool(body.get("approved", True)),
                reviewer_id=s.user_id,
                expected_digest=str(body.get("expectedDigest") or ""),
                tos_approved=bool(body.get("tosApproved", True)),
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"lifecycle": rec.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/activate")
    async def activate_connector_manifest(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        try:
            rec = svc.activate_manifest(
                conn_scope,
                provider_id,
                str(body.get("version") or "1.0.0"),
                expected_digest=str(body.get("expectedDigest") or ""),
                expected_revision=int(body.get("expectedRevision", 0)),
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"lifecycle": rec.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/publish")
    async def publish_connector_manifest(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        try:
            rec = svc.publish_manifest(
                conn_scope,
                provider_id,
                str(body.get("version") or "1.0.0"),
                expected_digest=str(body.get("expectedDigest") or ""),
                expected_revision=int(body.get("expectedRevision", 0)),
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"lifecycle": rec.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/enable")
    async def enable_connector_provider(provider_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        try:
            conn = svc.enable_provider(conn_scope, provider_id)
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"connection": conn.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/disable")
    async def disable_connector_provider(provider_id: str, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        try:
            conn = svc.disable_provider(conn_scope, provider_id)
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"connection": conn.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/revoke")
    async def revoke_connector_provider(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        try:
            out = svc.revoke_provider(conn_scope, provider_id, revoke_manifest=bool(body.get("revokeManifest", False)))
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return out

    @app.post("/v1/connectors/providers/{provider_id}/credentials", status_code=201)
    async def bind_connector_credentials(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        cred_type = str(body.get("credentialType") or "")
        granted_scopes = [str(x) for x in (body.get("grantedScopes") or []) if isinstance(x, str)]
        if cred_type == "api_key":
            raw_key = str(body.get("apiKey") or "")
            if not raw_key:
                raise HTTPException(422, detail={"error": "API_KEY_REQUIRED"})
            material = SecretMaterial(
                credential_type="api_key",
                _api_key=raw_key,
                header_name=str(body.get("headerName") or "Authorization"),
                header_prefix=str(body.get("headerPrefix") if body.get("headerPrefix") is not None else "Bearer "),
            )
        elif cred_type == "session_ref":
            raw_cookies = body.get("cookies")
            if not isinstance(raw_cookies, dict) or not raw_cookies:
                raise HTTPException(422, detail={"error": "SESSION_COOKIES_REQUIRED"})
            material = SecretMaterial(
                credential_type="session_ref",
                _cookies={str(k): str(v) for k, v in raw_cookies.items()},
            )
        else:
            raise HTTPException(422, detail={"error": "UNSUPPORTED_CREDENTIAL_TYPE"})
        try:
            conn = svc.bind_credential(
                conn_scope,
                provider_id=provider_id,
                material=material,
                granted_scopes=granted_scopes,
                expires_at=str(body["expiresAt"]) if body.get("expiresAt") else None,
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        # Never echo secret material; return only redacted connection metadata + opaque credential_ref.
        return {"connection": conn.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/oauth/start")
    async def start_connector_oauth(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        if connector_permit_issuer is None:
            raise HTTPException(503, detail={"error": "AUTH_UNAVAILABLE", "reason": "PERMIT_ISSUER_UNWIRED"})
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        try:
            res = svc.start_oauth(
                conn_scope,
                provider_id=provider_id,
                redirect_uri=str(body.get("redirectUri") or ""),
                requested_scopes=[str(x) for x in (body.get("requestedScopes") or []) if isinstance(x, str)],
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return res

    @app.post("/v1/connectors/providers/{provider_id}/oauth/callback")
    async def complete_connector_oauth(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        if connector_permit_issuer is None:
            raise HTTPException(503, detail={"error": "AUTH_UNAVAILABLE", "reason": "PERMIT_ISSUER_UNWIRED"})
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        oauth_err = str(body.get("error") or "").strip()
        state_val = str(body.get("state") or "")
        if oauth_err:
            if state_val:
                state_sha = hashlib.sha256(state_val.encode("utf-8")).hexdigest()
                svc.store.consume_oauth_state(conn_scope, provider_id=provider_id, state_token_sha256=state_sha)
            raise HTTPException(
                400,
                detail={
                    "error": "OAUTH_EXTERNAL_DENIED",
                    "detail": redact_connector_text(oauth_err)[:128],
                },
            )
        try:
            conn = await svc.complete_oauth(
                conn_scope,
                provider_id=provider_id,
                state=state_val,
                code=str(body.get("code") or ""),
                redirect_uri=str(body.get("redirectUri") or ""),
                permit_issuer=_bind_permit_issuer(connector_permit_issuer, conn_scope, provider_id, "oauth_exchange"),
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return {"connection": conn.model_dump(mode="json")}

    @app.post("/v1/connectors/providers/{provider_id}/test")
    async def test_connector_provider(provider_id: str, request: Request, s: ApiScope) -> dict[str, Any]:
        svc = _require_enabled()
        if connector_permit_issuer is None:
            raise HTTPException(503, detail={"error": "AUTH_UNAVAILABLE", "reason": "PERMIT_ISSUER_UNWIRED"})
        conn_scope = _scope_from_api(s)
        body = await _read_json_obj(request)
        op_id = str(body["operationId"]) if body.get("operationId") else None
        op_args = dict(body.get("arguments") or {}) if isinstance(body.get("arguments"), dict) else {}
        try:
            manifest = svc._find_manifest(conn_scope, provider_id)
            eff_op_id = op_id or next(
                op.operation_id for op in manifest.operations if op.read_only and op.enabled_by_default
            )
            ctx = ConnectorExecutionContext(
                tenant_id=conn_scope.tenant_id,
                owner_user_id=conn_scope.owner_user_id,
                workspace_id=conn_scope.workspace_id,
                task_id=f"probe-{uuid7()}",
                run_id=f"probe-{uuid7()}",
                intent_id=f"probe-{uuid7()}",
                attempt_id=f"probe-{uuid7()}",
                lease_epoch=1,
                goal_revision=1,
                request_sha256=canonical_request_digest(provider_id, eff_op_id, op_args),
                gateway_attested=True,
                deadline_epoch_s=time.time() + 15.0,
            )
            result = await svc.test_connection(
                conn_scope,
                ctx,
                provider_id=provider_id,
                operation_id=eff_op_id,
                arguments=op_args,
                permit_issuer=_bind_permit_issuer(connector_permit_issuer, conn_scope, provider_id, "connection_test"),
                refresh_permit_issuer=_bind_permit_issuer(
                    connector_permit_issuer, conn_scope, provider_id, "oauth_refresh"
                ),
            )
        except ConnectorError as exc:
            _raise_connector_http(exc)
        return result
