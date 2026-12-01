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
    *, fail: bool, source: Path | None = None, target: str = "test_sample.py"
) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[1] / "packages/development/scripts/ntlint_cell_fixture"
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


def test_real_cli_jsonl_is_parsed_as_candidates_only() -> None:
    result = _run_fixture(fail=False)
    assert result.returncode == 0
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
