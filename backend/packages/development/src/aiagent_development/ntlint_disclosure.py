"""Construct a reviewable ntlint disclosure request; this is not approval."""

from __future__ import annotations

import re
from typing import Any

from aiagent_domain import sha256_hex
from aiagent_domain.tools import TOOLS

from .code_intelligence.projection import ProjectionManifest, projection_manifest_digest
from .contracts import InvalidEvidence, InvalidPath, ProjectScope, require_digest, require_sha
from .ntlint_recipe import NTLINT_VERSION
from .ntlint_scan_recipe import NtlintScanRecipe, ntlint_scan_recipe
from .paths import safe_relative_path


def disclosure_request(
    scope: ProjectScope,
    manifest: ProjectionManifest,
    recipe: NtlintScanRecipe,
    *,
    snapshot_id: str,
    max_input_tokens: int,
    max_cost_micro_usd: int,
    wall_ms: int,
    toolchain_sha256: str,
    image_digest: str,
) -> dict[str, Any]:
    """Build the arguments hashed by the existing Tool Gateway approval flow.

    Callers must rehydrate scope and snapshot from their authorities, create a
    canonical Tool Intent and obtain an owner decision. This function provides
    no permission, budget reservation, credential, execution or egress.
    """
    identity = manifest.identity
    if (
        identity.tenant_id != scope.tenant_id
        or identity.owner_id != scope.owner_user_id
        or identity.revision != scope.workspace_revision
        or re.fullmatch(r"[1-9][0-9]{0,18}", scope.workspace_revision) is None
        or not 1 <= len(scope.project_id) <= 200
        or not 1 <= len(scope.workspace_id) <= 128
        or not isinstance(identity.binding_id, str)
        or not 1 <= len(identity.binding_id) <= 128
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in identity.binding_id)
        or len(scope.repository) > 200
        or not isinstance(snapshot_id, str)
        or not 1 <= len(snapshot_id) <= 128
        or any(ord(ch) < 33 or ord(ch) == 127 for ch in snapshot_id)
        or type(max_input_tokens) is not int
        or not 1 <= max_input_tokens <= 10_000_000
        or type(max_cost_micro_usd) is not int
        or not 0 <= max_cost_micro_usd <= 1_000_000_000
        or type(wall_ms) is not int
        or not 1 <= wall_ms <= 30_000
        or not isinstance(image_digest, str)
        or re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest) is None
    ):
        raise InvalidEvidence("invalid ntlint disclosure scope or limits")
    require_digest(toolchain_sha256)
    require_sha(identity.commit)
    try:
        arm = recipe.argv[-3]
        if arm == "bare":
            expected = ntlint_scan_recipe(manifest, tuple(recipe.argv[4:-4]), arm="bare")
        elif arm == "file":
            expected = ntlint_scan_recipe(manifest, tuple(recipe.argv[4:-4]), arm="file")
        else:
            raise InvalidEvidence("invalid ntlint disclosure recipe")
    except (AttributeError, IndexError, TypeError) as exc:
        raise InvalidEvidence("invalid ntlint disclosure recipe") from exc
    if recipe != expected or recipe.manifest_sha256 != projection_manifest_digest(manifest):
        raise InvalidEvidence("invalid ntlint disclosure recipe")
    return {
        "projectId": scope.project_id,
        "workspaceId": scope.workspace_id,
        "bindingId": identity.binding_id,
        "snapshotId": snapshot_id,
        "repository": scope.repository,
        "workspaceRevision": scope.workspace_revision,
        "commitSha": identity.commit,
        "manifestSha256": recipe.manifest_sha256,
        "paths": list(recipe.argv[4:-4]),
        "arm": arm,
        "provider": recipe.provider,
        "toolVersion": NTLINT_VERSION,
        "recipeSha256": recipe.recipe_sha256,
        "sourceBytes": manifest.total_bytes,
        "maxInputTokens": max_input_tokens,
        "maxCostMicroUsd": max_cost_micro_usd,
        "wallMs": wall_ms,
        "toolchainSha256": toolchain_sha256,
        "imageDigest": image_digest,
    }


def disclosure_request_sha256(arguments: dict[str, Any]) -> str:
    """Match the existing Tool Gateway request-hash convention exactly."""
    return sha256_hex({"tool": "ntlint.scan", "args": arguments})


def public_disclosure(arguments: object) -> dict[str, object] | None:  # noqa: PLR0911
    """Select bounded approval-display fields; this does not grant authority."""
    if not isinstance(arguments, dict) or set(arguments) != set(TOOLS["ntlint.scan"].parameters["required"]):
        return None
    string_limits = {
        "projectId": 200,
        "repository": 200,
        "commitSha": 64,
        "manifestSha256": 64,
        "snapshotId": 128,
        "workspaceId": 128,
        "bindingId": 128,
        "workspaceRevision": 19,
        "toolchainSha256": 64,
        "imageDigest": 71,
        "toolVersion": 16,
        "recipeSha256": 64,
    }
    if any(
        type(arguments.get(key)) is not str
        or not 1 <= len(arguments[key]) <= limit
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in arguments[key])
        for key, limit in string_limits.items()
    ):
        return None
    paths = arguments.get("paths")
    if (
        not isinstance(paths, list)
        or not 1 <= len(paths) <= 55
        or any(
            type(path) is not str or not path or len(path) > 1024 or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
            for path in paths
        )
        or len(set(paths)) != len(paths)
        or arguments.get("arm") not in ("bare", "file")
        or arguments.get("provider") != "typesafe-systemone"
        or arguments.get("toolVersion") != NTLINT_VERSION
    ):
        return None
    try:
        require_sha(arguments["commitSha"])
        require_digest(arguments["manifestSha256"])
        require_digest(arguments["toolchainSha256"])
        require_digest(arguments["recipeSha256"])
        if any(safe_relative_path(path) != path or path.startswith("-") for path in paths):
            return None
    except (InvalidEvidence, InvalidPath):
        return None
    if (
        re.fullmatch(r"[1-9][0-9]{0,18}", arguments["workspaceRevision"]) is None
        or re.fullmatch(r"sha256:[a-f0-9]{64}", arguments["imageDigest"]) is None
    ):
        return None
    for key, low, high in (
        ("sourceBytes", 0, 16_777_216),
        ("maxInputTokens", 1, 10_000_000),
        ("maxCostMicroUsd", 0, 1_000_000_000),
        ("wallMs", 1, 30_000),
    ):
        value = arguments.get(key)
        if type(value) is not int or not low <= value <= high:
            return None
    fields = (*string_limits, "paths", "arm", "provider", "sourceBytes", "maxInputTokens", "maxCostMicroUsd", "wallMs")
    return {key: arguments[key] for key in fields}
