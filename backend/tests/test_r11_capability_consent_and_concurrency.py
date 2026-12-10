"""R11 Backend Tests — Trusted Capability Confirmation (R11-01), Typed Payload/Output Schemas (R11-02),
and Concurrent Multi-Worker Capability Safety (R11-05) across InMemory and live PG15.
"""

from __future__ import annotations

import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
    UiCustomizationV2Error,
    canonical_sha256,
)
from aiagent_domain.canonical import sha256_bytes
from aiagent_domain.ui_ir_v2 import validate_manifest_v2
from conftest import PgEnv
from fastapi.testclient import TestClient

TENANT_A = "00000000-0000-7000-8000-00000000a001"
USER_A = "00000000-0000-7000-8000-00000000a002"
WS_A = "00000000-0000-7000-8000-00000000a003"
USER_B = "00000000-0000-7000-8000-00000000b002"
WS_B = "00000000-0000-7000-8000-00000000b003"


class _StubContextService:
    def __init__(self) -> None:
        self.compact_calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def read_usage(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope
        return {
            "channelId": payload.get("channelId") or payload.get("chatId") or "ch-1",
            "messageCount": 12,
            "estimatedTokens": 4200,
            "contextWindowTokens": 128000,
            "usagePercent": 3.28,
        }

    def compact(self, scope: Scope, payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        del scope
        with self._lock:
            self.compact_calls.append({"payload": copy.deepcopy(payload), "idem": idempotency_key})
            call_num = len(self.compact_calls)
        return {"compacted": True, "callNumber": call_num, "idempotencyKey": idempotency_key}


class _StubUsageService:
    def read_summary(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope
        return {
            "window": payload.get("window") or "month",
            "totalTasks": 5,
            "totalRuns": 7,
            "totalTokens": 12345,
            "totalCostUsd": 0.42,
            "currency": "USD",
        }


class _StubTranslateService:
    def translate(self, scope: Scope, *, text: str, target_language: str, max_output_tokens: int) -> dict[str, Any]:
        del scope, max_output_tokens
        return {
            "translatedText": f"[{target_language}] {text}",
            "targetLanguage": target_language,
            "nonAgentic": True,
        }


class _StubChatService:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def send_message(
        self, scope: Scope, *, text: str, payload: dict[str, Any], idempotency_key: str | None = None
    ) -> dict[str, Any]:
        del scope
        with self._lock:
            self.sent.append({"text": text, "payload": copy.deepcopy(payload), "idem": idempotency_key})
            n = len(self.sent)
        return {"sent": True, "messageId": f"msg-{n}", "text": text}


class _StubAgentService:
    def read_tasks(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope
        limit = int(payload.get("limit") or 20)
        tasks = [
            {"taskId": "t-1", "status": "RUNNING"},
            {"taskId": "t-2", "status": "COMPLETED"},
        ][:limit]
        return {"tasks": tasks, "total": len(tasks)}


class _AuthDb:
    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}

    def register_token(self, token: str, *, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self.tokens.get(params[0])
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        del tenant
        yield None

    @contextmanager
    def conn(self):
        yield None

    def close(self) -> None:
        return None


def _make_api_env() -> tuple[
    Any, InMemoryUiCustomizationV2Store, TestClient, dict[str, dict[str, Any]], dict[str, Any]
]:
    db = _AuthDb()
    store = InMemoryUiCustomizationV2Store()
    ctx_svc = _StubContextService()
    chat_svc = _StubChatService()
    svcs = {
        "context_service": ctx_svc,
        "usage_service": _StubUsageService(),
        "translate_service": _StubTranslateService(),
        "chat_service": chat_svc,
        "agent_service": _StubAgentService(),
    }
    users = {
        "a": {"token": "tok_r11_a", "tenant_id": TENANT_A, "user_id": USER_A, "workspace_id": WS_A},
        "b": {"token": "tok_r11_b", "tenant_id": TENANT_A, "user_id": USER_B, "workspace_id": WS_B},
    }
    for u in users.values():
        db.register_token(u["token"], tenant_id=u["tenant_id"], user_id=u["user_id"], workspace_id=u["workspace_id"])
    app = create_app(db=db)  # type: ignore[arg-type]
    app.state.ui_customization_v2_store = store
    app.state.ui_v2_capability_services = svcs
    return app, store, TestClient(app), users, {"context": ctx_svc, "chat": chat_svc}


def _hdr(u: dict[str, Any], **extra: str) -> dict[str, str]:
    h = {"Authorization": f"Bearer {u['token']}"}
    h.update(extra)
    return h


def _activate_ref(client: TestClient, u: dict[str, Any], ext_id: str) -> dict[str, Any]:
    manifest = copy.deepcopy(REFERENCE_EXTENSIONS[ext_id])
    r = client.post(
        "/v1/ui/v2/releases",
        headers=_hdr(u),
        json={"extensionId": ext_id, "version": manifest["version"], "packageKind": "client-ui", "manifest": manifest},
    )
    assert r.status_code == 201, r.text
    rel = r.json()["release"]
    ra = client.post(
        f"/v1/ui/v2/releases/{rel['releaseId']}/approve",
        headers=_hdr(u),
        json={"expectedArtifactSha256": rel["artifactSha256"], "approvedCapabilities": manifest["permissions"]},
    )
    assert ra.status_code == 200, ra.text
    st = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
    ract = client.post(
        f"/v1/ui/v2/releases/{rel['releaseId']}/activate",
        headers=_hdr(u),
        json={
            "expectedArtifactSha256": rel["artifactSha256"],
            "expectedConfigRevision": st["configRevision"],
            "expectedRevocationEpoch": st["revocationEpoch"],
        },
    )
    assert ract.status_code == 200, ract.text
    return rel


def _challenge_and_confirm(
    client: TestClient,
    u: dict[str, Any],
    *,
    ext_id: str,
    cap_id: str,
    rel_sha: str,
    epoch: int,
    payload: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    r_chal = client.post(
        "/v1/ui/v2/capabilities/execute",
        headers=_hdr(u),
        json={
            "extensionId": ext_id,
            "capabilityId": cap_id,
            "releaseSha256": rel_sha,
            "revocationEpoch": epoch,
            "payload": payload,
            "userConfirmed": True,  # bare boolean MUST NOT bypass challenge
        },
    )
    assert r_chal.status_code == 409, r_chal.text
    detail = r_chal.json()["detail"]
    assert detail["error"] == "USER_CONFIRMATION_REQUIRED"
    chal = detail["confirmationChallenge"]

    r_conf = client.post(
        "/v1/ui/v2/capabilities/confirm",
        headers=_hdr(u),
        json={
            "challengeId": chal["challengeId"],
            "extensionId": chal["extensionId"],
            "capabilityId": chal["capabilityId"],
            "artifactSha256": chal["artifactSha256"],
            "payloadSha256": chal["payloadSha256"],
            "configRevision": chal["configRevision"],
            "revocationEpoch": chal["revocationEpoch"],
        },
    )
    assert r_conf.status_code == 200, r_conf.text
    tok = str(r_conf.json()["confirmationToken"])
    assert tok.startswith("v2c_")
    return chal, tok


# ---------------------------------------------------------------------------
# R11-01: Trusted Capability Confirmation Tests
# ---------------------------------------------------------------------------


def test_r11_01_bare_user_confirmed_rejected_and_two_step_flow_enforced() -> None:
    _, store, raw_client, users, svcs = _make_api_env()
    with raw_client as client:
        u = users["a"]
        rel_cm = _activate_ref(client, u, "ext.context-meter")
        rel_qp = _activate_ref(client, u, "ext.quick-prompts")
        st = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
        epoch = st["revocationEpoch"]

        # 1. Bare userConfirmed: true MUST be rejected with 409 USER_CONFIRMATION_REQUIRED on both confirm-required caps
        for ext_id, cap_id, rel, payload in [
            ("ext.context-meter", "context.compact.run", rel_cm, {"chatId": "ch-1", "targetRatio": 0.5}),
            ("ext.quick-prompts", "chat.messages.send", rel_qp, {"chatId": "ch-1", "text": "Hello team"}),
        ]:
            r_bare = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=_hdr(u, **{"Idempotency-Key": f"bare-{cap_id}"}),
                json={
                    "extensionId": ext_id,
                    "capabilityId": cap_id,
                    "releaseSha256": rel["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                    "userConfirmed": True,
                },
            )
            assert r_bare.status_code == 409
            det = r_bare.json()["detail"]
            assert det["error"] == "USER_CONFIRMATION_REQUIRED"
            chal = det["confirmationChallenge"]
            assert chal["extensionId"] == ext_id
            assert chal["capabilityId"] == cap_id
            assert chal["releaseId"] == rel["releaseId"]
            assert chal["artifactSha256"] == rel["artifactSha256"]
            assert chal["payloadSha256"] == canonical_sha256(payload)
            assert chal["configRevision"] == st["configRevision"]
            assert chal["revocationEpoch"] == epoch
            assert chal["expiresAt"]
            assert chal["summary"]
        assert len(svcs["context"].compact_calls) == 0
        assert len(svcs["chat"].sent) == 0

        # 2. Full challenge -> confirm -> execute succeeds once
        payload = {"chatId": "ch-1", "text": "Confirmed message"}
        chal, tok = _challenge_and_confirm(
            client,
            u,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=rel_qp["artifactSha256"],
            epoch=epoch,
            payload=payload,
        )
        # Re-confirming the same challenge fails with 409 CONFIRMATION_ALREADY_USED
        r_reconf = client.post(
            "/v1/ui/v2/capabilities/confirm",
            headers=_hdr(u),
            json={
                "challengeId": chal["challengeId"],
                "extensionId": chal["extensionId"],
                "capabilityId": chal["capabilityId"],
                "artifactSha256": chal["artifactSha256"],
                "payloadSha256": chal["payloadSha256"],
                "configRevision": chal["configRevision"],
                "revocationEpoch": chal["revocationEpoch"],
            },
        )
        assert r_reconf.status_code == 409
        assert r_reconf.json()["detail"]["error"] == "CONFIRMATION_ALREADY_USED"

        # Tampered payload with valid token -> 409 CONFIRMATION_BINDING_MISMATCH (and token NOT consumed by mismatch!)
        r_tamper = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-tamper-1"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": {"chatId": "ch-1", "text": "EVIL TAMPERED MESSAGE"},
                "confirmationToken": tok,
            },
        )
        assert r_tamper.status_code == 409
        assert r_tamper.json()["detail"]["error"] == "CONFIRMATION_BINDING_MISMATCH"
        assert len(svcs["chat"].sent) == 0

        # Valid execution with matching payload -> 200
        r_ok = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-ok-1"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload,
                "confirmationToken": tok,
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        assert r_ok.json()["result"]["sent"] is True
        assert len(svcs["chat"].sent) == 1

        # Replay of consumed token -> 409 CONFIRMATION_ALREADY_USED
        r_replay = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-ok-2"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload,
                "confirmationToken": tok,
            },
        )
        assert r_replay.status_code == 409
        assert r_replay.json()["detail"]["error"] == "CONFIRMATION_ALREADY_USED"
        assert len(svcs["chat"].sent) == 1

        # Unknown / forged token -> 409 CONFIRMATION_INVALID
        r_fake = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-fake-1"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload,
                "confirmationToken": "v2c_forged_token_value",
            },
        )
        assert r_fake.status_code == 409
        assert r_fake.json()["detail"]["error"] == "CONFIRMATION_INVALID"

        # Expired token -> 409 CONFIRMATION_EXPIRED
        _, tok_exp = _challenge_and_confirm(
            client,
            u,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=rel_qp["artifactSha256"],
            epoch=epoch,
            payload=payload,
        )
        # Force expiry in store
        ws_state = store._ws(Scope(TENANT_A, USER_A, WS_A))
        for tk in list(ws_state.confirm_tokens.keys()):
            rec, _ = ws_state.confirm_tokens[tk]
            ws_state.confirm_tokens[tk] = (rec, time.time() - 5.0)
        r_exp = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-exp-1"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload,
                "confirmationToken": tok_exp,
            },
        )
        assert r_exp.status_code == 409
        assert r_exp.json()["detail"]["error"] == "CONFIRMATION_EXPIRED"

        # Token minted before extension disable -> rejected with 403 EXTENSION_NOT_ACTIVE after disable
        _, tok_dis = _challenge_and_confirm(
            client,
            u,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=rel_cm["artifactSha256"],
            epoch=epoch,
            payload={"chatId": "ch-1"},
        )
        st_cur = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
        r_dis = client.post(
            "/v1/ui/v2/extensions/ext.context-meter/disable",
            headers=_hdr(u),
            json={"expectedConfigRevision": st_cur["configRevision"]},
        )
        assert r_dis.status_code == 200
        r_after_dis = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "cmp-after-dis"}),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["revocationEpoch"],
                "payload": {"chatId": "ch-1"},
                "confirmationToken": tok_dis,
            },
        )
        assert r_after_dis.status_code == 403
        assert r_after_dis.json()["detail"]["error"] == "EXTENSION_NOT_ACTIVE"


