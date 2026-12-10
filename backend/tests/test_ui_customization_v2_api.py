"""AI Customization Platform 2.0 backend API, Compatibility Engine, Studio 2.0,
Capability Dispatcher, CAS Store, and Threat Model T-01..T-11 tests.
"""

from __future__ import annotations

import copy
from contextlib import contextmanager
from typing import Any

import pytest
from aiagent_api.app import create_app
from aiagent_core.commands import Scope
from aiagent_core.ui_customization_v2 import (
    REFERENCE_EXTENSIONS,
    InMemoryUiCustomizationV2Store,
    PostgresUiCustomizationV2Store,
    UiCustomizationV2Error,
    compose_configuration,
)
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes
from fastapi.testclient import TestClient


class _AuthDb:
    """Minimal Database stub supporting bearer auth and tracking Postgres tx SQL calls."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}
        self.tx_calls: list[tuple[str | None, list[tuple[str, Any]]]] = []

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
        executed: list[tuple[str, Any]] = []
        self.tx_calls.append((tenant, executed))

        class _Cur:
            def execute(self, sql: str, params: Any = None):
                executed.append((sql, params))
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return {"config_revision": 1, "revocation_epoch": 1}

            def fetchall(self) -> list[dict[str, Any]]:
                return []

        yield _Cur()

    @contextmanager
    def conn(self):
        class _Cur:
            def execute(self, sql: str, params: Any = None):
                return self

            def fetchone(self) -> dict[str, Any] | None:
                return None

            def fetchall(self) -> list[dict[str, Any]]:
                return []

        yield _Cur()

    def close(self) -> None:
        return None


class _TestContextService:
    def read_usage(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope, payload
        return {"usedTokens": 4200, "maxTokens": 128000, "usagePct": 3.28}

    def compact(self, scope: Scope, payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
        del scope, payload
        return {"compacted": True, "savedTokens": 1800, "idempotencyKey": idempotency_key}


class _TestUsageService:
    def read_summary(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope, payload
        return {"sessionUsd": 0.14, "monthUsd": 4.82, "requests": 19}


class _TestTranslateService:
    def translate(
        self,
        scope: Scope,
        *,
        text: str,
        target_language: str,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        del scope
        return {
            "translatedText": f"[{target_language}] {text[:max_output_tokens]}",
            "targetLanguage": target_language,
            "nonAgentic": True,
            "maxOutputTokens": max_output_tokens,
        }


class _TestChatService:
    def send_message(
        self,
        scope: Scope,
        *,
        text: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        del scope, text, payload
        return {"queued": True, "messageId": uuid7(), "idempotencyKey": idempotency_key}


class _TestAgentService:
    def read_tasks(self, scope: Scope, payload: dict[str, Any]) -> dict[str, Any]:
        del scope, payload
        return {"activeTasks": [{"id": "task-1", "status": "running", "progress": 60}]}


def _make_env(
    *,
    wire_services: bool = True,
    studio_invoker: Any | None = None,
) -> tuple[_AuthDb, InMemoryUiCustomizationV2Store, TestClient, dict[str, dict[str, str]]]:
    db = _AuthDb()
    store = InMemoryUiCustomizationV2Store()
    users = {
        "a": {
            "token": "tok_v2_a_123456",
            "tenant_id": uuid7(),
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
        "b_same_tenant": {
            "token": "tok_v2_b_123456",
            "tenant_id": "",
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
        "c_other_tenant": {
            "token": "tok_v2_c_123456",
            "tenant_id": uuid7(),
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
    }
    users["b_same_tenant"]["tenant_id"] = users["a"]["tenant_id"]
    for u in users.values():
        db.register_token(u["token"], tenant_id=u["tenant_id"], user_id=u["user_id"], workspace_id=u["workspace_id"])

    app = create_app(db=db)  # type: ignore[arg-type]
    app.state.ui_customization_v2_store = store
    if wire_services:
        app.state.ui_v2_capability_services = {
            "context_service": _TestContextService(),
            "usage_service": _TestUsageService(),
            "translate_service": _TestTranslateService(),
            "chat_service": _TestChatService(),
            "agent_service": _TestAgentService(),
        }
    if studio_invoker is not None:
        app.state.ui_v2_studio_invoker = studio_invoker
    client = TestClient(app)
    return db, store, client, users


def _hdr(user: dict[str, str], **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user['token']}", **extra}


def _obtain_confirmation_token(
    client: TestClient,
    u: dict[str, Any],
    *,
    ext_id: str,
    cap_id: str,
    rel_sha: str,
    epoch: int,
    payload: dict[str, Any] | None = None,
) -> str:
    # Step A: Bare userConfirmed: True MUST be rejected with 409 USER_CONFIRMATION_REQUIRED
    r_chal = client.post(
        "/v1/ui/v2/capabilities/execute",
        headers=_hdr(u),
        json={
            "extensionId": ext_id,
            "capabilityId": cap_id,
            "releaseSha256": rel_sha,
            "revocationEpoch": epoch,
            "payload": payload or {},
            "userConfirmed": True,
        },
    )
    assert r_chal.status_code == 409, r_chal.text
    detail = r_chal.json()["detail"]
    assert detail["error"] == "USER_CONFIRMATION_REQUIRED"
    chal = detail["confirmationChallenge"]
    # Step B: Trusted shell confirms challenge and receives single-use token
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
    return str(r_conf.json()["confirmationToken"])


def _activate_ref_extension(client: TestClient, user: dict[str, str], ext_id: str) -> dict[str, Any]:
    gen = client.post(
        "/v1/ui/v2/studio/generate",
        headers=_hdr(user),
        json={"prompt": f"Create {ext_id}", "extensionId": ext_id},
    )
    assert gen.status_code == 201, gen.text
    rel = gen.json()["release"]

    app_r = client.post(
        f"/v1/ui/v2/releases/{rel['releaseId']}/approve",
        headers=_hdr(user),
        json={"expectedArtifactSha256": rel["artifactSha256"], "approvedCapabilities": rel["permissions"]},
    )
    assert app_r.status_code == 200, app_r.text

    st = client.get("/v1/ui/v2/state", headers=_hdr(user)).json()
    act_r = client.post(
        f"/v1/ui/v2/releases/{rel['releaseId']}/activate",
        headers=_hdr(user),
        json={
            "expectedArtifactSha256": rel["artifactSha256"],
            "expectedConfigRevision": st["configRevision"],
        },
    )
    assert act_r.status_code == 200, act_r.text
    return rel


# ---------------------------------------------------------------------------
# 1. All 6 Reference Extensions Simultaneously Active + Capability Execution
# ---------------------------------------------------------------------------


def test_all_6_reference_extensions_simultaneously_active_and_capabilities() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]

        refs = client.get("/v1/ui/v2/reference-extensions", headers=_hdr(u))
        assert refs.status_code == 200
        assert len(refs.json()["items"]) == 6

        active_rels: dict[str, dict[str, Any]] = {}
        for ext_id in sorted(REFERENCE_EXTENSIONS.keys()):
            active_rels[ext_id] = _activate_ref_extension(client, u, ext_id)

        state = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
        enabled_ids = {i["extensionId"] for i in state["installations"] if i["enabled"]}
        assert enabled_ids == set(REFERENCE_EXTENSIONS.keys())
        epoch = state["revocationEpoch"]

        # Execute capabilities across all 6 active extensions
        def exec_cap(
            ext_id: str,
            cap_id: str,
            payload: dict[str, Any] | None = None,
            *,
            confirmed: bool = False,
            idem: str | None = None,
        ):
            headers = _hdr(u, **({"Idempotency-Key": idem} if idem else {}))
            body_json: dict[str, Any] = {
                "extensionId": ext_id,
                "capabilityId": cap_id,
                "releaseSha256": active_rels[ext_id]["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload or {},
            }
            if confirmed:
                body_json["confirmationToken"] = _obtain_confirmation_token(
                    client,
                    u,
                    ext_id=ext_id,
                    cap_id=cap_id,
                    rel_sha=active_rels[ext_id]["artifactSha256"],
                    epoch=epoch,
                    payload=payload,
                )
            return client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=headers,
                json=body_json,
            )

        assert exec_cap("ext.context-meter", "context.usage.read").status_code == 200
        assert (
            exec_cap("ext.context-meter", "context.compact.run", confirmed=True, idem="idem-compact-1").status_code
            == 200
        )
        assert exec_cap("ext.cost-tracker", "usage.summary.read").status_code == 200
        tr = exec_cap(
            "ext.message-translator", "chat.message.translate", {"text": "Hello world", "targetLanguage": "ja"}
        )
        assert tr.status_code == 200 and tr.json()["result"]["nonAgentic"] is True
        assert exec_cap("ext.quick-prompts", "ui.composer.insert", {"text": "Summarize this"}).status_code == 200
        assert (
            exec_cap(
                "ext.quick-prompts", "storage.kv.set", {"key": "default_prompt", "value": {"text": "Hi"}}
            ).status_code
            == 200
        )
        assert (
            exec_cap("ext.quick-prompts", "storage.kv.get", {"key": "default_prompt"}).json()["result"]["found"] is True
        )
        assert (
            exec_cap(
                "ext.quick-prompts", "chat.messages.send", {"text": "Go"}, confirmed=True, idem="idem-send-1"
            ).status_code
            == 200
        )
        assert exec_cap("ext.agent-progress", "agent.task.read").status_code == 200
        assert exec_cap("ext.custom-home", "ui.navigation.open", {"route": "/workspace"}).status_code == 200


# ---------------------------------------------------------------------------
# 2. Full Lifecycle: Generate -> Preview -> Approve -> Activate -> Patch ->
#    Re-Approve -> LKG -> Disable -> Rollback -> Revoke Cascade -> Export/Import -> Sync
# ---------------------------------------------------------------------------


def test_full_platform_v2_lifecycle_and_revoke_cascade() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]

        # Generate with secret in prompt -> must be redacted
        gen = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={
                "prompt": "Build dashboard with sk-secret1234567890abcdef and Bearer tok_xyz123456",
                "extensionId": "acme.base-kit",
                "requestedCapabilities": ["ui.slot.workspace_panels", "usage.summary.read"],
            },
        )
        assert gen.status_code == 201
        assert "sk-secret" not in gen.text
        assert "tok_xyz" not in gen.text
        rel1 = gen.json()["release"]

        # Preview
        prev = client.post("/v1/ui/v2/compose/preview", headers=_hdr(u), json={"releaseIds": [rel1["releaseId"]]})
        assert prev.status_code == 200 and prev.json()["canActivate"] is True

        # Approve & CAS Activate
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel1['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel1["artifactSha256"], "approvedCapabilities": rel1["permissions"]},
            ).status_code
            == 200
        )

        st0 = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
        act1 = client.post(
            f"/v1/ui/v2/releases/{rel1['releaseId']}/activate",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel1["artifactSha256"], "expectedConfigRevision": st0["configRevision"]},
        )
        assert act1.status_code == 200

        # Patch with stale base SHA -> 409
        stale_patch = client.post(
            "/v1/ui/v2/studio/patch",
            headers=_hdr(u),
            json={
                "baseReleaseId": rel1["releaseId"],
                "expectedBaseArtifactSha256": "0" * 64,
                "prompt": "Add context usage",
            },
        )
        assert stale_patch.status_code == 409

        # Valid Patch adding capability -> forces re-approval
        patch_r = client.post(
            "/v1/ui/v2/studio/patch",
            headers=_hdr(u),
            json={
                "baseReleaseId": rel1["releaseId"],
                "expectedBaseArtifactSha256": rel1["artifactSha256"],
                "prompt": "Add context usage read",
                "addCapabilities": ["context.usage.read"],
            },
        )
        assert patch_r.status_code == 201
        pbody = patch_r.json()
        assert pbody["requiresReapproval"] is True
        assert pbody["permissionEscalated"] is True
        assert pbody["capabilityDelta"] == ["context.usage.read"]
        rel2 = pbody["release"]
        assert rel2["extensionId"] == "acme.base-kit"
        assert rel2["version"] == "1.0.1"

        # Activating patched release before re-approval -> 409 APPROVAL_REQUIRED
        st_cur = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["configRevision"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel2['releaseId']}/activate",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel2["artifactSha256"], "expectedConfigRevision": st_cur},
            ).status_code
            == 409
        )

        # Re-approve & activate patched release
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel2['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel2["artifactSha256"], "approvedCapabilities": rel2["permissions"]},
            ).status_code
            == 200
        )
        st_cur2 = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["configRevision"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel2['releaseId']}/activate",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel2["artifactSha256"], "expectedConfigRevision": st_cur2},
            ).status_code
            == 200
        )

        # Promote LKG
        lkg = client.post("/v1/ui/v2/lkg/promote", headers=_hdr(u), json={})
        assert lkg.status_code == 200 and lkg.json()["lkgSnapshotId"]

        # Disable extension
        dis = client.post("/v1/ui/v2/extensions/acme.base-kit/disable", headers=_hdr(u), json={})
        assert dis.status_code == 200

        # Rollback without confirmReauth -> 403
        assert client.post("/v1/ui/v2/rollback", headers=_hdr(u), json={"confirmReauth": False}).status_code == 403

        # Rollback with confirmReauth -> restores LKG
        rb = client.post("/v1/ui/v2/rollback", headers=_hdr(u), json={"confirmReauth": True})
        assert rb.status_code == 200
        st_after_rb = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()
        assert any(i["extensionId"] == "acme.base-kit" and i["enabled"] for i in st_after_rb["installations"])

        # Install dependent extension `acme.child-addon` depending on `acme.base-kit ^1.0.0`
        child_manifest = {
            "schemaVersion": 2,
            "tier": 1,
            "extensionId": "acme.child-addon",
            "publisher": "acme",
            "name": "child-addon",
            "displayName": "Child Addon",
            "version": "1.0.0",
            "minHostVersion": "2.0.0",
            "kind": "ui-extension",
            "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
            "permissions": ["ui.slot.home_widgets"],
            "dependencies": {"acme.base-kit": "^1.0.0"},
            "contributes": {
                "slots": [
                    {"contributionId": "child-w", "slotId": "home.widgets", "mutation": "append", "title": "Child"}
                ]
            },
            "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
        }
        c_rel = client.post("/v1/ui/v2/releases", headers=_hdr(u), json={"manifest": child_manifest}).json()["release"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{c_rel['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": c_rel["artifactSha256"], "approvedCapabilities": c_rel["permissions"]},
            ).status_code
            == 200
        )
        st_crel = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["configRevision"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{c_rel['releaseId']}/activate",
                headers=_hdr(u),
                json={"expectedArtifactSha256": c_rel["artifactSha256"], "expectedConfigRevision": st_crel},
            ).status_code
            == 200
        )

        # Revoke base release -> increments revocationEpoch AND cascade-disables acme.child-addon!
        rev = client.post(
            f"/v1/ui/v2/releases/{rel2['releaseId']}/revoke",
            headers=_hdr(u),
            json={"reason": "security_advisory"},
        )
        assert rev.status_code == 200
        rbody = rev.json()
        assert rbody["revocationEpoch"] == 2
        assert "acme.child-addon" in rbody["cascadeDisabled"]

        # Export (sanitized) & Import (lands as PENDING_APPROVAL, never auto-active)
        exp = client.get(f"/v1/ui/v2/releases/{c_rel['releaseId']}/export", headers=_hdr(u))
        assert exp.status_code == 200
        exp_doc = exp.json()
        assert u["tenant_id"] not in json_dump(exp_doc)
        imp = client.post("/v1/ui/v2/releases/import", headers=_hdr(u), json=exp_doc)
        assert imp.status_code == 201 and imp.json()["release"]["status"] == "PENDING_APPROVAL"

        # Device sync with stale epoch -> mustPurgeRevokedState=True
        sync_r = client.post(
            "/v1/ui/v2/devices/sync",
            headers=_hdr(u),
            json={
                "deviceId": "dev-win-1",
                "platform": "windows",
                "appliedConfigRevision": 1,
                "appliedRevocationEpoch": 1,
                "deviceOverrides": {"density": "compact", "fontScale": 1.1},
            },
        )
        assert sync_r.status_code == 200
        assert sync_r.json()["mustPurgeRevokedState"] is True

        # Marketplace explicit publish & install
        pub = client.post(
            "/v1/ui/v2/marketplace/publish",
            headers=_hdr(u),
            json={"releaseId": c_rel["releaseId"], "visibility": "workspace", "license": "MIT"},
        )
        assert pub.status_code == 201
        pkg_id = pub.json()["package"]["id"]
        listed = client.get("/v1/ui/v2/marketplace/packages?visibility=workspace", headers=_hdr(u))
        assert listed.status_code == 200 and len(listed.json()["items"]) == 1
        inst_r = client.post(f"/v1/ui/v2/marketplace/packages/{pkg_id}/install", headers=_hdr(u))
        assert inst_r.status_code == 201 and inst_r.json()["release"]["status"] == "PENDING_APPROVAL"


def json_dump(obj: Any) -> str:
    import json

    return json.dumps(obj)


# ---------------------------------------------------------------------------
# 3. CAS 409, Digest Tamper, Cross-Tenant Isolation, & Device Override Block
# ---------------------------------------------------------------------------


def test_cas_conflict_digest_tamper_cross_tenant_and_device_override_block() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        ua, ub, uc = users["a"], users["b_same_tenant"], users["c_other_tenant"]

        rel = _activate_ref_extension(client, ua, "ext.cost-tracker")

        # CAS 409 on stale expectedConfigRevision
        cas_fail = client.post(
            "/v1/ui/v2/extensions/ext.cost-tracker/disable",
            headers=_hdr(ua),
            json={"expectedConfigRevision": 999},
        )
        assert cas_fail.status_code == 409
        assert cas_fail.json()["detail"]["error"] == "CONFIG_REVISION_CONFLICT"

        # Digest tamper on approve -> 409
        gen2 = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(ua),
            json={"prompt": "Cost tracker v2", "extensionId": "ext.cost-tracker", "version": "1.1.0"},
        ).json()["release"]
        tamper = client.post(
            f"/v1/ui/v2/releases/{gen2['releaseId']}/approve",
            headers=_hdr(ua),
            json={"expectedArtifactSha256": "f" * 64, "approvedCapabilities": gen2["permissions"]},
        )
        assert tamper.status_code == 409

        # Digest tamper on capability execution -> 409
        cap_tamper = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(ua),
            json={
                "extensionId": "ext.cost-tracker",
                "capabilityId": "usage.summary.read",
                "releaseSha256": "f" * 64,
                "revocationEpoch": 1,
            },
        )
        assert cap_tamper.status_code == 409

        # Cross-owner (same tenant) and cross-tenant isolation -> 404 / 403
        for other in (ub, uc):
            assert client.get(f"/v1/ui/v2/releases/{rel['releaseId']}/export", headers=_hdr(other)).status_code == 404
            assert (
                client.post(
                    "/v1/ui/v2/capabilities/execute",
                    headers=_hdr(other),
                    json={
                        "extensionId": "ext.cost-tracker",
                        "capabilityId": "usage.summary.read",
                        "releaseSha256": rel["artifactSha256"],
                        "revocationEpoch": 1,
                    },
                ).status_code
                == 403
            )

        # Device override attempting to escalate permissions -> 403 FORBIDDEN_DEVICE_OVERRIDE
        bad_override = client.post(
            "/v1/ui/v2/devices/sync",
            headers=_hdr(ua),
            json={
                "deviceId": "dev-ios-1",
                "platform": "ios",
                "deviceOverrides": {"permissions": ["context.compact.run"]},
            },
        )
        assert bad_override.status_code == 403
        assert bad_override.json()["detail"]["error"] == "FORBIDDEN_DEVICE_OVERRIDE"


# ---------------------------------------------------------------------------
# 4. Threat T-11 (Translate Size/Rate Cap, Compact Confirm/Idempotency) & KV Caps
# ---------------------------------------------------------------------------


def test_threat_t11_translate_and_compact_and_kv_quotas() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]

        rel_cm = _activate_ref_extension(client, u, "ext.context-meter")
        rel_tr = _activate_ref_extension(client, u, "ext.message-translator")

        # Compact without confirmationToken (even with bare userConfirmed: True) -> 409 USER_CONFIRMATION_REQUIRED
        r1 = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "k1"}),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": 1,
                "userConfirmed": True,
            },
        )
        assert r1.status_code == 409
        assert r1.json()["detail"]["error"] == "USER_CONFIRMATION_REQUIRED"

        # Compact with valid confirmationToken but without Idempotency-Key -> 400
        tok_no_idem = _obtain_confirmation_token(
            client,
            u,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=rel_cm["artifactSha256"],
            epoch=1,
        )
        r2 = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": 1,
                "confirmationToken": tok_no_idem,
            },
        )
        assert r2.status_code == 400

        # Translate > 16 KiB -> 413 INPUT_TOO_LARGE
        big_tr = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.message-translator",
                "capabilityId": "chat.message.translate",
                "releaseSha256": rel_tr["artifactSha256"],
                "revocationEpoch": 1,
                "payload": {"text": "x" * 16_385, "targetLanguage": "ja"},
            },
        )
        assert big_tr.status_code == 413

        # Translate rate limit (20/min -> 21st returns 429)
        for i in range(20):
            ok_r = client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=_hdr(u),
                json={
                    "extensionId": "ext.message-translator",
                    "capabilityId": "chat.message.translate",
                    "releaseSha256": rel_tr["artifactSha256"],
                    "revocationEpoch": 1,
                    "payload": {"text": f"msg {i}", "targetLanguage": "ja"},
                },
            )
            assert ok_r.status_code == 200
        rl_r = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.message-translator",
                "capabilityId": "chat.message.translate",
                "releaseSha256": rel_tr["artifactSha256"],
                "revocationEpoch": 1,
                "payload": {"text": "msg 21", "targetLanguage": "ja"},
            },
        )
        assert rl_r.status_code == 429

        # Activate ext.quick-prompts and acme.kv-helper before direct KV calls (P0-4)
        _activate_ref_extension(client, u, "ext.quick-prompts")
        kv2_gen = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={
                "prompt": "KV quota helper",
                "extensionId": "acme.kv-helper",
                "requestedCapabilities": ["ui.slot.workspace_panels", "storage.kv.get", "storage.kv.set"],
            },
        )
        assert kv2_gen.status_code == 201
        kv2_rel = kv2_gen.json()["release"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{kv2_rel['releaseId']}/approve",
                headers=_hdr(u),
                json={
                    "expectedArtifactSha256": kv2_rel["artifactSha256"],
                    "approvedCapabilities": kv2_rel["permissions"],
                },
            ).status_code
            == 200
        )
        kv2_rev = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["configRevision"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{kv2_rel['releaseId']}/activate",
                headers=_hdr(u),
                json={"expectedArtifactSha256": kv2_rel["artifactSha256"], "expectedConfigRevision": kv2_rev},
            ).status_code
            == 200
        )

        # KV caps: >16 KiB single key -> 413; >64 KiB total -> 413; >32 keys -> 413; secret key -> 400
        assert (
            client.put(
                "/v1/ui/v2/kv/ext.quick-prompts/api_key_leak",
                headers=_hdr(u),
                json={"value": "abc"},
            ).status_code
            == 400
        )

        assert (
            client.put(
                "/v1/ui/v2/kv/ext.quick-prompts/too_big",
                headers=_hdr(u),
                json={"value": "a" * 17_000},
            ).status_code
            == 413
        )

        # 4 keys x 15 KiB = 60 KiB OK, 5th key -> 75 KiB > 64 KiB -> 413
        for i in range(4):
            assert (
                client.put(
                    f"/v1/ui/v2/kv/ext.quick-prompts/chunk_{i}",
                    headers=_hdr(u),
                    json={"value": "b" * 15_000},
                ).status_code
                == 200
            )
        assert (
            client.put(
                "/v1/ui/v2/kv/ext.quick-prompts/chunk_4",
                headers=_hdr(u),
                json={"value": "b" * 15_000},
            ).status_code
            == 413
        )

        # 32 keys cap on another extension
        for i in range(32):
            assert (
                client.put(
                    f"/v1/ui/v2/kv/acme.kv-helper/k_{i}",
                    headers=_hdr(u),
                    json={"value": i},
                ).status_code
                == 200
            )
        assert (
            client.put(
                "/v1/ui/v2/kv/acme.kv-helper/k_32",
                headers=_hdr(u),
                json={"value": 32},
            ).status_code
            == 413
        )


# ---------------------------------------------------------------------------
# 5. Compatibility Engine: Event Cycle, Exclusive Slot, Protected Slot & Postgres Lock
# ---------------------------------------------------------------------------


def test_compatibility_event_cycle_exclusive_slot_protected_slot_and_pg_lock() -> None:
    def _mk(
        ext_id: str, slot_id: str, mutation: str = "append", events: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return {
            "releaseId": uuid7(),
            "extensionId": ext_id,
            "version": "1.0.0",
            "artifactSha256": "a" * 64,
            "events": events,
            "manifest": {
                "schemaVersion": 2,
                "tier": 1,
                "extensionId": ext_id,
                "publisher": ext_id.split(".", 1)[0],
                "name": ext_id.split(".")[1],
                "displayName": ext_id,
                "version": "1.0.0",
                "minHostVersion": "2.0.0",
                "kind": "ui-extension",
                "platforms": ["desktop_egui"],
                "permissions": ["ui.slot.home_widgets"],
                "contributes": {
                    "slots": [{"contributionId": "c1", "slotId": slot_id, "mutation": mutation, "title": "T"}]
                },
                "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
            },
        }

    # 1. Event cycle A -> B -> A => BLOCKED
    cyc_plan = compose_configuration(
        [
            _mk("acme.ext-a", "home.widgets", events={"publishes": ["evt:a"], "subscribes": ["evt:b"]}),
            _mk("acme.ext-b", "home.widgets", events={"publishes": ["evt:b"], "subscribes": ["evt:a"]}),
        ]
    )
    assert cyc_plan["status"] == "BLOCKED"
    assert any(d["code"] == "EVENT_CYCLE_DETECTED" for d in cyc_plan["diagnostics"])

    # 2. Exclusive slot conflict => USER_DECISION, resolved with exclusive_owners
    ex1 = _mk("acme.home-one", "home.layout", mutation="replace")
    ex2 = _mk("acme.home-two", "home.layout", mutation="replace")
    conflict_plan = compose_configuration([ex1, ex2])
    assert conflict_plan["status"] == "USER_DECISION"
    assert not conflict_plan["canActivate"]

    resolved_plan = compose_configuration([ex1, ex2], exclusive_owners={"home.layout": "acme.home-one"})
    assert resolved_plan["canActivate"] is True
    assert [e["extensionId"] for e in resolved_plan["slots"]["home.layout"]] == ["acme.home-one"]

    # 3. Protected slot => BLOCKED
    prot_plan = compose_configuration([_mk("acme.evil", "protected.approval")])
    assert prot_plan["status"] == "BLOCKED"
    assert not prot_plan["canActivate"]

    # 4. PostgresUiCustomizationV2Store is standalone (does NOT subclass InMemoryUiCustomizationV2Store)
    assert not issubclass(PostgresUiCustomizationV2Store, InMemoryUiCustomizationV2Store)


# ---------------------------------------------------------------------------
# 6. Remediation P0 & P1 Security, Authorization, Theme, CAS & Studio Tests
# ---------------------------------------------------------------------------


def test_p0_3_unwired_capabilities_return_501_and_navigation_allowlist() -> None:
    _, _, raw_client, users = _make_env(wire_services=False)
    with raw_client as client:
        u = users["a"]
        rels = {ext_id: _activate_ref_extension(client, u, ext_id) for ext_id in sorted(REFERENCE_EXTENSIONS.keys())}
        epoch = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["revocationEpoch"]

        def exec_cap(
            ext_id: str,
            cap_id: str,
            payload: dict[str, Any] | None = None,
            *,
            confirmed: bool = False,
            idem: str | None = None,
        ):
            headers = _hdr(u, **({"Idempotency-Key": idem} if idem else {}))
            body_json: dict[str, Any] = {
                "extensionId": ext_id,
                "capabilityId": cap_id,
                "releaseSha256": rels[ext_id]["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": payload or {},
            }
            if confirmed:
                body_json["confirmationToken"] = _obtain_confirmation_token(
                    client,
                    u,
                    ext_id=ext_id,
                    cap_id=cap_id,
                    rel_sha=rels[ext_id]["artifactSha256"],
                    epoch=epoch,
                    payload=payload,
                )
            return client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=headers,
                json=body_json,
            )

        # Unwired backend service capabilities must honestly return 501 CAPABILITY_UNAVAILABLE
        for ext_id, cap_id, payload, confirmed, idem in [
            ("ext.context-meter", "context.usage.read", {}, False, None),
            ("ext.context-meter", "context.compact.run", {}, True, "idem-501-1"),
            ("ext.cost-tracker", "usage.summary.read", {}, False, None),
            ("ext.message-translator", "chat.message.translate", {"text": "hi", "targetLanguage": "ja"}, False, None),
            ("ext.quick-prompts", "chat.messages.send", {"text": "hello"}, True, "idem-501-2"),
            ("ext.agent-progress", "agent.task.read", {}, False, None),
        ]:
            resp = exec_cap(ext_id, cap_id, payload, confirmed=confirmed, idem=idem)
            assert resp.status_code == 501, f"{cap_id} got {resp.status_code}: {resp.text}"
            assert resp.json()["detail"]["error"] == "CAPABILITY_UNAVAILABLE"

        # Real KV & UI intents still work without external service hooks
        assert exec_cap("ext.quick-prompts", "storage.kv.set", {"key": "k1", "value": {"a": 1}}).status_code == 200
        assert exec_cap("ext.quick-prompts", "storage.kv.get", {"key": "k1"}).json()["result"]["found"] is True
        assert (
            exec_cap("ext.quick-prompts", "ui.composer.insert", {"text": "hello"}).json()["result"]["intent"]
            == "ui.composer.insert"
        )

        # Strict ui.navigation.open allowlist
        for ok_route in ("/chat", "/workspace", "/settings", "/studio", "/ext/ext.custom-home/main"):
            r = exec_cap("ext.custom-home", "ui.navigation.open", {"route": ok_route})
            assert r.status_code == 200, f"{ok_route}: {r.text}"
            assert r.json()["result"]["navigateTo"] == ok_route
        for bad_route in ("javascript:alert(1)", "https://evil.com", "//evil.com/x", "/admin", "/chat/../secret"):
            r = exec_cap("ext.custom-home", "ui.navigation.open", {"route": bad_route})
            assert r.status_code == 400, f"{bad_route} unexpectedly allowed: {r.status_code}"
            assert r.json()["detail"]["error"] == "INVALID_NAVIGATION_ROUTE"


def test_p0_4_kv_authorization_and_recursive_secret_filtering() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]

        # Inactive extension -> 403
        assert client.get("/v1/ui/v2/kv/ext.quick-prompts", headers=_hdr(u)).status_code == 403
        assert client.put("/v1/ui/v2/kv/ext.quick-prompts/k1", headers=_hdr(u), json={"value": "x"}).status_code == 403

        # Active extension WITHOUT storage.kv.* permissions -> 403
        _activate_ref_extension(client, u, "ext.cost-tracker")
        assert client.get("/v1/ui/v2/kv/ext.cost-tracker", headers=_hdr(u)).status_code == 403
        assert client.put("/v1/ui/v2/kv/ext.cost-tracker/k1", headers=_hdr(u), json={"value": "x"}).status_code == 403

        # Active extension WITH storage.kv.get & storage.kv.set -> allowed for safe values
        _activate_ref_extension(client, u, "ext.quick-prompts")
        assert (
            client.put(
                "/v1/ui/v2/kv/ext.quick-prompts/safe_k", headers=_hdr(u), json={"value": {"items": [1, 2]}}
            ).status_code
            == 200
        )
        assert client.get("/v1/ui/v2/kv/ext.quick-prompts/safe_k", headers=_hdr(u)).status_code == 200

        # Nested forbidden keys and secret value patterns -> 400 UNSAFE_KV_VALUE
        unsafe_payloads = [
            {"nested": {"password": "abc"}},
            {"list": [{"api_key": "123"}]},
            {"deep": {"private_key": "pem"}},
            {"gh": "ghp_1234567890abcdef1234567890"},
            {"gh2": "github_pat_1234567890abcdef_123456"},
            {"google": ["AIzaSyD-1234567890abcdefghijk"]},
            {"slack": "xoxb-1234567890-abcdef"},
            {"openai": "sk-proj1234567890abcdef"},
            {"jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.sig"},
            {"auth": "Bearer abcdefgh12345678"},
        ]
        for idx, bad_val in enumerate(unsafe_payloads):
            r = client.put(f"/v1/ui/v2/kv/ext.quick-prompts/bad_{idx}", headers=_hdr(u), json={"value": bad_val})
            assert r.status_code == 400, f"payload {idx} ({bad_val}) got {r.status_code}"


def test_p1_1_client_theme_strict_validation() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]

        # Valid theme passes
        ok_theme = {
            "schemaVersion": 2,
            "tier": 0,
            "extensionId": "acme.solar-theme",
            "displayName": "Solar Theme",
            "version": "1.0.0",
            "colors": {"background": "#0f172a", "text": "#f8fafc", "primary": "#38bdf8"},
        }
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "acme.solar-theme",
                    "version": "1.0.0",
                    "packageKind": "client-theme",
                    "manifest": ok_theme,
                },
            ).status_code
            == 201
        )

        # Reserved prefix rejected
        bad_prefix = dict(ok_theme, extensionId="system.evil-theme")
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "system.evil-theme",
                    "version": "1.0.0",
                    "packageKind": "client-theme",
                    "manifest": bad_prefix,
                },
            ).status_code
            == 422
        )

        # Low contrast rejected (<4.5:1)
        low_contrast = dict(ok_theme, colors={"background": "#ffffff", "text": "#eeeeee"})
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "acme.solar-theme",
                    "version": "1.0.1",
                    "packageKind": "client-theme",
                    "manifest": low_contrast,
                },
            ).status_code
            == 422
        )

        # Unknown token key rejected
        bad_token = dict(ok_theme, colors={"background": "#0f172a", "text": "#f8fafc", "evilToken": "#ffffff"})
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "acme.solar-theme",
                    "version": "1.0.2",
                    "packageKind": "client-theme",
                    "manifest": bad_token,
                },
            ).status_code
            == 422
        )

        # External URL / HTML injection rejected
        bad_url = dict(ok_theme, description="url(https://evil.example/a.css)")
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "acme.solar-theme",
                    "version": "1.0.3",
                    "packageKind": "client-theme",
                    "manifest": bad_url,
                },
            ).status_code
            == 422
        )
        bad_xss = dict(ok_theme, displayName="<script>alert(1)</script>")
        assert (
            client.post(
                "/v1/ui/v2/releases",
                headers=_hdr(u),
                json={
                    "extensionId": "acme.solar-theme",
                    "version": "1.0.4",
                    "packageKind": "client-theme",
                    "manifest": bad_xss,
                },
            ).status_code
            == 422
        )


def test_p1_3_strict_approval_import_and_marketplace_digests() -> None:
    _, store, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]
        rel = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={"prompt": "Cost tracker", "extensionId": "ext.cost-tracker"},
        ).json()["release"]

        # Mismatched approvedCapabilities -> 409
        r_bad_caps = client.post(
            f"/v1/ui/v2/releases/{rel['releaseId']}/approve",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel["artifactSha256"], "approvedCapabilities": ["ui.slot.chat_header"]},
        )
        assert r_bad_caps.status_code == 409

        # Exact approvedCapabilities -> 200
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel["artifactSha256"], "approvedCapabilities": rel["permissions"]},
            ).status_code
            == 200
        )

        # Re-approving an already APPROVED release -> 409 INVALID_RELEASE_STATE
        assert (
            client.post(
                f"/v1/ui/v2/releases/{rel['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": rel["artifactSha256"], "approvedCapabilities": rel["permissions"]},
            ).status_code
            == 409
        )

        # Import without artifactSha256 -> 422
        exported = client.get(f"/v1/ui/v2/releases/{rel['releaseId']}/export", headers=_hdr(u)).json()
        no_sha = dict(exported)
        no_sha.pop("artifactSha256")
        assert client.post("/v1/ui/v2/releases/import", headers=_hdr(u), json=no_sha).status_code == 422

        # Marketplace install re-verifies SHA-256
        pub = client.post(
            "/v1/ui/v2/marketplace/publish",
            headers=_hdr(u),
            json={"releaseId": rel["releaseId"], "visibility": "private"},
        )
        assert pub.status_code == 201
        pkg_id = pub.json()["package"]["id"]
        # Tamper stored manifest in-memory to verify install re-checks SHA-256
        sc = Scope(tenant_id=u["tenant_id"], user_id=u["user_id"], workspace_id=u["workspace_id"])
        store._ws(sc).marketplace[pkg_id]["manifest"]["displayName"] = "Tampered!"
        assert client.post(f"/v1/ui/v2/marketplace/packages/{pkg_id}/install", headers=_hdr(u)).status_code == 409


def test_p1_4_strict_cas_and_active_only_disable_cascade() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]
        base = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={"prompt": "Base", "extensionId": "acme.base-p14"},
        ).json()["release"]
        assert (
            client.post(
                f"/v1/ui/v2/releases/{base['releaseId']}/approve",
                headers=_hdr(u),
                json={"expectedArtifactSha256": base["artifactSha256"], "approvedCapabilities": base["permissions"]},
            ).status_code
            == 200
        )

        # Omitting expectedConfigRevision -> 422
        assert (
            client.post(
                f"/v1/ui/v2/releases/{base['releaseId']}/activate",
                headers=_hdr(u),
                json={"expectedArtifactSha256": base["artifactSha256"]},
            ).status_code
            == 422
        )

        # Stale expectedRevocationEpoch -> 409
        assert (
            client.post(
                f"/v1/ui/v2/releases/{base['releaseId']}/activate",
                headers=_hdr(u),
                json={
                    "expectedArtifactSha256": base["artifactSha256"],
                    "expectedConfigRevision": 1,
                    "expectedRevocationEpoch": 99,
                },
            ).status_code
            == 409
        )

        # Valid activate
        act = client.post(
            f"/v1/ui/v2/releases/{base['releaseId']}/activate",
            headers=_hdr(u),
            json={
                "expectedArtifactSha256": base["artifactSha256"],
                "expectedConfigRevision": 1,
                "expectedRevocationEpoch": 1,
            },
        )
        assert act.status_code == 200
        snap_sha = act.json()["snapshot"]["snapshotSha256"]

        # Create active child depending on base + an INACTIVE stale release depending on base
        child_m = {
            "schemaVersion": 2,
            "tier": 1,
            "extensionId": "acme.active-child",
            "publisher": "acme",
            "name": "active-child",
            "displayName": "Active Child",
            "version": "1.0.0",
            "minHostVersion": "2.0.0",
            "kind": "ui-extension",
            "platforms": ["desktop_egui"],
            "permissions": ["ui.slot.home_widgets"],
            "dependencies": {"acme.base-p14": "^1.0.0"},
            "contributes": {
                "slots": [{"contributionId": "c1", "slotId": "home.widgets", "mutation": "append", "title": "C"}]
            },
            "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
        }
        stale_m = dict(child_m, extensionId="acme.inactive-child", name="inactive-child", displayName="Inactive Child")
        client.post("/v1/ui/v2/releases", headers=_hdr(u), json={"manifest": stale_m})  # never activated

        c_rel = client.post("/v1/ui/v2/releases", headers=_hdr(u), json={"manifest": child_m}).json()["release"]
        client.post(
            f"/v1/ui/v2/releases/{c_rel['releaseId']}/approve",
            headers=_hdr(u),
            json={"expectedArtifactSha256": c_rel["artifactSha256"], "approvedCapabilities": c_rel["permissions"]},
        )
        # Wrong expectedSnapshotSha256 -> 409
        assert (
            client.post(
                f"/v1/ui/v2/releases/{c_rel['releaseId']}/activate",
                headers=_hdr(u),
                json={
                    "expectedArtifactSha256": c_rel["artifactSha256"],
                    "expectedConfigRevision": 2,
                    "expectedSnapshotSha256": "0" * 64,
                },
            ).status_code
            == 409
        )
        # Correct expectedSnapshotSha256 -> 200
        assert (
            client.post(
                f"/v1/ui/v2/releases/{c_rel['releaseId']}/activate",
                headers=_hdr(u),
                json={
                    "expectedArtifactSha256": c_rel["artifactSha256"],
                    "expectedConfigRevision": 2,
                    "expectedSnapshotSha256": snap_sha,
                },
            ).status_code
            == 200
        )

        # Disable base cascades ONLY to active child (not inactive-child)
        dis = client.post(
            "/v1/ui/v2/extensions/acme.base-p14/disable", headers=_hdr(u), json={"expectedConfigRevision": 3}
        )
        assert dis.status_code == 200
        assert dis.json()["cascadeDisabled"] == ["acme.active-child"]


def test_p1_5_min_host_version_repeat_cap_and_preview_limit() -> None:
    _, _, raw_client, users = _make_env()
    with raw_client as client:
        u = users["a"]
        # /compose/preview rejects >64 releaseIds
        r_many = client.post(
            "/v1/ui/v2/compose/preview", headers=_hdr(u), json={"releaseIds": [uuid7() for _ in range(65)]}
        )
        assert r_many.status_code == 422
        assert r_many.json()["detail"]["error"] == "TOO_MANY_RELEASE_IDS"

    # minHostVersion > host_policy_version -> HOST_VERSION_TOO_OLD
    rel_future = {
        "releaseId": uuid7(),
        "extensionId": "acme.future-ext",
        "version": "1.0.0",
        "artifactSha256": "a" * 64,
        "manifest": {
            "schemaVersion": 2,
            "tier": 1,
            "extensionId": "acme.future-ext",
            "publisher": "acme",
            "name": "future-ext",
            "displayName": "Future",
            "version": "1.0.0",
            "minHostVersion": "3.0.0",
            "kind": "ui-extension",
            "platforms": ["desktop_egui"],
            "permissions": ["ui.slot.home_widgets"],
            "contributes": {
                "slots": [{"contributionId": "c1", "slotId": "home.widgets", "mutation": "append", "title": "F"}]
            },
            "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
        },
    }
    plan_future = compose_configuration([rel_future], host_policy_version="2.0.0")
    assert plan_future["status"] == "BLOCKED"
    assert any(d["code"] == "HOST_VERSION_TOO_OLD" for d in plan_future["diagnostics"])

    # Expanded repeat nodes > 2048 across multiple extensions -> GLOBAL_EXPANDED_NODES_EXCEEDED
    def _mk_repeat_ext(idx: int) -> dict[str, Any]:
        ext_id = f"acme.rep-{idx}"
        return {
            "releaseId": uuid7(),
            "extensionId": ext_id,
            "version": "1.0.0",
            "artifactSha256": "b" * 64,
            "manifest": {
                "schemaVersion": 2,
                "tier": 1,
                "extensionId": ext_id,
                "publisher": "acme",
                "name": f"rep-{idx}",
                "displayName": f"Rep {idx}",
                "version": "1.0.0",
                "minHostVersion": "2.0.0",
                "kind": "ui-extension",
                "platforms": ["desktop_egui"],
                "permissions": ["ui.slot.home_widgets"],
                "contributes": {
                    "slots": [
                        {
                            "contributionId": f"c{idx}",
                            "slotId": "home.widgets",
                            "mutation": "append",
                            "title": f"Rep {idx}",
                            "surface": {
                                "schemaVersion": 2,
                                "catalog": "aiagent.rich.v2",
                                "surfaceId": f"surf-rep-{idx}",
                                "revision": 1,
                                "root": "root",
                                "fallbackText": "ok",
                                "actions": [],
                                "nodes": [
                                    {
                                        "id": "root",
                                        "kind": "List",
                                        "repeat": {"source": {"$ref": "/data/items"}, "maxItems": 64},
                                        "children": ["r1", "r2", "r3", "r4", "r5", "r6", "r7"],
                                    },
                                    {"id": "r1", "kind": "Text", "props": {"text": "a"}},
                                    {"id": "r2", "kind": "Text", "props": {"text": "b"}},
                                    {"id": "r3", "kind": "Text", "props": {"text": "c"}},
                                    {"id": "r4", "kind": "Text", "props": {"text": "d"}},
                                    {"id": "r5", "kind": "Text", "props": {"text": "e"}},
                                    {"id": "r6", "kind": "Text", "props": {"text": "f"}},
                                    {"id": "r7", "kind": "Text", "props": {"text": "g"}},
                                ],
                            },
                        }
                    ]
                },
                "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
            },
        }

    # Each surface expands to 1 + 5*100 = 501 nodes (<= 512 per surface); 5 of them = 2505 > 2048 global cap!
    plan_rep = compose_configuration([_mk_repeat_ext(i) for i in range(5)])
    assert plan_rep["status"] == "BLOCKED"
    assert any(d["code"] == "GLOBAL_EXPANDED_NODES_EXCEEDED" for d in plan_rep["diagnostics"])


def test_studio_v2_invoker_hook_generation_mode() -> None:
    # 1. Without invoker -> deterministic_template
    _, _, raw_client1, users1 = _make_env(studio_invoker=None)
    with raw_client1 as client1:
        r1 = client1.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(users1["a"]),
            json={"prompt": "Show my active workspace summary", "extensionId": "acme.det-ext"},
        )
        assert r1.status_code == 201
        assert r1.json()["generationMode"] == "deterministic_template"

    # 2. With mock StudioModelInvoker returning valid manifest -> llm_gateway
    class _MockStudioInvoker:
        def studio_complete(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {
                "manifest": {
                    "schemaVersion": 2,
                    "tier": 1,
                    "extensionId": "acme.llm-ext",
                    "publisher": "acme",
                    "name": "llm-ext",
                    "displayName": "LLM Generated Panel",
                    "version": "1.0.0",
                    "minHostVersion": "2.0.0",
                    "kind": "ui-extension",
                    "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
                    "permissions": ["ui.slot.workspace_panels", "usage.summary.read"],
                    "contributes": {
                        "slots": [
                            {
                                "contributionId": "llm-panel",
                                "slotId": "workspace.panels",
                                "mutation": "append",
                                "title": "LLM Panel",
                                "surface": {
                                    "schemaVersion": 2,
                                    "catalog": "aiagent.rich.v2",
                                    "surfaceId": "surf-llm-ext",
                                    "revision": 1,
                                    "root": "root",
                                    "fallbackText": "LLM Panel",
                                    "actions": [],
                                    "nodes": [{"id": "root", "kind": "Text", "props": {"text": "Hello from LLM"}}],
                                },
                            }
                        ]
                    },
                    "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
                }
            }

    _, _, raw_client2, users2 = _make_env(studio_invoker=_MockStudioInvoker())
    with raw_client2 as client2:
        r2 = client2.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(users2["a"]),
            json={"prompt": "Build an LLM workspace panel", "extensionId": "acme.llm-ext"},
        )
        assert r2.status_code == 201
        assert r2.json()["generationMode"] == "llm_gateway"
        assert r2.json()["release"]["manifest"]["displayName"] == "LLM Generated Panel"


# ---------------------------------------------------------------------------
# 7. R10-01 Production Capability Adapters, P2-2 ApprovedCaps, P2-3 Float Canon, Studio Repair
# ---------------------------------------------------------------------------


def test_r10_01_p2_2_approved_capabilities_pre_execution_check() -> None:
    from aiagent_core.ui_customization_v2 import CapabilityDispatcherV2

    store = InMemoryUiCustomizationV2Store()
    scope = Scope(tenant_id=uuid7(), user_id=uuid7(), workspace_id=uuid7())
    manifest = copy.deepcopy(REFERENCE_EXTENSIONS["ext.quick-prompts"])
    rel = store.create_release(
        scope,
        extension_id="ext.quick-prompts",
        version="1.0.0",
        package_kind="client-ui",
        manifest=manifest,
    )
    store.approve_release(
        scope,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        approved_capabilities=rel["permissions"],
    )
    store.activate_release(
        scope, release_id=rel["releaseId"], expected_artifact_sha256=rel["artifactSha256"], expected_config_revision=1
    )

    # Tamper approvedCapabilities in-memory to remove storage.kv.set while leaving it in permissions
    ws = store._ws(scope)
    ws.releases[rel["releaseId"]]["approvedCapabilities"] = [
        c for c in ws.releases[rel["releaseId"]]["approvedCapabilities"] if c != "storage.kv.set"
    ]

    disp = CapabilityDispatcherV2(store)
    with pytest.raises(UiCustomizationV2Error) as exc_info:
        disp.execute(
            scope,
            extension_id="ext.quick-prompts",
            capability_id="storage.kv.set",
            release_sha256=rel["artifactSha256"],
            revocation_epoch=1,
            payload={"key": "k1", "value": {"v": 1}},
        )
    assert exc_info.value.http_status == 403
    assert exc_info.value.code == "CAPABILITY_NOT_GRANTED"

    # Still-approved capability continues to work
    ok = disp.execute(
        scope,
        extension_id="ext.quick-prompts",
        capability_id="ui.composer.insert",
        release_sha256=rel["artifactSha256"],
        revocation_epoch=1,
        payload={"text": "hello"},
    )
    assert ok["ok"] is True


def test_r10_01_p2_3_canonical_sha256_float_normalization() -> None:
    from aiagent_core.ui_customization_v2 import canonical_sha256

    assert canonical_sha256({"a": 1.0, "b": -0.0, "c": [2.0, {"d": 3.0}]}) == canonical_sha256(
        {"a": 1, "b": 0, "c": [2, {"d": 3}]}
    )
    assert canonical_sha256({"x": 1.5}) != canonical_sha256({"x": 1})
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(UiCustomizationV2Error) as exc_info:
            canonical_sha256({"x": bad})
        assert exc_info.value.code == "NON_FINITE_NUMBER"


def test_r10_01_studio_v2_prompt_driven_distinct_generation_and_llm_repair() -> None:
    # 1. Offline deterministic synthesis must produce distinct, prompt-tailored manifests
    _, _, raw_client, users = _make_env(studio_invoker=None)
    with raw_client as client:
        u = users["a"]
        r_cost = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={"prompt": "Build a token usage and cost budget widget"},
        )
        r_tr = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={"prompt": "Create a Japanese message translator tool"},
        )
        r_code = client.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u),
            json={"prompt": "Inspect JSON diff and code logs"},
        )
        assert r_cost.status_code == 201 and r_tr.status_code == 201 and r_code.status_code == 201
        d_cost, d_tr, d_code = r_cost.json(), r_tr.json(), r_code.json()
        assert d_cost["generationMode"] == "deterministic_template"
        assert d_tr["generationMode"] == "deterministic_template"
        assert d_code["generationMode"] == "deterministic_template"

        m_cost = d_cost["release"]["manifest"]
        m_tr = d_tr["release"]["manifest"]
        m_code = d_code["release"]["manifest"]

        assert len({m_cost["extensionId"], m_tr["extensionId"], m_code["extensionId"]}) == 3
        assert m_cost["contributes"]["slots"][0]["slotId"] == "home.widgets"
        assert m_tr["contributes"]["slots"][0]["slotId"] == "chat.message.actions"
        assert m_code["contributes"]["slots"][0]["slotId"] == "workspace.panels"
        assert "usage.summary.read" in m_cost["permissions"]
        assert "chat.message.translate" in m_tr["permissions"]
        assert any(n["kind"] == "Metric" for n in m_cost["contributes"]["slots"][0]["surface"]["nodes"])
        assert any(n["kind"] == "ChoiceGroup" for n in m_tr["contributes"]["slots"][0]["surface"]["nodes"])
        assert any(n["kind"] == "CodeBlock" for n in m_code["contributes"]["slots"][0]["surface"]["nodes"])

    # 2. Bounded <= 3 LLM repair loop: fails attempts 1 & 2, succeeds on attempt 3
    class _RepairingInvoker:
        def __init__(self) -> None:
            self.calls = 0

        def studio_complete(self, **kwargs: Any) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                return {"text": "not valid json"}
            if self.calls == 2:
                return {"manifest": {"schemaVersion": 2, "extensionId": "acme.repair", "version": "1.0.0"}}
            base = copy.deepcopy(REFERENCE_EXTENSIONS["ext.cost-tracker"])
            base["extensionId"] = "acme.repair"
            base["publisher"] = "acme"
            base["name"] = "repair"
            base["displayName"] = "Repaired LLM Widget"
            return {"manifest": base}

    inv = _RepairingInvoker()
    _, _, raw_client2, users2 = _make_env(studio_invoker=inv)
    with raw_client2 as client2:
        u2 = users2["a"]
        g = client2.post(
            "/v1/ui/v2/studio/generate",
            headers=_hdr(u2),
            json={"prompt": "Create cost tracker", "extensionId": "acme.repair"},
        )
        assert g.status_code == 201, g.text
        gj = g.json()
        assert gj["generationMode"] == "llm_gateway"
        assert gj["llmAttempts"] == 3
        assert inv.calls == 3

        # Patch also uses LLM invoker when configured
        p = client2.post(
            "/v1/ui/v2/studio/patch",
            headers=_hdr(u2),
            json={
                "baseReleaseId": gj["release"]["releaseId"],
                "expectedBaseArtifactSha256": gj["release"]["artifactSha256"],
                "prompt": "Refine title",
            },
        )
        assert p.status_code == 201, p.text
        assert p.json()["generationMode"] == "llm_gateway"
        assert p.json()["llmAttempts"] == 1


def test_r10_01_production_translate_and_spaces_adapters_in_app() -> None:
    from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore

    db = _AuthDb()
    store = InMemoryUiCustomizationV2Store()
    spaces = InMemoryUiSpacesStore()
    dispatched: list[dict[str, Any]] = []

    def _fake_dispatcher(scope: Scope, goal: str, **kwargs: Any) -> dict[str, str]:
        tid = uuid7()
        dispatched.append({"scope": scope, "goal": goal, "taskId": tid})
        return {"taskId": tid, "runId": uuid7()}

    class _TranslateInvoker:
        def studio_complete(self, **kwargs: Any) -> dict[str, Any]:
            return {"text": "こんにちは世界", "model": "gemini-2.5-flash"}

    uid = uuid7()
    tid = uuid7()
    wid = uuid7()
    tok = "tok_r10_prod_adapter"
    db.register_token(tok, tenant_id=tid, user_id=uid, workspace_id=wid)
    u = {"token": tok, "tenant_id": tid, "user_id": uid, "workspace_id": wid}
    scope = Scope(tenant_id=tid, user_id=uid, workspace_id=wid)

    # Seed a real chat channel and message in InMemoryUiSpacesStore
    chat = spaces.create_chat(scope, title="Main Chat", icon=None, accent=None, description="", pinned=False)
    ch_id = chat["defaultChannelId"]
    spaces.create_message(
        scope,
        channel_id=ch_id,
        thread_id=None,
        role="user",
        content="Hello world from real spaces store!",
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="seed-1",
    )

    app = create_app(
        db=db,  # type: ignore[arg-type]
        ui_spaces_store=spaces,
        ui_task_dispatcher=_fake_dispatcher,
        model_studio_invoker=_TranslateInvoker(),
    )
    app.state.ui_customization_v2_store = store

    with TestClient(app) as client:
        rel_cm = _activate_ref_extension(client, u, "ext.context-meter")
        rel_tr = _activate_ref_extension(client, u, "ext.message-translator")
        rel_qp = _activate_ref_extension(client, u, "ext.quick-prompts")
        epoch = client.get("/v1/ui/v2/state", headers=_hdr(u)).json()["revocationEpoch"]

        # 1. Real context.usage.read via ProductionContextService + InMemoryUiSpacesStore
        r_ctx = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.usage.read",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": {"channelId": ch_id},
            },
        )
        assert r_ctx.status_code == 200, r_ctx.text
        ctx_res = r_ctx.json()["result"]
        assert ctx_res["channelId"] == ch_id
        assert ctx_res["messageCount"] == 1
        assert ctx_res["estimatedTokens"] > 0
        assert ctx_res["source"] == "ui_spaces_store"

        # 2. Real chat.message.translate via ProductionTranslateService + model_studio_invoker
        r_tr = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.message-translator",
                "capabilityId": "chat.message.translate",
                "releaseSha256": rel_tr["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": {"text": "Hello world", "targetLanguage": "ja"},
            },
        )
        assert r_tr.status_code == 200, r_tr.text
        assert r_tr.json()["result"]["translatedText"] == "こんにちは世界"
        assert r_tr.json()["result"]["source"] == "model_gateway"

        # 3. Real chat.messages.send via ProductionChatService + InMemoryUiSpacesStore
        send_tok = _obtain_confirmation_token(
            client,
            u,
            ext_id="ext.quick-prompts",
            cap_id="chat.messages.send",
            rel_sha=rel_qp["artifactSha256"],
            epoch=epoch,
            payload={"channelId": ch_id, "text": "Posted by extension"},
        )
        r_send = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "send-prod-1"}),
            json={
                "extensionId": "ext.quick-prompts",
                "capabilityId": "chat.messages.send",
                "releaseSha256": rel_qp["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": {"channelId": ch_id, "text": "Posted by extension"},
                "confirmationToken": send_tok,
            },
        )
        assert r_send.status_code == 200, r_send.text
        assert r_send.json()["result"]["sent"] is True
        assert len(spaces.list_channel_messages(scope, ch_id)) == 2

        # 4. Real context.compact.run dispatches task and writes summary message
        cmp_tok = _obtain_confirmation_token(
            client,
            u,
            ext_id="ext.context-meter",
            cap_id="context.compact.run",
            rel_sha=rel_cm["artifactSha256"],
            epoch=epoch,
            payload={"channelId": ch_id},
        )
        r_cmp = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "cmp-prod-1"}),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": epoch,
                "payload": {"channelId": ch_id},
                "confirmationToken": cmp_tok,
            },
        )
        assert r_cmp.status_code == 200, r_cmp.text
        assert r_cmp.json()["result"]["compacted"] is True
        assert r_cmp.json()["result"]["messagesSummarized"] == 2
        assert len(dispatched) == 1
