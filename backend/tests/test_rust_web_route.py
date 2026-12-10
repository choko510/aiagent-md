"""Tests for R10 default Rust/WASM Web UI serving on /, /rust-web redirect, and /recovery."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from aiagent_api.app import create_app
from fastapi.testclient import TestClient

EXPECTED_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "style-src 'self'; "
    "img-src 'self' blob: data:; "
    "connect-src 'self' wss: https:; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _create_rust_dist(base: Path) -> Path:
    dist = base / "rust-web-dist"
    (dist / "pkg").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>rust-wasm-shell</body></html>", encoding="utf-8")
    (dist / "pkg" / "client_app_web.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
    (dist / "pkg" / "boot.mjs").write_text("export const boot = () => {};", encoding="utf-8")
    (dist / "pkg" / "helper.js").write_text("console.log('rust-web');", encoding="utf-8")
    (dist / "app.css").write_text("body { margin: 0; }", encoding="utf-8")
    (dist / "bootstrap.mjs").write_text("export const init = () => {};", encoding="utf-8")
    (dist / "fallback-nomodule.js").write_text("console.log('recovery');", encoding="utf-8")
    return dist


def _assert_security_headers(headers: dict[str, str] | object) -> None:
    csp = headers["content-security-policy"]  # type: ignore[index]
    assert csp == EXPECTED_CSP
    assert "'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    assert "'unsafe-inline'" not in csp
    assert headers["x-content-type-options"] == "nosniff"  # type: ignore[index]
    assert headers["referrer-policy"] == "no-referrer"  # type: ignore[index]


def test_rust_web_served_on_root_by_default_without_feature_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_dist = _create_rust_dist(tmp_path)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")
    (rust_dist / "escape.txt").symlink_to(secret_file)

    monkeypatch.delenv("AIAGENT_RUST_WEB_ENABLED", raising=False)
    monkeypatch.setenv("AIAGENT_RUST_WEB_DIST_DIR", str(rust_dist))

    app = create_app(db=SimpleNamespace())  # type: ignore[arg-type]
    with TestClient(app) as client:
        # Root / serves Rust WASM UI directly with strict CSP + Cache-Control
        root_resp = client.get("/")
        assert root_resp.status_code == 200
        assert "rust-wasm-shell" in root_resp.text
        _assert_security_headers(root_resp.headers)
        assert root_resp.headers["cache-control"] == "no-cache"

        # Root static assets served with exact MIME types & security headers
        wasm_resp = client.get("/pkg/client_app_web.wasm")
        assert wasm_resp.status_code == 200
        assert wasm_resp.headers["content-type"].startswith("application/wasm")
        assert wasm_resp.content == b"\x00asm\x01\x00\x00\x00"
        _assert_security_headers(wasm_resp.headers)
        assert "max-age=3600" in wasm_resp.headers["cache-control"]

        for js_path in ("/bootstrap.mjs", "/fallback-nomodule.js", "/pkg/boot.mjs", "/pkg/helper.js"):
            js_resp = client.get(js_path)
            assert js_resp.status_code == 200
            assert js_resp.headers["content-type"].startswith("application/javascript")
            _assert_security_headers(js_resp.headers)

        css_resp = client.get("/app.css")
        assert css_resp.status_code == 200
        assert css_resp.headers["content-type"].startswith("text/css")
        _assert_security_headers(css_resp.headers)

        # /rust-web and /rust-web/ redirect to / preserving query string
        for legacy_path in ("/rust-web?tab=console&sub=tasks", "/rust-web/?ui=v8&safe_mode=1"):
            redir = client.get(legacy_path, follow_redirects=False)
            assert redir.status_code == 307
            expected_qs = legacy_path.split("?", 1)[1]
            assert redir.headers["location"] == f"/?{expected_qs}"
            _assert_security_headers(redir.headers)

        # Path traversal & symlink escapes rejected with 404
        for bad_path in (
            "/pkg/%2e%2e/%2e%2e/secret.txt",
            "/rust-web/../secret.txt",
            "/rust-web/%2e%2e/secret.txt",
            "/rust-web/escape.txt",
            "/rust-web/does-not-exist.wasm",
        ):
            bad_resp = client.get(bad_path)
            assert bad_resp.status_code == 404
            assert "TOP_SECRET" not in bad_resp.text


def test_static_recovery_always_available_and_explicit_disable_respected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_dist = _create_rust_dist(tmp_path)
    empty_dist = tmp_path / "empty-rust-dist"
    empty_dist.mkdir()

    # Explicit False disables / static mounting, but /recovery remains available
    app_disabled = create_app(
        db=SimpleNamespace(),  # type: ignore[arg-type]
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=False,
    )
    with TestClient(app_disabled) as client:
        assert client.get("/").status_code == 404
        assert client.get("/rust-web").status_code == 404
        rec = client.get("/recovery")
        assert rec.status_code == 200
        assert "Safe-Start" in rec.text
        assert "/?safe_mode=1" in rec.text
        assert "/healthz" in rec.text
        assert rec.headers["cache-control"] == "no-store"
        _assert_security_headers(rec.headers)

    # Missing index.html -> / not registered (404), /recovery still works
    monkeypatch.delenv("AIAGENT_RUST_WEB_DIST_DIR", raising=False)
    app_missing_index = create_app(
        db=SimpleNamespace(),  # type: ignore[arg-type]
        rust_web_dist_dir=empty_dist,
        rust_web_enabled=True,
    )
    with TestClient(app_missing_index) as client:
        assert client.get("/").status_code == 404
        assert client.get("/recovery").status_code == 200
