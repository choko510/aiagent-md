"""R11-Final & HF-06 Mechanical Cross-Language API Contract Verification.

Validates:
1. Exact JSON request contracts emitted by Rust `workspace_contracts.rs` against real
   Backend Pydantic models (`aiagent_api.skills`, `aiagent_api.marketplace_routes`,
   `aiagent_multimodal.contracts`, `aiagent_domain.generated`), asserting exact
   `EXPECTED_OPERATION_IDS` parity (no weak `>= N` count checks).
2. Response contract verification for both valid backend-shaped JSON envelopes and
   malformed/missing-required-field envelopes (`approvalId`, `recordVersion`,
   `contentDigest`, `schemaDigest`, `manifestDigest`, `jobId`, `tools`) in both
   Python Pydantic models and Rust `workspace_contracts` response parser tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from aiagent_api.marketplace_routes import (
    ApproveMcpProviderRequest,
    BindMcpCredentialRequest,
    DisableMcpProviderRequest,
    DiscoverMcpEndpointRequest,
    EnableMcpProviderRequest,
    PinMcpProviderRequest,
    RegisterMcpProviderRequest,
    UpgradeMcpProviderRequest,
)
from aiagent_api.skills import (
    CreateApprovalRequest,
    EnableRequest,
    IngestSourceRequest,
    InstallRequest,
    RevisionRequest,
    RollbackRequest,
    UpdateRequest,
)
from aiagent_artifact_generation.contracts import GenerationRequestV1, RevisionRequestV1
from aiagent_domain.generated import ApprovalDecisionCommandV1, TaskSteerCommandV1, TaskSubmitCommandV1
from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
from pydantic import BaseModel, ConfigDict, Field, ValidationError

SAMPLE_SHA = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
SAMPLE_SHA_2 = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
R11_MANIFEST_PATH = Path(__file__).resolve().parent / "r11_required_flows.json"

EXPECTED_OPERATION_IDS: frozenset[str] = frozenset(
    {
        "skill_ingest_github",
        "skill_ingest_clawhub",
        "skill_approval",
        "skill_install",
        "skill_enable",
        "skill_disable",
        "skill_update",
        "mcp_discover",
        "mcp_register",
        "mcp_approve",
        "mcp_pin",
        "mcp_disable",
        "mcp_upgrade",
        "mm_handoff",
        "approval_decision",
        "task_steer",
        "artifact_html",
        "artifact_revise",
    }
)


# ---------------------------------------------------------------------------
# Strict Backend Response Envelope Contracts (HF-06)
# ---------------------------------------------------------------------------


class _SkillApprovalResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    approvalId: str = Field(min_length=1)
    policyRevision: str | None = None
    expiresAt: str | None = None


class _SkillApprovalReceipt(BaseModel):
    model_config = ConfigDict(extra="allow")
    result: _SkillApprovalResult


class SkillApprovalResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    receipt: _SkillApprovalReceipt


class SkillInstallationResponseItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1)
    releaseId: str = Field(min_length=1)
    recordVersion: int = Field(ge=1)
    contentDigest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    effective: str = Field(min_length=1)


class SkillInstallationsResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    installations: list[SkillInstallationResponseItem]


class SkillHistoryReleaseItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1)
    contentDigest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    state: str = Field(min_length=1)


class SkillHistoryResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    releases: list[SkillHistoryReleaseItem]


class McpProviderResponseItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    providerId: str = Field(min_length=1)
    recordVersion: int = Field(ge=1)
    manifestDigest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    schemaDigest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    effectiveState: str = Field(min_length=1)


class McpProvidersResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    providers: list[McpProviderResponseItem]


class McpDiscoverToolItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = Field(min_length=1)
    inputSchema: dict[str, Any]


class McpDiscoverResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    providerId: str = Field(min_length=1)
    endpointUrl: str = Field(min_length=1)
    schemaDigest: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    tools: list[McpDiscoverToolItem]


class MultimodalJobResponseEnvelope(BaseModel):
    model_config = ConfigDict(extra="allow")
    jobId: str = Field(min_length=1)
    status: str = Field(min_length=1)


def _cargo_bin_and_env() -> tuple[str, Path, dict[str, str]]:
    cargo = shutil.which("cargo") or "/usr/local/cargo/bin/cargo"
    if not Path(cargo).exists() and shutil.which("cargo") is None:
        pytest.fail("cargo binary not found; cannot verify Rust-emitted contracts")
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PATH"] = f"/usr/local/cargo/bin:{Path.home() / '.cargo/bin'}:{env.get('PATH', '')}"
    env.setdefault("CARGO_TARGET_DIR", "/tmp/r11-contract-target")
    return cargo, repo_root, env


def test_skill_request_contracts_match_pydantic_and_reject_omissions() -> None:
    # IngestSourceRequest (github & clawhub)
    IngestSourceRequest.model_validate({"sourceKind": "github", "locator": "https://github.com/org/repo"})
    IngestSourceRequest.model_validate({"sourceKind": "clawhub", "ownerHandle": "alice", "slug": "demo-skill"})

    # CreateApprovalRequest requires expectedContentDigest
    CreateApprovalRequest.model_validate(
        {
            "action": "install",
            "releaseId": "rel-1",
            "expectedContentDigest": SAMPLE_SHA,
        }
    )
    with pytest.raises(ValidationError):
        CreateApprovalRequest.model_validate({"action": "install", "releaseId": "rel-1"})

    # InstallRequest requires expectedContentDigest + approvalId
    InstallRequest.model_validate({"expectedContentDigest": SAMPLE_SHA, "approvalId": "apr-1"})
    with pytest.raises(ValidationError):
        InstallRequest.model_validate({"approvalId": "apr-1"})

    # EnableRequest requires expectedRevision + expectedContentDigest + approvalId
    EnableRequest.model_validate(
        {
            "expectedRevision": 1,
            "expectedContentDigest": SAMPLE_SHA,
            "approvalId": "apr-2",
        }
    )
    with pytest.raises(ValidationError):
        EnableRequest.model_validate({})

    # RevisionRequest (disable/remove) requires expectedRevision >= 1
    RevisionRequest.model_validate({"expectedRevision": 2})
    with pytest.raises(ValidationError):
        RevisionRequest.model_validate({})

    # UpdateRequest & RollbackRequest require all 4 fields
    upd_payload = {
        "targetReleaseId": "rel-2",
        "expectedRevision": 2,
        "expectedContentDigest": SAMPLE_SHA,
        "approvalId": "apr-3",
    }
    UpdateRequest.model_validate(upd_payload)
    RollbackRequest.model_validate(upd_payload)
    with pytest.raises(ValidationError):
        UpdateRequest.model_validate({})
    with pytest.raises(ValidationError):
        RollbackRequest.model_validate({"targetReleaseId": "rel-2"})


def test_mcp_request_contracts_match_pydantic_and_reject_empty_bodies() -> None:
    DiscoverMcpEndpointRequest.model_validate({"endpointUrl": "https://mcp.example.test/rpc"})

    reg_payload = {
        "providerId": "demo-mcp",
        "displayName": "Demo MCP",
        "endpointUrl": "https://mcp.example.test/rpc",
        "pinnedVersion": "1.0.0",
        "sourceKind": "manual",
        "transport": "streamable_http",
        "authMode": "none",
        "allowedTools": ["echo"],
        "toolSchemas": [
            {
                "name": "echo",
                "description": "Echo input",
                "inputSchema": {"type": "object"},
            }
        ],
        "manifest": {
            "providerId": "demo-mcp",
            "displayName": "Demo MCP",
            "endpointUrl": "https://mcp.example.test/rpc",
            "pinnedVersion": "1.0.0",
        },
    }
    RegisterMcpProviderRequest.model_validate(reg_payload)

    # Approve & Enable require expectedRecordVersion + expectedManifestDigest + expectedSchemaDigest
    cas_payload = {
        "expectedRecordVersion": 1,
        "expectedManifestDigest": SAMPLE_SHA,
        "expectedSchemaDigest": SAMPLE_SHA_2,
    }
    ApproveMcpProviderRequest.model_validate(cas_payload)
    EnableMcpProviderRequest.model_validate(cas_payload)
    with pytest.raises(ValidationError):
        ApproveMcpProviderRequest.model_validate({})
    with pytest.raises(ValidationError):
        EnableMcpProviderRequest.model_validate({})

    # Pin requires expectedRecordVersion + expectedSchemaDigest + tools
    PinMcpProviderRequest.model_validate(
        {
            "expectedRecordVersion": 2,
            "expectedSchemaDigest": SAMPLE_SHA_2,
            "tools": [
                {
                    "name": "echo",
                    "description": "Echo input",
                    "inputSchema": {"type": "object"},
                }
            ],
        }
    )
    with pytest.raises(ValidationError):
        PinMcpProviderRequest.model_validate({})

    # Disable requires expectedRecordVersion
    DisableMcpProviderRequest.model_validate({"expectedRecordVersion": 3})
    with pytest.raises(ValidationError):
        DisableMcpProviderRequest.model_validate({})

    # Upgrade requires expectedRecordVersion + endpointUrl + pinnedVersion
    UpgradeMcpProviderRequest.model_validate(
        {
            "expectedRecordVersion": 4,
            "endpointUrl": "https://mcp.example.test/rpc",
            "pinnedVersion": "1.1.0",
            "allowedTools": [],
            "toolSchemas": [],
            "manifest": {"endpointUrl": "https://mcp.example.test/rpc", "pinnedVersion": "1.1.0"},
        }
    )
    with pytest.raises(ValidationError):
        UpgradeMcpProviderRequest.model_validate({})


def test_multimodal_and_task_handoff_contracts_match_pydantic() -> None:
    # MmiRequestV1 requires non-empty idempotency_key & deadline_at
    req = MmiRequestV1(
        source_artifact_id="art-1",
        source=MmiSource(kind="user_upload", acquired_at="2026-12-08T00:00:00Z"),
        requested_fields=(),
        allow_local_ocr=False,
        idempotency_key="idem-mm-1",
        deadline_at="2026-12-09T00:00:00Z",
    )
    assert req.idempotency_key == "idem-mm-1"
    with pytest.raises(ValueError):
        MmiRequestV1(
            source_artifact_id="art-1",
            source=MmiSource(kind="user_upload", acquired_at="2026-12-08T00:00:00Z"),
            idempotency_key="",
            deadline_at="2026-12-09T00:00:00Z",
        )

    # TaskSubmitCommandV1 has extra="forbid": MUST accept clean handoff and REJECT artifact_ids
    TaskSubmitCommandV1.model_validate(
        {
            "schemaVersion": "1.0",
            "goal": "Analyze multimodal artifact art-1",
            "profile": "default",
        }
    )
    with pytest.raises(ValidationError):
        TaskSubmitCommandV1.model_validate(
            {
                "schemaVersion": "1.0",
                "goal": "Analyze multimodal artifact art-1",
                "artifact_ids": ["art-1"],
            }
        )


def test_r11_manifest_has_no_form_existence_only_flow_ids() -> None:
    manifest = json.loads(R11_MANIFEST_PATH.read_text(encoding="utf-8"))
    flow_ids = manifest["requiredFlowIds"]
    assert len(flow_ids) == manifest["requiredFlowCount"]
    assert len(set(flow_ids)) == len(flow_ids), "Duplicate flow IDs in r11_required_flows.json"
    for fid in flow_ids:
        assert not fid.endswith("-FORMS"), f"Form-existence-only flow ID is prohibited in R11-Final: {fid}"


def test_rust_emitted_contract_samples_validate_against_pydantic() -> None:
    """Invoke Rust workspace_contracts unit test and validate EVERY Rust-emitted JSON
    directly against Backend Pydantic models with exact EXPECTED_OPERATION_IDS parity."""
    cargo, repo_root, env = _cargo_bin_and_env()
    proc = subprocess.run(
        [
            cargo,
            "test",
            "-p",
            "client-app-web",
            "r11_emit_contract_samples_for_cross_lang_parity",
            "--locked",
            "--",
            "--nocapture",
        ],
        cwd=repo_root / "client-ui-rs",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    samples: dict[str, dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("R11_CONTRACT_SAMPLE:"):
            rest = line[len("R11_CONTRACT_SAMPLE:") :]
            name, raw = rest.split("=", 1)
            samples[name] = json.loads(raw)

    assert set(samples.keys()) == EXPECTED_OPERATION_IDS, (
        f"Exact operation ID mismatch: missing={sorted(EXPECTED_OPERATION_IDS - set(samples))}, "
        f"unexpected={sorted(set(samples) - EXPECTED_OPERATION_IDS)}"
    )

    IngestSourceRequest.model_validate(samples["skill_ingest_github"])
    IngestSourceRequest.model_validate(samples["skill_ingest_clawhub"])
    CreateApprovalRequest.model_validate(samples["skill_approval"])
    InstallRequest.model_validate(samples["skill_install"])
    EnableRequest.model_validate(samples["skill_enable"])
    RevisionRequest.model_validate(samples["skill_disable"])
    UpdateRequest.model_validate(samples["skill_update"])
    RollbackRequest.model_validate(samples["skill_update"])

    DiscoverMcpEndpointRequest.model_validate(samples["mcp_discover"])
    RegisterMcpProviderRequest.model_validate(samples["mcp_register"])
    ApproveMcpProviderRequest.model_validate(samples["mcp_approve"])
    EnableMcpProviderRequest.model_validate(samples["mcp_approve"])
    PinMcpProviderRequest.model_validate(samples["mcp_pin"])
    DisableMcpProviderRequest.model_validate(samples["mcp_disable"])
    UpgradeMcpProviderRequest.model_validate(samples["mcp_upgrade"])

    TaskSubmitCommandV1.model_validate(samples["mm_handoff"])
    assert "artifact_ids" not in samples["mm_handoff"]
    ApprovalDecisionCommandV1.model_validate(samples["approval_decision"])
    TaskSteerCommandV1.model_validate(samples["task_steer"])
    GenerationRequestV1.model_validate(samples["artifact_html"])
    RevisionRequestV1.model_validate(samples["artifact_revise"])


def test_response_contracts_validate_backend_envelopes_and_reject_malformed_payloads() -> None:
    """HF-06 Response Contract Verification: validate both valid backend-shaped JSON
    envelopes and fail-closed rejection of missing/malformed required fields across
    Python Pydantic models AND Rust `workspace_contracts` response parsers."""
    # 1. Skill approval receipt envelope: valid vs missing approvalId
    SkillApprovalResponseEnvelope.model_validate(
        {
            "receipt": {
                "receiptId": "rcpt-1",
                "status": "APPROVED",
                "result": {
                    "approvalId": "apr-123",
                    "policyRevision": "pol-v1",
                    "expiresAt": "2026-12-10T00:00:00Z",
                },
            }
        }
    )
    with pytest.raises(ValidationError):
        SkillApprovalResponseEnvelope.model_validate({"receipt": {"result": {}}})
    with pytest.raises(ValidationError):
        SkillApprovalResponseEnvelope.model_validate({"receipt": {"result": {"approvalId": ""}}})

    # 2. Skill installations envelope: valid vs missing recordVersion / contentDigest
    SkillInstallationsResponseEnvelope.model_validate(
        {
            "installations": [
                {
                    "id": "inst-1",
                    "skillName": "demo-skill",
                    "releaseId": "rel-1",
                    "recordVersion": 1,
                    "contentDigest": SAMPLE_SHA,
                    "effective": "enabled",
                }
            ]
        }
    )
    with pytest.raises(ValidationError):
        SkillInstallationsResponseEnvelope.model_validate(
            {
                "installations": [
                    {
                        "id": "inst-1",
                        "releaseId": "rel-1",
                        "contentDigest": SAMPLE_SHA,
                        "effective": "enabled",
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        SkillInstallationsResponseEnvelope.model_validate(
            {
                "installations": [
                    {
                        "id": "inst-1",
                        "releaseId": "rel-1",
                        "recordVersion": 0,
                        "contentDigest": SAMPLE_SHA,
                        "effective": "enabled",
                    }
                ]
            }
        )
    with pytest.raises(ValidationError):
        SkillInstallationsResponseEnvelope.model_validate(
            {
                "installations": [
                    {
                        "id": "inst-1",
                        "releaseId": "rel-1",
                        "recordVersion": 1,
                        "effective": "enabled",
                    }
                ]
            }
        )

    # 3. Skill history envelope: valid vs missing contentDigest / state
    SkillHistoryResponseEnvelope.model_validate(
        {
            "releases": [
                {
                    "id": "rel-1",
                    "contentDigest": SAMPLE_SHA,
                    "state": "installed",
                }
            ]
        }
    )
    with pytest.raises(ValidationError):
        SkillHistoryResponseEnvelope.model_validate({"releases": [{"id": "rel-1", "state": "installed"}]})
    with pytest.raises(ValidationError):
        SkillHistoryResponseEnvelope.model_validate(
            {"releases": [{"id": "rel-1", "contentDigest": "not-a-sha", "state": "installed"}]}
        )

    # 4. MCP providers list envelope: valid vs missing recordVersion / manifestDigest / schemaDigest
    McpProvidersResponseEnvelope.model_validate(
        {
            "providers": [
                {
                    "providerId": "demo-mcp",
                    "recordVersion": 2,
                    "manifestDigest": SAMPLE_SHA,
                    "schemaDigest": SAMPLE_SHA_2,
                    "effectiveState": "approved",
                }
            ]
        }
    )
    for omitted in ("recordVersion", "manifestDigest", "schemaDigest"):
        bad_item: dict[str, Any] = {
            "providerId": "demo-mcp",
            "recordVersion": 2,
            "manifestDigest": SAMPLE_SHA,
            "schemaDigest": SAMPLE_SHA_2,
            "effectiveState": "approved",
        }
        del bad_item[omitted]
        with pytest.raises(ValidationError):
            McpProvidersResponseEnvelope.model_validate({"providers": [bad_item]})

    # 5. MCP discover response envelope: valid vs missing schemaDigest / tools
    McpDiscoverResponseEnvelope.model_validate(
        {
            "providerId": "demo-mcp",
            "endpointUrl": "http://127.0.0.1:9999/mcp",
            "schemaDigest": SAMPLE_SHA_2,
            "tools": [{"name": "alpha_tool", "inputSchema": {"type": "object"}}],
        }
    )
    with pytest.raises(ValidationError):
        McpDiscoverResponseEnvelope.model_validate(
            {
                "providerId": "demo-mcp",
                "endpointUrl": "http://127.0.0.1:9999/mcp",
                "tools": [{"name": "alpha_tool", "inputSchema": {"type": "object"}}],
            }
        )
    with pytest.raises(ValidationError):
        McpDiscoverResponseEnvelope.model_validate(
            {
                "providerId": "demo-mcp",
                "endpointUrl": "http://127.0.0.1:9999/mcp",
                "schemaDigest": SAMPLE_SHA_2,
            }
        )

    # 6. Multimodal parse job response envelope: valid vs missing jobId / status
    MultimodalJobResponseEnvelope.model_validate({"jobId": "job-123", "status": "QUEUED"})
    with pytest.raises(ValidationError):
        MultimodalJobResponseEnvelope.model_validate({"artifactId": "art-456", "status": "QUEUED"})
    with pytest.raises(ValidationError):
        MultimodalJobResponseEnvelope.model_validate({"jobId": "job-123"})

    # 7. Execute Rust host-side response parser & integrity tests directly via cargo
    cargo, repo_root, env = _cargo_bin_and_env()
    proc = subprocess.run(
        [
            cargo,
            "test",
            "-p",
            "client-app-web",
            "workspace_contracts::tests::",
            "--locked",
        ],
        cwd=repo_root / "client-ui-rs",
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    # 6b. MCP credential bind request contract (valid vs empty secret)
    BindMcpCredentialRequest.model_validate(
        {"headerName": "X-API-Key", "secret": "r11-test-credential"}
    )
    with pytest.raises(ValidationError):
        BindMcpCredentialRequest.model_validate({"headerName": "X-API-Key", "secret": ""})

    assert "test result: ok." in proc.stdout
    assert "0 failed" in proc.stdout
    match = re.search(r"(\d+) passed; 0 failed", proc.stdout)
    assert match is not None, f"Unexpected cargo test summary: {proc.stdout}"
    assert int(match.group(1)) >= 1, f"Zero Rust contract tests ran: {proc.stdout}"
    assert "hf05_mcp_credential_bind_request_validates_and_matches_backend_contract" in proc.stdout
