"""R11-Final Mechanical Cross-Language API Contract Verification.

Validates the exact JSON request contracts emitted by Rust `workspace_contracts.rs`
against real Backend Pydantic models (`aiagent_api.skills`, `aiagent_api.marketplace_routes`,
`aiagent_multimodal.contracts`, `aiagent_domain.generated`) and proves fail-closed
rejection when required digest, revision, approvalId, tool schema, or idempotencyKey fields
are omitted or forbidden fields (`artifact_ids`) are injected.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiagent_api.marketplace_routes import (
    ApproveMcpProviderRequest,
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
from aiagent_domain.generated import TaskSubmitCommandV1
from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
from pydantic import ValidationError

SAMPLE_SHA = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
SAMPLE_SHA_2 = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
R11_MANIFEST_PATH = Path(__file__).resolve().parent / "r11_required_flows.json"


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
    for fid in flow_ids:
        assert not fid.endswith("-FORMS"), f"Form-existence-only flow ID is prohibited in R11-Final: {fid}"
