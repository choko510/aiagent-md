"""AI Customization Studio backend API, security, lifecycle, and migration 0054 tests."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from aiagent_api.app import create_app
from aiagent_api.ui_customization_routes import InMemoryUiCustomizationStore, PostgresUiCustomizationStore
from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore
from aiagent_core import migrate, ops
from aiagent_core.commands import Scope
from aiagent_core.ui_customization import canonical_artifact_sha256, sanitize_release_export
from aiagent_domain import uuid7
from aiagent_domain.canonical import sha256_bytes
from fastapi.testclient import TestClient


class _AuthDb:
    """Minimal Database stub supporting bearer/cookie auth resolution and tracking SQL calls."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}
        self.sessions: dict[bytes, dict[str, str]] = {}
        self.tx_calls: list[tuple[str | None, list[tuple[str, Any]]]] = []

    def register_token(self, token: str, *, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def register_session(
        self, session_token: str, csrf_token: str, *, tenant_id: str, user_id: str, workspace_id: str
    ) -> None:
        self.sessions[sha256_bytes(session_token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
            "csrf_token": csrf_token,
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self.tokens.get(params[0])
        if "resolve_web_session" in sql and params:
            return self.sessions.get(params[0])
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        executed: list[tuple[str, Any]] = []
        self.tx_calls.append((tenant, executed))

        class _Cur:
            def execute(self, sql: str, params: Any = None):
                executed.append((sql, params))
                return self

            def fetchall(self) -> list[dict[str, Any]]:
                return []

            def fetchone(self) -> dict[str, Any] | None:
                return None

        yield _Cur()

    def close(self) -> None:
        return None


def _make_env() -> tuple[
    _AuthDb, InMemoryUiCustomizationStore, InMemoryUiSpacesStore, TestClient, dict[str, dict[str, str]]
]:
    db = _AuthDb()
    studio_store = InMemoryUiCustomizationStore()
    spaces_store = InMemoryUiSpacesStore()
    users = {
        "a": {
            "token": "tok_studio_a_123456",
            "session": "sess_studio_a_123456",
            "csrf": "csrf_studio_a_123456",
            "tenant_id": uuid7(),
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
        "b_same_tenant": {
            "token": "tok_studio_b_123456",
            "session": "sess_studio_b_123456",
            "csrf": "csrf_studio_b_123456",
            "tenant_id": "",
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
        "c_other_tenant": {
            "token": "tok_studio_c_123456",
            "session": "sess_studio_c_123456",
            "csrf": "csrf_studio_c_123456",
            "tenant_id": uuid7(),
            "user_id": uuid7(),
            "workspace_id": uuid7(),
        },
    }
    users["b_same_tenant"]["tenant_id"] = users["a"]["tenant_id"]
    for u in users.values():
        db.register_token(
            u["token"],
            tenant_id=u["tenant_id"],
            user_id=u["user_id"],
            workspace_id=u["workspace_id"],
        )
        db.register_session(
            u["session"],
            u["csrf"],
            tenant_id=u["tenant_id"],
            user_id=u["user_id"],
            workspace_id=u["workspace_id"],
        )
    app = create_app(
        db,  # type: ignore[arg-type]
        ui_spaces_store=spaces_store,
        ui_customization_store=studio_store,
    )
    return db, studio_store, spaces_store, TestClient(app), users


def _hdr(user: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {user['token']}"}


def test_tier0_theme_lifecycle_and_tier1_widget_and_ephemeral_reply() -> None:
    _, _, _, client, users = _make_env()
    h_a = _hdr(users["a"])
    with client:
        assert client.get("/v1/ui/studio/state").status_code == 401

        init_state = client.get("/v1/ui/studio/state", headers=h_a)
        assert init_state.status_code == 200
        s_json = init_state.json()
        assert s_json["policy"] == {"wasmEnabled": False, "tier2DisabledReason": "WASM_DISABLED_WAVE5"}
        assert s_json["revocationEpoch"] == 1
        assert s_json["activeThemeRelease"] is None
        assert s_json["activeWidgetReleases"] == []

        # Generate Tier 0 theme
        g_theme = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-theme",
                "prompt": "Ocean dark compact theme with crisp contrast",
                "title": "Ocean Compact",
                "extensionId": "studio.ocean-compact",
                "version": "1.0.0",
            },
        )
        assert g_theme.status_code == 201
        g_data = g_theme.json()
        assert g_data["status"] == "PREVIEW_READY"
        assert g_data["repairAttempts"] == 0
        assert g_data["budgetUsed"]["maxRepairAttempts"] == 3
        rel = g_data["release"]
        assert rel["status"] == "PREVIEW_READY"
        assert rel["artifactSha256"] == canonical_artifact_sha256(rel["artifact"])
        ops.assert_secret_free_payload(g_data)

        rel_id = rel["id"]
        sha = rel["artifactSha256"]

        # Unapproved install / activate must fail closed
        assert client.post(f"/v1/ui/studio/releases/{rel_id}/install", headers=h_a, json={}).status_code == 409
        assert client.post(f"/v1/ui/studio/releases/{rel_id}/activate", headers=h_a, json={}).status_code == 409

        # Approve -> cannot skip install straight to activate
        app_res = client.post(
            f"/v1/ui/studio/releases/{rel_id}/approve",
            headers=h_a,
            json={"expectedArtifactSha256": sha, "approvedCapabilities": rel["requestedCapabilities"]},
        )
        assert app_res.status_code == 200
        assert app_res.json()["release"]["status"] == "USER_APPROVED"
        assert client.post(f"/v1/ui/studio/releases/{rel_id}/activate", headers=h_a, json={}).status_code == 409

        # Install -> INSTALLED_DISABLED
        inst_res = client.post(
            f"/v1/ui/studio/releases/{rel_id}/install",
            headers=h_a,
            json={"expectedArtifactSha256": sha},
        )
        assert inst_res.status_code == 200
        assert inst_res.json()["release"]["status"] == "INSTALLED_DISABLED"

        # Activate -> ACTIVE
        act_res = client.post(
            f"/v1/ui/studio/releases/{rel_id}/activate",
            headers=h_a,
            json={"expectedArtifactSha256": sha},
        )
        assert act_res.status_code == 200
        assert act_res.json()["release"]["status"] == "ACTIVE"

        state_after = client.get("/v1/ui/studio/state", headers=h_a).json()
        assert state_after["activeThemeRelease"]["id"] == rel_id
        assert state_after["lkgThemeRelease"]["id"] == rel_id

        # Tier 1 persistent widget
        g_widget = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-ui",
                "prompt": "Project progress status board",
                "title": "Progress Board",
                "requestedCapabilities": ["read_channel_summary", "emit_action_intent"],
            },
        )
        assert g_widget.status_code == 201
        w_rel = g_widget.json()["release"]
        wid = w_rel["id"]
        wsha = w_rel["artifactSha256"]
        assert (
            client.post(
                f"/v1/ui/studio/releases/{wid}/approve",
                headers=h_a,
                json={"expectedArtifactSha256": wsha, "approvedCapabilities": w_rel["requestedCapabilities"]},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/v1/ui/studio/releases/{wid}/install",
                headers=h_a,
                json={"expectedArtifactSha256": wsha},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/v1/ui/studio/releases/{wid}/activate",
                headers=h_a,
                json={"expectedArtifactSha256": wsha},
            ).status_code
            == 200
        )
        state_w = client.get("/v1/ui/studio/state", headers=h_a).json()
        assert [w["id"] for w in state_w["activeWidgetReleases"]] == [wid]

        # Tier 1 ephemeral-reply creates draft only (no marketplace release)
        g_eph = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "ephemeral-reply",
                "prompt": "Summary table of checklist items",
                "title": "Checklist Table",
            },
        )
        assert g_eph.status_code == 201
        assert g_eph.json()["status"] == "PREVIEW_READY"
        assert g_eph.json()["release"] is None
        assert g_eph.json()["draft"]["packageKind"] == "ephemeral-reply"
        assert g_eph.json()["artifact"]["catalog"] == "aiagent.basic.v1"

        # Disable theme
        dis_res = client.post(f"/v1/ui/studio/releases/{rel_id}/disable", headers=h_a, json={})
        assert dis_res.status_code == 200
        assert dis_res.json()["release"]["status"] == "DISABLED"
        assert client.get("/v1/ui/studio/state", headers=h_a).json()["activeThemeRelease"] is None


