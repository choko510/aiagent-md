"""R12 Backend Tests — Human-Readable Trusted Consent & Session Binding (R12-01),
Stable Operation Identity & Receipts (R12-03), and Unresolved Operation Retention,
Reconciliation, Capacity Limits, & Concurrency (R12-04) across InMemory and live PG15.
"""

from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core import admin
from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_core.ui_customization_v2 import (
    REFERENCE_EXTENSIONS,
    CapabilityDispatcherV2,
    InMemoryUiCustomizationV2Store,
    PostgresUiCustomizationV2Store,
    ProductionChatService,
    UiCustomizationV2Error,
    build_confirmation_preview,
    canonical_sha256,
)
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes
from conftest import PgEnv
from fastapi.testclient import TestClient


class _StubContextService:
    def __init__(self) -> None:
        self.compact_calls: list[dict[str, Any]] = []

    def read_usage(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope, payload
        return {"usedTokens": 1200, "maxTokens": 128000, "utilizationPct": 0.94}

    def compact(self, scope: Scope, payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        self.compact_calls.append({"scope": scope, "payload": dict(payload), "idempotencyKey": idempotency_key})
        return {
            "compacted": True,
            "channelId": str(payload.get("channelId") or payload.get("chatId") or "ch-default"),
            "summaryMessageId": f"sum-{len(self.compact_calls)}",
            "messagesSummarized": 12,
        }


class _StubChatService:
    def __init__(self, *, return_bad_output: bool = False, delay_s: float = 0.0) -> None:
        self.sent: list[dict[str, Any]] = []
        self.return_bad_output = return_bad_output
        self.delay_s = delay_s
        self._lock = threading.Lock()
        self.receipts: dict[str, dict[str, Any]] = {}

    def send_message(
        self,
        scope: Scope,
        *,
        text: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        del scope
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        with self._lock:
            msg_id = f"msg-{len(self.sent) + 1}"
            self.sent.append({"text": text, "payload": dict(payload), "idempotencyKey": idempotency_key, "id": msg_id})
            if idempotency_key:
                self.receipts[idempotency_key] = {
                    "found": True,
                    "resourceId": msg_id,
                    "messageId": msg_id,
                    "channelId": str(payload.get("channelId") or payload.get("chatId") or "ch-1"),
                }
        if self.return_bad_output:
            # Simulates downstream side effect committed, but response fails schema validation (forbidden key)
            return {"sent": True, "messageId": msg_id, "api_key": "leaked-internal-field"}
        return {
            "sent": True,
            "messageId": msg_id,
            "channelId": str(payload.get("channelId") or payload.get("chatId") or "ch-1"),
        }

    def lookup_receipt(self, scope: Scope, *, idempotency_key: str) -> dict[str, Any] | None:
        del scope
        with self._lock:
            return copy.deepcopy(self.receipts.get(idempotency_key))


def _activate_pg_ext(store: PostgresUiCustomizationV2Store, scope: Scope, ext_id: str) -> dict[str, Any]:
    manifest = copy.deepcopy(REFERENCE_EXTENSIONS[ext_id])
    rel = store.create_release(
        scope,
        extension_id=ext_id,
        version="1.0.0",
        package_kind="client-ui",
        manifest=manifest,
    )
    store.approve_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        approved_capabilities=list(manifest.get("permissions", [])),
    )
    st = store.get_state(scope)
    store.activate_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        expected_config_revision=int(st["configRevision"]),
    )
    return rel


def _issue_pg_web_session(api_db: Database, *, bearer_token: str) -> tuple[str, str]:
    """Create a real web session via agent.create_web_session and return (raw_cookie, csrf_token)."""
    raw_cookie = secrets.token_urlsafe(32)
    csrf_tok = secrets.token_urlsafe(32)
    token_sha = sha256_bytes(bearer_token.encode("utf-8"))
    s_hash = sha256_bytes(raw_cookie.encode("utf-8"))
    row = api_db.one(
        "SELECT * FROM agent.create_web_session(%s, %s, %s, %s, %s)",
        (token_sha, uuid7(), s_hash, csrf_tok, 3600),
    )
    assert row is not None
    return raw_cookie, csrf_tok


def _revoke_pg_web_session(api_db: Database, raw_cookie: str) -> None:
    s_hash = sha256_bytes(raw_cookie.encode("utf-8"))
    api_db.one("SELECT agent.revoke_web_session(%s)", (s_hash,))


def _seed_pg_channel(owner_db: Database, scope: Scope) -> str:
    space_id = uuid7()
    channel_id = uuid7()
    with owner_db.tx() as c:
        c.execute(
            "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name)"
            " VALUES (%s, %s, %s, %s, 'personal', 'Personal')",
            (space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
        )
        c.execute(
            "INSERT INTO agent.ui_channels"
            " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
            " VALUES (%s, %s, %s, %s, %s, 'main', 'General', true)",
            (channel_id, space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
        )
    return channel_id


def _assert_preview_shape(preview: dict[str, Any], *, ext_id: str, cap_id: str, payload_sha: str) -> None:
    required_keys = {
        "actionTitle",
        "summary",
        "target",
        "destination",
        "sideEffects",
        "riskLevel",
        "structuredFields",
        "capabilityId",
        "extensionId",
        "payloadSha256",
    }
    assert required_keys.issubset(preview.keys())
    assert isinstance(preview["actionTitle"], str) and len(preview["actionTitle"].strip()) >= 5
    assert isinstance(preview["summary"], str) and len(preview["summary"].strip()) >= 10
    assert preview["summary"].strip() != payload_sha
    assert isinstance(preview["target"], str) and preview["target"].strip()
    assert isinstance(preview["destination"], str) and preview["destination"].strip()
    assert isinstance(preview["sideEffects"], list) and len(preview["sideEffects"]) >= 1
    assert all(isinstance(s, str) and s.strip() for s in preview["sideEffects"])
    assert preview["riskLevel"] in ("high", "medium", "low")
    assert isinstance(preview["structuredFields"], list) and len(preview["structuredFields"]) >= 2
    for field in preview["structuredFields"]:
        assert isinstance(field, dict)
        assert isinstance(field.get("label"), str) and field["label"].strip()
        assert isinstance(field.get("value"), str) and field["value"].strip()
    assert preview["capabilityId"] == cap_id
    assert preview["extensionId"] == ext_id
    assert preview["payloadSha256"] == payload_sha


def test_r12_01_human_readable_confirmation_preview_and_session_binding_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """R12-01 on live PG15:
    - Human-readable confirmationPreview for context.compact.run, chat.messages.send, and generic fallback.
    - Secret redaction in confirmationPreview.
    - Auth session binding: logout/re-login with new session cookie rejects old challenge & token
      with 409 CONFIRMATION_SESSION_MISMATCH, and raw cookie/token is never persisted.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = pg.db("api", max_size=4)
    ctx_svc = _StubContextService()
    chat_svc = _StubChatService()
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_cm = _activate_pg_ext(pg_store, scope, "ext.context-meter")
        rel_qp = _activate_pg_ext(pg_store, scope, "ext.quick-prompts")
        st = pg_store.get_state(scope)
        epoch = int(st["revocationEpoch"])

        app = create_app(api_db)
        app.state.ui_customization_v2_store = pg_store
        app.state.ui_v2_capability_services = {"context_service": ctx_svc, "chat_service": chat_svc}

        cookie_1, csrf_1 = _issue_pg_web_session(api_db, bearer_token=tenant["token"])
        cookie_2, csrf_2 = _issue_pg_web_session(api_db, bearer_token=tenant["token"])

        with TestClient(app) as client:
            # 1. context.compact.run human-readable confirmationPreview in challenge + confirm response
            compact_payload = {"channelId": "ch-alpha", "targetRatio": 0.4}
            compact_sha = canonical_sha256(compact_payload)
            r_chal_cm = client.post(
                "/v1/ui/v2/capabilities/execute",
                cookies={"aiagent_session": cookie_1},
                headers={"x-csrf-token": csrf_1, "Idempotency-Key": "op-cm-preview-1"},
                json={
                    "extensionId": "ext.context-meter",
                    "capabilityId": "context.compact.run",
                    "releaseSha256": rel_cm["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": compact_payload,
                },
            )
            assert r_chal_cm.status_code == 409
            chal_cm = r_chal_cm.json()["detail"]["confirmationChallenge"]
            assert chal_cm["operationId"] == "op-cm-preview-1"
            preview_cm = chal_cm["confirmationPreview"]
            _assert_preview_shape(
                preview_cm,
                ext_id="ext.context-meter",
                cap_id="context.compact.run",
                payload_sha=compact_sha,
            )
            assert preview_cm["actionTitle"] == "Compact Conversation Context"
            assert preview_cm["riskLevel"] == "medium"
            assert "ch-alpha" in preview_cm["target"]
            assert "40%" in preview_cm["summary"]

            # 2. chat.messages.send human-readable confirmationPreview + secret redaction
            secret_str = "sk-live-secret999999999999"
            chat_payload = {"channelId": "ch-beta", "threadId": "th-9", "text": f"Deploy key {secret_str} now"}
            chat_sha = canonical_sha256(chat_payload)
            r_chal_chat = client.post(
                "/v1/ui/v2/capabilities/execute",
                cookies={"aiagent_session": cookie_1},
                headers={"x-csrf-token": csrf_1, "Idempotency-Key": "op-chat-preview-1"},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": chat_payload,
                },
            )
            assert r_chal_chat.status_code == 409
            chal_chat = r_chal_chat.json()["detail"]["confirmationChallenge"]
            preview_chat = chal_chat["confirmationPreview"]
            _assert_preview_shape(
                preview_chat,
                ext_id="ext.quick-prompts",
                cap_id="chat.messages.send",
                payload_sha=chat_sha,
            )
            assert preview_chat["actionTitle"] == "Send Chat Message"
            assert preview_chat["riskLevel"] == "high"
            assert "ch-beta" in preview_chat["destination"]
            assert "th-9" in preview_chat["destination"]
            assert secret_str not in json.dumps(preview_chat)
            assert "[REDACTED]" in preview_chat["summary"]

            # Generic fallback preview check
            generic_preview = build_confirmation_preview(
                "custom.privileged.action",
                "acme.demo",
                {"target": "workspace-1", "count": 3},
                canonical_sha256({"target": "workspace-1", "count": 3}),
            )
            _assert_preview_shape(
                generic_preview,
                ext_id="acme.demo",
                cap_id="custom.privileged.action",
                payload_sha=canonical_sha256({"target": "workspace-1", "count": 3}),
            )

            # 3. Session binding on confirm: trying to confirm session 1's challenge with session 2 -> 409 CONFIRMATION_SESSION_MISMATCH
            r_wrong_sess_confirm = client.post(
                "/v1/ui/v2/capabilities/confirm",
                cookies={"aiagent_session": cookie_2},
                headers={"x-csrf-token": csrf_2},
                json={
                    "challengeId": chal_cm["challengeId"],
                    "extensionId": chal_cm["extensionId"],
                    "capabilityId": chal_cm["capabilityId"],
                    "artifactSha256": chal_cm["artifactSha256"],
                    "payloadSha256": chal_cm["payloadSha256"],
                    "configRevision": chal_cm["configRevision"],
                    "revocationEpoch": chal_cm["revocationEpoch"],
                },
            )
            assert r_wrong_sess_confirm.status_code == 409
            assert r_wrong_sess_confirm.json()["detail"]["error"] == "CONFIRMATION_SESSION_MISMATCH"

            # Confirm with original session 1 succeeds and returns confirmationPreview
            r_confirm_ok = client.post(
                "/v1/ui/v2/capabilities/confirm",
                cookies={"aiagent_session": cookie_1},
                headers={"x-csrf-token": csrf_1},
                json={
                    "challengeId": chal_cm["challengeId"],
                    "extensionId": chal_cm["extensionId"],
                    "capabilityId": chal_cm["capabilityId"],
                    "artifactSha256": chal_cm["artifactSha256"],
                    "payloadSha256": chal_cm["payloadSha256"],
                    "configRevision": chal_cm["configRevision"],
                    "revocationEpoch": chal_cm["revocationEpoch"],
                },
            )
            assert r_confirm_ok.status_code == 200, r_confirm_ok.text
            confirm_body = r_confirm_ok.json()
            tok_s1 = confirm_body["confirmationToken"]
            assert tok_s1.startswith("v2c_")
            assert confirm_body["confirmationPreview"] == preview_cm
            assert confirm_body["operationId"] == "op-cm-preview-1"

            # Verify raw session cookie is NEVER stored in agent.ui_capability_runtime_guard
            with dbs["owner"].tx() as c:
                rows = c.execute(
                    "SELECT payload_json::text AS txt FROM agent.ui_capability_runtime_guard WHERE tenant_id = %s",
                    (scope.tenant_id,),
                ).fetchall()
                joined = "\n".join(str(r["txt"]) for r in rows)
                assert cookie_1 not in joined
                assert cookie_2 not in joined
                assert tok_s1 not in joined

            # 4. Simulate logout of session 1 -> revoked session rejected with 401
            _revoke_pg_web_session(api_db, cookie_1)
            r_revoked = client.post(
                "/v1/ui/v2/capabilities/execute",
                cookies={"aiagent_session": cookie_1},
                headers={"x-csrf-token": csrf_1, "Idempotency-Key": "op-cm-preview-1"},
                json={
                    "extensionId": "ext.context-meter",
                    "capabilityId": "context.compact.run",
                    "releaseSha256": rel_cm["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": compact_payload,
                    "confirmationToken": tok_s1,
                },
            )
            assert r_revoked.status_code == 401

            # 5. Re-logged in with session 2 -> presenting session 1's confirmationToken MUST fail with 409 CONFIRMATION_SESSION_MISMATCH
            r_relogin_exec = client.post(
                "/v1/ui/v2/capabilities/execute",
                cookies={"aiagent_session": cookie_2},
                headers={"x-csrf-token": csrf_2, "Idempotency-Key": "op-cm-preview-1"},
                json={
                    "extensionId": "ext.context-meter",
                    "capabilityId": "context.compact.run",
                    "releaseSha256": rel_cm["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": compact_payload,
                    "confirmationToken": tok_s1,
                },
            )
            assert r_relogin_exec.status_code == 409
            assert r_relogin_exec.json()["detail"]["error"] == "CONFIRMATION_SESSION_MISMATCH"
            assert len(ctx_svc.compact_calls) == 0
    finally:
        api_db.close()


def test_r12_03_stable_operation_id_reissue_receipt_lookup_and_token_reuse_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """R12-03 on live PG15:
    - Token 1 expires -> reissue Token 2 for SAME operationId/Idempotency-Key -> executes once.
    - Completed operation replay returns stored receipt without needing a fresh confirmation token.
    - Same Idempotency-Key with different payload/capability/releaseDigest -> 409 IDEMPOTENCY_KEY_CONFLICT.
    - Different Idempotency-Key reusing already-consumed confirmationToken -> 409 CONFIRMATION_ALREADY_USED.
    - GET /v1/idempotency/receipts/{key}?operationName=ui.v2.capability and GET /v1/ui/v2/capabilities/receipts/{key}
      return authoritative, secret-free, tenant+user-isolated receipts.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    other_tenant = admin.provision_tenant(pg.owner)
    api_db = pg.db("api", max_size=4)
    chat_svc = _StubChatService()
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_qp = _activate_pg_ext(pg_store, scope, "ext.quick-prompts")
        st = pg_store.get_state(scope)
        epoch = int(st["revocationEpoch"])

        app = create_app(api_db)
        app.state.ui_customization_v2_store = pg_store
        app.state.ui_v2_capability_services = {"chat_service": chat_svc}

        hdr_a = {"Authorization": f"Bearer {tenant['token']}"}
        hdr_other = {"Authorization": f"Bearer {other_tenant['token']}"}
        op_key = f"op-stable-{secrets.token_hex(6)}"
        secret_msg = "SUPER_SECRET_CAPABILITY_TEXT_991122"
        payload = {"channelId": "ch-receipt", "text": f"Hello {secret_msg}"}

        with TestClient(app) as client:
            # 1. Issue challenge 1 & confirm -> token 1
            r1 = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                },
            )
            assert r1.status_code == 409
            chal1 = r1.json()["detail"]["confirmationChallenge"]
            tok1 = client.post(
                "/v1/ui/v2/capabilities/confirm",
                headers=hdr_a,
                json={
                    "challengeId": chal1["challengeId"],
                    "extensionId": chal1["extensionId"],
                    "capabilityId": chal1["capabilityId"],
                    "artifactSha256": chal1["artifactSha256"],
                    "payloadSha256": chal1["payloadSha256"],
                    "configRevision": chal1["configRevision"],
                    "revocationEpoch": chal1["revocationEpoch"],
                },
            ).json()["confirmationToken"]

            # Force token 1 expiry in PG15
            with dbs["owner"].tx() as c:
                c.execute(
                    "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '5 minutes'"
                    " WHERE tenant_id = %s AND starts_with(guard_key, '__confirm_token__')",
                    (scope.tenant_id,),
                )
            r_exp = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                    "confirmationToken": tok1,
                },
            )
            assert r_exp.status_code == 409
            assert r_exp.json()["detail"]["error"] == "CONFIRMATION_EXPIRED"

            # 2. Re-issue challenge 2 & confirm -> token 2 for the SAME Idempotency-Key!
            r2 = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                },
            )
            assert r2.status_code == 409
            chal2 = r2.json()["detail"]["confirmationChallenge"]
            assert chal2["challengeId"] != chal1["challengeId"]
            assert chal2["operationId"] == op_key
            tok2 = client.post(
                "/v1/ui/v2/capabilities/confirm",
                headers=hdr_a,
                json={
                    "challengeId": chal2["challengeId"],
                    "extensionId": chal2["extensionId"],
                    "capabilityId": chal2["capabilityId"],
                    "artifactSha256": chal2["artifactSha256"],
                    "payloadSha256": chal2["payloadSha256"],
                    "configRevision": chal2["configRevision"],
                    "revocationEpoch": chal2["revocationEpoch"],
                },
            ).json()["confirmationToken"]

            # Execute with token 2 bound to op_key -> trying a DIFFERENT op key fails closed with CONFIRMATION_BINDING_MISMATCH
            r_wrong_op = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": "op-different-key"},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                    "confirmationToken": tok2,
                },
            )
            assert r_wrong_op.status_code == 409
            assert r_wrong_op.json()["detail"]["error"] == "CONFIRMATION_BINDING_MISMATCH"

            # Execute with matching op_key -> 200 OK once
            r_exec = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                    "confirmationToken": tok2,
                },
            )
            assert r_exec.status_code == 200, r_exec.text
            exec_body = r_exec.json()
            assert exec_body["operationId"] == op_key
            assert exec_body["result"]["messageId"] == "msg-1"
            assert len(chat_svc.sent) == 1

            # 3. Completed operation replay with SAME Idempotency-Key & NO confirmationToken -> returns stored receipt cleanly!
            r_replay_ok = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                },
            )
            assert r_replay_ok.status_code == 200
            assert r_replay_ok.json() == exec_body
            assert len(chat_svc.sent) == 1

            # 4. Same Idempotency-Key with different payload -> 409 IDEMPOTENCY_KEY_CONFLICT
            r_conflict = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": op_key},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": {"channelId": "ch-receipt", "text": "Different text"},
                },
            )
            assert r_conflict.status_code == 409
            assert r_conflict.json()["detail"]["error"] == "IDEMPOTENCY_KEY_CONFLICT"

            # 5. Different Idempotency-Key reusing already-consumed token 2 -> 409 CONFIRMATION_ALREADY_USED
            r_tok_reuse = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers={**hdr_a, "Idempotency-Key": "op-brand-new-key"},
                json={
                    "extensionId": "ext.quick-prompts",
                    "capabilityId": "chat.messages.send",
                    "releaseSha256": rel_qp["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                    "confirmationToken": tok2,
                },
            )
            assert r_tok_reuse.status_code == 409
            assert r_tok_reuse.json()["detail"]["error"] == "CONFIRMATION_ALREADY_USED"

            # 6. Receipt lookup via #168 endpoint GET /v1/idempotency/receipts/{key}?operationName=ui.v2.capability
            r_rec = client.get(
                f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.quick-prompts",
                headers=hdr_a,
            )
            assert r_rec.status_code == 200, r_rec.text
            rec_json = r_rec.json()
            assert rec_json["status"] == "COMMITTED"
            assert rec_json["operationName"] == "ui.v2.capability"
            assert rec_json["resourceId"] == "msg-1"
            assert rec_json["httpStatus"] == 200
            assert rec_json["completedAt"] is not None
            assert rec_json["reconciliationStatus"] == "NONE"
            assert secret_msg not in r_rec.text
            assert tok2 not in r_rec.text

            # Cross-tenant isolation on #168 receipt endpoint
            r_rec_other = client.get(
                f"/v1/idempotency/receipts/{op_key}?operationName=ui.v2.capability&extensionId=ext.quick-prompts",
                headers=hdr_other,
            )
            assert r_rec_other.status_code == 200
            assert r_rec_other.json()["status"] == "NOT_FOUND"

            # 7. Read-only receipt endpoint GET /v1/ui/v2/capabilities/receipts/{key}
            r_v2_rec = client.get(
                f"/v1/ui/v2/capabilities/receipts/{op_key}?extensionId=ext.quick-prompts", headers=hdr_a
            )
            assert r_v2_rec.status_code == 200
            v2_rec = r_v2_rec.json()
            assert v2_rec["status"] == "COMMITTED"
            assert v2_rec["extensionId"] == "ext.quick-prompts"
            assert v2_rec["capabilityId"] == "chat.messages.send"
            assert v2_rec["resourceId"] == "msg-1"
            assert secret_msg not in r_v2_rec.text
    finally:
        api_db.close()


