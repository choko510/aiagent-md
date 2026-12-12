"""R3: Installer & Server Connectivity Setup tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from aiagent_core.connectivity_setup import (
    ConnectivityConfig,
    ConnectivityConfigError,
    connectivity_state_path,
    load_connectivity_config,
    normalize_public_origin,
    run_connectivity_diagnostics,
    save_connectivity_config_with_rollback,
    unpublish_connectivity,
    validate_connectivity_config,
)


def test_default_connectivity_is_local_only_and_external_off() -> None:
    cfg = validate_connectivity_config(ConnectivityConfig())
    assert cfg.ingressMode == "local_only"
    assert cfg.externalExposureEnabled is False
    assert cfg.bindHost == "127.0.0.1"
    assert cfg.deviceGatewayEnabled is False


def test_rejects_quick_tunnel_plaintext_remote_and_wildcard_proxies() -> None:
    with pytest.raises(ConnectivityConfigError, match="Quick Tunnels"):
        normalize_public_origin("https://random-word.trycloudflare.com")
    with pytest.raises(ConnectivityConfigError, match="https://"):
        normalize_public_origin("http://ai.example.com")
    assert normalize_public_origin("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert normalize_public_origin("ai.example.com/") == "https://ai.example.com"

    with pytest.raises(ConnectivityConfigError, match="wildcard"):
        validate_connectivity_config(ConnectivityConfig(trustedProxyCidrs=["*"]))
    with pytest.raises(ConnectivityConfigError, match="/0"):
        validate_connectivity_config(ConnectivityConfig(trustedProxyCidrs=["0.0.0.0/0"]))


def test_save_rollback_unpublish_and_upgrade_preservation(tmp_path: Path) -> None:
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()

    initial = ConnectivityConfig(
        ingressMode="cloudflare_tunnel",
        publicOrigin="https://ai.example.com",
    )
    res = save_connectivity_config_with_rollback(compose_dir, initial)
    assert res["ok"] is True
    loaded = load_connectivity_config(compose_dir)
    assert loaded is not None
    assert loaded.ingressMode == "cloudflare_tunnel"
    assert loaded.externalExposureEnabled is True
    assert loaded.publicOrigin == "https://ai.example.com"

    def failing_apply(_cfg: ConnectivityConfig) -> None:
        raise RuntimeError("simulated apply failure")

    with pytest.raises(ConnectivityConfigError, match="rolled back"):
        save_connectivity_config_with_rollback(
            compose_dir,
            ConnectivityConfig(ingressMode="reverse_proxy", publicOrigin="https://bad.example.com"),
            apply_fn=failing_apply,
        )

    # Original config preserved after rollback
    after_rollback = load_connectivity_config(compose_dir)
    assert after_rollback is not None
    assert after_rollback.ingressMode == "cloudflare_tunnel"
    assert after_rollback.publicOrigin == "https://ai.example.com"

    # Unpublish reverts to local_only
    unpub = unpublish_connectivity(compose_dir)
    assert unpub["ok"] is True
    after_unpub = load_connectivity_config(compose_dir)
    assert after_unpub is not None
    assert after_unpub.ingressMode == "local_only"
    assert after_unpub.externalExposureEnabled is False
    assert after_unpub.bindHost == "127.0.0.1"
    assert after_unpub.publicOrigin is None


def test_diagnostics_against_real_fastapi_server() -> None:
    import socket
    import threading
    import time

    import uvicorn
    from aiagent_api.app import create_app

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    class _DummyDb:
        def one(self, *_args: object, **_kwargs: object) -> None:
            return None

        def all(self, *_args: object, **_kwargs: object) -> list[object]:
            return []

        def close(self) -> None:
            pass

    app = create_app(db=_DummyDb())  # type: ignore[arg-type]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    try:
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        diag = run_connectivity_diagnostics(f"http://127.0.0.1:{port}", local_port=port)
        assert diag["overallOk"] is True
        assert diag["dns"]["ok"] is True
        assert diag["http"]["ok"] is True
        assert diag["sse"]["ok"] is True
        assert diag["sse"]["heartbeatSeconds"] <= 25
        assert diag["wss"]["wssConnectPath"] == "/v1/device/connect"
    finally:
        server.should_exit = True
        t.join(timeout=5)


def test_ops_cli_connectivity_setup_status_unpublish(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    fake_repo = tmp_path / "repo"
    (fake_repo / "deploy" / "compose").mkdir(parents=True)
    (fake_repo / "deploy" / "compose" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")

    env = {"PYTHONPATH": str(repo_root / "backend" / "packages" / "core" / "src")}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "aiagent_core.ops",
            "--repo-root",
            str(fake_repo),
            "connectivity",
            "setup",
            "--ingress",
            "cloudflare_tunnel",
            "--public-origin",
            "https://my.example.com",
            "--non-interactive",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["config"]["ingressMode"] == "cloudflare_tunnel"
    assert connectivity_state_path(fake_repo / "deploy" / "compose").is_file()

    proc_unpub = subprocess.run(
        [
            sys.executable,
            "-m",
            "aiagent_core.ops",
            "--repo-root",
            str(fake_repo),
            "connectivity",
            "unpublish",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_unpub.returncode == 0, proc_unpub.stderr
    unpub_payload = json.loads(proc_unpub.stdout)
    assert unpub_payload["config"]["ingressMode"] == "local_only"
    assert unpub_payload["config"]["externalExposureEnabled"] is False
