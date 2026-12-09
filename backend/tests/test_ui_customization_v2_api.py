"""AI Customization Platform 2.0 backend API, Compatibility Engine, Studio 2.0,
Capability Dispatcher, CAS Store, and Threat Model T-01..T-11 tests.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from aiagent_api.app import create_app
from aiagent_core.commands import Scope
from aiagent_core.ui_customization_v2 import (
    REFERENCE_EXTENSIONS,
    InMemoryUiCustomizationV2Store,
    PostgresUiCustomizationV2Store,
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


def _make_env() -> tuple[_AuthDb, InMemoryUiCustomizationV2Store, TestClient, dict[str, dict[str, str]]]:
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
    client = TestClient(app)
    return db, store, client, users


def _hdr(user: dict[str, str], **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user['token']}", **extra}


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
        json={"expectedArtifactSha256": rel["artifactSha256"]},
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
        def exec_cap(ext_id: str, cap_id: str, payload: dict[str, Any] | None = None, *, confirmed: bool = False, idem: str | None = None):
            headers = _hdr(u, **({"Idempotency-Key": idem} if idem else {}))
            return client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=headers,
                json={
                    "extensionId": ext_id,
                    "capabilityId": cap_id,
                    "releaseSha256": active_rels[ext_id]["artifactSha256"],
                    "revocationEpoch": epoch,
                    "payload": payload or {},
                    "userConfirmed": confirmed,
                },
            )

        assert exec_cap("ext.context-meter", "context.usage.read").status_code == 200
        assert exec_cap("ext.context-meter", "context.compact.run", confirmed=True, idem="idem-compact-1").status_code == 200
        assert exec_cap("ext.cost-tracker", "usage.summary.read").status_code == 200
        tr = exec_cap("ext.message-translator", "chat.message.translate", {"text": "Hello world", "targetLanguage": "ja"})
        assert tr.status_code == 200 and tr.json()["result"]["nonAgentic"] is True
        assert exec_cap("ext.quick-prompts", "ui.composer.insert", {"text": "Summarize this"}).status_code == 200
        assert exec_cap("ext.quick-prompts", "storage.kv.set", {"key": "default_prompt", "value": {"text": "Hi"}}).status_code == 200
        assert exec_cap("ext.quick-prompts", "storage.kv.get", {"key": "default_prompt"}).json()["result"]["found"] is True
        assert exec_cap("ext.quick-prompts", "chat.messages.send", {"text": "Go"}, confirmed=True, idem="idem-send-1").status_code == 200
        assert exec_cap("ext.agent-progress", "agent.task.read").status_code == 200
        assert exec_cap("ext.custom-home", "ui.navigation.open", {"route": "/console"}).status_code == 200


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
        assert client.post(
            f"/v1/ui/v2/releases/{rel1['releaseId']}/approve",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel1["artifactSha256"]},
        ).status_code == 200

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
        assert client.post(
            f"/v1/ui/v2/releases/{rel2['releaseId']}/activate",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel2["artifactSha256"]},
        ).status_code == 409

        # Re-approve & activate patched release
        assert client.post(
            f"/v1/ui/v2/releases/{rel2['releaseId']}/approve",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel2["artifactSha256"]},
        ).status_code == 200
        assert client.post(
            f"/v1/ui/v2/releases/{rel2['releaseId']}/activate",
            headers=_hdr(u),
            json={"expectedArtifactSha256": rel2["artifactSha256"]},
        ).status_code == 200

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
                "slots": [{"contributionId": "child-w", "slotId": "home.widgets", "mutation": "append", "title": "Child"}]
            },
            "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
        }
        c_rel = client.post("/v1/ui/v2/releases", headers=_hdr(u), json={"manifest": child_manifest}).json()["release"]
        assert client.post(
            f"/v1/ui/v2/releases/{c_rel['releaseId']}/approve",
            headers=_hdr(u),
            json={"expectedArtifactSha256": c_rel["artifactSha256"]},
        ).status_code == 200
        assert client.post(
            f"/v1/ui/v2/releases/{c_rel['releaseId']}/activate",
            headers=_hdr(u),
            json={"expectedArtifactSha256": c_rel["artifactSha256"]},
        ).status_code == 200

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
            json={"expectedArtifactSha256": "f" * 64},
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
            assert client.post(
                "/v1/ui/v2/capabilities/execute",
                headers=_hdr(other),
                json={
                    "extensionId": "ext.cost-tracker",
                    "capabilityId": "usage.summary.read",
                    "releaseSha256": rel["artifactSha256"],
                    "revocationEpoch": 1,
                },
            ).status_code == 403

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

        # Compact without userConfirmed -> 403
        r1 = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u, **{"Idempotency-Key": "k1"}),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": 1,
                "userConfirmed": False,
            },
        )
        assert r1.status_code == 403

        # Compact without Idempotency-Key -> 400
        r2 = client.post(
            "/v1/ui/v2/capabilities/execute",
            headers=_hdr(u),
            json={
                "extensionId": "ext.context-meter",
                "capabilityId": "context.compact.run",
                "releaseSha256": rel_cm["artifactSha256"],
                "revocationEpoch": 1,
                "userConfirmed": True,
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

        # KV caps: >16 KiB single key -> 413; >64 KiB total -> 413; >32 keys -> 413; secret key -> 400
        assert client.put(
            "/v1/ui/v2/kv/ext.quick-prompts/api_key_leak",
            headers=_hdr(u),
            json={"value": "abc"},
        ).status_code == 400

        assert client.put(
            "/v1/ui/v2/kv/ext.quick-prompts/too_big",
            headers=_hdr(u),
            json={"value": "a" * 17_000},
        ).status_code == 413

        # 4 keys x 15 KiB = 60 KiB OK, 5th key -> 75 KiB > 64 KiB -> 413
        for i in range(4):
            assert client.put(
                f"/v1/ui/v2/kv/ext.quick-prompts/chunk_{i}",
                headers=_hdr(u),
                json={"value": "b" * 15_000},
            ).status_code == 200
        assert client.put(
            "/v1/ui/v2/kv/ext.quick-prompts/chunk_4",
            headers=_hdr(u),
            json={"value": "b" * 15_000},
        ).status_code == 413

        # 32 keys cap on another extension
        for i in range(32):
            assert client.put(
                f"/v1/ui/v2/kv/ext.cost-tracker/k_{i}",
                headers=_hdr(u),
                json={"value": i},
            ).status_code == 200
        assert client.put(
            "/v1/ui/v2/kv/ext.cost-tracker/k_32",
            headers=_hdr(u),
            json={"value": 32},
        ).status_code == 413


# ---------------------------------------------------------------------------
# 5. Compatibility Engine: Event Cycle, Exclusive Slot, Protected Slot & Postgres Lock
# ---------------------------------------------------------------------------


def test_compatibility_event_cycle_exclusive_slot_protected_slot_and_pg_lock() -> None:
    def _mk(ext_id: str, slot_id: str, mutation: str = "append", events: dict[str, Any] | None = None) -> dict[str, Any]:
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
                "publisher": ext_id.split(".")[0],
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

    # 4. PostgresUiCustomizationV2Store locks ui_workspace_config_head FOR UPDATE
    db = _AuthDb()
    pg_store = PostgresUiCustomizationV2Store(db)  # type: ignore[arg-type]
    sc = Scope(tenant_id=uuid7(), user_id=uuid7(), workspace_id=uuid7())
    rel = pg_store.create_release(
        sc,
        extension_id="ext.cost-tracker",
        version="1.0.0",
        package_kind="client-ui",
        manifest=REFERENCE_EXTENSIONS["ext.cost-tracker"],
    )
    pg_store.approve_release(sc, release_id=rel["releaseId"], expected_artifact_sha256=rel["artifactSha256"])
    pg_store.activate_release(
        sc,
        release_id=rel["releaseId"],
        expected_artifact_sha256=rel["artifactSha256"],
        expected_config_revision=1,
    )
    all_sql = "\n".join(sql for _, calls in db.tx_calls for sql, _ in calls)
    assert "ui_workspace_config_head" in all_sql
    assert "FOR UPDATE" in all_sql
    assert "aiagent.owner_user_id" in all_sql