def test_r12_04_unresolved_retention_response_validation_reconciliation_gc_and_concurrency_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """R12-04 on live PG15:
    1. IN_PROGRESS & OUTCOME_UNKNOWN are NEVER deleted/overwritten/re-executed when expires_at <= now().
    2. Downstream side-effect commit + response schema validation failure -> OUTCOME_UNKNOWN
       (failureStage='RESPONSE_VALIDATION', downstreamCommitted=True) -> reconciled to COMPLETED.
    3. Crash recovery: IN_PROGRESS reconciled against real PG agent.ui_messages -> COMPLETED,
       and absent downstream side effect -> RECONCILED_NOT_EXECUTED.
    4. Safe GC evicts ONLY expired COMPLETED records, NEVER IN_PROGRESS/OUTCOME_UNKNOWN.
    5. Capacity limit: 429 UNRESOLVED_OPERATIONS_LIMIT enforced and relieved upon reconciliation.
    6. Multi-worker ThreadPoolExecutor concurrency on live PG15.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    channel_id = _seed_pg_channel(dbs["owner"], scope)
    db1 = pg.db("api", max_size=6)
    db2 = pg.db("api", max_size=6)
    try:
        store1 = PostgresUiCustomizationV2Store(db1, max_unresolved_operations=2)
        store2 = PostgresUiCustomizationV2Store(db2, max_unresolved_operations=2)
        rel_qp = _activate_pg_ext(store1, scope, "ext.quick-prompts")
        st = store1.get_state(scope)
        epoch = int(st["revocationEpoch"])
        qp_sha = str(rel_qp["artifactSha256"])

        def _mint_token(disp: CapabilityDispatcherV2, payload: dict[str, Any], op_id: str) -> str:
            with pytest.raises(UiCustomizationV2Error) as exc:
                disp.execute(
                    scope,
                    extension_id="ext.quick-prompts",
                    capability_id="chat.messages.send",
                    release_sha256=qp_sha,
                    revocation_epoch=epoch,
                    payload=payload,
                    idempotency_key=op_id,
                )
            chal = exc.value.detail["confirmationChallenge"]
            return str(
                disp.confirm_challenge(
                    scope,
                    challenge_id=chal["challengeId"],
                    extension_id=chal["extensionId"],
                    capability_id=chal["capabilityId"],
                    artifact_sha256=chal["artifactSha256"],
                    payload_sha256=chal["payloadSha256"],
                    config_revision=int(chal["configRevision"]),
                    revocation_epoch=int(chal["revocationEpoch"]),
                )["confirmationToken"]
            )

        # --- 1. Downstream commit + response validation failure -> OUTCOME_UNKNOWN (NEVER released!) ---
        bad_chat = _StubChatService(return_bad_output=True)
        disp_bad = CapabilityDispatcherV2(store1, chat_service=bad_chat)
        p_val = {"channelId": channel_id, "text": "Post-commit validation failure test"}
        op_val = f"op-resp-val-{secrets.token_hex(4)}"
        tok_val = _mint_token(disp_bad, p_val, op_val)
        with pytest.raises(UiCustomizationV2Error) as exc_val:
            disp_bad.execute(
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload=p_val,
                confirmation_token=tok_val,
                idempotency_key=op_val,
            )
        assert exc_val.value.http_status == 502
        assert exc_val.value.code == "IDEMPOTENCY_OUTCOME_UNKNOWN"
        assert exc_val.value.detail["failureStage"] == "RESPONSE_VALIDATION"
        assert exc_val.value.detail["downstreamCommitted"] is True
        assert len(bad_chat.sent) == 1

        # Backdate expires_at to 7 days in the past on PG15 -> MUST NOT expire, delete, or re-execute!
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '7 days'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"ext.quick-prompts:{op_val}"),
            )
        gc_res = store1.gc_idempotency_guards(scope)
        assert gc_res["retainedUnresolved"] == 1

        with pytest.raises(UiCustomizationV2Error) as exc_retry_val:
            disp_bad.execute(
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload=p_val,
                idempotency_key=op_val,
            )
        assert exc_retry_val.value.code == "IDEMPOTENCY_OUTCOME_UNKNOWN"
        assert len(bad_chat.sent) == 1  # ZERO re-execution!

        rec_before = disp_bad.get_operation_receipt(scope, operation_key=op_val, extension_id="ext.quick-prompts")
        assert rec_before["status"] == "OUTCOME_UNKNOWN"
        assert rec_before["failureStage"] == "RESPONSE_VALIDATION"
        assert rec_before["downstreamCommitted"] is True

        # --- 2. Simulate worker crash leaving IN_PROGRESS + backdated expires_at ---
        op_crash = f"op-crash-{secrets.token_hex(4)}"
        p_crash = {"channelId": channel_id, "text": "Crash recovery message"}
        p_crash_sha = canonical_sha256(p_crash)
        status_claim, _ = store1.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_crash,
            capability_id="chat.messages.send",
            payload_sha256=p_crash_sha,
            artifact_sha256=qp_sha,
        )
        assert status_claim == "CLAIMED"
        # Backdate IN_PROGRESS expires_at to 30 days ago -> MUST still block re-execution and survive GC!
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '30 days'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"ext.quick-prompts:{op_crash}"),
            )
        gc_res2 = store1.gc_idempotency_guards(scope)
        assert gc_res2["retainedUnresolved"] == 2

        # --- 3. Capacity limit (max_unresolved_operations=2): 3rd new operation MUST fail with 429 UNRESOLVED_OPERATIONS_LIMIT ---
        op_cap = f"op-cap-{secrets.token_hex(4)}"
        with pytest.raises(UiCustomizationV2Error) as exc_cap:
            store1.acquire_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_cap,
                capability_id="chat.messages.send",
                payload_sha256=p_crash_sha,
                artifact_sha256=qp_sha,
            )
        assert exc_cap.value.http_status == 429
        assert exc_cap.value.code == "UNRESOLVED_OPERATIONS_LIMIT"

        # --- 4. Reconcile op_val (OUTCOME_UNKNOWN -> COMPLETED) & op_crash against real PG agent.ui_messages ---
        reconciled_val = disp_bad.reconcile_unresolved_operation(
            scope, extension_id="ext.quick-prompts", idempotency_key=op_val
        )
        assert reconciled_val["status"] == "COMMITTED"
        assert reconciled_val["reconciliationStatus"] == "RECONCILED_COMMITTED"
        assert reconciled_val["resourceId"] == "msg-1"

        # Now insert the real downstream row in agent.ui_messages (as if worker committed before crashing)
        prod_chat = ProductionChatService(lambda: db1)
        prod_res = prod_chat.send_message(
            scope, text="Crash recovery message", payload=p_crash, idempotency_key=op_crash
        )
        disp_pg = CapabilityDispatcherV2(store2)  # No service hook -> reconciles directly from PG agent.ui_messages!
        reconciled_crash = disp_pg.reconcile_unresolved_operation(
            scope, extension_id="ext.quick-prompts", idempotency_key=op_crash
        )
        assert reconciled_crash["status"] == "COMMITTED"
        assert reconciled_crash["reconciliationStatus"] == "RECONCILED_COMMITTED"
        assert reconciled_crash["resourceId"] == prod_res["messageId"]

        # --- 5. Reconcile an unresolved op proven NOT executed -> RECONCILED_NOT_EXECUTED ---
        op_absent = f"op-absent-{secrets.token_hex(4)}"
        store1.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_absent,
            capability_id="chat.messages.send",
            payload_sha256=p_crash_sha,
            artifact_sha256=qp_sha,
        )
        # HF-02: Absence alone (even with mark_not_executed_if_absent=True) keeps IN_PROGRESS unresolved
        rec_early = disp_pg.reconcile_unresolved_operation(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_absent,
            mark_not_executed_if_absent=True,
        )
        assert rec_early["status"] == "IN_PROGRESS"
        assert rec_early["reconciliationStatus"] == "STILL_UNRESOLVED"
        assert rec_early["nonExecutionProofRequired"] is True
        assert rec_early["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

        # Even after 60s elapsed, absence without authoritative proof STILL stays unresolved
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET updated_at = now() - interval '60 seconds'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"ext.quick-prompts:{op_absent}"),
            )
        rec_aged = disp_pg.reconcile_unresolved_operation(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_absent,
            mark_not_executed_if_absent=True,
        )
        assert rec_aged["status"] == "IN_PROGRESS"
        assert rec_aged["reconciliationStatus"] == "STILL_UNRESOLVED"
        assert rec_aged["nonExecutionProofRequired"] is True
        assert rec_aged["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

        # Authoritative non-execution proof transitions to RECONCILED_NOT_EXECUTED
        rec_absent = store1.reconcile_idempotency_record(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_absent,
            outcome="RECONCILED_NOT_EXECUTED",
            proven_not_executed=True,
            non_execution_proof={"source": "authoritative_verifier", "fenced": True},
        )
        assert rec_absent["status"] == "RECONCILED_NOT_EXECUTED"
        assert rec_absent["reconciliationStatus"] == "RECONCILED_NOT_EXECUTED"

        # Expired COMPLETED record IS evicted by GC while active unresolved ops are retained
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '1 hour'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"ext.quick-prompts:{op_val}"),
            )
        gc_after = store1.gc_idempotency_guards(scope)
        assert gc_after["deleted"] >= 1
        assert gc_after["retainedUnresolved"] == 0

        # --- 6. Multi-worker ThreadPoolExecutor concurrency on live PG15 ---
        conc_chat = _StubChatService(delay_s=0.05)
        disp_w1 = CapabilityDispatcherV2(store1, chat_service=conc_chat)
        disp_w2 = CapabilityDispatcherV2(store2, chat_service=conc_chat)
        p_conc = {"channelId": channel_id, "text": "Concurrent PG15 R12 test"}
        op_conc = f"op-conc-{secrets.token_hex(4)}"
        tok_w1 = _mint_token(disp_w1, p_conc, op_conc)
        tok_w2 = _mint_token(disp_w2, p_conc, op_conc)
        barrier = threading.Barrier(2)

        def _worker(disp: CapabilityDispatcherV2, tok: str) -> str:
            barrier.wait(timeout=5.0)
            try:
                res = disp.execute(
                    scope,
                    extension_id="ext.quick-prompts",
                    capability_id="chat.messages.send",
                    release_sha256=qp_sha,
                    revocation_epoch=epoch,
                    payload=p_conc,
                    confirmation_token=tok,
                    idempotency_key=op_conc,
                )
                return f"OK:{res['result']['messageId']}"
            except UiCustomizationV2Error as exc:
                return f"ERR:{exc.http_status}:{exc.code}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_worker, disp_w1, tok_w1)
            f2 = pool.submit(_worker, disp_w2, tok_w2)
            outcomes = sorted([f1.result(timeout=10.0), f2.result(timeout=10.0)])

        assert len(conc_chat.sent) == 1
        assert outcomes[0] == "ERR:409:IDEMPOTENCY_IN_PROGRESS" or outcomes[0].startswith("OK:msg-1")
        assert outcomes[1] == "OK:msg-1"

        # --- 7. Verify HTTP receipt + reconcile endpoints on live PG15 ---
        app = create_app(db1)
        app.state.ui_customization_v2_store = store1
        app.state.ui_v2_capability_services = {"chat_service": conc_chat}
        hdr_a = {"Authorization": f"Bearer {tenant['token']}"}
        with TestClient(app) as client:
            r_r = client.get(
                f"/v1/idempotency/receipts/{op_conc}?operationName=ui.v2.capability&extensionId=ext.quick-prompts",
                headers=hdr_a,
            )
            assert r_r.status_code == 200
            assert r_r.json()["status"] == "COMMITTED"

            # Create an IN_PROGRESS op and reconcile via POST /v1/ui/v2/capabilities/reconcile
            op_http_rec = f"op-http-rec-{secrets.token_hex(4)}"
            store1.acquire_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_http_rec,
                capability_id="chat.messages.send",
                payload_sha256=p_crash_sha,
                artifact_sha256=qp_sha,
            )
            r_inprog = client.get(
                f"/v1/idempotency/receipts/{op_http_rec}?operationName=ui.v2.capability&extensionId=ext.quick-prompts",
                headers=hdr_a,
            )
            assert r_inprog.status_code == 200
            assert r_inprog.json()["status"] == "IN_PROGRESS"

            # HF-02: Absence alone via HTTP reconcile keeps IN_PROGRESS unresolved even with markNotExecutedIfAbsent=True
            r_reconcile_early = client.post(
                "/v1/ui/v2/capabilities/reconcile",
                headers=hdr_a,
                json={
                    "extensionId": "ext.quick-prompts",
                    "operationId": op_http_rec,
                    "markNotExecutedIfAbsent": True,
                },
            )
            assert r_reconcile_early.status_code == 200
            assert r_reconcile_early.json()["status"] == "IN_PROGRESS"
            assert r_reconcile_early.json()["reconciliationStatus"] == "STILL_UNRESOLVED"
            assert r_reconcile_early.json()["nonExecutionProofRequired"] is True
            assert r_reconcile_early.json()["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

            with dbs["owner"].tx() as c:
                c.execute(
                    "UPDATE agent.ui_capability_runtime_guard SET updated_at = now() - interval '60 seconds'"
                    " WHERE tenant_id = %s AND guard_key = %s",
                    (scope.tenant_id, f"ext.quick-prompts:{op_http_rec}"),
                )
            r_reconcile = client.post(
                "/v1/ui/v2/capabilities/reconcile",
                headers=hdr_a,
                json={
                    "extensionId": "ext.quick-prompts",
                    "operationId": op_http_rec,
                    "markNotExecutedIfAbsent": True,
                },
            )
            assert r_reconcile.status_code == 200
            assert r_reconcile.json()["status"] == "IN_PROGRESS"
            assert r_reconcile.json()["reconciliationStatus"] == "STILL_UNRESOLVED"
            assert r_reconcile.json()["nonExecutionProofRequired"] is True
            assert r_reconcile.json()["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"
    finally:
        db1.close()
        db2.close()


def test_r12_04_in_memory_unresolved_retention_gc_and_capacity_limit() -> None:
    """Verify InMemoryUiCustomizationV2Store matches PG15 unresolved retention, GC, and capacity limits."""
    scope = Scope(uuid7(), uuid7(), uuid7())
    store = InMemoryUiCustomizationV2Store(max_unresolved_operations=1)
    chat_svc = _StubChatService()
    disp = CapabilityDispatcherV2(store, chat_service=chat_svc)
    manifest = copy.deepcopy(REFERENCE_EXTENSIONS["ext.quick-prompts"])
    rel = store.create_release(
        scope, extension_id="ext.quick-prompts", version="1.0.0", package_kind="client-ui", manifest=manifest
    )
    store.approve_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        approved_capabilities=list(manifest.get("permissions", [])),
    )
    st = store.get_state(scope)
    store.activate_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        expected_config_revision=int(st["configRevision"]),
    )

    p_sha = canonical_sha256({"text": "hello"})
    art_sha = str(rel["artifactSha256"])
    store.acquire_idempotency(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="mem-op-1",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
    )
    # Force past timestamp in memory -> MUST NOT be evicted by GC or overwritten by acquire_idempotency
    ws = store._ws(scope)
    rec, _ = ws.idempotency_guards["ext.quick-prompts:mem-op-1"]
    ws.idempotency_guards["ext.quick-prompts:mem-op-1"] = (rec, time.time() - 3600.0)
    gc_out = store.gc_idempotency_guards(scope)
    assert gc_out["retainedUnresolved"] == 1
    assert "ext.quick-prompts:mem-op-1" in ws.idempotency_guards

    with pytest.raises(UiCustomizationV2Error) as exc_lim:
        store.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key="mem-op-2",
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
    assert exc_lim.value.http_status == 429
    assert exc_lim.value.code == "UNRESOLVED_OPERATIONS_LIMIT"

    rec_mem_early = disp.reconcile_unresolved_operation(
        scope, extension_id="ext.quick-prompts", idempotency_key="mem-op-1", mark_not_executed_if_absent=True
    )
    assert rec_mem_early["status"] == "IN_PROGRESS"
    assert rec_mem_early["reconciliationStatus"] == "STILL_UNRESOLVED"
    assert rec_mem_early["nonExecutionProofRequired"] is True
    assert rec_mem_early["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

    # Even after aging 60s, absence without authoritative proof MUST NOT mark RECONCILED_NOT_EXECUTED
    stale_iso = (datetime.now(UTC) - timedelta(seconds=60)).isoformat()
    rec_stale, exp_stale = ws.idempotency_guards["ext.quick-prompts:mem-op-1"]
    rec_stale["updatedAt"] = stale_iso
    ws.idempotency_guards["ext.quick-prompts:mem-op-1"] = (rec_stale, exp_stale)

    rec_mem_aged = disp.reconcile_unresolved_operation(
        scope, extension_id="ext.quick-prompts", idempotency_key="mem-op-1", mark_not_executed_if_absent=True
    )
    assert rec_mem_aged["status"] == "IN_PROGRESS"
    assert rec_mem_aged["reconciliationStatus"] == "STILL_UNRESOLVED"
    assert rec_mem_aged["nonExecutionProofRequired"] is True

    # Authoritative proof transitions to RECONCILED_NOT_EXECUTED
    rec_res = store.reconcile_idempotency_record(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="mem-op-1",
        outcome="RECONCILED_NOT_EXECUTED",
        proven_not_executed=True,
        non_execution_proof={"source": "authoritative_verifier", "fenced": True},
    )
    assert rec_res["status"] == "RECONCILED_NOT_EXECUTED"

    # Now mem-op-2 can be claimed cleanly
    claimed, _ = store.acquire_idempotency(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="mem-op-2",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
    )
    assert claimed == "CLAIMED"


def test_r12_p1_1_reconcile_never_overwrites_completed_and_guards_active_in_progress(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P1-1] Regression test (InMemory + live PG15):
    - Calling reconcile_idempotency_record(..., outcome="RECONCILED_NOT_EXECUTED") after a row
      has transitioned to COMPLETED MUST NEVER overwrite COMPLETED (preserves envelope & downstreamCommitted).
    - Active IN_PROGRESS and OUTCOME_UNKNOWN rows cannot be marked RECONCILED_NOT_EXECUTED
      without authoritative non-execution proof (409 NON_EXECUTION_PROOF_REQUIRED).
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    p_sha = canonical_sha256({"text": "hello"})
    art_sha = canonical_sha256({"artifact": "v1"})
    envelope = {
        "ok": True,
        "capabilityId": "chat.messages.send",
        "extensionId": "ext.quick-prompts",
        "operationId": "op-term-1",
        "result": {"sent": True, "messageId": "msg-committed-1", "channelId": "ch-1"},
    }

    # --- InMemory check ---
    mem_store = InMemoryUiCustomizationV2Store()
    mem_store.acquire_idempotency(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="op-term-1",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
    )
    # HF-02: IN_PROGRESS cannot be marked not-executed without authoritative non-execution proof
    with pytest.raises(UiCustomizationV2Error) as exc_mem_inprog:
        mem_store.reconcile_idempotency_record(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key="op-term-1",
            outcome="RECONCILED_NOT_EXECUTED",
        )
    assert exc_mem_inprog.value.http_status == 409
    assert exc_mem_inprog.value.code == "NON_EXECUTION_PROOF_REQUIRED"

    # Transition to COMPLETED, then attempt late RECONCILED_NOT_EXECUTED
    mem_store.complete_idempotency(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="op-term-1",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
        envelope=envelope,
    )
    mem_after = mem_store.reconcile_idempotency_record(
        scope,
        extension_id="ext.quick-prompts",
        idempotency_key="op-term-1",
        outcome="RECONCILED_NOT_EXECUTED",
    )
    assert mem_after["status"] == "COMMITTED"
    assert mem_after["resourceId"] == "msg-committed-1"
    assert mem_after["result"] == envelope["result"]
    mem_stored = mem_store.get_idempotency_record(scope, extension_id="ext.quick-prompts", idempotency_key="op-term-1")
    assert mem_stored is not None
    assert mem_stored["state"] == "COMPLETED"
    assert mem_stored["envelope"] == envelope

    # --- Live PG15 check ---
    api_db = pg.db("api", max_size=4)
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        op_pg = f"op-term-pg-{secrets.token_hex(4)}"
        pg_env = {**envelope, "operationId": op_pg}
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_pg,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        with pytest.raises(UiCustomizationV2Error) as exc_pg_inprog:
            pg_store.reconcile_idempotency_record(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_pg,
                outcome="RECONCILED_NOT_EXECUTED",
            )
        assert exc_pg_inprog.value.http_status == 409
        assert exc_pg_inprog.value.code == "NON_EXECUTION_PROOF_REQUIRED"

        pg_store.complete_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_pg,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
            envelope=pg_env,
        )
        pg_after = pg_store.reconcile_idempotency_record(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_pg,
            outcome="RECONCILED_NOT_EXECUTED",
        )
        assert pg_after["status"] == "COMMITTED"
        assert pg_after["resourceId"] == "msg-committed-1"
        assert pg_after["result"] == pg_env["result"]
        pg_stored = pg_store.get_idempotency_record(scope, extension_id="ext.quick-prompts", idempotency_key=op_pg)
        assert pg_stored is not None
        assert pg_stored["state"] == "COMPLETED"
        assert pg_stored["envelope"] == pg_env

        # HF-02: OUTCOME_UNKNOWN requires proven_not_executed=True before transitioning to RECONCILED_NOT_EXECUTED
        op_unk = f"op-unk-pg-{secrets.token_hex(4)}"
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_unk,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        pg_store.mark_idempotency_outcome_unknown(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_unk,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
            error_detail="timeout",
            failure_stage="DOWNSTREAM_EXECUTION",
            downstream_committed=False,
        )
        with pytest.raises(UiCustomizationV2Error) as exc_unk_proof:
            pg_store.reconcile_idempotency_record(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_unk,
                outcome="RECONCILED_NOT_EXECUTED",
            )
        assert exc_unk_proof.value.http_status == 409
        assert exc_unk_proof.value.code == "NON_EXECUTION_PROOF_REQUIRED"

        with pytest.raises(UiCustomizationV2Error) as exc_unk_no_payload:
            pg_store.reconcile_idempotency_record(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_unk,
                outcome="RECONCILED_NOT_EXECUTED",
                proven_not_executed=True,
                non_execution_proof=None,
            )
        assert exc_unk_no_payload.value.http_status == 409
        assert exc_unk_no_payload.value.code == "NON_EXECUTION_PROOF_REQUIRED"

        unk_rec = pg_store.reconcile_idempotency_record(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_unk,
            outcome="RECONCILED_NOT_EXECUTED",
            proven_not_executed=True,
            non_execution_proof={"source": "downstream_ledger", "authoritative": True},
        )
        assert unk_rec["status"] == "RECONCILED_NOT_EXECUTED"
    finally:
        api_db.close()


def test_r12_p1_2_pg15_concurrent_unresolved_operations_limit_atomic(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P1-2] Multi-threaded PG15 concurrency regression test:
    Launch 6 concurrent workers with distinct operationIds against a workspace with
    max_unresolved_operations=2; strictly at most 2 succeed and the rest fail with
    429 UNRESOLVED_OPERATIONS_LIMIT.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = pg.db("api", max_size=8)
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db, max_unresolved_operations=2)
        p_sha = canonical_sha256({"text": "concurrency-cap"})
        art_sha = canonical_sha256({"artifact": "v1"})
        n_workers = 6
        barrier = threading.Barrier(n_workers)

        def _claim(idx: int) -> str:
            op_id = f"op-conc-cap-{idx}-{secrets.token_hex(4)}"
            barrier.wait(timeout=5.0)
            try:
                status, _ = pg_store.acquire_idempotency(
                    scope,
                    extension_id="ext.quick-prompts",
                    idempotency_key=op_id,
                    capability_id="chat.messages.send",
                    payload_sha256=p_sha,
                    artifact_sha256=art_sha,
                )
                return f"OK:{status}"
            except UiCustomizationV2Error as exc:
                return f"ERR:{exc.http_status}:{exc.code}"

        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = [pool.submit(_claim, i) for i in range(n_workers)]
            results = [f.result(timeout=15.0) for f in futs]

        succeeded = [r for r in results if r == "OK:CLAIMED"]
        limited = [r for r in results if r == "ERR:429:UNRESOLVED_OPERATIONS_LIMIT"]
        assert len(succeeded) == 2, f"Expected exactly 2 claims, got {results}"
        assert len(limited) == n_workers - 2, f"Expected {n_workers - 2} 429s, got {results}"

        gc_out = pg_store.gc_idempotency_guards(scope)
        assert gc_out["retainedUnresolved"] == 2
    finally:
        api_db.close()


def test_r12_p2_1_operation_id_max_length_422_and_zero_unresolved_rows_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P2-1] Regression test:
    121-char and 140-char Idempotency-Key / operationId return HTTP 422 INVALID_OPERATION_ID
    up front and leave 0 unresolved guard rows in PG15.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = pg.db("api", max_size=4)
    chat_svc = _StubChatService()
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_qp = _activate_pg_ext(pg_store, scope, "ext.quick-prompts")
        st = pg_store.get_state(scope)
        epoch = int(st["revocationEpoch"])

        app = create_app(api_db)
        app.state.ui_customization_v2_store = pg_store
        app.state.ui_v2_capability_services = {"chat_service": chat_svc}
        hdr = {"Authorization": f"Bearer {tenant['token']}"}

        with TestClient(app) as client:
            for bad_len in (121, 140):
                bad_key = "k" * bad_len
                r_exec = client.post(
                    "/v1/ui/v2/capabilities/execute",
                    headers={**hdr, "Idempotency-Key": bad_key},
                    json={
                        "extensionId": "ext.quick-prompts",
                        "capabilityId": "chat.messages.send",
                        "releaseSha256": rel_qp["artifactSha256"],
                        "revocationEpoch": epoch,
                        "payload": {"channelId": "ch-1", "text": "hello"},
                    },
                )
                assert r_exec.status_code == 422
                assert r_exec.json()["detail"]["error"] == "INVALID_OPERATION_ID"

                r_confirm = client.post(
                    "/v1/ui/v2/capabilities/confirm",
                    headers=hdr,
                    json={
                        "challengeId": uuid7(),
                        "extensionId": "ext.quick-prompts",
                        "capabilityId": "chat.messages.send",
                        "artifactSha256": rel_qp["artifactSha256"],
                        "payloadSha256": canonical_sha256({"text": "hello"}),
                        "configRevision": int(st["configRevision"]),
                        "revocationEpoch": epoch,
                        "operationId": bad_key,
                    },
                )
                assert r_confirm.status_code == 422
                assert r_confirm.json()["detail"]["error"] == "INVALID_OPERATION_ID"

                r_receipt = client.get(f"/v1/ui/v2/capabilities/receipts/{bad_key}", headers=hdr)
                assert r_receipt.status_code == 422
                assert r_receipt.json()["detail"]["error"] == "INVALID_OPERATION_ID"

                r_reconcile = client.post(
                    "/v1/ui/v2/capabilities/reconcile",
                    headers=hdr,
                    json={"extensionId": "ext.quick-prompts", "operationId": bad_key},
                )
                assert r_reconcile.status_code == 422
                assert r_reconcile.json()["detail"]["error"] == "INVALID_OPERATION_ID"

        gc_out = pg_store.gc_idempotency_guards(scope)
        assert gc_out["retainedUnresolved"] == 0
        assert len(chat_svc.sent) == 0
    finally:
        api_db.close()


def test_r12_p3_2_in_memory_lookup_operation_receipt_returns_latest_updated_at() -> None:
    """[P3-2] When extension_id is omitted, InMemory lookup_operation_receipt returns the latest updatedAt."""
    scope = Scope(uuid7(), uuid7(), uuid7())
    store = InMemoryUiCustomizationV2Store()
    p_sha = canonical_sha256({"text": "x"})
    art_sha = canonical_sha256({"a": 1})

    store.acquire_idempotency(
        scope,
        extension_id="ext.older",
        idempotency_key="shared-op",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
    )
    assert store.complete_idempotency(
        scope,
        extension_id="ext.older",
        idempotency_key="shared-op",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
        envelope={"result": {"messageId": "msg-older"}},
    )
    ws = store._ws(scope)
    old_rec, old_exp = ws.idempotency_guards["ext.older:shared-op"]
    old_rec["updatedAt"] = "2026-01-01T00:00:00+00:00"
    ws.idempotency_guards["ext.older:shared-op"] = (old_rec, old_exp)

    store.acquire_idempotency(
        scope,
        extension_id="ext.newer",
        idempotency_key="shared-op",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
    )
    assert store.complete_idempotency(
        scope,
        extension_id="ext.newer",
        idempotency_key="shared-op",
        capability_id="chat.messages.send",
        payload_sha256=p_sha,
        artifact_sha256=art_sha,
        envelope={"result": {"messageId": "msg-newer"}},
    )
    new_rec, new_exp = ws.idempotency_guards["ext.newer:shared-op"]
    new_rec["updatedAt"] = "2026-06-01T00:00:00+00:00"
    ws.idempotency_guards["ext.newer:shared-op"] = (new_rec, new_exp)

    # P1-02: Omitting extension_id is abolished and raises 400 EXTENSION_ID_REQUIRED
    with pytest.raises(UiCustomizationV2Error) as exc_missing:
        store.lookup_operation_receipt(scope, operation_key="shared-op")
    assert exc_missing.value.http_status == 400
    assert exc_missing.value.code == "EXTENSION_ID_REQUIRED"

    receipt_old = store.lookup_operation_receipt(scope, operation_key="shared-op", extension_id="ext.older")
    assert receipt_old["status"] == "COMMITTED"
    assert receipt_old["extensionId"] == "ext.older"
    assert receipt_old["resourceId"] == "msg-older"
    assert receipt_old["outcomeClassification"] == "COMMITTED_SUCCESS"

    receipt_new = store.lookup_operation_receipt(scope, operation_key="shared-op", extension_id="ext.newer")
    assert receipt_new["status"] == "COMMITTED"
    assert receipt_new["extensionId"] == "ext.newer"
    assert receipt_new["resourceId"] == "msg-newer"
    assert receipt_new["outcomeClassification"] == "COMMITTED_SUCCESS"


# ---------------------------------------------------------------------------
# HF-02: Authoritative Reconciliation Safety (Live PG15 Verification)
# ---------------------------------------------------------------------------


def _mint_confirm_token(
    disp: CapabilityDispatcherV2,
    scope: Scope,
    *,
    extension_id: str,
    capability_id: str,
    release_sha256: str,
    revocation_epoch: int,
    payload: dict[str, Any],
    op_id: str,
) -> str:
    with pytest.raises(UiCustomizationV2Error) as exc:
        disp.execute(
            scope,
            extension_id=extension_id,
            capability_id=capability_id,
            release_sha256=release_sha256,
            revocation_epoch=revocation_epoch,
            payload=payload,
            idempotency_key=op_id,
        )
    chal = exc.value.detail["confirmationChallenge"]
    return str(
        disp.confirm_challenge(
            scope,
            challenge_id=chal["challengeId"],
            extension_id=chal["extensionId"],
            capability_id=chal["capabilityId"],
            artifact_sha256=chal["artifactSha256"],
            payload_sha256=chal["payloadSha256"],
            config_revision=int(chal["configRevision"]),
            revocation_epoch=int(chal["revocationEpoch"]),
        )["confirmationToken"]
    )


def test_hf02_long_running_worker_over_30s_concurrent_reconcile_and_commit_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """HF-02 (a) on live PG15:
    Worker running >30s (65s backdated) + concurrent reconcile(markNotExecutedIfAbsent=True):
    worker stays IN_PROGRESS (STILL_UNRESOLVED), then finishes and commits COMPLETED cleanly.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    channel_id = _seed_pg_channel(dbs["owner"], scope)
    db1 = pg.db("api", max_size=4)
    db2 = pg.db("api", max_size=4)
    entered = threading.Event()
    proceed = threading.Event()

    class _GatedChatService:
        def __init__(self) -> None:
            self.sent_count = 0

        def send_message(
            self,
            sc: Scope,
            *,
            text: str,
            payload: dict[str, Any],
            idempotency_key: str | None = None,
        ) -> dict[str, Any]:
            del sc, text
            entered.set()
            assert proceed.wait(timeout=10.0)
            self.sent_count += 1
            return {
                "sent": True,
                "messageId": f"msg-slow-{idempotency_key}",
                "channelId": str(payload.get("channelId") or channel_id),
            }

    try:
        store1 = PostgresUiCustomizationV2Store(db1)
        store2 = PostgresUiCustomizationV2Store(db2)
        rel_qp = _activate_pg_ext(store1, scope, "ext.quick-prompts")
        epoch = int(store1.get_state(scope)["revocationEpoch"])
        qp_sha = str(rel_qp["artifactSha256"])

        gated_chat = _GatedChatService()
        disp_worker = CapabilityDispatcherV2(store1, chat_service=gated_chat)
        disp_reconciler = CapabilityDispatcherV2(store2)

        op_id = f"op-hf02-slow-{secrets.token_hex(4)}"
        payload = {"channelId": channel_id, "text": "Slow worker >60s"}
        tok = _mint_confirm_token(
            disp_worker,
            scope,
            extension_id="ext.quick-prompts",
            capability_id="chat.messages.send",
            release_sha256=qp_sha,
            revocation_epoch=epoch,
            payload=payload,
            op_id=op_id,
        )

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                disp_worker.execute,
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload=payload,
                confirmation_token=tok,
                idempotency_key=op_id,
            )
            assert entered.wait(timeout=5.0)

            # Simulate worker running for 65 seconds (>30s old age threshold)
            with dbs["owner"].tx() as c:
                c.execute(
                    "UPDATE agent.ui_capability_runtime_guard SET updated_at = now() - interval '65 seconds'"
                    " WHERE tenant_id = %s AND guard_key = %s",
                    (scope.tenant_id, f"ext.quick-prompts:{op_id}"),
                )

            # Concurrent reconcile with markNotExecutedIfAbsent=True MUST keep IN_PROGRESS
            rec_mid = disp_reconciler.reconcile_unresolved_operation(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                mark_not_executed_if_absent=True,
            )
            assert rec_mid["status"] == "IN_PROGRESS"
            assert rec_mid["reconciliationStatus"] == "STILL_UNRESOLVED"
            assert rec_mid["nonExecutionProofRequired"] is True
            assert rec_mid["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

            # Allow slow worker to finish and commit COMPLETED
            proceed.set()
            env = fut.result(timeout=10.0)

        assert env["ok"] is True
        assert env["result"]["messageId"] == f"msg-slow-{op_id}"
        assert gated_chat.sent_count == 1

        final_rec = disp_reconciler.get_operation_receipt(scope, operation_key=op_id, extension_id="ext.quick-prompts")
        assert final_rec["status"] == "COMMITTED"
        assert final_rec["resourceId"] == f"msg-slow-{op_id}"
    finally:
        proceed.set()
        db1.close()
        db2.close()


def test_hf02_delayed_worker_completion_error_release_fenced_after_reconcile_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """HF-02 (b) on live PG15:
    Reconcile commits COMPLETED (bumping executionGeneration + fenced=True); stale worker calling
    complete_idempotency, mark_idempotency_outcome_unknown, and release_idempotency with old lease/gen
    all return False and never overwrite COMPLETED. Also verifies execute() handles fencing cleanly.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    channel_id = _seed_pg_channel(dbs["owner"], scope)
    api_db = pg.db("api", max_size=6)
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_qp = _activate_pg_ext(pg_store, scope, "ext.quick-prompts")
        epoch = int(pg_store.get_state(scope)["revocationEpoch"])
        qp_sha = str(rel_qp["artifactSha256"])
        p_body = {"channelId": channel_id, "text": "Fenced worker message"}
        p_sha = canonical_sha256(p_body)

        op_id = f"op-hf02-fence-{secrets.token_hex(4)}"
        claim_status, claim_meta = pg_store.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_id,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=qp_sha,
        )
        assert claim_status == "CLAIMED"
        assert isinstance(claim_meta, dict)
        old_lease = str(claim_meta["leaseToken"])
        old_gen = int(claim_meta["executionGeneration"])
        assert old_gen == 1

        # Downstream commits the real message in agent.ui_messages
        prod_chat = ProductionChatService(lambda: api_db)
        prod_res = prod_chat.send_message(scope, text=p_body["text"], payload=p_body, idempotency_key=op_id)

        # Reconciler sees committed downstream message -> COMPLETED (generation bumped to 2, fenced=True)
        disp = CapabilityDispatcherV2(pg_store)
        reconciled = disp.reconcile_unresolved_operation(scope, extension_id="ext.quick-prompts", idempotency_key=op_id)
        assert reconciled["status"] == "COMMITTED"
        assert reconciled["reconciliationStatus"] == "RECONCILED_COMMITTED"
        assert reconciled["resourceId"] == prod_res["messageId"]
        assert reconciled["executionGeneration"] == 2

        # Stale worker attempts all 3 mutating transitions with old lease/generation -> ALL return False
        stale_env = {
            "ok": True,
            "capabilityId": "chat.messages.send",
            "extensionId": "ext.quick-prompts",
            "operationId": op_id,
            "result": {"sent": True, "messageId": "stale-msg-overwrite", "channelId": channel_id},
        }
        assert (
            pg_store.complete_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=qp_sha,
                envelope=stale_env,
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )
        assert (
            pg_store.mark_idempotency_outcome_unknown(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=qp_sha,
                error_detail="late_worker_timeout",
                failure_stage="DOWNSTREAM_EXECUTION",
                downstream_committed=False,
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )
        assert (
            pg_store.release_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )

        # Verify authoritative COMPLETED record was NEVER overwritten
        stored = pg_store.get_idempotency_record(scope, extension_id="ext.quick-prompts", idempotency_key=op_id)
        assert stored is not None
        assert stored["state"] == "COMPLETED"
        assert stored["fenced"] is True
        assert stored["executionGeneration"] == 2
        assert stored["downstreamRef"] == prod_res["messageId"]
        assert stored["envelope"]["result"]["messageId"] == prod_res["messageId"]

        # Verify execute() fenced mid-flight by RECONCILED_NOT_EXECUTED raises 409 STALE_EXECUTION_LEASE
        op_fenced_exec = f"op-hf02-exec-fence-{secrets.token_hex(4)}"
        entered_f = threading.Event()
        proceed_f = threading.Event()

        class _FencedExecChat:
            def send_message(
                self,
                sc: Scope,
                *,
                text: str,
                payload: dict[str, Any],
                idempotency_key: str | None = None,
            ) -> dict[str, Any]:
                del sc, text, idempotency_key
                entered_f.set()
                assert proceed_f.wait(timeout=10.0)
                return {"sent": True, "messageId": "late-msg-after-fence", "channelId": str(payload["channelId"])}

        disp_f = CapabilityDispatcherV2(pg_store, chat_service=_FencedExecChat())
        tok_f = _mint_confirm_token(
            disp_f,
            scope,
            extension_id="ext.quick-prompts",
            capability_id="chat.messages.send",
            release_sha256=qp_sha,
            revocation_epoch=epoch,
            payload=p_body,
            op_id=op_fenced_exec,
        )
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                disp_f.execute,
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload=p_body,
                confirmation_token=tok_f,
                idempotency_key=op_fenced_exec,
            )
            assert entered_f.wait(timeout=5.0)
            pg_store.reconcile_idempotency_record(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_fenced_exec,
                outcome="RECONCILED_NOT_EXECUTED",
                proven_not_executed=True,
                non_execution_proof={"source": "authoritative_fence", "fenced": True},
            )
            proceed_f.set()
            with pytest.raises(UiCustomizationV2Error) as exc_stale:
                fut.result(timeout=10.0)
        assert exc_stale.value.http_status == 409
        assert exc_stale.value.code == "STALE_EXECUTION_LEASE"
    finally:
        api_db.close()


def test_hf02_disconnect_outcome_unknown_proof_required_and_fences_late_worker_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """HF-02 (c) on live PG15:
    Disconnect/worker stop -> OUTCOME_UNKNOWN; absence alone keeps OUTCOME_UNKNOWN (STILL_UNRESOLVED);
    authoritative provenNotExecuted=True transitions to RECONCILED_NOT_EXECUTED and fences any late worker.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    channel_id = _seed_pg_channel(dbs["owner"], scope)
    api_db = pg.db("api", max_size=4)
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_qp = _activate_pg_ext(pg_store, scope, "ext.quick-prompts")
        qp_sha = str(rel_qp["artifactSha256"])
        p_body = {"channelId": channel_id, "text": "Disconnect test"}
        p_sha = canonical_sha256(p_body)
        op_id = f"op-hf02-unk-{secrets.token_hex(4)}"

        claim_status, claim_meta = pg_store.acquire_idempotency(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_id,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=qp_sha,
        )
        assert claim_status == "CLAIMED"
        assert isinstance(claim_meta, dict)
        old_lease = str(claim_meta["leaseToken"])
        old_gen = int(claim_meta["executionGeneration"])

        # Worker disconnects and marks OUTCOME_UNKNOWN
        assert pg_store.mark_idempotency_outcome_unknown(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_id,
            capability_id="chat.messages.send",
            payload_sha256=p_sha,
            artifact_sha256=qp_sha,
            error_detail="ConnectionResetError: downstream closed",
            failure_stage="DOWNSTREAM_EXECUTION",
            downstream_committed=False,
            lease_token=old_lease,
            execution_generation=old_gen,
        )

        # Absence alone (even with mark_not_executed_if_absent=True & aged 60s) keeps OUTCOME_UNKNOWN
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET updated_at = now() - interval '60 seconds'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"ext.quick-prompts:{op_id}"),
            )
        disp_no_proof = CapabilityDispatcherV2(pg_store)
        rec_still = disp_no_proof.reconcile_unresolved_operation(
            scope,
            extension_id="ext.quick-prompts",
            idempotency_key=op_id,
            mark_not_executed_if_absent=True,
        )
        assert rec_still["status"] == "OUTCOME_UNKNOWN"
        assert rec_still["reconciliationStatus"] == "STILL_UNRESOLVED"
        assert rec_still["nonExecutionProofRequired"] is True
        assert rec_still["reason"] == "ABSENCE_IS_NOT_PROOF_OF_NON_EXECUTION"

        # Downstream authoritative proof of non-execution transitions to RECONCILED_NOT_EXECUTED
        class _AuthoritativeAbsentChat:
            def lookup_receipt(self, sc: Scope, *, idempotency_key: str) -> dict[str, Any]:
                del sc
                return {
                    "provenNotExecuted": True,
                    "nonExecutionProof": {
                        "source": "downstream_ledger",
                        "operationId": idempotency_key,
                        "verified": True,
                    },
                }

        disp_with_proof = CapabilityDispatcherV2(pg_store, chat_service=_AuthoritativeAbsentChat())
        rec_not_exec = disp_with_proof.reconcile_unresolved_operation(
            scope, extension_id="ext.quick-prompts", idempotency_key=op_id
        )
        assert rec_not_exec["status"] == "RECONCILED_NOT_EXECUTED"
        assert rec_not_exec["reconciliationStatus"] == "RECONCILED_NOT_EXECUTED"
        assert rec_not_exec["executionGeneration"] == 2
        assert rec_not_exec["nonExecutionProof"]["source"] == "downstream_ledger"

        # Late worker is fenced out from all mutations
        assert (
            pg_store.complete_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=qp_sha,
                envelope={"ok": True, "result": {"sent": True, "messageId": "late-msg"}},
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )
        assert (
            pg_store.mark_idempotency_outcome_unknown(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=qp_sha,
                error_detail="late_err",
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )
        assert (
            pg_store.release_idempotency(
                scope,
                extension_id="ext.quick-prompts",
                idempotency_key=op_id,
                lease_token=old_lease,
                execution_generation=old_gen,
            )
            is False
        )
    finally:
        api_db.close()


def test_hf02_multi_side_effect_context_compact_reconciliation_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """HF-02 (d) on live PG15:
    Multi-side-effect reconciliation for context.compact.run:
    1. Partial commit (task in agent.api_idempotency committed, summary message absent) -> PARTIAL_SIDE_EFFECTS_UNRESOLVED.
    2. Full commit (task + summary message) -> COMPLETED with both side effects.
    3. All-proven-not-executed -> RECONCILED_NOT_EXECUTED.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    channel_id = _seed_pg_channel(dbs["owner"], scope)
    api_db = pg.db("api", max_size=4)
    try:
        pg_store = PostgresUiCustomizationV2Store(api_db)
        rel_cm = _activate_pg_ext(pg_store, scope, "ext.context-meter")
        cm_sha = str(rel_cm["artifactSha256"])
        p_body = {"channelId": channel_id, "targetRatio": 0.5}
        p_sha = canonical_sha256(p_body)

        disp_pg = CapabilityDispatcherV2(pg_store)

        # --- 1. Partial commit: task committed in agent.api_idempotency, summary message ABSENT ---
        op_partial = f"op-hf02-part-{secrets.token_hex(4)}"
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_partial,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=cm_sha,
        )
        task_id_partial = uuid7()
        with dbs["owner"].tx() as c:
            c.execute(
                """
                INSERT INTO agent.api_idempotency (
                    tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                    response_http_status, response_json, completed_at, expires_at
                )
                VALUES (%s, %s, 'task.submit', %s, %s, 200, %s::jsonb, now(), now() + interval '1 day')
                """,
                (
                    scope.tenant_id,
                    scope.user_id,
                    f"ctx-compact:{channel_id}:{op_partial}",
                    p_sha,
                    json.dumps({"taskId": task_id_partial}),
                ),
            )

        rec_partial = disp_pg.reconcile_unresolved_operation(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_partial,
            mark_not_executed_if_absent=True,
        )
        assert rec_partial["status"] == "IN_PROGRESS"
        assert rec_partial["reconciliationStatus"] == "PARTIAL_SIDE_EFFECTS_UNRESOLVED"
        assert rec_partial["nonExecutionProofRequired"] is True
        se_by_kind = {se["kind"]: se for se in rec_partial["sideEffects"]}
        assert se_by_kind["compact_task"]["status"] == "COMMITTED"
        assert se_by_kind["compact_task"]["resourceId"] == task_id_partial
        assert se_by_kind["compact_summary_message"]["status"] == "ABSENT"

        # --- 2. Full commit: BOTH task in agent.api_idempotency AND summary message in agent.ui_messages ---
        op_full = f"op_hf02_full%100_{secrets.token_hex(4)}"
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_full,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=cm_sha,
        )
        task_id_full = uuid7()
        summary_msg_id = uuid7()
        with dbs["owner"].tx() as c:
            c.execute(
                """
                INSERT INTO agent.api_idempotency (
                    tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                    response_http_status, response_json, completed_at, expires_at
                )
                VALUES (%s, %s, 'task.submit', %s, %s, 200, %s::jsonb, now(), now() + interval '1 day')
                """,
                (
                    scope.tenant_id,
                    scope.user_id,
                    f"ctx-compact:{channel_id}:{op_full}",
                    p_sha,
                    json.dumps({"taskId": task_id_full}),
                ),
            )
            ch_row = c.execute(
                "SELECT space_id FROM agent.ui_channels WHERE id = %s",
                (channel_id,),
            ).fetchone()
            assert ch_row is not None
            c.execute(
                """
                INSERT INTO agent.ui_messages (
                    id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, idempotency_key
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'system', '[Context compacted]', %s)
                """,
                (
                    summary_msg_id,
                    str(ch_row["space_id"]),
                    channel_id,
                    scope.tenant_id,
                    scope.user_id,
                    scope.workspace_id,
                    f"compact:{op_full}",
                ),
            )

        rec_full = disp_pg.reconcile_unresolved_operation(
            scope, extension_id="ext.context-meter", idempotency_key=op_full
        )
        assert rec_full["status"] == "COMMITTED"
        assert rec_full["reconciliationStatus"] == "RECONCILED_COMMITTED"
        assert rec_full["resourceId"] == summary_msg_id
        assert rec_full["result"]["summaryMessageId"] == summary_msg_id
        assert rec_full["result"]["taskId"] == task_id_full
        full_se = {se["kind"]: se for se in rec_full["sideEffects"]}
        assert full_se["compact_summary_message"]["status"] == "COMMITTED"
        assert full_se["compact_task"]["status"] == "COMMITTED"

        # --- 3. All-proven-not-executed -> RECONCILED_NOT_EXECUTED ---
        op_none = f"op-hf02-none-{secrets.token_hex(4)}"
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_none,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=cm_sha,
        )

        class _ProvenAbsentCompactSvc:
            def lookup_receipt(self, sc: Scope, *, idempotency_key: str) -> dict[str, Any]:
                del sc
                return {
                    "sideEffects": [
                        {"kind": "compact_summary_message", "status": "PROVEN_NOT_EXECUTED"},
                        {"kind": "compact_task", "status": "PROVEN_NOT_EXECUTED"},
                    ],
                    "nonExecutionProof": {
                        "source": "compact_coordinator",
                        "operationId": idempotency_key,
                        "fenced": True,
                    },
                }

        disp_absent = CapabilityDispatcherV2(pg_store, context_service=_ProvenAbsentCompactSvc())
        rec_none = disp_absent.reconcile_unresolved_operation(
            scope, extension_id="ext.context-meter", idempotency_key=op_none
        )
        assert rec_none["status"] == "RECONCILED_NOT_EXECUTED"
        assert rec_none["reconciliationStatus"] == "RECONCILED_NOT_EXECUTED"
        assert rec_none["nonExecutionProof"]["source"] == "compact_coordinator"
        assert len(rec_none["sideEffects"]) == 2
        assert all(se["status"] == "PROVEN_NOT_EXECUTED" for se in rec_none["sideEffects"])

        # --- 4. Reverse partial commit (summary message COMMITTED, compact task ABSENT)
        #        plus unrelated api_idempotency row with same bare operationId MUST NOT falsely match ---
        op_rev = f"op_hf02_rev_{secrets.token_hex(4)}"
        pg_store.acquire_idempotency(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_rev,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=cm_sha,
        )
        rev_msg_id = uuid7()
        with dbs["owner"].tx() as c:
            ch_row = c.execute(
                "SELECT space_id FROM agent.ui_channels WHERE id = %s",
                (channel_id,),
            ).fetchone()
            assert ch_row is not None
            c.execute(
                """
                INSERT INTO agent.ui_messages (
                    id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, idempotency_key
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'system', '[Context compacted rev]', %s)
                """,
                (
                    rev_msg_id,
                    str(ch_row["space_id"]),
                    channel_id,
                    scope.tenant_id,
                    scope.user_id,
                    scope.workspace_id,
                    f"compact:{op_rev}",
                ),
            )
            # Unrelated API operation sharing bare operation_key MUST be ignored
            c.execute(
                """
                INSERT INTO agent.api_idempotency (
                    tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                    response_http_status, response_json, completed_at, expires_at
                )
                VALUES (%s, %s, 'memory.write', %s, %s, 200, %s::jsonb, now(), now() + interval '1 day')
                """,
                (
                    scope.tenant_id,
                    scope.user_id,
                    op_rev,
                    p_sha,
                    json.dumps({"taskId": "unrelated-memory-op"}),
                ),
            )

        rec_rev = disp_pg.reconcile_unresolved_operation(
            scope,
            extension_id="ext.context-meter",
            idempotency_key=op_rev,
            mark_not_executed_if_absent=True,
        )
        assert rec_rev["status"] == "IN_PROGRESS"
        assert rec_rev["reconciliationStatus"] == "PARTIAL_SIDE_EFFECTS_UNRESOLVED"
        assert rec_rev["nonExecutionProofRequired"] is True
        rev_se = {se["kind"]: se for se in rec_rev["sideEffects"]}
        assert rev_se["compact_summary_message"]["status"] == "COMMITTED"
        assert rev_se["compact_summary_message"]["resourceId"] == rev_msg_id
        assert rev_se["compact_task"]["status"] == "ABSENT"
    finally:
        api_db.close()


# ---------------------------------------------------------------------------
# R12-Final: P1-01 (SQL _ Wildcard), P1-02 (Strict extensionId + Namespacing),
# and P1-04 (Compound context.compact.run Classification & No-Dup Recovery)
# ---------------------------------------------------------------------------


@pytest.mark.pg
def test_r12_final_p1_01_wildcard_extension_id_cannot_bypass_limits_gc_or_receipts_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P1-01] Extension ID `abconfirmx.example` matches SQL `_` wildcard `__confirm_%`,
    so `starts_with(guard_key, '__confirm_')` MUST ensure it cannot bypass the 64-unresolved limit,
    is never evicted by GC while unresolved, and is always returned by receipt & record lookups.
    """
    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        wildcard_ext = "abconfirmx.example"
        p_sha = canonical_sha256({"text": "wildcard"})
        art_sha = canonical_sha256({"ext": wildcard_ext})

        # Fill all 64 unresolved slots with wildcard_ext
        op_ids: list[str] = []
        for idx in range(64):
            op_id = f"op-wc-{idx:02d}-{secrets.token_hex(3)}"
            op_ids.append(op_id)
            store.acquire_idempotency(
                scope,
                extension_id=wildcard_ext,
                idempotency_key=op_id,
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )

        # 65th unresolved op MUST hit 429 UNRESOLVED_OPERATIONS_LIMIT_EXCEEDED
        with pytest.raises(UiCustomizationV2Error) as exc_lim:
            store.acquire_idempotency(
                scope,
                extension_id=wildcard_ext,
                idempotency_key=f"op-wc-65-{secrets.token_hex(3)}",
                capability_id="chat.messages.send",
                payload_sha256=p_sha,
                artifact_sha256=art_sha,
            )
        assert exc_lim.value.http_status == 429
        assert exc_lim.value.code == "UNRESOLVED_OPERATIONS_LIMIT"

        # Backdate expires_at on first unresolved op and run GC -> MUST NOT evict unresolved row
        target_op = op_ids[0]
        with dbs["owner"].tx() as c:
            c.execute(
                "UPDATE agent.ui_capability_runtime_guard SET expires_at = now() - interval '2 days'"
                " WHERE tenant_id = %s AND guard_key = %s",
                (scope.tenant_id, f"{wildcard_ext}:{target_op}"),
            )
        gc_out = store.gc_idempotency_guards(scope)
        assert gc_out["deleted"] == 0
        assert gc_out["retainedUnresolved"] == 64

        # Normal record lookup + store receipt lookup MUST find it
        rec = store.get_idempotency_record(scope, extension_id=wildcard_ext, idempotency_key=target_op)
        assert rec is not None
        assert rec["state"] == "IN_PROGRESS"

        receipt = store.lookup_operation_receipt(scope, operation_key=target_op, extension_id=wildcard_ext)
        assert receipt["status"] == "IN_PROGRESS"
        assert receipt["extensionId"] == wildcard_ext
        assert receipt["outcomeClassification"] == "IN_PROGRESS"

        # Both HTTP receipt endpoints MUST return the wildcard_ext record
        app = create_app(api_db)
        app.state.ui_customization_v2_store = store
        hdr = {"Authorization": f"Bearer {tenant['token']}"}
        with TestClient(app) as client:
            r1 = client.get(
                f"/v1/idempotency/receipts/{target_op}?operationName=ui.v2.capability&extensionId={wildcard_ext}",
                headers=hdr,
            )
            assert r1.status_code == 200, r1.text
            assert r1.json()["status"] == "IN_PROGRESS"
            assert r1.json()["extensionId"] == wildcard_ext

            r2 = client.get(
                f"/v1/ui/v2/capabilities/receipts/{target_op}?extensionId={wildcard_ext}",
                headers=hdr,
            )
            assert r2.status_code == 200, r2.text
            assert r2.json()["status"] == "IN_PROGRESS"
            assert r2.json()["extensionId"] == wildcard_ext
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_p1_02_strict_extension_isolation_and_long_key_collision_free_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P1-02] Strict extensionId isolation across receipts & downstream chat/compaction side effects,
    mandatory extensionId on both receipt endpoints, and collision-free guard keys > 256 chars.
    """
    from aiagent_core.ui_customization_v2 import ProductionContextService, _build_v2_guard_key

    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        app = create_app(api_db)
        app.state.ui_customization_v2_store = store
        hdr = {"Authorization": f"Bearer {tenant['token']}"}

        # 1. Missing/blank extensionId returns 400 EXTENSION_ID_REQUIRED on BOTH receipt endpoints
        shared_op = f"op-shared-{secrets.token_hex(5)}"
        with TestClient(app) as client:
            for url in (
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability",
                f"/v1/idempotency/receipts/{shared_op}?operationName=ui.v2.capability&extensionId=",
                f"/v1/ui/v2/capabilities/receipts/{shared_op}",
                f"/v1/ui/v2/capabilities/receipts/{shared_op}?extensionId=%20",
            ):
                resp = client.get(url, headers=hdr)
                assert resp.status_code == 400, f"{url} -> {resp.status_code} {resp.text}"
                assert resp.json()["detail"]["error"] == "EXTENSION_ID_REQUIRED"

        # 2. Isolated downstream chat.messages.send & context.compact.run for ext.alpha vs ext.beta with SAME operationId
        space_id = uuid7()
        channel_id = uuid7()
        with dbs["owner"].tx() as c:
            c.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name)"
                " VALUES (%s, %s, %s, %s, 'personal', 'P1-02 Space')",
                (space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
            )
            c.execute(
                "INSERT INTO agent.ui_channels"
                " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
                " VALUES (%s, %s, %s, %s, %s, 'main', 'P1-02 Channel', true)",
                (channel_id, space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
            )

        chat_svc = ProductionChatService(lambda: api_db)
        out_a = chat_svc.send_message(
            scope,
            text="hello from alpha",
            payload={"channelId": channel_id},
            idempotency_key=shared_op,
            extension_id="ext.alpha",
        )
        out_b = chat_svc.send_message(
            scope,
            text="hello from beta",
            payload={"channelId": channel_id},
            idempotency_key=shared_op,
            extension_id="ext.beta",
        )
        assert out_a["messageId"] != out_b["messageId"]

        # Re-sending with same (ext.alpha, shared_op) reuses out_a["messageId"] without creating a 3rd row
        out_a_replay = chat_svc.send_message(
            scope,
            text="hello from alpha",
            payload={"channelId": channel_id},
            idempotency_key=shared_op,
            extension_id="ext.alpha",
        )
        assert out_a_replay["messageId"] == out_a["messageId"]

        # Context compaction downstream isolation across ext.alpha vs ext.beta with same operationId
        dispatched_keys: list[str] = []

        def _fake_task_dispatcher(
            sc: Scope, goal: str, *, profile: str = "default", idempotency_key: str = ""
        ) -> dict[str, Any]:
            del sc, goal, profile
            dispatched_keys.append(idempotency_key)
            return {"taskId": f"task-{len(dispatched_keys)}"}

        ctx_svc = ProductionContextService(lambda: api_db, task_dispatcher=_fake_task_dispatcher)
        compact_op = f"op-compact-{secrets.token_hex(5)}"
        c_a = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=compact_op, extension_id="ext.alpha")
        c_b = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=compact_op, extension_id="ext.beta")
        assert c_a["summaryMessageId"] != c_b["summaryMessageId"]
        assert c_a["taskId"] != c_b["taskId"]
        assert len(dispatched_keys) == 2
        assert dispatched_keys[0] != dispatched_keys[1]

        # 3. Long extensionId + operationId > 256 chars MUST NOT collide (InMemory & PG15)
        long_ext = "ext." + ("a" * 200)
        long_op_1 = ("x" * 100) + "-one"
        long_op_2 = ("x" * 100) + "-two"
        gk1 = _build_v2_guard_key(long_ext, long_op_1)
        gk2 = _build_v2_guard_key(long_ext, long_op_2)
        assert gk1 != gk2
        assert len(gk1) == 68 and gk1.startswith("v2k:")
        assert not gk1.startswith("__confirm_")

        sha1 = canonical_sha256({"n": 1})
        sha2 = canonical_sha256({"n": 2})
        art_sha = canonical_sha256({"art": 1})

        # InMemory store
        mem = InMemoryUiCustomizationV2Store()
        mem.acquire_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_1,
            capability_id="chat.messages.send",
            payload_sha256=sha1,
            artifact_sha256=art_sha,
        )
        mem.complete_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_1,
            capability_id="chat.messages.send",
            payload_sha256=sha1,
            artifact_sha256=art_sha,
            envelope={"result": {"messageId": "mem-1"}},
        )
        mem.acquire_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_2,
            capability_id="chat.messages.send",
            payload_sha256=sha2,
            artifact_sha256=art_sha,
        )
        mem.complete_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_2,
            capability_id="chat.messages.send",
            payload_sha256=sha2,
            artifact_sha256=art_sha,
            envelope={"result": {"messageId": "mem-2"}},
        )
        assert (
            mem.lookup_operation_receipt(scope, operation_key=long_op_1, extension_id=long_ext)["resourceId"] == "mem-1"
        )
        assert (
            mem.lookup_operation_receipt(scope, operation_key=long_op_2, extension_id=long_ext)["resourceId"] == "mem-2"
        )

        # PG15 store
        store.acquire_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_1,
            capability_id="chat.messages.send",
            payload_sha256=sha1,
            artifact_sha256=art_sha,
        )
        store.complete_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_1,
            capability_id="chat.messages.send",
            payload_sha256=sha1,
            artifact_sha256=art_sha,
            envelope={"result": {"messageId": "pg-1"}},
        )
        store.acquire_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_2,
            capability_id="chat.messages.send",
            payload_sha256=sha2,
            artifact_sha256=art_sha,
        )
        store.complete_idempotency(
            scope,
            extension_id=long_ext,
            idempotency_key=long_op_2,
            capability_id="chat.messages.send",
            payload_sha256=sha2,
            artifact_sha256=art_sha,
            envelope={"result": {"messageId": "pg-2"}},
        )
        assert (
            store.lookup_operation_receipt(scope, operation_key=long_op_1, extension_id=long_ext)["resourceId"]
            == "pg-1"
        )
        assert (
            store.lookup_operation_receipt(scope, operation_key=long_op_2, extension_id=long_ext)["resourceId"]
            == "pg-2"
        )
    finally:
        api_db.close()


@pytest.mark.pg
def test_r12_final_p1_04_compound_context_compact_classification_and_no_dup_recovery_pg15(
    pg: PgEnv,
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """[P1-04] Compound `context.compact.run` side-effect classification on PG15:
    - Full success -> COMMITTED_SUCCESS (COMMITTED, 200)
    - Partial with task HTTP 4xx/5xx -> COMMITTED_FAILURE (never COMMITTED_SUCCESS, preserves sideEffects)
    - Partial with corrupt/invalid task response_json -> COMMITTED_FAILURE
    - Partial with task IN_PROGRESS (completed_at IS NULL) -> IN_PROGRESS
    - Partial with summary committed & task ABSENT -> OUTCOME_UNKNOWN (never COMMITTED_SUCCESS)
    - ProductionContextService.compact() recovery produces zero duplicate messages or tasks
    """
    from aiagent_core.ui_customization_v2 import ProductionContextService, _build_downstream_op_key

    scope = Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    api_db = Database(pg.dsn["api"])
    try:
        store = PostgresUiCustomizationV2Store(api_db)
        rel_ctx = _activate_pg_ext(store, scope, "ext.context-meter")
        art_sha = rel_ctx["artifactSha256"]
        ext_id = "ext.context-meter"

        space_id = uuid7()
        channel_id = uuid7()
        with dbs["owner"].tx() as c:
            c.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name)"
                " VALUES (%s, %s, %s, %s, 'personal', 'P1-04 Space')",
                (space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
            )
            c.execute(
                "INSERT INTO agent.ui_channels"
                " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
                " VALUES (%s, %s, %s, %s, %s, 'main', 'P1-04 Channel', true)",
                (channel_id, space_id, scope.tenant_id, scope.user_id, scope.workspace_id),
            )

        p_sha = canonical_sha256({"channelId": channel_id})

        def _seed_summary(op_id: str) -> str:
            msg_id = uuid7()
            sum_key = _build_downstream_op_key("compact_msg", ext_id, op_id)
            with dbs["owner"].tx() as c:
                c.execute(
                    "INSERT INTO agent.ui_messages"
                    " (id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, role, content, idempotency_key)"
                    " VALUES (%s, %s, %s, %s, %s, %s, 'system', '[summary]', %s)",
                    (msg_id, space_id, channel_id, scope.tenant_id, scope.user_id, scope.workspace_id, sum_key),
                )
            return msg_id

        def _seed_task_row(
            op_id: str,
            *,
            http_status: int | None,
            resp_json: Any,
            completed: bool,
        ) -> None:
            task_key = _build_downstream_op_key("compact_task", ext_id, op_id)
            with dbs["owner"].tx() as c:
                c.execute(
                    """
                    INSERT INTO agent.api_idempotency (
                        tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                        response_http_status, response_json, completed_at, expires_at
                    )
                    VALUES (%s, %s, 'task.submit', %s, %s, %s, %s::jsonb, %s, now() + interval '1 day')
                    """,
                    (
                        scope.tenant_id,
                        scope.user_id,
                        task_key,
                        p_sha,
                        http_status,
                        json.dumps(resp_json) if resp_json is not None else None,
                        datetime.now(UTC) if completed else None,
                    ),
                )

        # Configure dispatcher with a task_dispatcher-bearing ProductionContextService so compact_task is required
        dispatch_calls: list[str] = []

        def _task_dispatcher(
            sc: Scope, goal: str, *, profile: str = "default", idempotency_key: str = ""
        ) -> dict[str, Any]:
            del sc, goal, profile
            dispatch_calls.append(idempotency_key)
            tid = f"task-rec-{len(dispatch_calls)}"
            with dbs["owner"].tx() as c:
                c.execute(
                    """
                    INSERT INTO agent.api_idempotency (
                        tenant_id, actor_user_id, operation_name, operation_key, request_sha256,
                        response_http_status, response_json, completed_at, expires_at
                    )
                    VALUES (%s, %s, 'task.submit', %s, %s, 201, %s::jsonb, now(), now() + interval '1 day')
                    ON CONFLICT DO NOTHING
                    """,
                    (scope.tenant_id, scope.user_id, idempotency_key, p_sha, json.dumps({"taskId": tid})),
                )
            return {"taskId": tid}

        ctx_svc = ProductionContextService(lambda: api_db, task_dispatcher=_task_dispatcher)
        disp = CapabilityDispatcherV2(store=store, context_service=ctx_svc)

        # --- Case A: Full success -> COMMITTED_SUCCESS ---
        op_ok = f"op-p104-ok-{secrets.token_hex(4)}"
        store.acquire_idempotency(
            scope,
            extension_id=ext_id,
            idempotency_key=op_ok,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        msg_ok = _seed_summary(op_ok)
        _seed_task_row(op_ok, http_status=201, resp_json={"taskId": "task-ok-1"}, completed=True)
        rec_ok = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_ok)
        assert rec_ok["status"] == "COMMITTED"
        assert rec_ok["httpStatus"] == 200
        assert rec_ok["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert rec_ok["resourceId"] == msg_ok
        se_ok = {se["kind"]: se for se in rec_ok["sideEffects"]}
        assert se_ok["compact_summary_message"]["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert se_ok["compact_task"]["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert se_ok["compact_task"]["resourceId"] == "task-ok-1"

        # --- Case B: Partial success with task HTTP 500 -> COMMITTED_FAILURE ---
        op_fail_500 = f"op-p104-500-{secrets.token_hex(4)}"
        store.acquire_idempotency(
            scope,
            extension_id=ext_id,
            idempotency_key=op_fail_500,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        msg_500 = _seed_summary(op_fail_500)
        _seed_task_row(op_fail_500, http_status=500, resp_json={"error": "BOOM"}, completed=True)
        rec_500 = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_fail_500)
        assert rec_500["outcomeClassification"] == "COMMITTED_FAILURE"
        assert rec_500["httpStatus"] == 500
        assert rec_500["reconciliationStatus"] == "RECONCILED_FAILED"
        se_500 = {se["kind"]: se for se in rec_500["sideEffects"]}
        assert se_500["compact_summary_message"]["status"] == "COMMITTED"
        assert se_500["compact_summary_message"]["resourceId"] == msg_500
        assert se_500["compact_task"]["status"] == "FAILED"
        assert se_500["compact_task"]["outcomeClassification"] == "COMMITTED_FAILURE"

        # Verify persisted receipt via lookup_operation_receipt also reports COMMITTED_FAILURE
        stored_500 = store.lookup_operation_receipt(scope, operation_key=op_fail_500, extension_id=ext_id)
        assert stored_500["outcomeClassification"] == "COMMITTED_FAILURE"
        assert stored_500["httpStatus"] == 500

        # --- Case C: Partial success with corrupt/invalid task response_json (missing taskId) -> COMMITTED_FAILURE ---
        op_corrupt = f"op-p104-corrupt-{secrets.token_hex(4)}"
        store.acquire_idempotency(
            scope,
            extension_id=ext_id,
            idempotency_key=op_corrupt,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        _seed_summary(op_corrupt)
        _seed_task_row(op_corrupt, http_status=201, resp_json={"unexpected": True}, completed=True)
        rec_corrupt = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_corrupt)
        assert rec_corrupt["outcomeClassification"] == "COMMITTED_FAILURE"
        assert rec_corrupt["httpStatus"] >= 400
        se_corrupt = {se["kind"]: se for se in rec_corrupt["sideEffects"]}
        assert se_corrupt["compact_task"]["outcomeClassification"] == "COMMITTED_FAILURE"

        # --- Case D: Partial success with task IN_PROGRESS (completed_at IS NULL) -> IN_PROGRESS ---
        op_inprog = f"op-p104-inprog-{secrets.token_hex(4)}"
        store.acquire_idempotency(
            scope,
            extension_id=ext_id,
            idempotency_key=op_inprog,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        _seed_summary(op_inprog)
        _seed_task_row(op_inprog, http_status=None, resp_json=None, completed=False)
        rec_inprog = disp.reconcile_unresolved_operation(scope, extension_id=ext_id, idempotency_key=op_inprog)
        assert rec_inprog["status"] == "IN_PROGRESS"
        assert rec_inprog["outcomeClassification"] == "IN_PROGRESS"
        se_inprog = {se["kind"]: se for se in rec_inprog["sideEffects"]}
        assert se_inprog["compact_summary_message"]["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert se_inprog["compact_task"]["outcomeClassification"] == "IN_PROGRESS"

        # --- Case E: Partial success with summary committed & task ABSENT -> OUTCOME_UNKNOWN ---
        op_absent = f"op-p104-absent-{secrets.token_hex(4)}"
        store.acquire_idempotency(
            scope,
            extension_id=ext_id,
            idempotency_key=op_absent,
            capability_id="context.compact.run",
            payload_sha256=p_sha,
            artifact_sha256=art_sha,
        )
        _seed_summary(op_absent)
        rec_absent = disp.reconcile_unresolved_operation(
            scope, extension_id=ext_id, idempotency_key=op_absent, mark_not_executed_if_absent=True
        )
        assert rec_absent["outcomeClassification"] == "OUTCOME_UNKNOWN"
        assert rec_absent["status"] != "COMMITTED"
        se_absent = {se["kind"]: se for se in rec_absent["sideEffects"]}
        assert se_absent["compact_summary_message"]["outcomeClassification"] == "COMMITTED_SUCCESS"
        assert se_absent["compact_task"]["status"] == "ABSENT"

        # --- Case F: ProductionContextService.compact() recovery produces ZERO duplicate messages or tasks ---
        op_recover = f"op-p104-rec-{secrets.token_hex(4)}"
        before_calls = len(dispatch_calls)
        first = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=op_recover, extension_id=ext_id)
        second = ctx_svc.compact(scope, {"channelId": channel_id}, idempotency_key=op_recover, extension_id=ext_id)
        assert first["summaryMessageId"] == second["summaryMessageId"]
        assert first["taskId"] == second["taskId"]
        # Task dispatcher called ONLY ONCE because second call reused committed api_idempotency row
        assert len(dispatch_calls) == before_calls + 1

        sum_key_rec = _build_downstream_op_key("compact_msg", ext_id, op_recover)
        with dbs["owner"].tx() as c:
            cnt = c.execute(
                "SELECT count(*) AS cnt FROM agent.ui_messages WHERE tenant_id = %s AND idempotency_key = %s",
                (scope.tenant_id, sum_key_rec),
            ).fetchone()["cnt"]
        assert int(cnt) == 1
    finally:
        api_db.close()
