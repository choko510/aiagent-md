"""Opt-in real CLI compatibility against a synthetic, offline local provider."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiagent_development.contracts import InvalidEvidence
from aiagent_development.ntlint_report import parse_ntlint_jsonl

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("AIAGENT_NTLINT_MOCK_E2E") != "1",
    reason="requires disposable offline ntlint Docker fixture",
)


def _run_fixture(
    *,
    fail: bool,
    source: Path | None = None,
    target: str = "test_sample.py",
    capture: Path | None = None,
    arm: str = "bare",
) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1] / "packages/development/scripts/ntlint_cell_fixture"
    capture_args = (
        ["-e", "NTLINT_FIXTURE_CAPTURE=1", "--mount", f"type=bind,src={capture},dst=/capture"] if capture else []
    )
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--memory",
            "512m",
            "--pids-limit",
            "64",
            "--entrypoint",
            "/usr/local/bin/node",
            "-e",
            f"NTLINT_FIXTURE_FAIL={int(fail)}",
            "-e",
            f"NTLINT_FIXTURE_TARGET={target}",
            "-e",
            f"NTLINT_FIXTURE_ARM={arm}",
            *capture_args,
            "--mount",
            f"type=bind,src={source or root / 'sample'},dst=/synthetic,readonly",
            "--mount",
            f"type=bind,src={root / 'mock_provider.mjs'},dst=/fixture.mjs,readonly",
            "codex-ntlint-offline-fixture",
            "/fixture.mjs",
        ],
        capture_output=True,
        text=True,
        timeout=40,
        check=False,
    )


def test_real_cli_jsonl_is_parsed_as_candidates_only(tmp_path: Path) -> None:
    import json

    from aiagent_gateways.ntlint_provider import parse_ntlint_wire_request

    result = _run_fixture(fail=False, capture=tmp_path)
    assert result.returncode == 0
    body = (tmp_path / "request.json").read_bytes()
    assert b"fixture-key" not in body
    sent = json.loads(body)
    assert sent["state"] == ""
    assert any("assert 1 + 1 == 2" in q["instructions"]["code"] for q in sent["questions"].values())
    request = parse_ntlint_wire_request(body, arm="bare")
    assert len(request.question_ids) == 5
    report = parse_ntlint_jsonl(
        result.stdout,
        exit_code=result.returncode,
        source_sha="a" * 40,
        expected_sha="a" * 40,
        allowed_paths=("test_sample.py",),
    )
    assert report.status == "REVIEW_REQUIRED" and report.verdicts == 5
    assert len(report.findings) == 5 and all(item.message_id == "candidate" for item in report.findings)
    assert all(not hasattr(item, "subject") for item in report.findings)


def test_provider_failure_is_not_a_success() -> None:
    result = _run_fixture(fail=True)
    assert result.returncode == 2
    try:
        report = parse_ntlint_jsonl(
            result.stdout,
            exit_code=result.returncode,
            source_sha="a" * 40,
            expected_sha="a" * 40,
            allowed_paths=("test_sample.py",),
        )
    except InvalidEvidence:
        return
    assert report.status == "INCOMPLETE" and not report.complete


def test_real_cli_file_arm_currently_sends_empty_state(tmp_path: Path) -> None:
    import json

    from aiagent_gateways.ntlint_provider import parse_ntlint_wire_request

    result = _run_fixture(fail=False, capture=tmp_path, arm="file")
    assert result.returncode == 0
    body = (tmp_path / "request.json").read_bytes()
    # Upstream 0.1.1 currently hard-codes an empty state in run.ts, despite
    # documenting file mode as sending the full file. Preserve conservative
    # disclosure approval until the pinned upstream behavior is resolved.
    request = json.loads(body)
    assert request["state"] == ""
    assert any("assert 1 + 1 == 2" in q["instructions"]["code"] for q in request["questions"].values())
    assert len(parse_ntlint_wire_request(body, arm="file").question_ids) == 5
    assert len(parse_ntlint_wire_request(body, arm="bare").question_ids) == 5


def test_scan_runner_without_supervisor_bridge_is_refused() -> None:
    root = Path(__file__).resolve().parents[1] / "packages/development/scripts/ntlint_cell_fixture"
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            "/usr/local/bin/node",
            "--mount",
            f"type=bind,src={root / 'sample'},dst=/synthetic,readonly",
            "--workdir",
            "/synthetic",
            "codex-ntlint-offline-fixture",
            "--openssl-config=/dev/null",
            "/usr/local/lib/aiagent-ntlint/scan-runner.mjs",
            "check",
            "test_sample.py",
            "--arm",
            "bare",
            "--cache",
            "none",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2 and result.stdout == ""