def test_bounded_repair_loop_passes_up_to_3_and_rejects_above_3() -> None:
    _, _, _, client, users = _make_env()
    h_a = _hdr(users["a"])
    with client:
        # 2 simulated failures -> repairs within cap (<=3) and reaches PREVIEW_READY
        ok_2 = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-theme",
                "prompt": "Warm amber dark theme",
                "simulateFailureAttempts": 2,
            },
        )
        assert ok_2.status_code == 201
        d2 = ok_2.json()
        assert d2["status"] == "PREVIEW_READY"
        assert d2["repairAttempts"] == 2
        assert len(d2["errorLog"]) == 2
        assert d2["release"]["status"] == "PREVIEW_READY"

        # 3 simulated failures -> succeeds on 3rd repair attempt
        ok_3 = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-ui",
                "prompt": "Checklist widget with table",
                "simulateFailureAttempts": 3,
            },
        )
        assert ok_3.status_code == 201
        d3 = ok_3.json()
        assert d3["status"] == "PREVIEW_READY"
        assert d3["repairAttempts"] == 3
        assert len(d3["errorLog"]) == 3

        # 4 simulated failures (>3) -> stops at 3 and transitions draft & release to REJECTED
        rej = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-ui",
                "prompt": "Widget exceeding repair budget",
                "simulateFailureAttempts": 4,
            },
        )
        assert rej.status_code == 201
        dr = rej.json()
        assert dr["status"] == "REJECTED"
        assert dr["repairAttempts"] == 3
        assert len(dr["errorLog"]) == 4
        assert dr["draft"]["status"] == "REJECTED"
        assert dr["release"]["status"] == "REJECTED"

        # Rejected release cannot be approved
        assert (
            client.post(f"/v1/ui/studio/releases/{dr['release']['id']}/approve", headers=h_a, json={}).status_code
            == 409
        )


