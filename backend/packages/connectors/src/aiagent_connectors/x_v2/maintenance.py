"""R9: Upstream maintenance automation — release detection, signature drift, license audit, capability health, canary gate."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import inspect
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from aiagent_connectors.x_v2.contracts import XCapabilityHealth, XErrorCode, XProviderError, XProviderId
from aiagent_connectors.x_v2.port import XProviderRegistry

ALLOWED_PERMISSIVE_LICENSE_TOKENS: frozenset[str] = frozenset(
    {"MIT", "BSD", "APACHE", "MPL", "PSF", "ISC", "PYTHON SOFTWARE FOUNDATION"}
)
FORBIDDEN_COPYLEFT_TOKENS: tuple[str, ...] = ("AGPL", "LGPL", "SSPL", "BUSL", "GPL")

# Pinned method signature baselines for twifork==2.5.0 (twikit.Client) and twscrape==0.21.1 (twscrape.API)
PINNED_TWIFORK_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "set_cookies": ("cookies",),
    "search_tweet": ("query", "product"),
    "get_tweet_by_id": ("tweet_id",),
    "get_user_by_screen_name": ("screen_name",),
    "get_user_by_id": ("user_id",),
    "get_user_tweets": ("user_id", "tweet_type"),
    "search_user": ("query",),
    "get_trends": ("category",),
    "get_timeline": (),
    "get_bookmarks": (),
    "get_list_tweets": ("list_id",),
    "get_community_tweets": ("community_id",),
    "get_notifications": ("type",),
}

PINNED_TWSCRAPE_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "search": ("q",),
    "tweet_details": ("twid",),
    "user_by_login": ("login",),
    "user_by_id": ("uid",),
    "search_user": ("q",),
    "user_tweets": ("uid",),
    "tweet_replies": ("twid",),
    "trends": ("trend_id",),
    "bookmarks": (),
    "list_timeline": ("list_id",),
    "community_tweets": ("community_id",),
}


class PinnedDependencyVersion(BaseModel):
    model_config = ConfigDict(frozen=True)

    package: str
    pinned_version: str


class ReleaseCandidateFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    package: str
    pinned_version: str
    latest_version: str
    update_available: bool
    auto_apply_allowed: bool = False


class SignatureDriftItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_id: XProviderId
    method_name: str
    issue: str


class LicenseAuditFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    package: str
    version: str
    license_expression: str
    compliant: bool
    reason: str


class UpdateCandidatePRPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    branch_name: str
    title: str
    candidates: tuple[ReleaseCandidateFinding, ...]
    required_checks: tuple[str, ...]
    auto_merge_allowed: bool = False


class CanaryGateConfig(BaseModel):
    """Fail-closed live canary gate (standard CI NEVER enables live X traffic)."""

    model_config = ConfigDict(frozen=True)

    written_permission_attested: bool = False
    canary_explicitly_enabled: bool = False
    authorized_account_ref: str | None = None

    def assert_allowed(self) -> None:
        if not self.canary_explicitly_enabled:
            raise XProviderError(XErrorCode.BLOCKED_POLICY, "Live canary is disabled by default (CANARY_DISABLED)")
        if not self.written_permission_attested:
            raise XProviderError(XErrorCode.BLOCKED_POLICY, "Live canary requires verified X written permission")
        if not self.authorized_account_ref or not self.authorized_account_ref.strip():
            raise XProviderError(XErrorCode.LOGIN_REQUIRED, "Live canary requires an authorized_account_ref")


def parse_pinned_x_dependencies(pyproject_path: Path) -> tuple[PinnedDependencyVersion, ...]:
    """Extract exact pinned versions of twifork and twscrape from connectors/pyproject.toml."""
    text = pyproject_path.read_text(encoding="utf-8")
    out: list[PinnedDependencyVersion] = []
    for pkg in ("twifork", "twscrape"):
        m = re.search(rf'"{pkg}==([^"]+)"', text)
        if m:
            out.append(PinnedDependencyVersion(package=pkg, pinned_version=m.group(1)))
    return tuple(out)


def detect_release_updates(
    pinned: tuple[PinnedDependencyVersion, ...],
    latest_versions: dict[str, str],
) -> tuple[ReleaseCandidateFinding, ...]:
    """Compare pinned versions against upstream release metadata (never auto-applies)."""
    findings: list[ReleaseCandidateFinding] = []
    for dep in pinned:
        latest = latest_versions.get(dep.package, dep.pinned_version)
        findings.append(
            ReleaseCandidateFinding(
                package=dep.package,
                pinned_version=dep.pinned_version,
                latest_version=latest,
                update_available=(latest != dep.pinned_version),
                auto_apply_allowed=False,
            )
        )
    return tuple(findings)


def check_method_signatures(
    target_cls: type[Any],
    expected_params: dict[str, tuple[str, ...]],
    *,
    provider_id: XProviderId,
) -> tuple[SignatureDriftItem, ...]:
    """Inspect class method signatures against pinned baseline to detect upstream API breaks."""
    drifts: list[SignatureDriftItem] = []
    for method_name, req_params in expected_params.items():
        fn = getattr(target_cls, method_name, None)
        if fn is None or not callable(fn):
            drifts.append(SignatureDriftItem(provider_id=provider_id, method_name=method_name, issue="missing_method"))
            continue
        sig = inspect.signature(fn)
        param_names = set(sig.parameters.keys())
        for p in req_params:
            if p not in param_names:
                drifts.append(
                    SignatureDriftItem(
                        provider_id=provider_id,
                        method_name=method_name,
                        issue=f"missing_required_param:{p}",
                    )
                )
    return tuple(drifts)


def detect_all_upstream_signature_drift() -> tuple[SignatureDriftItem, ...]:
    """Verify installed twikit.Client and twscrape.API match pinned signature baselines."""
    import twikit
    import twscrape

    drifts: list[SignatureDriftItem] = []
    drifts.extend(check_method_signatures(twikit.Client, PINNED_TWIFORK_REQUIRED_PARAMS, provider_id="twifork"))
    drifts.extend(check_method_signatures(twscrape.API, PINNED_TWSCRAPE_REQUIRED_PARAMS, provider_id="twscrape"))
    return tuple(drifts)


def evaluate_license_string(package: str, version: str, license_str: str) -> LicenseAuditFinding:
    """Validate that a package license string is permissive and contains no copyleft terms."""
    upper = (license_str or "").upper()
    for bad in FORBIDDEN_COPYLEFT_TOKENS:
        if bad in upper:
            return LicenseAuditFinding(
                package=package,
                version=version,
                license_expression=license_str,
                compliant=False,
                reason=f"forbidden_copyleft:{bad}",
            )
    for ok in ALLOWED_PERMISSIVE_LICENSE_TOKENS:
        if ok in upper:
            return LicenseAuditFinding(
                package=package,
                version=version,
                license_expression=license_str,
                compliant=True,
                reason="permissive_allowlisted",
            )
    return LicenseAuditFinding(
        package=package,
        version=version,
        license_expression=license_str or "UNKNOWN",
        compliant=False,
        reason="unrecognized_license",
    )


def audit_installed_x_licenses(
    packages: tuple[str, ...] = ("twifork", "twscrape", "httpx"),
) -> tuple[LicenseAuditFinding, ...]:
    """Audit installed distribution metadata licenses for X provider packages."""
    results: list[LicenseAuditFinding] = []
    for pkg in packages:
        meta = importlib_metadata.metadata(pkg)
        version = importlib_metadata.version(pkg)
        lic = meta.get("License") or meta.get("License-Expression") or ""
        if not lic:
            classifiers = meta.get_all("Classifier") or []
            lic_classifiers = [c for c in classifiers if c.startswith("License ::")]
            lic = "; ".join(lic_classifiers)
        results.append(evaluate_license_string(pkg, version, lic))
    return tuple(results)


def build_capability_health_report(
    registry: XProviderRegistry,
    *,
    tenant_id: str = "global",
) -> dict[str, dict[str, str]]:
    """Build per-provider, per-capability health matrix (e.g. search: HEALTHY, notifications: PROVIDER_CHANGED)."""
    report: dict[str, dict[str, str]] = {}
    for pid in registry.list_providers():
        caps = registry.discover_capabilities(pid)
        hmap = registry.circuit_breaker.health_map(pid, caps, tenant_id=tenant_id)
        report[pid] = {
            cap.value: hmap.get(cap.value, XCapabilityHealth.UNSUPPORTED).value
            for cap in sorted(caps, key=lambda c: c.value)
        }
    return report


def build_update_pr_plan(findings: tuple[ReleaseCandidateFinding, ...]) -> UpdateCandidatePRPlan | None:
    """Generate a draft PR plan when upstream updates are detected (never auto-merges)."""
    updates = tuple(f for f in findings if f.update_available)
    if not updates:
        return None
    slug = "-".join(f"{u.package}-{u.latest_version}" for u in updates)
    summary = ", ".join(f"{u.package} {u.pinned_version}->{u.latest_version}" for u in updates)
    return UpdateCandidatePRPlan(
        branch_name=f"chore/x-upstream-update-{slug}",
        title=f"chore(x-connector-v2): evaluate upstream update ({summary})",
        candidates=updates,
        required_checks=(
            "import_smoke_test",
            "signature_drift_test",
            "license_audit_test",
            "capability_contract_test",
            "auth_contract_test",
            "response_parser_test",
            "pagination_contract_test",
            "error_mapping_test",
            "transport_boundary_test",
            "credential_nondisclosure_test",
        ),
        auto_merge_allowed=False,
    )
