"""Tests for the isolated, feature-flagged /rust-web static WASM route."""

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


def _create_classic_dist(base: Path) -> Path:
    dist = base / "classic-dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>classic-react</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('classic');", encoding="utf-8")
    return dist


def _create_rust_dist(base: Path) -> Path:
    dist = base / "rust-web-dist"
    (dist / "pkg").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><html><body>rust-wasm-shell</body></html>", encoding="utf-8")
    (dist / "pkg" / "client_app_web.wasm").write_bytes(b"\x00asm\x01\x00\x00\x00")
    (dist / "pkg" / "boot.mjs").write_text("export const boot = () => {};", encoding="utf-8")
    (dist / "pkg" / "helper.js").write_text("console.log('rust-web');", encoding="utf-8")
    (dist / "style.css").write_text("body { margin: 0; }", encoding="utf-8")
    return dist


def _assert_security_headers(headers: dict[str, str] | object) -> None:
    csp = headers["content-security-policy"]  # type: ignore[index]
    assert csp == EXPECTED_CSP
    assert "'wasm-unsafe-eval'" in csp
    assert "'unsafe-eval'" not in csp
    assert "'unsafe-inline'" not in csp
    assert headers["x-content-type-options"] == "nosniff"  # type: ignore[index]
    assert headers["referrer-policy"] == "no-referrer"  # type: ignore[index]


@pytest.mark.parametrize("flag_value", [None, "", "0", "false", "FALSE", "yes", "on"])
def test_rust_web_disabled_by_default_and_classic_react_unaffected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag_value: str | None
) -> None:
    classic_dist = _create_classic_dist(tmp_path)
    rust_dist = _create_rust_dist(tmp_path)

    if flag_value is None:
        monkeypatch.delenv("AIAGENT_RUST_WEB_ENABLED", raising=False)
    else:
        monkeypatch.setenv("AIAGENT_RUST_WEB_ENABLED", flag_value)
    monkeypatch.setenv("AIAGENT_RUST_WEB_DIST_DIR", str(rust_dist))

    app = create_app(db=SimpleNamespace(), web_dist_dir=classic_dist)  # type: ignore[arg-type]
    with TestClient(app) as client:
        assert client.get("/rust-web").status_code == 404
        assert client.get("/rust-web/").status_code == 404
        assert client.get("/rust-web/pkg/client_app_web.wasm").status_code == 404

        classic_root = client.get("/")
        assert classic_root.status_code == 200
        assert "classic-react" in classic_root.text
        assert "content-security-policy" not in classic_root.headers

        classic_asset = client.get("/assets/app.js")
        assert classic_asset.status_code == 200
        assert "classic" in classic_asset.text


@pytest.mark.parametrize("flag_value", ["1", "true", "TRUE", " true "])
def test_rust_web_enabled_serves_assets_headers_blocks_traversal_and_coexists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag_value: str
) -> None:
    classic_dist = _create_classic_dist(tmp_path)
    rust_dist = _create_rust_dist(tmp_path)
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    # Symlink escaping rust_dist_root must also be rejected
    escape_link = rust_dist / "escape.txt"
    escape_link.symlink_to(secret_file)

    monkeypatch.setenv("AIAGENT_RUST_WEB_ENABLED", flag_value)
    monkeypatch.setenv("AIAGENT_RUST_WEB_DIST_DIR", str(rust_dist))

    app = create_app(db=SimpleNamespace(), web_dist_dir=classic_dist)  # type: ignore[arg-type]
    with TestClient(app) as client:
        # Index on both /rust-web and /rust-web/
        for path in ("/rust-web", "/rust-web/"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "rust-wasm-shell" in resp.text
            _assert_security_headers(resp.headers)

        # .wasm served as application/wasm
        wasm_resp = client.get("/rust-web/pkg/client_app_web.wasm")
        assert wasm_resp.status_code == 200
        assert wasm_resp.headers["content-type"].startswith("application/wasm")
        assert wasm_resp.content == b"\x00asm\x01\x00\x00\x00"
        _assert_security_headers(wasm_resp.headers)

        # .mjs / .js served as application/javascript
        for js_path in ("/rust-web/pkg/boot.mjs", "/rust-web/pkg/helper.js"):
            js_resp = client.get(js_path)
            assert js_resp.status_code == 200
            assert js_resp.headers["content-type"].startswith("application/javascript")
            _assert_security_headers(js_resp.headers)

        # .css served as text/css
        css_resp = client.get("/rust-web/style.css")
        assert css_resp.status_code == 200
        assert css_resp.headers["content-type"].startswith("text/css")
        _assert_security_headers(css_resp.headers)

        # Path traversal attempts rejected with 404
        for bad_path in (
            "/rust-web/../secret.txt",
            "/rust-web/%2e%2e/secret.txt",
            "/rust-web/pkg/%2e%2e/%2e%2e/secret.txt",
            "/rust-web/escape.txt",
            "/rust-web/does-not-exist.wasm",
        ):
            bad_resp = client.get(bad_path)
            assert bad_resp.status_code == 404
            assert "TOP_SECRET" not in bad_resp.text

        # Classic React / coexists untouched
        classic_root = client.get("/")
        assert classic_root.status_code == 200
        assert "classic-react" in classic_root.text
        assert "content-security-policy" not in classic_root.headers

        classic_asset = client.get("/assets/app.js")
        assert classic_asset.status_code == 200
        assert "classic" in classic_asset.text


def test_rust_web_explicit_args_override_env_and_require_index_html(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rust_dist = _create_rust_dist(tmp_path)
    empty_dist = tmp_path / "empty-rust-dist"
    empty_dist.mkdir()

    # Explicit False disables even when env var is "1"
    monkeypatch.setenv("AIAGENT_RUST_WEB_ENABLED", "1")
    app_disabled = create_app(
        db=SimpleNamespace(),  # type: ignore[arg-type]
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=False,
    )
    with TestClient(app_disabled) as client:
        assert client.get("/rust-web").status_code == 404

    # Explicit True enables even when env var is unset
    monkeypatch.delenv("AIAGENT_RUST_WEB_ENABLED", raising=False)
    app_enabled = create_app(
        db=SimpleNamespace(),  # type: ignore[arg-type]
        rust_web_dist_dir=rust_dist,
        rust_web_enabled=True,
    )
    with TestClient(app_enabled) as client:
        resp = client.get("/rust-web")
        assert resp.status_code == 200
        _assert_security_headers(resp.headers)

    # Missing index.html -> route not registered (404)
    app_missing_index = create_app(
        db=SimpleNamespace(),  # type: ignore[arg-type]
        rust_web_dist_dir=empty_dist,
        rust_web_enabled=True,
    )
    with TestClient(app_missing_index) as client:
        assert client.get("/rust-web").status_code == 404
