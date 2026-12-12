"""Unified, versioned Tool Registry wrapping built-in TOOLS/PROFILE_TOOLS with safe dynamic registration (CAMP-A R10).

This registry provides contract-versioned discovery, dependency checking, revocation, and security-downgrade
protection for downstream campaigns (CAMP-D Search/Browser, CAMP-G Artifact tools, MCP tools) without replacing
the Tool Gateway authorization boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from aiagent_domain.tools import PROFILE_TOOLS, TOOLS

_RISK_RANK: dict[str, int] = {
    "read": 0,
    "write_reversible": 1,
    "external_irreversible": 2,
}


class ToolRegistryError(ValueError):
    """Raised when a tool manifest violates schema, contract compatibility, or security invariants."""


@dataclass(frozen=True)
class ToolProviderIdentity:
    provider_id: str
    kind: str
    version: str
    owner_campaign: str


@dataclass(frozen=True)
class ToolContractVersion:
    major: int
    minor: int
    patch: int

    def __post_init__(self) -> None:
        if self.major < 0 or self.minor < 0 or self.patch < 0:
            raise ToolRegistryError("contract version components must be non-negative integers")

    def is_compatible_with(self, other: ToolContractVersion) -> bool:
        """Return True if this contract version is backwards-compatible with `other` under SemVer rules."""
        if self.major != other.major:
            return False
        if self.major == 0:
            return self.minor == other.minor and self.patch >= other.patch
        return (self.minor, self.patch) >= (other.minor, other.patch)

    @classmethod
    def parse(cls, raw: str) -> ToolContractVersion:
        parts = raw.strip().split(".")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            raise ToolRegistryError(f"invalid SemVer contract version: {raw!r}")
        return cls(int(parts[0]), int(parts[1]), int(parts[2]))

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


@dataclass(frozen=True)
class ToolManifest:
    tool_key: str
    contract_version: ToolContractVersion
    provider: ToolProviderIdentity
    risk_class: str  # read | write_reversible | external_irreversible
    approval_required: bool
    executor: str
    parameters_schema: dict[str, Any]
    capabilities: frozenset[str] = frozenset()
    entitlement: str | None = None
    authority_scope: str = "tenant"
    dependencies: tuple[str, ...] = ()
    feature_flag: str | None = None
    revoked: bool = False
    deprecation_notice: str | None = None
    description: str = ""
    egress: tuple[str, ...] = ()
    profiles: tuple[str, ...] = ()

    def provider_schema(self) -> dict[str, Any]:
        return {
            "name": self.tool_key,
            "description": self.description or self.tool_key,
            "parameters": self.parameters_schema,
        }


def _validate_manifest_schema(manifest: ToolManifest) -> None:
    if not isinstance(manifest.tool_key, str) or not manifest.tool_key.strip():
        raise ToolRegistryError("tool_key must be a non-empty string")
    if manifest.risk_class not in _RISK_RANK:
        raise ToolRegistryError(f"unsupported risk_class: {manifest.risk_class!r}")
    if not isinstance(manifest.executor, str) or not manifest.executor.strip():
        raise ToolRegistryError("executor must be a non-empty string")
    schema = manifest.parameters_schema
    if not isinstance(schema, dict) or schema.get("type") != "object" or not isinstance(schema.get("properties"), dict):
        raise ToolRegistryError(
            f"parameters_schema for {manifest.tool_key!r} must be a JSON Schema object with a properties dict"
        )


class ToolRegistry:
    """Versioned tool registry with schema validation, contract checks, revocation, and downgrade protection."""

    def __init__(self) -> None:
        self._manifests: dict[str, ToolManifest] = {}
        self._builtin_keys: set[str] = set()
        self._profile_tools: dict[str, set[str]] = {}
        self._revocation_reasons: dict[str, str] = {}

    def register(
        self,
        manifest: ToolManifest,
        *,
        profiles: tuple[str, ...] = (),
        builtin: bool = False,
    ) -> ToolManifest:
        """Register or safely upgrade a ToolManifest.

        Validates JSON schema and SemVer compatibility, and forbids overriding built-in or high-risk tools
        with a weaker risk_class or with approval_required=False.
        """
        _validate_manifest_schema(manifest)
        existing = self._manifests.get(manifest.tool_key)
        if existing is not None:
            if existing.revoked and not manifest.revoked:
                raise ToolRegistryError(
                    f"cannot silently un-revoke tool {manifest.tool_key!r} via register(); use unrevoke() explicitly"
                )
            if not manifest.contract_version.is_compatible_with(existing.contract_version):
                raise ToolRegistryError(
                    f"tool {manifest.tool_key!r} contract {manifest.contract_version} is incompatible with {existing.contract_version}"
                )
            is_protected = (
                manifest.tool_key in self._builtin_keys
                or existing.approval_required
                or existing.risk_class == "external_irreversible"
            )
            if is_protected:
                if _RISK_RANK[manifest.risk_class] < _RISK_RANK[existing.risk_class]:
                    raise ToolRegistryError(
                        f"cannot weaken risk_class for tool {manifest.tool_key!r} "
                        f"from {existing.risk_class!r} to {manifest.risk_class!r}"
                    )
                if existing.approval_required and not manifest.approval_required:
                    raise ToolRegistryError(
                        f"cannot disable approval_required for protected tool {manifest.tool_key!r}"
                    )
                if (
                    manifest.tool_key in self._builtin_keys
                    and not builtin
                    and (
                        manifest.provider.provider_id != existing.provider.provider_id
                        or manifest.executor != existing.executor
                        or manifest.egress != existing.egress
                        or manifest.authority_scope != existing.authority_scope
                    )
                ):
                        raise ToolRegistryError(
                            f"cannot override provider/executor/egress/authority_scope on builtin tool {manifest.tool_key!r}"
                        )

        merged_profiles = tuple(sorted(set(manifest.profiles) | set(profiles)))
        stored = replace(manifest, profiles=merged_profiles) if merged_profiles != manifest.profiles else manifest
        self._manifests[stored.tool_key] = stored
        if builtin:
            self._builtin_keys.add(stored.tool_key)
        for prof in merged_profiles:
            self._profile_tools.setdefault(prof, set()).add(stored.tool_key)
        if not stored.revoked:
            self._revocation_reasons.pop(stored.tool_key, None)
        return stored

    def revoke(self, tool_key: str, reason: str) -> ToolManifest:
        """Revoke a registered tool so it is excluded from active discovery and resolution."""
        existing = self._manifests.get(tool_key)
        if existing is None:
            raise ToolRegistryError(f"cannot revoke unknown tool: {tool_key!r}")
        notice = reason.strip() if reason else (existing.deprecation_notice or "revoked")
        updated = replace(existing, revoked=True, deprecation_notice=notice)
        self._manifests[tool_key] = updated
        self._revocation_reasons[tool_key] = notice
        return updated

    def unrevoke(self, tool_key: str) -> ToolManifest:
        """Explicitly restore a previously revoked tool manifest."""
        existing = self._manifests.get(tool_key)
        if existing is None:
            raise ToolRegistryError(f"cannot unrevoke unknown tool: {tool_key!r}")
        updated = replace(existing, revoked=False, deprecation_notice=None)
        self._manifests[tool_key] = updated
        self._revocation_reasons.pop(tool_key, None)
        return updated

    def revocation_reason(self, tool_key: str) -> str | None:
        return self._revocation_reasons.get(tool_key)

    def discover(
        self,
        *,
        profile: str | None = None,
        capability: str | None = None,
        entitlement: str | None = None,
        include_revoked: bool = False,
    ) -> list[ToolManifest]:
        """Discover registered tools filtered by optional profile, capability, entitlement, and revocation state."""
        allowed_keys = self._profile_tools.get(profile, set()) if profile is not None else None
        out: list[ToolManifest] = []
        for key in sorted(self._manifests):
            if allowed_keys is not None and key not in allowed_keys:
                continue
            m = self._manifests[key]
            if m.revoked and not include_revoked:
                continue
            if capability is not None and capability not in m.capabilities:
                continue
            if entitlement is not None and m.entitlement != entitlement:
                continue
            out.append(m)
        return out

    def resolve(self, tool_key: str, *, include_revoked: bool = False) -> ToolManifest | None:
        """Resolve a single tool manifest by key (returns None if unknown or revoked unless include_revoked=True)."""
        m = self._manifests.get(tool_key)
        if m is None:
            return None
        if m.revoked and not include_revoked:
            return None
        return m

    def check_dependencies(self, tool_key: str) -> tuple[bool, list[str]]:
        """Verify that a tool and all of its declared dependencies are registered and non-revoked."""
        m = self._manifests.get(tool_key)
        if m is None:
            return False, [f"missing tool: {tool_key}"]
        issues: list[str] = []
        if m.revoked:
            issues.append(f"tool revoked: {tool_key}")
        for dep in m.dependencies:
            dep_manifest = self._manifests.get(dep)
            if dep_manifest is None:
                issues.append(f"missing dependency: {dep}")
            elif dep_manifest.revoked:
                issues.append(f"revoked dependency: {dep}")
        return len(issues) == 0, issues


def build_default_tool_registry() -> ToolRegistry:
    """Build the default ToolRegistry pre-populated from aiagent_domain.tools.TOOLS and PROFILE_TOOLS."""
    registry = ToolRegistry()
    builtin_provider = ToolProviderIdentity(
        provider_id="aiagent.builtin",
        kind="builtin",
        version="1.0.0",
        owner_campaign="core",
    )
    default_version = ToolContractVersion(1, 0, 0)
    for key, spec in TOOLS.items():
        profiles = tuple(sorted(p for p, keys in PROFILE_TOOLS.items() if key in keys))
        caps = frozenset({spec.risk_class, spec.executor, *spec.egress})
        manifest = ToolManifest(
            tool_key=spec.key,
            contract_version=default_version,
            provider=builtin_provider,
            risk_class=spec.risk_class,
            approval_required=spec.approval_required,
            executor=spec.executor,
            parameters_schema=spec.parameters,
            capabilities=caps,
            entitlement=None,
            authority_scope="tenant",
            dependencies=(),
            feature_flag=None,
            revoked=False,
            deprecation_notice=None,
            description=spec.description,
            egress=spec.egress,
            profiles=profiles,
        )
        registry.register(manifest, profiles=profiles, builtin=True)
    return registry
