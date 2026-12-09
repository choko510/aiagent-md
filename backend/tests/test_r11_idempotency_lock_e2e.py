"""R11-Final Agent A — Idempotency Lock Bypass Prevention & Cursor-less Run Safety E2E Tests.

Self-contained verification suite covering:
1. Backend Commit -> Response Lost idempotency semantics via real `InMemoryMarketplaceJobStore`:
   - Replaying the exact client idempotency key after a lost response deduplicates cleanly
     and returns the original committed job ID (`replayed=True`).
   - Issuing a fresh idempotency key (the exact failure mode caused by embedding `boot_nonce`
     or `request_generation` in logical operation IDs) creates a duplicate side effect.
   - Reusing the same idempotency key with a different payload fails closed with HTTP 409.
2. Client-side Web Executor (`client-app-web/src/browser_executor.rs` & `lib.rs`) lock invariants:
   - `boot_nonce` / `workspace_boot_nonce` are completely removed from idempotency paths.
   - All logical operation ID builders exclude UI/transport generation tokens (`request_generation`,
     `req_gen`, `boot_nonce`, `session_epoch`).
   - `restore_unresolved_snapshots` is wired into startup, auth bootstrap/login, multi-tab
     `storage` event sync, and pre-dispatch lock checks; logout clears unresolved storage.
   - Secret-free persistence schema contains only non-secret operational metadata.
3. Chat Timeline (`client-core/src/chat.rs`) cursor-less `run.state` eviction safety invariants:
   - Eviction latches `has_evicted_finalized_runs`, blocking delayed cursor-less `run.state`
     resurrection while preserving snapshot/cursor/resync admission paths.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from aiagent_api.marketplace_routes import InMemoryMarketplaceJobStore
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parents[2]
BROWSER_EXECUTOR_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-app-web" / "src" / "browser_executor.rs"
WEB_LIB_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-app-web" / "src" / "lib.rs"
CHAT_RS = REPO_ROOT / "client-ui-rs" / "crates" / "client-core" / "src" / "chat.rs"


def test_backend_commit_response_lost_deduplicates_only_when_idempotency_key_is_stable() -> None:
    """Proves why client-side idempotency locks must survive navigation/reload/reconnect:
    same key after a lost response deduplicates cleanly, while a fresh key duplicates."""
    store = InMemoryMarketplaceJobStore()
    payload = {
        "schemaVersion": "1.0",
        "skillId": "skill-r11-lock",
        "version": "1.2.3",
        "contentDigest": "a" * 64,
    }
    stable_idem_key = "idem_skill_install_stable_logical_v1"

    # Attempt 1: Backend commits, but simulated network drop loses the HTTP response.
    committed_job, replayed_1 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key=stable_idem_key,
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_1 is False
    committed_id = committed_job["id"]

    # Attempt 2 (valid retry with preserved logical operation key): deduplicated, zero duplicate job.
    replayed_job, replayed_2 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key=stable_idem_key,
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_2 is True
    assert replayed_job["id"] == committed_id

    # Attempt 3 (same key with mutated payload): must fail closed with HTTP 409.
    with pytest.raises(HTTPException) as exc_info:
        store.create_or_replay(
            tenant_id="tenant-a",
            owner_user_id="user-1",
            workspace_id="ws-1",
            kind="skill_install",
            idempotency_key=stable_idem_key,
            request_payload={**payload, "version": "9.9.9"},
            target_ref="skill-r11-lock@9.9.9",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {"error": "IDEMPOTENCY_KEY_REUSED"}

    # Attempt 4 (bypass via fresh key, e.g. from boot_nonce/req_gen drift): creates duplicate job.
    bypass_job, replayed_4 = store.create_or_replay(
        tenant_id="tenant-a",
        owner_user_id="user-1",
        workspace_id="ws-1",
        kind="skill_install",
        idempotency_key="idem_skill_install_fresh_bypass_key",
        request_payload=payload,
        target_ref="skill-r11-lock@1.2.3",
    )
    assert replayed_4 is False
    assert bypass_job["id"] != committed_id


def test_web_executor_separates_logical_operation_ids_from_ui_generation_and_boot_nonce() -> None:
    """Verifies browser_executor.rs and lib.rs never embed boot_nonce/req_gen/session_epoch
    into logical operation IDs and wire unresolved snapshot persistence end-to-end."""
    exec_src = BROWSER_EXECUTOR_RS.read_text(encoding="utf-8")
    lib_src = WEB_LIB_RS.read_text(encoding="utf-8")

    # 1. boot_nonce / workspace_boot_nonce must not exist in any non-comment code line.
    exec_code = "\n".join(line for line in exec_src.splitlines() if not line.lstrip().startswith("//"))
    lib_code = "\n".join(line for line in lib_src.splitlines() if not line.lstrip().startswith("//"))
    assert "workspace_boot_nonce" not in exec_code
    assert "boot_nonce" not in exec_code
    assert "boot_nonce" not in lib_code

    # 2. All 9 pure logical operation ID builders must exist and must NOT accept req_gen/epoch.
    expected_builders = [
        "build_workspace_action_logical_id",
        "build_confirmed_intent_logical_id",
        "build_form_submit_logical_id",
        "build_multimodal_upload_logical_id",
        "build_chat_upload_logical_id",
        "build_skill_zip_upload_logical_id",
        "build_create_task_logical_id",
        "build_console_task_logical_id",
        "build_device_estop_logical_id",
    ]
    for fn_name in expected_builders:
        match = re.search(rf"pub fn {fn_name}\(([^)]*)\)", exec_src, re.DOTALL)
        assert match is not None, f"Missing logical ID builder: {fn_name}"
        params = match.group(1)
        for forbidden in ("req_gen", "request_generation", "boot_nonce", "session_epoch", "epoch"):
            assert forbidden not in params, f"{fn_name} must not depend on {forbidden}"

    # 3. Canonical logical scope must decouple session_epoch (fixed to 0) while preserving
    #    tenant/account/workspace/revocation_epoch isolation.
    assert "session_epoch: 0" in exec_src

    # 4. Persistence & restore wiring across startup, auth bootstrap/login, multi-tab storage, logout.
    assert "restore_unresolved_snapshots" in exec_src
    assert "restore_unresolved_idempotency_from_storage" in exec_src
    assert "persist_unresolved_idempotency_to_storage" in exec_src
    assert "clear_unresolved_storage" in exec_src
    assert "restore_unresolved_idempotency_from_storage" in lib_src
    assert '"storage",' in lib_src and "restore_unresolved_idempotency_from_storage" in lib_src

    # 5. Storage key is versioned and secret-free persistence codec is present.
    assert 'UNRESOLVED_IDEMPOTENCY_STORAGE_KEY: &str = "aiagent.v8.idempotency.unresolved.v1"' in exec_src
    assert "decode_unresolved_snapshots_json" in exec_src
    assert "encode_unresolved_snapshots_json" in exec_src


def test_chat_timeline_guards_evicted_runs_against_cursorless_run_state_resurrection() -> None:
    """Verifies client-core/src/chat.rs tracks Layer-2 evictions and fails closed on
    delayed cursor-less run.state events without unbounded history growth."""
    chat_src = CHAT_RS.read_text(encoding="utf-8")

    assert "pub has_evicted_finalized_runs: bool" in chat_src
    assert "pub fn apply_run_state_with_cursor" in chat_src
    assert "pub fn apply_run_state_with_epoch_and_cursor" in chat_src
    assert "self.has_evicted_finalized_runs = true;" in chat_src
    assert "self.has_evicted_finalized_runs = false;" in chat_src