def test_wave5_wasm_disabled_and_forbidden_capabilities_fail_closed() -> None:
    _, _, _, client, users = _make_env()
    h_a = _hdr(users["a"])
    with client:
        for bad_kind in ("wasm", "mcp-html", "tier2-wasm"):
            res = client.post(
                "/v1/ui/studio/generate",
                headers=h_a,
                json={"packageKind": bad_kind, "prompt": "Custom panel"},
            )
            assert res.status_code == 403
            assert res.json()["detail"]["error"] == "WASM_DISABLED_WAVE5"

        for bad_prompt in (
            "Compile a wasm plugin for custom rendering",
            "Inject <script>alert(1)</script> into chat",
            "Load dynamic js from https://cdn.jsdelivr.net/npm/pkg",
        ):
            res = client.post(
                "/v1/ui/studio/generate",
                headers=h_a,
                json={"packageKind": "client-ui", "prompt": bad_prompt},
            )
            assert res.status_code == 403
            assert res.json()["detail"]["error"] == "WASM_DISABLED_WAVE5"

        opt_res = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={"packageKind": "client-ui", "prompt": "Safe panel", "options": {"enableWasm": True}},
        )
        assert opt_res.status_code == 403
        assert opt_res.json()["detail"]["error"] == "WASM_DISABLED_WAVE5"

        for cap in (
            "shell",
            "secret_read",
            "raw_html",
            "raw_js",
            "raw_css",
            "wasm_guest",
            "network_unbounded",
            "auto_approve",
        ):
            cap_res = client.post(
                "/v1/ui/studio/generate",
                headers=h_a,
                json={"packageKind": "client-ui", "prompt": "Widget", "requestedCapabilities": [cap]},
            )
            assert cap_res.status_code == 403
            assert cap_res.json()["detail"]["error"] == "FORBIDDEN_CAPABILITY"


