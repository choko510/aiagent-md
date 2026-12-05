"""Approval request construction is not authority or Provider execution."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import ProjectionFile, ProjectionManifest
from aiagent_development.contracts import InvalidEvidence, ProjectScope
from aiagent_development.ntlint_disclosure import disclosure_request, disclosure_request_sha256, public_disclosure
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_domain.tools import PROFILE_TOOLS, TOOLS
from jsonschema import Draft202012Validator


@pytest.fixture
def context():
    scope = ProjectScope("tenant", "owner", "project", "workspace", "example/repo", "feat/a", "a" * 40, "1")
    manifest = ProjectionManifest(
        Identity("tenant", "owner", "binding", "1", "b" * 40),
        "c" * 40,
        (ProjectionFile("tests/test_a.py", "d" * 40, "e" * 64, 20),),
        20,
        Coverage.PARTIAL,
        (),
        "ntlint-selected-v1",
    )
    recipe = ntlint_scan_recipe(manifest, ("tests/test_a.py",), arm="bare")
    return scope, manifest, recipe


def build(context, **overrides):
    scope, manifest, recipe = context
    options = {
        "snapshot_id": "snapshot",
        "max_input_tokens": 1000,
        "max_cost_micro_usd": 2500,
        "wall_ms": 30000,
        "toolchain_sha256": "f" * 64,
        "image_digest": "sha256:" + "1" * 64,
    }
    options.update(overrides)
    return disclosure_request(scope, manifest, recipe, **options)


def test_request_binds_all_disclosure_fields_but_grants_no_egress(context):
    request = build(context)
    spec = TOOLS["ntlint.scan"]
    assert Draft202012Validator(spec.parameters).is_valid(request)
    assert spec.approval_required and spec.risk_class == "external_irreversible"
    assert not spec.egress and all("ntlint.scan" not in tools for tools in PROFILE_TOOLS.values())
    assert request["paths"] == ["tests/test_a.py"] and request["arm"] == "bare"
    assert public_disclosure(request) is not None
    for key, value in (
        ("commitSha", "d" * 40),
        ("paths", ["other.py"]),
        ("arm", "file"),
        ("provider", "other"),
        ("maxInputTokens", 999),
        ("maxCostMicroUsd", 2499),
        ("wallMs", 29999),
        ("imageDigest", "sha256:" + "2" * 64),
        ("recipeSha256", "3" * 64),
        ("toolVersion", "0.2.0"),
    ):
        changed = {**request, key: value}
        assert disclosure_request_sha256(changed) != disclosure_request_sha256(request)


def test_malformed_and_cross_owner_scopes_fail_closed(context):
    scope, manifest, recipe = context
    for bad_scope in (
        replace(scope, owner_user_id="other"),
        replace(scope, tenant_id="other"),
        replace(scope, workspace_revision="2"),
    ):
        with pytest.raises(InvalidEvidence):
            disclosure_request(
                bad_scope,
                manifest,
                recipe,
                snapshot_id="snapshot",
                max_input_tokens=100,
                max_cost_micro_usd=1,
                wall_ms=1000,
                toolchain_sha256="f" * 64,
                image_digest="sha256:" + "1" * 64,
            )
    for change in (
        {"max_input_tokens": 0},
        {"max_cost_micro_usd": -1},
        {"wall_ms": 30001},
        {"image_digest": "invalid"},
    ):
        with pytest.raises(InvalidEvidence):
            build(context, **change)
    for mutation in (
        {"paths": ["../private.py"]},
        {"paths": []},
        {"provider": "other"},
        {"commitSha": "broken"},
        {"maxCostMicroUsd": True},
        {"unexpected": "hidden"},
    ):
        invalid = deepcopy(build(context))
        invalid.update(mutation)
        assert public_disclosure(invalid) is None
