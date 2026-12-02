"""How the Tool Gateway & API reach Sentinel: authenticated RPC in deployment, a direct object in unit tests."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from typing import Any

from aiagent_core.control import Claim
from aiagent_core.rpc import RpcClient

from .executors import Destination

_EMPTY_BODY_SHA256 = sha256(b"").hexdigest()


class RpcSentinel:
    def __init__(self, client: RpcClient) -> None:
        self.client = client

    def authorize(self, claim: Claim, intent_id: str, dest: Destination) -> str:
        payload: dict[str, Any] = {
            "claim": claim.to_wire(),
            "intentId": intent_id,
            "scheme": dest.scheme,
            "host": dest.host,
            "port": dest.port,
            "method": dest.method,
        }
        if dest.target_path is not None:
            payload["targetPath"] = dest.target_path
        if dest.body_sha256 is not None:
            payload["bodySha256"] = dest.body_sha256
        res = asyncio.run(self.client.call("sentinel.authorize", payload))
        return str(res["permit"])

    def authorize_mcp_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        provider_id: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        purpose: str,
    ) -> str:
        res = asyncio.run(
            self.client.call(
                "sentinel.authorize_mcp_control",
                {
                    "tenantId": tenant_id,
                    "ownerUserId": owner_user_id,
                    "providerId": provider_id,
                    "scheme": scheme,
                    "host": host,
                    "port": port,
                    "method": method,
                    "purpose": purpose,
                },
            )
        )
        return str(res["permit"])

    def authorize_reconcile(self, tenant_id: str, intent_id: str, dest: Destination) -> str:
        payload: dict[str, Any] = {
            "tenantId": tenant_id,
            "intentId": intent_id,
            "scheme": dest.scheme,
            "host": dest.host,
            "port": dest.port,
        }
        if dest.target_path is not None:
            payload["targetPath"] = dest.target_path
        res = asyncio.run(self.client.call("sentinel.authorize_reconcile", payload))
        return str(res["permit"])

    def authorize_dev_pr_read(self, tenant_id: str, owner_user_id: str, intent_id: str, dest: Destination) -> str:
        payload: dict[str, Any] = {
            "tenantId": tenant_id,
            "ownerUserId": owner_user_id,
            "intentId": intent_id,
            "scheme": dest.scheme,
            "host": dest.host,
            "port": dest.port,
        }
        if dest.target_path is not None:
            payload["targetPath"] = dest.target_path
        res = asyncio.run(self.client.call("sentinel.authorize_dev_pr_read", payload))
        return str(res["permit"])

    def authorize_human_takeover(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        session_id: str,
        dest: Destination,
        *,
        target_path: str = "/",
        body_sha256: str | None = None,
    ) -> str:
        res = asyncio.run(
            self.client.call(
                "sentinel.authorize_human_takeover",
                {
                    "tenantId": tenant_id,
                    "userId": user_id,
                    "workspaceId": workspace_id,
                    "sessionId": session_id,
                    "scheme": dest.scheme,
                    "host": dest.host,
                    "port": dest.port,
                    "method": dest.method,
                    "targetPath": target_path,
                    "bodySha256": body_sha256 if body_sha256 is not None else _EMPTY_BODY_SHA256,
                },
            )
        )
        return str(res["permit"])

    def authorize_marketplace_read(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        dest: Destination,
        *,
        target_path: str = "/",
    ) -> str:
        res = asyncio.run(
            self.client.call(
                "sentinel.authorize_marketplace_read",
                {
                    "tenantId": tenant_id,
                    "userId": user_id,
                    "workspaceId": workspace_id,
                    "scheme": dest.scheme,
                    "host": dest.host,
                    "port": dest.port,
                    "targetPath": target_path,
                },
            )
        )
        return str(res["permit"])


class LocalSentinel:
    def __init__(self, sentinel: Any) -> None:
        self.s = sentinel

    def authorize(self, claim: Claim, intent_id: str, dest: Destination) -> str:
        return str(
            self.s.authorize(
                claim,
                intent_id,
                dest.scheme,
                dest.host,
                dest.port,
                dest.method,
                target_path=dest.target_path,
                body_sha256=dest.body_sha256,
            )
        )

    def authorize_reconcile(self, tenant_id: str, intent_id: str, dest: Destination) -> str:
        return str(
            self.s.authorize_reconcile(
                tenant_id,
                intent_id,
                dest.scheme,
                dest.host,
                dest.port,
                target_path=dest.target_path,
            )
        )

    def authorize_dev_pr_read(self, tenant_id: str, owner_user_id: str, intent_id: str, dest: Destination) -> str:
        return str(
            self.s.authorize_dev_pr_read(
                tenant_id,
                owner_user_id,
                intent_id,
                dest.scheme,
                dest.host,
                dest.port,
                target_path=dest.target_path,
            )
        )

    def authorize_mcp_control(
        self,
        tenant_id: str,
        owner_user_id: str,
        provider_id: str,
        scheme: str,
        host: str,
        port: int,
        method: str,
        purpose: str,
    ) -> str:
        return str(
            self.s.authorize_mcp_control(tenant_id, owner_user_id, provider_id, scheme, host, port, method, purpose)
        )

    def authorize_human_takeover(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        session_id: str,
        dest: Destination,
        *,
        target_path: str = "/",
        body_sha256: str | None = None,
    ) -> str:
        return str(
            self.s.authorize_human_takeover(
                tenant_id,
                user_id,
                workspace_id,
                session_id,
                dest.scheme,
                dest.host,
                dest.port,
                dest.method,
                target_path,
                body_sha256 if body_sha256 is not None else _EMPTY_BODY_SHA256,
            )
        )

    def authorize_notification(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        intent_id: str,
        binding_id: str,
        scheme: str,
        host: str,
        port: int,
        method: str = "POST",
        *,
        target_path: str = "/",
        body_sha256: str | None = None,
        attempt_id: str = "",
        attempt_no: int = 0,
        lease_epoch: int = 0,
        lease_owner_ref: str = "",
        send_token: str = "",
    ) -> str:
        return str(
            self.s.authorize_notification(
                tenant_id,
                user_id,
                workspace_id,
                intent_id,
                binding_id,
                scheme,
                host,
                port,
                method,
                target_path,
                body_sha256 if body_sha256 is not None else _EMPTY_BODY_SHA256,
                attempt_id,
                attempt_no,
                lease_epoch,
                lease_owner_ref,
                send_token,
            )
        )

    def authorize_marketplace_read(
        self,
        tenant_id: str,
        user_id: str,
        workspace_id: str,
        dest: Destination,
        *,
        target_path: str = "/",
    ) -> str:
        return str(
            self.s.authorize_marketplace_read(
                tenant_id,
                user_id,
                workspace_id,
                dest.scheme,
                dest.host,
                dest.port,
                target_path,
            )
        )