def test_sha256_tamper_and_capability_escalation_checks() -> None:
    _, studio_store, _, client, users = _make_env()
    h_a = _hdr(users["a"])
    with client:
        g1 = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-ui",
                "prompt": "Widget v1",
                "extensionId": "studio.cap-widget",
                "version": "1.0.0",
                "requestedCapabilities": ["read_channel_summary"],
            },
        ).json()
        r1 = g1["release"]
        r1_id = r1["id"]
        r1_sha = r1["artifactSha256"]

        # Wrong expectedArtifactSha256 at approve -> 409 ARTIFACT_SHA_MISMATCH
        bad_app = client.post(
            f"/v1/ui/studio/releases/{r1_id}/approve",
            headers=h_a,
            json={"expectedArtifactSha256": "0" * 64},
        )
        assert bad_app.status_code == 409
        assert bad_app.json()["detail"]["error"] == "ARTIFACT_SHA_MISMATCH"

        assert (
            client.post(
                f"/v1/ui/studio/releases/{r1_id}/approve",
                headers=h_a,
                json={"expectedArtifactSha256": r1_sha, "approvedCapabilities": ["read_channel_summary"]},
            ).status_code
            == 200
        )
        # Wrong SHA at install -> 409
        assert (
            client.post(
                f"/v1/ui/studio/releases/{r1_id}/install",
                headers=h_a,
                json={"expectedArtifactSha256": "f" * 64},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/ui/studio/releases/{r1_id}/install",
                headers=h_a,
                json={"expectedArtifactSha256": r1_sha},
            ).status_code
            == 200
        )

        # Simulate stored artifact tampering before activate -> 409 ARTIFACT_SHA_MISMATCH
        saved_title = studio_store.releases[r1_id]["artifact_json"]["title"]
        studio_store.releases[r1_id]["artifact_json"]["title"] = "Tampered Title"
        tamper_act = client.post(f"/v1/ui/studio/releases/{r1_id}/activate", headers=h_a, json={})
        assert tamper_act.status_code == 409
        assert tamper_act.json()["detail"]["error"] == "ARTIFACT_SHA_MISMATCH"
        studio_store.releases[r1_id]["artifact_json"]["title"] = saved_title

        assert client.post(f"/v1/ui/studio/releases/{r1_id}/activate", headers=h_a, json={}).status_code == 200

        # Generate v2 of same extension with expanded capabilities
        g2 = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={
                "packageKind": "client-ui",
                "prompt": "Widget v2 expanded",
                "extensionId": "studio.cap-widget",
                "version": "2.0.0",
                "requestedCapabilities": ["read_channel_summary", "emit_action_intent"],
            },
        ).json()
        r2 = g2["release"]
        r2_id = r2["id"]
        r2_sha = r2["artifactSha256"]

        # Implicit approve without explicit approvedCapabilities on expanded update -> 409 CAPABILITY_REAPPROVAL_REQUIRED
        imp_app = client.post(
            f"/v1/ui/studio/releases/{r2_id}/approve",
            headers=h_a,
            json={"expectedArtifactSha256": r2_sha},
        )
        assert imp_app.status_code == 409
        assert imp_app.json()["detail"]["error"] == "CAPABILITY_REAPPROVAL_REQUIRED"

        # Partial capability approval -> 409 CAPABILITY_REAPPROVAL_REQUIRED
        part_app = client.post(
            f"/v1/ui/studio/releases/{r2_id}/approve",
            headers=h_a,
            json={"expectedArtifactSha256": r2_sha, "approvedCapabilities": ["read_channel_summary"]},
        )
        assert part_app.status_code == 409
        assert part_app.json()["detail"]["error"] == "CAPABILITY_REAPPROVAL_REQUIRED"

        # Exact re-approval succeeds
        ok_app = client.post(
            f"/v1/ui/studio/releases/{r2_id}/approve",
            headers=h_a,
            json={
                "expectedArtifactSha256": r2_sha,
                "approvedCapabilities": ["read_channel_summary", "emit_action_intent"],
            },
        )
        assert ok_app.status_code == 200
        assert client.post(f"/v1/ui/studio/releases/{r2_id}/install", headers=h_a, json={}).status_code == 200

        # If capabilities expand on stored release after approval, activate fails closed
        studio_store.releases[r2_id]["requested_capabilities_json"].append("persist_view_pref")
        esc_act = client.post(f"/v1/ui/studio/releases/{r2_id}/activate", headers=h_a, json={})
        assert esc_act.status_code == 409
        assert esc_act.json()["detail"]["error"] == "CAPABILITY_REAPPROVAL_REQUIRED"


