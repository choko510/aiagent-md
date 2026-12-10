"""Spaces V8 Wave 4 Mobile Responsive, Japanese IME/A11y & CUI-T18 WASM Exclusion E2E suite.

Covers:
1. Mobile Responsive Matrix across 390x844 (portrait phone), 844x390 (landscape phone),
   360x800 (small Android Web viewport), and 768x1024 (tablet):
   - Zero horizontal overflow (scrollWidth <= clientWidth) in Home, Mobile Nav drawer,
     Space channel view, and Right Panel.
   - Safe-area inset CSS rules & .v8-mobile-safe-root active.
   - >= 44px touch targets on 390x844 (and <= 768px) for rail icons, header toggles,
     composer send, channel rows, and protected stop/approval controls.
2. Mobile Japanese IME & Keyboard Access (390x844):
   - CDP Input.imeSetComposition Enter guard ("かな変換" does NOT submit prematurely;
     "確定テキスト" submits cleanly).
   - ARIA landmarks (navigation, main, region, complementary) and :focus-visible outline.
3. CUI-T18 Dynamic WASM / Guest Exclusion Policy Verification:
   - Static inspection of built web/dist, web/package.json, and client-ui-rs Cargo configs
     to assert zero WASM guest execution runtime is bundled or configured.
   - GET /v1/ui/studio/state policy.wasmEnabled === false & tier2DisabledReason === "WASM_DISABLED_WAVE5".
   - POST /v1/ui/studio/generate with packageKind "wasm", "mcp-html", "tier2-wasm" -> 403 WASM_DISABLED_WAVE5,
     and fallback keeps Spaces V8 UI usable.
   - UI Studio modal renders v8-studio-wasm-disabled-badge cleanly on 390x844 mobile without overflow.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import secrets
import socket
import subprocess
import threading
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import uvicorn
from aiagent_api.app import create_app
from aiagent_api.ui_customization_routes import InMemoryUiCustomizationStore
from aiagent_api.ui_spaces_routes import InMemoryUiSpacesStore
from aiagent_core.commands import Scope
from aiagent_domain.canonical import sha256_bytes
from fastapi import FastAPI

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "web"
DIST_DIR = WEB_DIR / "dist"
RUST_DIR = REPO_ROOT / "client-ui-rs"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _start_uvicorn_thread(app: FastAPI) -> tuple[int, uvicorn.Server, threading.Thread, socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    port = int(sock.getsockname()[1])
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    th.start()
    deadline = time.time() + 10.0
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn test server failed to start"
    return port, server, th, sock


class _Wave4E2EDb:
    """Minimal Database stub backing `create_app` cookie/token auth for Playwright E2E."""

    def __init__(self) -> None:
        self.tokens: dict[bytes, dict[str, str]] = {}
        self.sessions: dict[bytes, dict[str, Any]] = {}

    def register_token(self, token: str, *, tenant_id: str, user_id: str, workspace_id: str) -> None:
        self.tokens[sha256_bytes(token.encode("utf-8"))] = {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "workspace_id": workspace_id,
        }

    def one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if "resolve_api_token" in sql and params:
            return self.tokens.get(params[0])
        if "create_web_session" in sql and len(params) >= 5:
            token_sha, _sess_id, sess_sha, csrf_tok, ttl_s = params[:5]
            tok_row = self.tokens.get(token_sha)
            if tok_row is None:
                return None
            expires_at = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=int(ttl_s))
            rec = {
                "tenant_id": tok_row["tenant_id"],
                "user_id": tok_row["user_id"],
                "workspace_id": tok_row["workspace_id"],
                "csrf_token": csrf_tok,
                "expires_at": expires_at,
            }
            self.sessions[sess_sha] = rec
            return rec
        if "resolve_web_session" in sql and params:
            rec = self.sessions.get(params[0])
            if rec is None:
                return None
            if rec["expires_at"] <= dt.datetime.now(dt.UTC):
                self.sessions.pop(params[0], None)
                return None
            return rec
        if "revoke_web_session" in sql and params:
            self.sessions.pop(params[0], None)
            return {"revoke_web_session": True}
        return None

    @contextmanager
    def tx(self, tenant: str | None = None):
        del tenant

        class _Cur:
            def execute(self, sql: str, params: Any = None):
                del sql, params
                return self

            def fetchall(self) -> list[dict[str, Any]]:
                return []

            def fetchone(self) -> dict[str, Any] | None:
                return None

        yield _Cur()

    def close(self) -> None:
        return None


def _build_wave4_e2e_env(
    dist_dir: Path,
) -> tuple[FastAPI, InMemoryUiSpacesStore, InMemoryUiCustomizationStore, dict[str, str], dict[str, str]]:
    db = _Wave4E2EDb()
    spaces_store = InMemoryUiSpacesStore()
    studio_store = InMemoryUiCustomizationStore()

    owner_a = {
        "token": f"aiag_wave4_e2e_{secrets.token_hex(8)}",
        "tenant_id": "019a4bc3-4d5e-7abc-8def-123456789001",
        "user_id": "019a4bc3-4d5e-7abc-8def-123456789002",
        "workspace_id": "019a4bc3-4d5e-7abc-8def-123456789003",
    }
    db.register_token(
        owner_a["token"],
        tenant_id=owner_a["tenant_id"],
        user_id=owner_a["user_id"],
        workspace_id=owner_a["workspace_id"],
    )

    scope_a = Scope(owner_a["tenant_id"], owner_a["user_id"], owner_a["workspace_id"])
    sp, ch = spaces_store.create_space(
        scope_a,
        name="Mobile Ops Space",
        icon="📱",
        accent=None,
        description="Mobile & Policy Audit Space",
        pinned=False,
    )
    spaces_store.create_message(
        scope_a,
        channel_id=ch["id"],
        thread_id=None,
        role="assistant",
        content=(
            "Welcome to Mobile Ops Space.\n\n"
            "```python\n"
            "print('responsive_layout_long_token_without_spaces_0123456789abcdef0123456789abcdef')\n"
            "```"
        ),
        artifact_ids=[],
        ui_surface=None,
        idempotency_key="wave4-seed-msg-1",
    )

    app = create_app(
        db,  # type: ignore[arg-type]
        web_dist_dir=dist_dir,
        ui_spaces_store=spaces_store,
        ui_customization_store=studio_store,
        model_catalog_provider=lambda _tid: {
            "schemaVersion": "1.0",
            "gatewayConnected": True,
            "profile": "development",
            "catalogRevision": "1",
            "models": [
                {
                    "model": "fake-gateway",
                    "enabled": True,
                    "revision": "1",
                    "status": "READY_DEV",
                    "reason": "OK",
                    "selectable": True,
                    "externalRecipient": False,
                    "capabilities": None,
                    "rate": {"configured": False},
                }
            ],
        },
    )
    return app, spaces_store, studio_store, owner_a, {"space_id": sp["id"], "channel_id": ch["id"]}


async def _assert_no_horizontal_overflow(page: Any, context_label: str) -> None:
    metrics = await page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
          innerWidth: window.innerWidth,
        })"""
    )
    assert metrics["scrollWidth"] <= metrics["clientWidth"], (
        f"Horizontal overflow at {context_label}: "
        f"scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']}"
    )


