"""Integration unit tests for Phase 5 typed read-only native workspace operations."""

from __future__ import annotations

import pytest
from aiagent_api.device_routes import ALLOWED_CAPABILITY_KINDS
from aiagent_core.control import Claim
from aiagent_domain import tools as domain_tools
from aiagent_domain import uuid7
from aiagent_gateways.device_executor import (
    _CAPABILITY_BY_OP,
    _NATIVE_WORKSPACE_READONLY_OPS,
    DeviceExecutor,
    device_real_drivers_enabled,
)
from aiagent_gateways.executors import ExecutorFailed

EXPECTED_NATIVE_OPS = {
    "native_read_file",
    "native_read_file_range",
    "native_search_text",
    "native_find_files",
    "native_list_directory",
    "native_file_metadata",
    "native_count_lines",
    "native_disk_usage",
    "native_sort_lines",
    "native_unique_lines",
    "native_compare_files",
    "native_batch_readonly",
}


class _DummyTx:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def __enter__(self) -> _DummyTx:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, _sql: str, _params: tuple[object, ...]) -> _DummyTx:
        return self

    def fetchone(self) -> dict[str, object] | None:
        return self._row


class _DummyDb:
    def __init__(self, row: dict[str, object] | None) -> None:
        self._row = row

    def tx(self, *, tenant: str) -> _DummyTx:
        assert tenant
        return _DummyTx(self._row)


class _DummyDispatcher:
    pass


def _sample_claim() -> Claim:
    return Claim(
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        task_id=uuid7(),
        run_id=uuid7(),
        lease_epoch=1,
        goal_revision=1,
        worker_ref="worker-test",
        restore_incarnation=0,
    )


def test_native_ops_registered_under_workspace_read_native_and_hide_upstream_details() -> None:
    assert "workspace_read_native" in ALLOWED_CAPABILITY_KINDS
    assert _NATIVE_WORKSPACE_READONLY_OPS == EXPECTED_NATIVE_OPS
    for op in EXPECTED_NATIVE_OPS:
        assert _CAPABILITY_BY_OP[op] == "workspace_read_native"

    spec = domain_tools.TOOLS["device_inspect_readonly"]
    enum_ops = set(spec.parameters["properties"]["operation"]["enum"])
    assert EXPECTED_NATIVE_OPS.issubset(enum_ops)
    assert "nativePayload" in spec.parameters["properties"]
    # LLM-facing tool surface must never expose upstream OSS names or implementation details.
    assert "fastsh" not in spec.description.lower()
    assert "fastsh" not in str(spec.parameters).lower()


def test_native_drivers_default_off_and_production_hard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", raising=False)
    allowed, reason = device_real_drivers_enabled(profile="development")
    assert not allowed
    assert reason == "DEVICE_REAL_DRIVERS_DISABLED"

    monkeypatch.setenv("AIAGENT_DEVICE_REAL_DRIVERS_ENABLED", "1")
    allowed_prod, reason_prod = device_real_drivers_enabled(profile="production")
    assert not allowed_prod
    assert reason_prod == "DEVICE_PRODUCTION_DISABLED"


def test_bind_request_requires_workspace_and_payload_and_hashes_payload() -> None:
    db = _DummyDb({"device_claim_epoch": 3, "paused": False, "emergency_stopped": False, "revoked": False})
    executor = DeviceExecutor(db, dispatcher=_DummyDispatcher())  # type: ignore[arg-type]
    claim = _sample_claim()
    dev_id = uuid7()

    with pytest.raises(ExecutorFailed, match="NATIVE_WORKSPACE_SCOPE_REQUIRED"):
        executor.bind_request(
            "device_inspect_readonly",
            {"deviceId": dev_id, "operation": "native_read_file", "workspaceId": "ws-1"},
            claim=claim,
        )

    with pytest.raises(ExecutorFailed, match="NATIVE_WORKSPACE_SCOPE_REQUIRED"):
        executor.bind_request(
            "device_inspect_readonly",
            {
                "deviceId": dev_id,
                "operation": "native_read_file",
                "nativePayload": {"op": "read_file", "path": "a.txt"},
            },
            claim=claim,
        )

    bound = executor.bind_request(
        "device_inspect_readonly",
        {
            "deviceId": dev_id,
            "operation": "native_read_file",
            "workspaceId": "ws-1",
            "nativePayload": {"op": "read_file", "path": "a.txt"},
        },
        claim=claim,
    )
    assert bound["workspaceId"] == "ws-1"
    assert bound["deviceClaimEpoch"] == 3
    assert len(bound["nativePayloadSha256"]) == 64


def test_validate_consent_scope_enforces_allowed_workspace_ids() -> None:
    db = _DummyDb(None)
    executor = DeviceExecutor(db, dispatcher=_DummyDispatcher())  # type: ignore[arg-type]

    for op in ("native_read_file", "native_search_text", "native_batch_readonly"):
        with pytest.raises(ExecutorFailed, match="WORKSPACE_NOT_PERMITTED"):
            executor._validate_consent_scope(op, {"workspaceId": "ws-evil"}, {"allowedWorkspaceIds": ["ws-good"]})

        with pytest.raises(ExecutorFailed, match="WORKSPACE_NOT_PERMITTED"):
            executor._validate_consent_scope(op, {"workspaceId": "ws-good"}, {})

        executor._validate_consent_scope(op, {"workspaceId": "ws-good"}, {"allowedWorkspaceIds": ["ws-good"]})