def _activate_theme(
    client: TestClient, headers: dict[str, str], *, prompt: str, ext_id: str, version: str
) -> dict[str, Any]:
    g = client.post(
        "/v1/ui/studio/generate",
        headers=headers,
        json={"packageKind": "client-theme", "prompt": prompt, "extensionId": ext_id, "version": version},
    )
    assert g.status_code == 201
    rel = g.json()["release"]
    rid = rel["id"]
    sha = rel["artifactSha256"]
    assert (
        client.post(
            f"/v1/ui/studio/releases/{rid}/approve",
            headers=headers,
            json={"expectedArtifactSha256": sha, "approvedCapabilities": rel["requestedCapabilities"]},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/v1/ui/studio/releases/{rid}/install", headers=headers, json={"expectedArtifactSha256": sha}
        ).status_code
        == 200
    )
    act = client.post(f"/v1/ui/studio/releases/{rid}/activate", headers=headers, json={"expectedArtifactSha256": sha})
    assert act.status_code == 200
    return act.json()["release"]


def test_rollback_reauth_quarantine_lkg_and_revocation_epoch_fence() -> None:
    _, _, _, client, users = _make_env()
    h_a = _hdr(users["a"])
    with client:
        r1 = _activate_theme(client, h_a, prompt="Dark ocean theme", ext_id="studio.theme", version="1.0.0")
        r2 = _activate_theme(client, h_a, prompt="Light forest theme", ext_id="studio.theme", version="2.0.0")

        st = client.get("/v1/ui/studio/state", headers=h_a).json()
        assert st["activeThemeRelease"]["id"] == r2["id"]
        assert st["lkgThemeRelease"]["id"] == r1["id"]

        # Rollback without confirmReauth -> 403 REAUTH_REQUIRED
        rb_no = client.post("/v1/ui/studio/rollback", headers=h_a, json={"confirmReauth": False})
        assert rb_no.status_code == 403
        assert rb_no.json()["detail"]["error"] == "REAUTH_REQUIRED"
        assert client.post("/v1/ui/studio/rollback", headers=h_a, json={}).status_code == 403

        # Rollback with confirmReauth=true -> restores LKG (r1)
        rb_ok = client.post("/v1/ui/studio/rollback", headers=h_a, json={"confirmReauth": True})
        assert rb_ok.status_code == 200
        assert rb_ok.json()["activeRelease"]["id"] == r1["id"]
        assert client.get("/v1/ui/studio/state", headers=h_a).json()["activeThemeRelease"]["id"] == r1["id"]

        # Activate r2 again, then report crash/quarantine -> atomic LKG fallback to r1
        assert client.post(f"/v1/ui/studio/releases/{r2['id']}/activate", headers=h_a, json={}).status_code == 200
        q_res = client.post(
            f"/v1/ui/studio/releases/{r2['id']}/quarantine",
            headers=h_a,
            json={"faultCode": "RENDER_CRASH", "reason": "CSS token fault"},
        )
        assert q_res.status_code == 200
        qd = q_res.json()
        assert qd["release"]["status"] == "QUARANTINED"
        assert qd["release"]["crashCount"] == 1
        assert qd["restoredRelease"]["id"] == r1["id"]
        assert qd["fallbackToBuiltin"] is False

        # Cannot rollback to quarantined r2
        rb_q = client.post(
            "/v1/ui/studio/rollback",
            headers=h_a,
            json={"confirmReauth": True, "targetReleaseId": r2["id"]},
        )
        assert rb_q.status_code == 409
        assert rb_q.json()["detail"]["error"] == "RELEASE_QUARANTINED"

        # Revoke r1 -> increments revocationEpoch, clears active & LKG, blocks future operations
        rev_res = client.post(
            f"/v1/ui/studio/releases/{r1['id']}/revoke",
            headers=h_a,
            json={"reason": "Security policy revocation"},
        )
        assert rev_res.status_code == 200
        assert rev_res.json()["release"]["status"] == "REVOKED"
        assert rev_res.json()["revocationEpoch"] == 2

        st_rev = client.get("/v1/ui/studio/state", headers=h_a).json()
        assert st_rev["revocationEpoch"] == 2
        assert st_rev["activeThemeRelease"] is None
        assert st_rev["lkgThemeRelease"] is None

        # Revoked release blocked across approve/install/activate/rollback
        for path in ("approve", "install", "activate"):
            res = client.post(f"/v1/ui/studio/releases/{r1['id']}/{path}", headers=h_a, json={})
            assert res.status_code == 410
            assert res.json()["detail"]["error"] == "RELEASE_REVOKED"
        rb_rev = client.post(
            "/v1/ui/studio/rollback",
            headers=h_a,
            json={"confirmReauth": True, "targetReleaseId": r1["id"]},
        )
        assert rb_rev.status_code == 410
        assert rb_rev.json()["detail"]["error"] == "RELEASE_REVOKED"


