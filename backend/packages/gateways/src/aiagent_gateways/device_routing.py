"""Local/Cloud device capability routing, CAS cross-device task handoff, and emergency stop controls (BE-52, BE-53, BE-54)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class RouteTarget(StrEnum):
    LOCAL_DEVICE = "local_device"
    CLOUD_FALLBACK = "cloud_fallback"
    REJECTED = "rejected"


class HandoffError(PermissionError):
    """Raised on CAS conflict, stale device, unresolved UNKNOWN effect, or forbidden secret/USB transfer."""


FORBIDDEN_HANDOFF_KEYS: frozenset[str] = frozenset(
    {"api_key", "secret", "token", "password", "cookie", "live_pid", "usb_handle", "private_key"}
)


@dataclass(frozen=True)
class DeviceCapabilityAd:
    device_id: str
    tenant_id: str
    owner_id: str
    os_name: str
    sdk_tags: frozenset[str] = frozenset()
    has_gpu: bool = False
    usb_devices: frozenset[str] = frozenset()
    free_ram_mb: int = 2048
    online: bool = True
    healthy: bool = True
    revoked: bool = False
    permitted_capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ExecutionRequirement:
    tenant_id: str
    owner_id: str
    required_capability: str
    required_os: str | None = None
    required_sdks: frozenset[str] = frozenset()
    requires_gpu: bool = False
    requires_usb: bool = False
    min_ram_mb: int = 512
    allow_cloud_fallback: bool = True


@dataclass(frozen=True)
class RoutingDecision:
    target: RouteTarget
    selected_device_id: str | None
    reason: str
    provenance: dict[str, object] = field(default_factory=dict)


class LocalCloudRouter:
    """Selects between authorized local devices and safe cloud fallback based on capabilities and health."""

    def __init__(self) -> None:
        self._emergency_stopped: set[str] = set()

    def emergency_stop(self, device_id: str) -> None:
        self._emergency_stopped.add(device_id)

    def route(self, *, req: ExecutionRequirement, devices: list[DeviceCapabilityAd]) -> RoutingDecision:
        eligible: list[DeviceCapabilityAd] = []
        for dev in devices:
            if dev.revoked or dev.device_id in self._emergency_stopped:
                continue
            if not dev.online or not dev.healthy:
                continue
            if dev.tenant_id != req.tenant_id or dev.owner_id != req.owner_id:
                continue
            if req.required_capability not in dev.permitted_capabilities:
                continue
            if req.required_os is not None and dev.os_name.lower() != req.required_os.lower():
                continue
            if not req.required_sdks.issubset(dev.sdk_tags):
                continue
            if req.requires_gpu and not dev.has_gpu:
                continue
            if req.requires_usb and not dev.usb_devices:
                continue
            if dev.free_ram_mb < req.min_ram_mb:
                continue
            eligible.append(dev)

        if eligible:
            eligible.sort(key=lambda d: (-d.free_ram_mb, d.device_id))
            chosen = eligible[0]
            return RoutingDecision(
                target=RouteTarget.LOCAL_DEVICE,
                selected_device_id=chosen.device_id,
                reason="matched healthy authorized local device",
                provenance={"device_id": chosen.device_id, "os": chosen.os_name, "capability": req.required_capability},
            )

        if req.allow_cloud_fallback and not req.requires_usb:
            return RoutingDecision(
                target=RouteTarget.CLOUD_FALLBACK,
                selected_device_id=None,
                reason="no eligible local device online; falling back safely to cloud",
                provenance={"execution_plane": "cloud", "capability": req.required_capability},
            )

        return RoutingDecision(
            target=RouteTarget.REJECTED,
            selected_device_id=None,
            reason="no eligible local device and cloud fallback disallowed or USB required",
            provenance={"capability": req.required_capability},
        )


@dataclass
class TaskHandoffRecord:
    task_id: str
    tenant_id: str
    owner_id: str
    active_device_id: str
    workspace_revision: str
    handoff_revision: int
    checkpoint_id: str
    artifact_ids: tuple[str, ...] = ()
    has_unknown_effect: bool = False


class CrossDeviceHandoffManager:
    """Manages CAS-fenced task handoff across devices while blocking secret/USB/process transfer and unresolved UNKNOWN effects."""

    def __init__(self) -> None:
        self._records: dict[str, TaskHandoffRecord] = {}

    def register(self, record: TaskHandoffRecord) -> None:
        self._records[record.task_id] = record

    def handoff(
        self,
        *,
        task_id: str,
        tenant_id: str,
        owner_id: str,
        from_device_id: str,
        to_device_id: str,
        expected_revision: int,
        new_checkpoint_id: str,
        transfer_payload: dict[str, object],
    ) -> TaskHandoffRecord:
        rec = self._records.get(task_id)
        if rec is None:
            raise HandoffError(f"task {task_id!r} not found")
        if rec.tenant_id != tenant_id or rec.owner_id != owner_id:
            raise HandoffError("tenant/owner mismatch on handoff")
        if rec.active_device_id != from_device_id:
            raise HandoffError(f"stale device {from_device_id!r}; active owner is {rec.active_device_id!r}")
        if rec.handoff_revision != expected_revision:
            raise HandoffError(f"CAS revision mismatch: expected {expected_revision}, got {rec.handoff_revision}")
        if rec.has_unknown_effect:
            raise HandoffError("cannot hand off task with unresolved UNKNOWN effect; reconcile first")

        for k in transfer_payload:
            low = k.lower()
            if any(bad in low for bad in FORBIDDEN_HANDOFF_KEYS):
                raise HandoffError(f"forbidden secret/process/USB key in handoff payload: {k!r}")

        updated = TaskHandoffRecord(
            task_id=rec.task_id,
            tenant_id=rec.tenant_id,
            owner_id=rec.owner_id,
            active_device_id=to_device_id,
            workspace_revision=rec.workspace_revision,
            handoff_revision=rec.handoff_revision + 1,
            checkpoint_id=new_checkpoint_id,
            artifact_ids=rec.artifact_ids,
            has_unknown_effect=False,
        )
        self._records[task_id] = updated
        return updated


@dataclass(frozen=True)
class ScreenshotRoiRequest:
    """Typed backend/device contract for screenshot ROI selection without touching general client UI."""

    session_id: str
    device_id: str
    x: int
    y: int
    width: int
    height: int

    def __post_init__(self) -> None:
        if self.x < 0 or self.y < 0 or self.width <= 0 or self.height <= 0:
            raise ValueError("invalid ROI coordinates")
