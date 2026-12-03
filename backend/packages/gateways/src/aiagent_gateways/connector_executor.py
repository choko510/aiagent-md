"""Gateway-mediated, owner-scoped read-only Connector Tool Executor (AI-05)."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from aiagent_connectors.adapters import BUILTIN_STATIC_MANIFESTS
from aiagent_connectors.contracts import (
    ConnectorError,
    ConnectorExecutionContext,
    ConnectorManifest,
    ConnectorScope,
    CredentialAccessError,
    canonical_request_digest,
)
from aiagent_connectors.credentials import CredentialVaultCrypto
from aiagent_connectors.dispatcher import (
    EgressDestination,
    ForwardProxyConnectorTransport,
    build_operation_target,
)
from aiagent_connectors.service import ConnectorService, connector_availability_decision
from aiagent_connectors.store import ConnectorStore, InMemoryConnectorStore, PostgresConnectorStore
from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_domain.canonical import sha256_bytes

from .executors import Destination, ExecutorFailed, ExecutorUnknown

_EMPTY_BODY_SHA256 = sha256_bytes(b"")


class ConnectorToolExecutor:
    """Executes published, read-only connectors through Tool Gateway + Sentinel Forward Proxy."""

    def __init__(
        self,
        db: Database | None,
        *,
        proxy_url: str | None = None,
        crypto: CredentialVaultCrypto | None = None,
        service: ConnectorService | None = None,
        store: ConnectorStore | None = None,
        static_manifests: tuple[ConnectorManifest, ...] = BUILTIN_STATIC_MANIFESTS,
        sentinel: Any = None,
        allow_insecure_for_tests: bool = False,
    ) -> None:
        self.db = db
        self.sentinel = sentinel
        eff_store = store or (PostgresConnectorStore(db) if db is not None else InMemoryConnectorStore())
        eff_crypto = crypto or CredentialVaultCrypto.from_env(allow_ephemeral_test_key=(config.profile() == "test"))
        self.service = service or ConnectorService(
            store=eff_store,
            crypto=eff_crypto,
            transport=ForwardProxyConnectorTransport(proxy_url=proxy_url),
            static_manifests=static_manifests,
            allow_insecure_for_tests=allow_insecure_for_tests,
        )
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    def _scope_for_claim(self, claim: Claim) -> ConnectorScope:
        if self.db is None:
            raise ExecutorFailed("CONNECTOR_DB_UNAVAILABLE")
        with self.db.tx(tenant=claim.tenant_id) as c:
            try:
                control.check_current(c, claim)
            except control.ControlError as exc:
                raise ExecutorFailed(exc.code) from exc
            task = c.execute(
                "SELECT workspace_id FROM agent.tasks WHERE tenant_id=%s AND id=%s AND owner_user_id=%s",
                (claim.tenant_id, claim.task_id, claim.owner_user_id),
            ).fetchone()
            if task is None:
                raise ExecutorFailed("SCOPE_REVOKED")
            workspace_id = str(task["workspace_id"])
            if not control.scope_active(c, claim.tenant_id, claim.owner_user_id, workspace_id):
                raise ExecutorFailed("SCOPE_REVOKED")
        return ConnectorScope(
            tenant_id=claim.tenant_id,
            owner_user_id=claim.owner_user_id,
            workspace_id=workspace_id,
        )

    def list_run_connectors(self, claim: Claim) -> list[dict[str, Any]]:
        if not connector_availability_decision(profile=config.profile())[0]:
            return []
        try:
            scope = self._scope_for_claim(claim)
        except ExecutorFailed:
            return []
        return self.service.list_published_for_run(scope)

    def destination_for_tool(
        self,
        tool: str,
        args: dict[str, Any],
        *,
        bound_form: Any = None,
        claim: Claim | None = None,
        intent: dict[str, Any] | None = None,
    ) -> Destination | None:
        del tool, bound_form, intent
        allowed, reason = connector_availability_decision(profile=config.profile())
        if not allowed:
            raise ExecutorFailed(reason)
        if claim is None:
            raise ExecutorFailed("CLAIM_REQUIRED")
        scope = self._scope_for_claim(claim)
        provider_id = str(args.get("providerId") or "")
        operation_id = str(args.get("operationId") or "")
        op_args = dict(args.get("arguments") or {})
        try:
            manifest, op, _ = self.service.registry.resolve_for_execution(scope, provider_id, operation_id)
            target_url, target_path, _, _, body_bytes = build_operation_target(
                manifest, op, op_args, cursor=None, page_number=1
            )
            conn = self.service.store.get_connection(scope, manifest.provider_id)
            if conn is not None and not conn.enabled:
                raise ExecutorFailed("CONNECTOR_DISABLED")
            if op.credential_type != "none":
                cred_ref = conn.credential_ref if conn is not None else None
                cred_status = self.service.broker.inspect_status(
                    scope,
                    cred_ref,
                    provider_id=manifest.provider_id,
                    bound_origin=manifest.origin,
                    required_scope=op.scope,
                    credential_type=op.credential_type,
                )
                if cred_status.reason_code in (
                    "CREDENTIAL_NOT_FOUND",
                    "PROVIDER_MISMATCH",
                    "ORIGIN_MISMATCH",
                    "AUTH_REVOKED",
                    "INSUFFICIENT_SCOPE",
                ):
                    raise ExecutorFailed(cred_status.reason_code)
                if not cred_status.available:
                    # Skip allocating a Sentinel permit when no credential exists; execute() fails closed cleanly.
                    return None
        except ConnectorError as exc:
            raise ExecutorFailed(exc.code) from exc

        parsed = urlsplit(target_url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        body_sha = sha256_bytes(body_bytes) if body_bytes is not None else _EMPTY_BODY_SHA256
        return Destination(
            scheme=scheme,
            host=host,
            port=port,
            method=op.method,
            target_path=target_path,
            body_sha256=body_sha,
        )

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        allowed, reason = connector_availability_decision(profile=config.profile())
        if not allowed:
            raise ExecutorFailed(reason)
        ctx = self.context.get(effect_key)
        if not ctx:
            raise ExecutorFailed("UNATTESTED_EXECUTION")
        claim = Claim(
            tenant_id=str(ctx["tenant_id"]),
            owner_user_id=str(ctx["owner_user_id"]),
            task_id=str(ctx["task_id"]),
            run_id=str(ctx["run_id"]),
            lease_epoch=int(ctx["lease_epoch"]),
            goal_revision=int(ctx["goal_revision"]),
            worker_ref=str(ctx["worker_ref"]),
            restore_incarnation=int(ctx["restore_incarnation"]),
        )
        scope = self._scope_for_claim(claim)
        provider_id = str(args["providerId"])
        operation_id = str(args["operationId"])
        op_args = dict(args.get("arguments") or {})
        max_pages_ovr = args.get("maxPages")
        max_items_ovr = args.get("maxItems")

        exec_ctx = ConnectorExecutionContext(
            tenant_id=scope.tenant_id,
            owner_user_id=scope.owner_user_id,
            workspace_id=scope.workspace_id,
            task_id=claim.task_id,
            run_id=claim.run_id,
            intent_id=str(ctx["intent_id"]),
            attempt_id=str(ctx["attempt_id"]),
            lease_epoch=claim.lease_epoch,
            goal_revision=claim.goal_revision,
            request_sha256=canonical_request_digest(provider_id, operation_id, op_args),
            gateway_attested=True,
            deadline_epoch_s=time.time() + 25.0,
            max_pages_override=int(max_pages_ovr) if isinstance(max_pages_ovr, int) else None,
            max_items_override=int(max_items_ovr) if isinstance(max_items_ovr, int) else None,
        )

        raw_issuer = ctx.get("permit_issuer")
        permit_issuer = None
        if callable(raw_issuer):

            async def _adapt_issuer(dest: EgressDestination) -> str:
                gw_dest = Destination(
                    scheme=dest.scheme,
                    host=dest.host,
                    port=dest.port,
                    method=dest.method,
                    target_path=dest.target_path,
                    body_sha256=dest.body_sha256,
                )
                return str(await raw_issuer(gw_dest))

            permit_issuer = _adapt_issuer

        refresh_issuer = None
        if self.sentinel is not None and hasattr(self.sentinel, "authorize_connector_control"):
            from .sentinel_port import SentinelConnectorPermitIssuer

            refresh_issuer = SentinelConnectorPermitIssuer(self.sentinel).bind(scope, provider_id, "oauth_refresh")
        elif permit_issuer is not None:
            refresh_issuer = permit_issuer

        try:
            obs = await self.service.invoke_readonly(
                scope,
                exec_ctx,
                provider_id=provider_id,
                operation_id=operation_id,
                arguments=op_args,
                initial_permit=permit,
                permit_issuer=permit_issuer,
                refresh_permit_issuer=refresh_issuer,
            )
            if obs.status == "uncertain":
                raise ExecutorUnknown(obs.error_code or "CONNECTOR_OUTCOME_UNKNOWN")
            return obs.to_wire()
        except CredentialAccessError as exc:
            raise ExecutorFailed(exc.code) from exc
        except ConnectorError as exc:
            if exc.post_send:
                raise ExecutorUnknown(exc.code) from exc
            raise ExecutorFailed(exc.code) from exc

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del effect_key, permit
        return None
