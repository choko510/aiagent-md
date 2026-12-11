"""R9 offline compatibility & upstream maintenance test suite."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from aiagent_connectors.x_v2.contracts import XCapability, XCapabilityHealth, XErrorCode, XProviderError
from aiagent_connectors.x_v2.maintenance import (
    CanaryGateConfig,
    audit_installed_x_licenses,
    build_capability_health_report,
    build_update_pr_plan,
    check_method_signatures,
    detect_all_upstream_signature_drift,
    detect_release_updates,
    evaluate_license_string,
    parse_pinned_x_dependencies,
)
from aiagent_connectors.x_v2.port import OfficialXApiV2Provider, XProviderRegistry


def test_import_smoke_and_pinned_versions() -> None:
    import twikit
    import twscrape

    assert hasattr(twikit, "Client")
    assert hasattr(twscrape, "API")

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pinned = parse_pinned_x_dependencies(pyproject)
    by_pkg = {p.package: p.pinned_version for p in pinned}
    assert by_pkg["twifork"] == "2.5.0"
    assert by_pkg["twscrape"] == "0.21.1"


def test_signature_drift_passes_on_pinned_and_catches_breakage() -> None:
    drifts = detect_all_upstream_signature_drift()
    assert drifts == (), f"Unexpected upstream signature drift: {drifts}"

    class _BrokenClient:
        def search_tweet(self, q_renamed: str) -> None:
            pass

    broken = check_method_signatures(
        _BrokenClient, {"search_tweet": ("query", "product"), "get_tweet_by_id": ("tweet_id",)}, provider_id="twifork"
    )
    assert len(broken) == 3


def test_license_audit_passes_installed_and_flags_copyleft() -> None:
    findings = audit_installed_x_licenses()
    assert all(f.compliant for f in findings), f"Non-compliant licenses: {findings}"

    bad = evaluate_license_string("evilpkg", "1.0.0", "AGPL-3.0-only")
    assert bad.compliant is False
    assert "AGPL" in bad.reason


def test_release_update_detection_and_update_pr_plan() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    pinned = parse_pinned_x_dependencies(pyproject)
    # No update
    same = detect_release_updates(pinned, {"twifork": "2.5.0", "twscrape": "0.21.1"})
    assert build_update_pr_plan(same) is None

    # New upstream release detected -> draft PR plan (never auto-merged)
    newer = detect_release_updates(pinned, {"twifork": "2.6.0", "twscrape": "0.21.1"})
    plan = build_update_pr_plan(newer)
    assert plan is not None
    assert plan.auto_merge_allowed is False
    assert "twifork-2.6.0" in plan.branch_name
    assert "transport_boundary_test" in plan.required_checks


def test_capability_level_health_report() -> None:
    reg = XProviderRegistry()
    reg.register(OfficialXApiV2Provider(), enabled_by_default=True)
    reg.circuit_breaker.set_health(
        "official_x_api", XCapability.SEARCH_POSTS, XCapabilityHealth.DEGRADED, tenant_id="t1"
    )
    report = build_capability_health_report(reg, tenant_id="t1")
    assert report["official_x_api"]["search_posts"] == "DEGRADED"
    assert report["official_x_api"]["session_verify"] == "HEALTHY"


def test_canary_gate_is_strictly_fail_closed() -> None:
    with pytest.raises(XProviderError) as err1:
        CanaryGateConfig().assert_allowed()
    assert err1.value.code == XErrorCode.BLOCKED_POLICY

    with pytest.raises(XProviderError) as err2:
        CanaryGateConfig(
            canary_explicitly_enabled=True, written_permission_attested=False, authorized_account_ref="acct_1"
        ).assert_allowed()
    assert err2.value.code == XErrorCode.BLOCKED_POLICY

    with pytest.raises(XProviderError) as err3:
        CanaryGateConfig(
            canary_explicitly_enabled=True, written_permission_attested=True, authorized_account_ref=""
        ).assert_allowed()
    assert err3.value.code == XErrorCode.LOGIN_REQUIRED

    # All 3 present -> allowed
    CanaryGateConfig(
        canary_explicitly_enabled=True, written_permission_attested=True, authorized_account_ref="acct_canary_1"
    ).assert_allowed()
    assert SimpleNamespace(ok=True).ok