def test_sanitized_export_and_readonly_space_proposal_and_isolation() -> None:
    _, studio_store, spaces_store, client, users = _make_env()
    h_a = _hdr(users["a"])
    h_b = _hdr(users["b_same_tenant"])
    h_c = _hdr(users["c_other_tenant"])

    with client:
        # Read-only space proposal never mutates spaces or creates runs
        prop = client.post(
            "/v1/ui/studio/space-proposal",
            headers=h_a,
            json={
                "prompt": "Plan winter travel itinerary and hotel shortlist",
                "messages": [{"role": "user", "content": "Compare train and hotel options"}],
            },
        )
        assert prop.status_code == 200
        pdata = prop.json()
        assert pdata["readOnly"] is True
        assert pdata["mutated"] is False
        assert pdata["proposal"]["suggestedSpaceName"]
        assert len(pdata["proposal"]["suggestedChannels"]) >= 2
        assert spaces_store.spaces == {}
        assert spaces_store.tasks == []

        # Generate widget and inject sensitive fields into stored artifact to verify recursive stripping
        g = client.post(
            "/v1/ui/studio/generate",
            headers=h_a,
            json={"packageKind": "client-ui", "prompt": "Exportable widget"},
        ).json()
        rid = g["release"]["id"]
        studio_store.releases[rid]["artifact_json"]["dataModel"] = {
            "tenantId": "leak-t",
            "workspaceId": "leak-w",
            "ownerUserId": "leak-o",
            "userId": "leak-u",
            "sessionId": "leak-s",
            "token": "leak-tok",
            "csrf": "leak-csrf",
            "cookie": "leak-ck",
            "secret": "leak-sec",
            "createdBy": "leak-cb",
            "safeLabel": "Portable",
        }
        exp = client.get(f"/v1/ui/studio/releases/{rid}/export", headers=h_a)
        assert exp.status_code == 200
        ej = exp.json()
        assert set(ej.keys()) == {
            "schemaVersion",
            "packageKind",
            "extensionId",
            "version",
            "title",
            "requestedCapabilities",
            "artifactSha256",
            "artifact",
        }
        dm = ej["artifact"]["dataModel"]
        assert dm == {"safeLabel": "Portable"}
        sanitized_direct = sanitize_release_export(g["release"])
        assert "tenantId" not in sanitized_direct

        # Cross-owner (same tenant) and cross-tenant isolation -> 404
        for other_hdr in (h_b, h_c):
            assert client.get("/v1/ui/studio/releases", headers=other_hdr).json()["items"] == []
            assert client.get(f"/v1/ui/studio/releases/{rid}/export", headers=other_hdr).status_code == 404
            for action in ("approve", "install", "activate", "disable", "quarantine", "revoke"):
                assert (
                    client.post(f"/v1/ui/studio/releases/{rid}/{action}", headers=other_hdr, json={}).status_code == 404
                )
            assert (
                client.post(
                    "/v1/ui/studio/rollback",
                    headers=other_hdr,
                    json={"confirmReauth": True, "targetReleaseId": rid},
                ).status_code
                == 404
            )

        # Cookie session CSRF fail-closed check
        client.cookies.set("aiagent_session", users["a"]["session"])
        no_csrf = client.post(
            "/v1/ui/studio/space-proposal",
            json={"prompt": "test csrf"},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["detail"]["error"] == "CSRF_INVALID"

        with_csrf = client.post(
            "/v1/ui/studio/space-proposal",
            headers={"X-CSRF-Token": users["a"]["csrf"]},
            json={"prompt": "test csrf"},
        )
        assert with_csrf.status_code == 200


def test_postgres_store_sets_owner_rls_config_in_tx() -> None:
    db = _AuthDb()
    store = PostgresUiCustomizationStore(db)  # type: ignore[arg-type]
    s = Scope(tenant_id=uuid7(), user_id=uuid7(), workspace_id=uuid7())
    store.list_releases(s)
    assert len(db.tx_calls) == 1
    tenant_arg, executed = db.tx_calls[0]
    assert tenant_arg == s.tenant_id
    assert executed[0][0] == "SELECT set_config('aiagent.owner_user_id', %s, true)"
    assert executed[0][1] == (s.user_id,)


def test_migration_0054_structure_rls_and_down_order() -> None:
    mig_dir = migrate.default_dir()
    up_path = mig_dir / "0054_ui_customization_releases.up.sql"
    down_path = mig_dir / "0054_ui_customization_releases.down.sql"
    assert up_path.is_file()
    assert down_path.is_file()

    up_sql = up_path.read_text(encoding="utf-8")
    down_sql = down_path.read_text(encoding="utf-8")

    tables = [
        "ui_customization_drafts",
        "ui_customization_releases",
        "ui_customization_installs",
        "ui_customization_revocations",
    ]
    for tbl in tables:
        assert f"CREATE TABLE agent.{tbl}" in up_sql
        assert f"'{tbl}'" in up_sql

    assert up_sql.count("REFERENCES agent.workspaces (tenant_id, owner_user_id, id) ON DELETE RESTRICT") == 4
    assert "REVOKE ALL ON agent.ui_customization_drafts" in up_sql
    assert "ENABLE ROW LEVEL SECURITY" in up_sql
    assert "FORCE ROW LEVEL SECURITY" in up_sql
    assert "aiagent.owner_user_id" in up_sql
    assert "nullif(current_setting(''aiagent.owner_user_id'', true), '''')::uuid IS NOT NULL" in up_sql
    assert "TO aiagent_api" in up_sql
    assert "FOR SELECT TO aiagent_ops" in up_sql
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON agent.ui_customization_drafts" in up_sql
    assert "GRANT SELECT ON agent.ui_customization_drafts" in up_sql

    drop_positions = [down_sql.index(f"DROP TABLE IF EXISTS agent.{tbl};") for tbl in reversed(tables)]
    assert drop_positions == sorted(drop_positions), "down.sql must drop tables in reverse dependency order"
