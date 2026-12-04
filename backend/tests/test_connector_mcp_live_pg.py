"""PostgreSQL 0041 integration tests for Sentinel connector grants, CAS refresh, and VaultMcpCredentialBroker."""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any

import psycopg
import pytest
from aiagent_connectors.adapters import make_https_json_manifest
from aiagent_connectors.contracts import ConnectorScope
from aiagent_connectors.credentials import (
    CredentialVaultCrypto,
    RefreshResult,
    SecretMaterial,
    VaultConnectorCredentialBroker,
)
from aiagent_connectors.service import ConnectorService
from aiagent_connectors.store import PostgresConnectorStore
from aiagent_core import admin
from aiagent_gateways.mcp_executor import VaultMcpCredentialBroker
from aiagent_mcp_adapter.config import ProviderConfig
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_sentinel.authority import EgressConfig, Sentinel
from aiagent_sentinel.netpolicy import EgressDenied


def test_0041_sentinel_grants_and_mcp_credential_rls(pg: Any, dbs: dict[str, Any], tenant: dict[str, Any]) -> None:
    other = admin.provision_tenant(pg.owner)
    scope_a = ConnectorScope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    store_api = PostgresConnectorStore(dbs["api"])
    manifest = make_https_json_manifest(
        provider_id="gh_pg_test",
        display_name="GH PG Test",
        origin="https://api.github.com",
        operation_id="get_repo",
        path_pattern="/repos/{owner}/{repo}",
        input_schema={"type": "object", "properties": {"owner": {"type": "string"}, "repo": {"type": "string"}}},
        credential_type="oauth2",
        scope="repo:status",
    )
    svc = ConnectorService(store=store_api, crypto=CredentialVaultCrypto({"v1": b"K" * 32}, "v1"))
    svc.publish_staged_manifest(scope_a, manifest, reviewer_id="sec-admin")
    svc.bind_credential(
        scope_a,
        provider_id="gh_pg_test",
        material=SecretMaterial(credential_type="oauth2", _access_token="tok_pg_1", _refresh_token="ref_pg_1"),
        granted_scopes=("repo:status",),
    )

    # Sentinel can read connector_manifests and connector_connections, but MUST be denied connector_credential_refs.
    with dbs["sentinel"].conn() as c:
        assert (
            c.execute(
                "SELECT COUNT(*) AS n FROM agent.connector_manifests WHERE tenant_id=%s", (tenant["tenantId"],)
            ).fetchone()["n"]
            >= 1
        )
        assert (
            c.execute(
                "SELECT COUNT(*) AS n FROM agent.connector_connections WHERE tenant_id=%s", (tenant["tenantId"],)
            ).fetchone()["n"]
            >= 1
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("SELECT * FROM agent.connector_credential_refs")

    # VaultMcpCredentialBroker stores AEAD-sealed MCP credentials and enforces tenant/owner RLS.
    prov_a = ProviderConfig(
        provider_id="mcp_pg_srv",
        tenant_id=tenant["tenantId"],
        owner_user_id=tenant["userId"],
        display_name="MCP PG",
        endpoint="https://mcp.example.com/mcp",
        enabled=True,
        auth_mode="bearer",
        credential_binding_ref="bind-pg-1",
        allowed_tools=("echo",),
    )
    mcp_crypto = CredentialVaultCrypto({"v1": b"V" * 32}, "v1")
    broker_api = VaultMcpCredentialBroker(dbs["api"], mcp_crypto)
    broker_api.store_credential(prov_a, "mcp_pg_secret_987")

    broker_gw = VaultMcpCredentialBroker(dbs["tool_gateway"], mcp_crypto)
    resolved = asyncio.run(broker_gw.resolve(prov_a))
    assert resolved is not None and resolved.value == "mcp_pg_secret_987"

    prov_other = prov_a.model_copy(update={"tenant_id": other["tenantId"], "owner_user_id": other["userId"]})
    with pytest.raises(McpError) as err:
        asyncio.run(broker_gw.resolve(prov_other))
    assert err.value.code is ErrorCode.CREDENTIAL_UNAVAILABLE


@pytest.mark.asyncio
async def test_0041_pg_sentinel_control_permit_and_cas_refresh_non_resurrection(
    dbs: dict[str, Any], tenant: dict[str, Any]
) -> None:
    scope = ConnectorScope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    store = PostgresConnectorStore(dbs["api"])
    crypto = CredentialVaultCrypto({"v1": b"C" * 32}, "v1")
    broker = VaultConnectorCredentialBroker(store, crypto)
    svc = ConnectorService(store=store, crypto=crypto, broker=broker)

    manifest = make_https_json_manifest(
        provider_id="pg_oauth_prov",
        display_name="PG OAuth Prov",
        origin="https://api.example.com",
        operation_id="get_item",
        path_pattern="/v1/items/{id}",
        input_schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        credential_type="oauth2",
        scope="items:read",
    )
    svc.publish_staged_manifest(scope, manifest, reviewer_id="sec-admin")
    conn = svc.bind_credential(
        scope,
        provider_id="pg_oauth_prov",
        material=SecretMaterial(credential_type="oauth2", _access_token="acc_pg_1", _refresh_token="ref_pg_1"),
        granted_scopes=("items:read",),
    )
    assert conn.credential_ref is not None

    cfg = EgressConfig.from_json(
        json.dumps(
            {
                "destinations": {
                    "api-example": {
                        "scheme": "https",
                        "host": "api.example.com",
                        "port": 443,
                        "methods": ["GET", "POST"],
                        "needs_permit": True,
                        "identities": ["tool_gateway"],
                    }
                }
            }
        ),
        production=False,
    )
    sentinel = Sentinel(dbs["sentinel"], cfg, secrets.token_bytes(32))
    permit = sentinel.authorize_connector_control(
        scope.tenant_id,
        scope.owner_user_id,
        scope.workspace_id,
        "pg_oauth_prov",
        "connection_test",
        "https",
        "api.example.com",
        443,
        "GET",
        "/v1/items/item-42",
    )
    tid, _ = sentinel.verify_connector_control(permit, "https", "api.example.com", 443, "GET", "/v1/items/item-42")
    assert tid == scope.tenant_id
    with pytest.raises(EgressDenied, match="PERMIT_INVALID_AT_SEND"):
        sentinel.verify_connector_control(permit, "https", "api.example.com", 443, "GET", "/v1/items/item-42")

    # Concurrent revoke in DB during refresh MUST NOT resurrect revoked credential
    async def _revoke_mid_refresh(rt: str) -> RefreshResult:
        del rt
        svc.revoke_provider(scope, "pg_oauth_prov")
        return RefreshResult(ok=True, access_token="acc_resurrected", refresh_token="ref_resurrected")

    res = await broker.single_flight_refresh(
        scope, conn.credential_ref, expected_version=1, refresh_fn=_revoke_mid_refresh
    )
    assert res.available is False
    assert res.status == "REVOKED"