def test_r11_01_read_only_capabilities_execute_directly_without_confirmation() -> None:
    _, _, raw_client, users, _ = _make_api_env()
    with raw_client as client:
        u = users["a"]
        rels = {ext_id: _activate_ref(client, u, ext_id) for ext_id in sorted(REFERENCE_EXTENSIONS.keys())}
        epoch = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["revocationEpoch"]

        cases = [
            ("ext.context-meter", "context.usage.read", {"chatId": "ch-1"}),
            ("ext.cost-tracker", "usage.summary.read", {"window": "week"}),
            (
                "ext.message-translator",
                "chat.message.translate",
                {"messageId": "m-1", "text": "Hello", "targetLanguage": "ja"},
            ),
            ("ext.agent-progress", "agent.task.read", {"limit": 10}),
            ("ext.quick-prompts", "ui.composer.insert", {"text": "Summarize", "mode": "append"}),
        ]
        for ext_id, cap_id, payload in cases:
            r = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=_hdr(u),
                json={
                    "extensionId": ext_id,
                    "capabilityId": cap_id,
                    "releaseSha256": rels[ext_id]["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                },
            )
            assert r.status_code == 200, f"{cap_id}: {r.text}"
            res = r.json()["result"]
            if cap_id == "context.usage.read":
                assert res["usedTokens"] == 4200 and res["maxTokens"] == 128000 and res["utilizationPct"] == 3.28
            elif cap_id == "usage.summary.read":
                assert res["totalCostUsd"] == 0.42 and res["currency"] == "USD"
            elif cap_id == "chat.message.translate":
                assert res["messageId"] == "m-1" and res["translatedText"] == "[ja] Hello"
            elif cap_id == "agent.task.read":
                assert res["activeCount"] == 1 and len(res["tasks"]) == 2
            elif cap_id == "ui.composer.insert":
                assert res["mode"] == "append" and res["insertedChars"] == len("Summarize")


# ---------------------------------------------------------------------------
# R11-02: Typed Payload Schema Validation & Forbidden Key Rejection + 6 Ref Exts
# ---------------------------------------------------------------------------


def test_r11_02_typed_payload_validation_forbidden_keys_and_reference_extensions() -> None:
    # Verify all 6 reference extensions pass strict v2 manifest validation
    assert len(REFERENCE_EXTENSIONS) == 6
    for ext_id, manifest in REFERENCE_EXTENSIONS.items():
        res = validate_manifest_v2(manifest)
        assert res.valid, f"{ext_id} failed validation: {res.reject_code} {res.message}"

    _, _, raw_client, users, _ = _make_api_env()
    with raw_client as client:
        u = users["a"]
        rels = {ext_id: _activate_ref(client, u, ext_id) for ext_id in sorted(REFERENCE_EXTENSIONS.keys())}
        epoch = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["revocationEpoch"]

        def post_cap(ext_id: str, cap_id: str, payload: dict[str, Any]):
            return client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=_hdr(u),
                json={
                    "extensionId": ext_id,
                    "capabilityId": cap_id,
                    "releaseSha256": rels[ext_id]["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload,
                },
            )

        # Forbidden sensitive / internal keys (top-level and nested) -> 422 INVALID_CAPABILITY_PAYLOAD
        for bad_key in (
            "authorization",
            "Cookie",
            "csrfToken",
            "sessionToken",
            "password",
            "mySecret",
            "apiKey",
            "internalState",
            "otherExtensionStorage",
        ):
            r = post_cap("ext.context-meter", "context.usage.read", {bad_key: "leak"})
            assert r.status_code == 422, f"{bad_key} not rejected: {r.status_code}"
            assert r.json()["detail"]["error"] == "INVALID_CAPABILITY_PAYLOAD"

            r_nested = post_cap("ext.context-meter", "context.usage.read", {"meta": {bad_key: "nested"}})
            assert r_nested.status_code == 422

        # Typed field validation failures -> 422 INVALID_CAPABILITY_PAYLOAD
        bad_payloads = [
            ("ext.context-meter", "context.usage.read", {"chatId": ""}),
            ("ext.context-meter", "context.compact.run", {"targetRatio": 0.05}),
            ("ext.context-meter", "context.compact.run", {"targetRatio": 0.95}),
            ("ext.context-meter", "context.compact.run", {"targetRatio": True}),
            ("ext.cost-tracker", "usage.summary.read", {"window": "decade"}),
            ("ext.message-translator", "chat.message.translate", {"text": "", "targetLanguage": "ja"}),
            ("ext.message-translator", "chat.message.translate", {"text": "hi", "targetLanguage": ""}),
            ("ext.quick-prompts", "ui.composer.insert", {"text": ""}),
            ("ext.quick-prompts", "ui.composer.insert", {"text": "hi", "mode": "overwrite"}),
            ("ext.quick-prompts", "chat.messages.send", {"text": "   "}),
            ("ext.agent-progress", "agent.task.read", {"limit": 0}),
            ("ext.agent-progress", "agent.task.read", {"limit": 101}),
            ("ext.agent-progress", "agent.task.read", {"limit": True}),
        ]
        for ext_id, cap_id, bad_payload in bad_payloads:
            r = post_cap(ext_id, cap_id, bad_payload)
            assert r.status_code == 422, f"{cap_id} {bad_payload} got {r.status_code}: {r.text}"
            assert r.json()["detail"]["error"] == "INVALID_CAPABILITY_PAYLOAD"


# ---------------------------------------------------------------------------
# R11-05: Live PG15 Concurrent Multi-Worker Capability Safety Tests
# ---------------------------------------------------------------------------


def _pg_confirm_token(
    disp: CapabilityDispatcherV2,
    scope: Scope,
    *,
    ext_id: str,
    cap_id: str,
    rel_sha: str,
    epoch: int,
    payload: dict[str, Any],
) -> str:
    with pytest.raises(UiCustomizationV2Error) as exc_c:
        disp.execute(
            scope,
            extension_id=ext_id,
            capability_id=cap_id,
            release_sha256=rel_sha,
            revocation_epoch=epoch,
            payload=payload,
            user_confirmed=True,
        )
    assert exc_c.value.http_status == 409
    assert exc_c.value.code == "USER_CONFIRMATION_REQUIRED"
    chal = exc_c.value.detail["confirmationChallenge"]
    conf = disp.confirm_challenge(
        scope,
        challenge_id=chal["challengeId"],
        extension_id=chal["extensionId"],
        capability_id=chal["capabilityId"],
        artifact_sha256=chal["artifactSha256"],
        payload_sha256=chal["payloadSha256"],
        config_revision=chal["configRevision"],
        revocation_epoch=chal["revocationEpoch"],
    )
    return str(conf["confirmationToken"])


@pytest.mark.pg
def test_r11_05_live_pg15_concurrent_idempotency_outcome_unknown_and_revocation_race(pg: PgEnv) -> None:
    """Live PG15 multi-worker concurrency proof:
    1. Simultaneous identical Idempotency-Key across 2 DB workers -> downstream called ONCE; loser gets 409 IN_PROGRESS.
    2. Same Idempotency-Key with different payload or different capability -> 409 IDEMPOTENCY_KEY_CONFLICT.
    3. Ambiguous downstream TimeoutError -> OUTCOME_UNKNOWN -> retry returns 409 IDEMPOTENCY_OUTCOME_UNKNOWN.
    4. Concurrent replay of same confirmationToken across 2 DB workers -> exactly 1 wins; other gets ALREADY_USED.
    5. Race with extension disable/revocation immediately before downstream -> rejected with 0 downstream side effects.
    """
    t = admin.provision_tenant(pg.owner)
    scope = Scope(tenant_id=t["tenantId"], user_id=t["userId"], workspace_id=t["workspaceId"])

    db1 = Database(pg.dsn["api"], min_size=1, max_size=4)
    db2 = Database(pg.dsn["api"], min_size=1, max_size=4)
    try:
        store1 = PostgresUiCustomizationV2Store(db1)
        store2 = PostgresUiCustomizationV2Store(db2)

        # Activate ext.context-meter and ext.quick-prompts
        rels: dict[str, dict[str, Any]] = {}
        for ext_id in ("ext.context-meter", "ext.quick-prompts"):
            manifest = copy.deepcopy(REFERENCE_EXTENSIONS[ext_id])
            rel = store1.create_release(
                scope,
                extension_id=ext_id,
                version=manifest["version"],
                package_kind="client-ui",
                manifest=manifest,
            )
            store1.approve_release(
                scope,
                release_id=str(rel["releaseId"]),
                expected_artifact_sha256=str(rel["artifactSha256"]),
                approved_capabilities=list(manifest["permissions"]),
            )
            st = store1.get_state(scope)
            store1.activate_release(
                scope,
                release_id=str(rel["releaseId"]),
                expected_artifact_sha256=str(rel["artifactSha256"]),
                expected_config_revision=int(st["configRevision"]),
                expected_revocation_epoch=int(st["revocationEpoch"]),
            )
            rels[ext_id] = rel

        epoch = int(store1.get_state(scope)["revocationEpoch"])
        cm_sha = str(rels["ext.context-meter"]["artifactSha256"])
        qp_sha = str(rels["ext.quick-prompts"]["artifactSha256"])

        # --- Scenario 1: Simultaneous identical Idempotency-Key across 2 workers ---
        entered_downstream = threading.Event()
        release_downstream = threading.Event()
        call_count = 0
        call_lock = threading.Lock()

        class _SlowCompactService:
            def compact(
                self, s: Scope, payload: dict[str, Any], *, idempotency_key: str | None = None
            ) -> dict[str, Any]:
                del s, payload
                nonlocal call_count
                with call_lock:
                    call_count += 1
                    n = call_count
                entered_downstream.set()
                release_downstream.wait(timeout=5.0)
                return {"compacted": True, "callNumber": n, "idempotencyKey": idempotency_key}

        slow_svc = _SlowCompactService()
        disp1 = CapabilityDispatcherV2(store1, context_service=slow_svc, chat_service=_StubChatService())
        disp2 = CapabilityDispatcherV2(store2, context_service=slow_svc, chat_service=_StubChatService())

        tok_w1 = _pg_confirm_token(
            disp1,
            scope,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=cm_sha,
            epoch=epoch,
            payload={"chatId": "c1"},
        )
        tok_w2 = _pg_confirm_token(
            disp2,
            scope,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=cm_sha,
            epoch=epoch,
            payload={"chatId": "c1"},
        )

        def _run_w1() -> dict[str, Any]:
            return disp1.execute(
                scope,
                extension_id="ext.context-meter",
                capability_id="context.compact.run",
                release_sha256=cm_sha,
                revocation_epoch=epoch,
                payload={"chatId": "c1"},
                confirmation_token=tok_w1,
                idempotency_key="pg-race-idem-1",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_run_w1)
            assert entered_downstream.wait(timeout=5.0)
            # Worker 2 fires while Worker 1 is IN_PROGRESS -> MUST get 409 IDEMPOTENCY_IN_PROGRESS
            with pytest.raises(UiCustomizationV2Error) as exc_inprog:
                disp2.execute(
                    scope,
                    extension_id="ext.context-meter",
                    capability_id="context.compact.run",
                    release_sha256=cm_sha,
                    revocation_epoch=epoch,
                    payload={"chatId": "c1"},
                    confirmation_token=tok_w2,
                    idempotency_key="pg-race-idem-1",
                )
            assert exc_inprog.value.http_status == 409
            assert exc_inprog.value.code == "IDEMPOTENCY_IN_PROGRESS"
            release_downstream.set()
            res1 = f1.result(timeout=5.0)

        assert res1["ok"] is True
        assert call_count == 1  # Downstream invoked EXACTLY ONCE!

        # Replay after completion with fresh confirmation token returns cached envelope without re-invoking downstream
        tok_replay = _pg_confirm_token(
            disp2,
            scope,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=cm_sha,
            epoch=epoch,
            payload={"chatId": "c1"},
        )
        res_replay = disp2.execute(
            scope,
            extension_id="ext.context-meter",
            capability_id="context.compact.run",
            release_sha256=cm_sha,
            revocation_epoch=epoch,
            payload={"chatId": "c1"},
            confirmation_token=tok_replay,
            idempotency_key="pg-race-idem-1",
        )
        assert res_replay == res1
        assert call_count == 1

        # --- Scenario 2: Same Idempotency-Key with different payload -> 409 IDEMPOTENCY_KEY_CONFLICT ---
        tok_diff = _pg_confirm_token(
            disp2,
            scope,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=cm_sha,
            epoch=epoch,
            payload={"chatId": "c2-different"},
        )
        with pytest.raises(UiCustomizationV2Error) as exc_conflict:
            disp2.execute(
                scope,
                extension_id="ext.context-meter",
                capability_id="context.compact.run",
                release_sha256=cm_sha,
                revocation_epoch=epoch,
                payload={"chatId": "c2-different"},
                confirmation_token=tok_diff,
                idempotency_key="pg-race-idem-1",
            )
        assert exc_conflict.value.http_status == 409
        assert exc_conflict.value.code == "IDEMPOTENCY_KEY_CONFLICT"

        # --- Scenario 3: Ambiguous downstream TimeoutError -> OUTCOME_UNKNOWN -> retry returns 409 ---
        timeout_calls = 0

        class _TimeoutChatService:
            def send_message(
                self, s: Scope, *, text: str, payload: dict[str, Any], idempotency_key: str | None = None
            ) -> dict[str, Any]:
                del s, text, payload, idempotency_key
                nonlocal timeout_calls
                timeout_calls += 1
                raise TimeoutError("downstream RPC timed out after dispatch")

        disp_timeout = CapabilityDispatcherV2(store1, chat_service=_TimeoutChatService())
        tok_to1 = _pg_confirm_token(
            disp_timeout,
            scope,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=qp_sha,
            epoch=epoch,
            payload={"text": "ping"},
        )
        with pytest.raises(UiCustomizationV2Error) as exc_to:
            disp_timeout.execute(
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload={"text": "ping"},
                confirmation_token=tok_to1,
                idempotency_key="pg-timeout-idem-1",
            )
        assert exc_to.value.http_status == 504
        assert exc_to.value.code == "IDEMPOTENCY_OUTCOME_UNKNOWN"
        assert timeout_calls == 1

        # Retry on Worker 2 with same Idempotency-Key -> 409 IDEMPOTENCY_OUTCOME_UNKNOWN, ZERO re-execution!
        tok_to2 = _pg_confirm_token(
            disp2,
            scope,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=qp_sha,
            epoch=epoch,
            payload={"text": "ping"},
        )
        with pytest.raises(UiCustomizationV2Error) as exc_unk:
            disp2.execute(
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload={"text": "ping"},
                confirmation_token=tok_to2,
                idempotency_key="pg-timeout-idem-1",
            )
        assert exc_unk.value.http_status == 409
        assert exc_unk.value.code == "IDEMPOTENCY_OUTCOME_UNKNOWN"
        assert timeout_calls == 1

        # --- Scenario 4: Concurrent single-use confirmationToken replay across 2 PG workers ---
        shared_chat = _StubChatService()
        disp_c1 = CapabilityDispatcherV2(store1, chat_service=shared_chat)
        disp_c2 = CapabilityDispatcherV2(store2, chat_service=shared_chat)
        single_tok = _pg_confirm_token(
            disp_c1,
            scope,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=qp_sha,
            epoch=epoch,
            payload={"text": "once"},
        )
        barrier = threading.Barrier(2)

        def _race_token(disp: CapabilityDispatcherV2, idem: str) -> str:
            barrier.wait(timeout=5.0)
            try:
                disp.execute(
                    scope,
                    extension_id="ext.quick-prompts",
                    capability_id="chat.messages.send",
                    release_sha256=qp_sha,
                    revocation_epoch=epoch,
                    payload={"text": "once"},
                    confirmation_token=single_tok,
                    idempotency_key=idem,
                )
                return "OK"
            except UiCustomizationV2Error as exc:
                return f"ERR:{exc.http_status}:{exc.code}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_race_token, disp_c1, "pg-tok-race-a")
            fb = pool.submit(_race_token, disp_c2, "pg-tok-race-b")
            outcomes = sorted([fa.result(timeout=5.0), fb.result(timeout=5.0)])
        assert outcomes == ["ERR:409:CONFIRMATION_ALREADY_USED", "OK"]
        assert len(shared_chat.sent) == 1

        # --- Scenario 5: Race with extension revocation/disable right before downstream execution ---
        revoked_chat = _StubChatService()

        class _RevokeBeforeDownstreamStore(PostgresUiCustomizationV2Store):
            def __init__(self, db: Database, *, revoker: PostgresUiCustomizationV2Store) -> None:
                super().__init__(db)
                self._revoker = revoker
                self._triggered = False

            def acquire_idempotency(self, s: Scope, **kwargs: Any) -> tuple[str, dict[str, Any] | None]:
                res = super().acquire_idempotency(s, **kwargs)
                if not self._triggered:
                    self._triggered = True
                    st_now = self._revoker.get_state(s)
                    self._revoker.disable_extension(
                        s, extension_id="ext.quick-prompts", expected_config_revision=int(st_now["configRevision"])
                    )
                return res

        race_store = _RevokeBeforeDownstreamStore(db1, revoker=store2)
        disp_race = CapabilityDispatcherV2(race_store, chat_service=revoked_chat)
        tok_race = _pg_confirm_token(
            disp_race,
            scope,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=qp_sha,
            epoch=epoch,
            payload={"text": "blocked"},
        )
        with pytest.raises(UiCustomizationV2Error) as exc_rev:
            disp_race.execute(
                scope,
                extension_id="ext.quick-prompts",
                capability_id="chat.messages.send",
                release_sha256=qp_sha,
                revocation_epoch=epoch,
                payload={"text": "blocked"},
                confirmation_token=tok_race,
                idempotency_key="pg-revoke-race-1",
            )
        assert exc_rev.value.http_status in (403, 409, 410)
        assert len(revoked_chat.sent) == 0  # ZERO downstream side effects!
    finally:
        db1.close()
        db2.close()