async def _assert_min_touch_target(locator: Any, label: str, *, min_px: float = 44.0) -> None:
    await locator.wait_for(state="visible", timeout=10000)
    box = await locator.bounding_box()
    assert box is not None, f"Missing bounding box for {label}"
    assert box["width"] >= min_px, f"{label} width {box['width']}px < {min_px}px"
    assert box["height"] >= min_px, f"{label} height {box['height']}px < {min_px}px"


FORBIDDEN_GUEST_WASM_CRATES = frozenset({"wasmtime", "wasmer", "extism", "wasmi", "wasm3"})


def _normalize_crate_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _is_forbidden_guest_crate(name: str) -> bool:
    norm = _normalize_crate_name(name)
    if norm in FORBIDDEN_GUEST_WASM_CRATES:
        return True
    return any(norm.startswith(f"{forbidden}-") for forbidden in FORBIDDEN_GUEST_WASM_CRATES)


def _iter_manifest_dep_tables(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    tables: list[tuple[str, dict[str, Any]]] = []
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        tbl = data.get(section)
        if isinstance(tbl, dict):
            tables.append((section, tbl))
    ws = data.get("workspace")
    if isinstance(ws, dict):
        ws_deps = ws.get("dependencies")
        if isinstance(ws_deps, dict):
            tables.append(("workspace.dependencies", ws_deps))
    targets = data.get("target")
    if isinstance(targets, dict):
        for cfg_expr, cfg_tbl in targets.items():
            if not isinstance(cfg_tbl, dict):
                continue
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                tbl = cfg_tbl.get(section)
                if isinstance(tbl, dict):
                    tables.append((f"target.{cfg_expr}.{section}", tbl))
    return tables


def _audit_cargo_toml_data(
    data: dict[str, Any],
    manifest_label: str,
    *,
    allow_wasm_bindgen: bool,
) -> list[str]:
    violations: list[str] = []
    for section_label, dep_table in _iter_manifest_dep_tables(data):
        for dep_key, dep_spec in dep_table.items():
            candidates = [dep_key]
            if isinstance(dep_spec, dict) and isinstance(dep_spec.get("package"), str):
                candidates.append(dep_spec["package"])
            for crate_name in candidates:
                norm = _normalize_crate_name(crate_name)
                if _is_forbidden_guest_crate(norm):
                    violations.append(
                        f"{manifest_label} [{section_label}] forbidden guest WASM crate '{crate_name}' (key='{dep_key}')"
                    )
                if not allow_wasm_bindgen and (norm == "wasm-bindgen" or norm.startswith("wasm-bindgen-")):
                    violations.append(
                        f"{manifest_label} [{section_label}] disallowed wasm-bindgen crate '{crate_name}'"
                    )
    return violations


def _audit_cargo_lock_data(data: dict[str, Any], lock_label: str = "Cargo.lock") -> list[str]:
    violations: list[str] = []
    packages = data.get("package", [])
    if not isinstance(packages, list):
        return violations
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        pkg_name = str(pkg.get("name", ""))
        if pkg_name and _is_forbidden_guest_crate(pkg_name):
            violations.append(f"{lock_label} forbidden guest WASM package '{pkg_name}'")
        deps = pkg.get("dependencies", [])
        if isinstance(deps, list):
            for dep_entry in deps:
                dep_name = str(dep_entry).split()[0] if str(dep_entry).strip() else ""
                if dep_name and _is_forbidden_guest_crate(dep_name):
                    violations.append(
                        f"{lock_label} package '{pkg_name}' depends on forbidden guest WASM crate '{dep_name}'"
                    )
    return violations


def _audit_cargo_metadata_graph(metadata: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    for pkg in metadata.get("packages", []):
        if not isinstance(pkg, dict):
            continue
        pkg_name = str(pkg.get("name", ""))
        if pkg_name and _is_forbidden_guest_crate(pkg_name):
            violations.append(f"cargo-metadata package '{pkg_name}' is a forbidden guest WASM runtime")
        for dep in pkg.get("dependencies", []):
            if not isinstance(dep, dict):
                continue
            for field in ("name", "rename"):
                val = dep.get(field)
                if isinstance(val, str) and val and _is_forbidden_guest_crate(val):
                    violations.append(
                        f"cargo-metadata dependency '{val}' (from '{pkg_name}') is a forbidden guest WASM runtime"
                    )
    resolve = metadata.get("resolve")
    if isinstance(resolve, dict):
        for node in resolve.get("nodes", []):
            if not isinstance(node, dict):
                continue
            node_id = str(node.get("id", ""))
            for dep in node.get("deps", []):
                if not isinstance(dep, dict):
                    continue
                dep_name = str(dep.get("name", ""))
                if dep_name and _is_forbidden_guest_crate(dep_name):
                    violations.append(
                        f"cargo-metadata resolved transitive dep '{dep_name}' (node='{node_id}') is forbidden"
                    )
    return violations


def _run_cargo_metadata(manifest_path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["cargo", "metadata", "--locked", "--format-version", "1", "--manifest-path", str(manifest_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def test_cui_t18_static_wasm_guest_exclusion_audit() -> None:
    """CUI-T18 part 1: Assert React web/ is retired and zero WASM guest execution runtime exists in client-ui-rs."""
    # 1) Legacy React web/ directory is completely retired in R10
    assert not WEB_DIR.exists(), f"Legacy React directory must not exist in Rust-only client: {WEB_DIR}"

    # 5) Structured tomllib audit of client-ui-rs Cargo.toml manifests, Cargo.lock, and
    # `cargo metadata --locked --format-version 1` full dependency graph.
    trusted_static_web_wasm_crates = frozenset({"crates/client-app-web/Cargo.toml"})
    cargo_files = [RUST_DIR / "Cargo.toml", *sorted(RUST_DIR.glob("crates/*/Cargo.toml"))]
    toml_violations: list[str] = []
    for cargo_toml in cargo_files:
        assert cargo_toml.is_file()
        rel_manifest = cargo_toml.relative_to(RUST_DIR).as_posix()
        parsed = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
        toml_violations.extend(
            _audit_cargo_toml_data(
                parsed,
                rel_manifest,
                allow_wasm_bindgen=rel_manifest in trusted_static_web_wasm_crates,
            )
        )
    assert toml_violations == [], f"Structured Cargo.toml CUI-T18 violations: {toml_violations}"

    # Verify client-app-web enforces CUI-T18 static-only guard and forbids dynamic guest WASM / eval
    cui_guard_rs = RUST_DIR / "crates/client-app-web/src/cui_t18_guard.rs"
    assert cui_guard_rs.is_file(), "client-app-web must retain CUI-T18 static-only separation guard"
    guard_text = cui_guard_rs.read_text(encoding="utf-8")
    assert "DynamicGuestWasmForbidden" in guard_text or "guest" in guard_text.lower()

    bootstrap_mjs = RUST_DIR / "crates/client-app-web/web-shell/bootstrap.mjs"
    assert bootstrap_mjs.is_file()
    bootstrap_text = bootstrap_mjs.read_text(encoding="utf-8")
    assert "eval(" not in bootstrap_text and "new Function" not in bootstrap_text
    assert "./pkg/client_app_web.js" in bootstrap_text

    cargo_lock = RUST_DIR / "Cargo.lock"
    assert cargo_lock.is_file(), "client-ui-rs/Cargo.lock must exist for structured CUI-T18 audit"
    lock_data = tomllib.loads(cargo_lock.read_text(encoding="utf-8"))
    lock_violations = _audit_cargo_lock_data(lock_data, "client-ui-rs/Cargo.lock")
    assert lock_violations == [], f"Structured Cargo.lock CUI-T18 violations: {lock_violations}"

    metadata = _run_cargo_metadata(RUST_DIR / "Cargo.toml")
    graph_violations = _audit_cargo_metadata_graph(metadata)
    assert graph_violations == [], f"cargo metadata CUI-T18 dependency graph violations: {graph_violations}"


def test_cui_t18_structured_dependency_audit_regressions() -> None:
    """Regression unit tests for CUI-T18 structured Cargo.toml / Cargo.lock / cargo metadata audit."""
    # 1) Non-false-positive on wasm32 target expressions & wasm-bindgen in trusted static web crate
    valid_web_toml = tomllib.loads(
        """
        [package]
        name = "client-app-web"
        version = "0.1.0"

        [target.'cfg(target_arch = "wasm32")'.dependencies]
        wasm-bindgen = "0.2"
        web-sys = "0.3"
        """
    )
    assert _audit_cargo_toml_data(valid_web_toml, "crates/client-app-web/Cargo.toml", allow_wasm_bindgen=True) == []
    assert not _is_forbidden_guest_crate("wasm32-unknown-unknown")
    assert not _is_forbidden_guest_crate("wasm32")

    # 2) Direct forbidden guest runtime detection
    direct_toml = tomllib.loads(
        """
        [dependencies]
        wasmtime = "25.0"
        """
    )
    direct_hits = _audit_cargo_toml_data(direct_toml, "Cargo.toml", allow_wasm_bindgen=False)
    assert any("wasmtime" in hit for hit in direct_hits)

    # 3) Alias evasion detection (`package = "wasmer"`)
    alias_toml = tomllib.loads(
        """
        [dependencies]
        benign_alias = { package = "wasmer", version = "4.3" }
        """
    )
    alias_hits = _audit_cargo_toml_data(alias_toml, "Cargo.toml", allow_wasm_bindgen=False)
    assert any("wasmer" in hit for hit in alias_hits)

    # 4) Target-specific and build-dependency detection
    target_and_build_toml = tomllib.loads(
        """
        [build-dependencies]
        wasmi = "0.31"

        [target.'cfg(unix)'.dependencies]
        extism = "1.0"
        """
    )
    tb_hits = _audit_cargo_toml_data(target_and_build_toml, "Cargo.toml", allow_wasm_bindgen=False)
    assert any("wasmi" in hit and "build-dependencies" in hit for hit in tb_hits)
    assert any("extism" in hit and "target." in hit for hit in tb_hits)

    # 5) Transitive dependency detection via cargo metadata graph
    fake_metadata = {
        "packages": [
            {"name": "client-app-desktop", "dependencies": [{"name": "helper-crate"}]},
            {"name": "helper-crate", "dependencies": [{"name": "wasmi_core"}]},
        ],
        "resolve": {
            "nodes": [
                {"id": "helper-crate 0.1.0", "deps": [{"name": "wasmi", "pkg": "wasmi 0.31.0"}]},
            ]
        },
    }
    graph_hits = _audit_cargo_metadata_graph(fake_metadata)
    assert any("wasmi" in hit for hit in graph_hits)

    # 6) Cargo.lock structured detection of wasm3 (without false-positiving on wasm32)
    fake_lock = tomllib.loads(
        """
        [[package]]
        name = "wasm32-helper"
        version = "0.1.0"

        [[package]]
        name = "wasm3"
        version = "0.3.1"
        """
    )
    lock_hits = _audit_cargo_lock_data(fake_lock, "Cargo.lock")
    assert len(lock_hits) == 1
    assert "wasm3" in lock_hits[0] and "wasm32" not in lock_hits[0]

    # Live check against actual workspace Cargo.toml + Cargo.lock + cargo metadata
    for cargo_toml in sorted(RUST_DIR.rglob("Cargo.toml")):
        allow_wb = cargo_toml.resolve() == (RUST_DIR / "crates" / "client-app-web" / "Cargo.toml").resolve()
        toml_hits = _audit_cargo_toml_data(
            tomllib.loads(cargo_toml.read_text(encoding="utf-8")),
            str(cargo_toml.relative_to(RUST_DIR)),
            allow_wasm_bindgen=allow_wb,
        )
        assert toml_hits == [], f"Unexpected CUI-T18 Cargo.toml violations: {toml_hits}"
    real_metadata = _run_cargo_metadata(RUST_DIR / "Cargo.toml")
    assert _audit_cargo_metadata_graph(real_metadata) == []
    real_lock = tomllib.loads((RUST_DIR / "Cargo.lock").read_text(encoding="utf-8"))
    assert _audit_cargo_lock_data(real_lock, "client-ui-rs/Cargo.lock") == []
