"""Wave 7 Gate tests: Local/Cloud Routing, Cross-Device Task Handoff, and Emergency Stop (BE-52..54)."""

from __future__ import annotations

import pytest
from aiagent_gateways.device_routing import (
    CrossDeviceHandoffManager,
    DeviceCapabilityAd,
    ExecutionRequirement,
    HandoffError,
    LocalCloudRouter,
    RouteTarget,
    ScreenshotRoiRequest,
    TaskHandoffRecord,
)


def test_be52_54_local_cloud_routing_emergency_stop_and_offline_fallback() -> None:
    router = LocalCloudRouter()
    dev_gpu = DeviceCapabilityAd(
        device_id="pc-gpu",
        tenant_id="t1",
        owner_id="u1",
        os_name="windows",
        sdk_tags=frozenset({"android-sdk", "adb"}),
        has_gpu=True,
        usb_devices=frozenset({"pixel-9"}),
        free_ram_mb=8192,
        permitted_capabilities=frozenset({"device.adb", "device.build"}),
    )
    req = ExecutionRequirement(
        tenant_id="t1",
        owner_id="u1",
        required_capability="device.adb",
        required_os="windows",
        required_sdks=frozenset({"adb"}),
        requires_usb=True,
    )
    d1 = router.route(req=req, devices=[dev_gpu])
    assert d1.target == RouteTarget.LOCAL_DEVICE and d1.selected_device_id == "pc-gpu"

    # Emergency stop immediately blocks device; USB requirement cannot fall back to cloud
    router.emergency_stop("pc-gpu")
    d2 = router.route(req=req, devices=[dev_gpu])
    assert d2.target == RouteTarget.REJECTED

    # Non-USB requirement falls back safely to cloud when local device offline/stopped
    req_cloud_ok = ExecutionRequirement(
        tenant_id="t1",
        owner_id="u1",
        required_capability="device.build",
        allow_cloud_fallback=True,
    )
    d3 = router.route(req=req_cloud_ok, devices=[dev_gpu])
    assert d3.target == RouteTarget.CLOUD_FALLBACK

    roi = ScreenshotRoiRequest(session_id="s1", device_id="pc-gpu", x=10, y=20, width=300, height=200)
    assert roi.width == 300


def test_be53_cross_device_handoff_cas_unknown_effect_and_secret_block() -> None:
    mgr = CrossDeviceHandoffManager()
    mgr.register(
        TaskHandoffRecord(
            task_id="t-1",
            tenant_id="t1",
            owner_id="u1",
            active_device_id="pc-1",
            workspace_revision="sha-1",
            handoff_revision=1,
            checkpoint_id="cp-1",
            has_unknown_effect=False,
        )
    )

    # Secret/USB transfer blocked
    with pytest.raises(HandoffError, match="forbidden"):
        mgr.handoff(
            task_id="t-1",
            tenant_id="t1",
            owner_id="u1",
            from_device_id="pc-1",
            to_device_id="pc-2",
            expected_revision=1,
            new_checkpoint_id="cp-2",
            transfer_payload={"api_key": "never-transfer"},
        )

    # Valid CAS handoff succeeds
    rec2 = mgr.handoff(
        task_id="t-1",
        tenant_id="t1",
        owner_id="u1",
        from_device_id="pc-1",
        to_device_id="pc-2",
        expected_revision=1,
        new_checkpoint_id="cp-2",
        transfer_payload={"artifact_manifest": ["art-1"]},
    )
    assert rec2.active_device_id == "pc-2" and rec2.handoff_revision == 2

    # Stale device rejected
    with pytest.raises(HandoffError, match="stale device"):
        mgr.handoff(
            task_id="t-1",
            tenant_id="t1",
            owner_id="u1",
            from_device_id="pc-1",
            to_device_id="pc-3",
            expected_revision=2,
            new_checkpoint_id="cp-3",
            transfer_payload={},
        )

    # Unresolved UNKNOWN effect blocks handoff
    mgr.register(
        TaskHandoffRecord(
            task_id="t-unk",
            tenant_id="t1",
            owner_id="u1",
            active_device_id="pc-1",
            workspace_revision="sha-2",
            handoff_revision=1,
            checkpoint_id="cp-1",
            has_unknown_effect=True,
        )
    )
    with pytest.raises(HandoffError, match="UNKNOWN effect"):
        mgr.handoff(
            task_id="t-unk",
            tenant_id="t1",
            owner_id="u1",
            from_device_id="pc-1",
            to_device_id="pc-2",
            expected_revision=1,
            new_checkpoint_id="cp-2",
            transfer_payload={},
        )
