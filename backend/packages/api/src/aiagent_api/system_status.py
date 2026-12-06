"""Secret-free aggregated system status projection for the Settings / Health UI (UX-05).

This module is strictly read-only. It exposes no secrets, no DSNs, no operator-only
host controls, and never grants execution or production authorization.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from aiagent_core import config, migrate, ops
from aiagent_core.db import Database
from aiagent_core.logging import redact as redact_secrets
from aiagent_core.resources import ResourceGovernor
from aiagent_core.step4_gate import capability_snapshot

from aiagent_api.model_routes import fetch_model_health

_RECOVERY_HINTS: dict[str, str] = {
    "MODEL_GATEWAY_UNWIRED": "AIAGENT_MODEL_GATEWAY_ENDPOINT と API Model RPC 鍵を設定し、model-gateway を起動してください。",
    "MODEL_GATEWAY_UNREACHABLE": "model-gateway プロセスまたはネットワーク接続を確認し、/readyz が正常か点検してください。",
    "SANDBOX_ENDPOINT_UNSET": "Tool/Browser Sandbox を利用する場合は AIAGENT_SANDBOX_ENDPOINT を設定してください。",
    "MCP_DISABLED": "MCP を利用する場合は非本番環境で AIAGENT_MCP_ENABLED=1 と MCP_ADAPTER_ENABLED=1 を設定してください。",
    "MCP_ADAPTER_ENABLED_REQUIRED": "AIAGENT_MCP_ENABLED=1 に加え、MCP_ADAPTER_ENABLED=1 の設定が必要です。",
    "WATCH_AUTO_DISPATCH_DISABLED": "Watch 自動実行は現在無効です（手動トリガーまたは開発用設定を確認してください）。",
    "EVENT_INGESTION_DISABLED": "Event/Webhook 受信は無効です。開発環境では AIAGENT_EVENT_INGESTION_ENABLED=1 で有効化できます。",
    "EVENT_INGESTION_API_ONLY_WORKER_OFF": "Event 受信のみ有効です。自動ディスパッチを行う場合は relay ワーカーを起動してください。",
    "DEVICE_DISABLED": "Device 制御は無効です。開発環境では AIAGENT_DEVICE_ENABLED=1 が必要です。",
    "WEB_DIST_NOT_BUILT": "Web UI を配信するには web/ で `npm run build` を実行し AIAGENT_WEB_DIST_DIR を指定してください。",
}


def _collect_db_and_worker_status(db: Database) -> tuple[dict[str, Any], dict[str, Any]]:
    schema_info: dict[str, Any] = {
        "dbReachable": False,
        "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
        "schemaVersion": None,
        "minCompatibleWriter": None,
        "restoreIncarnation": None,
        "dispatchPaused": None,
        "compatible": False,
        "reason": "DB_UNCHECKED",
    }
    workers_info: dict[str, Any] = {
        "eventWorkers": [],
        "runningCount": 0,
        "degradedCount": 0,
        "stoppedCount": 0,
    }
    with db.conn() as c:
        ctrl = c.execute(
            "SELECT schema_version, min_compatible_reader, min_compatible_writer,"
            " restore_incarnation, dispatch_paused, changed_at FROM agent.schema_control WHERE singleton"
        ).fetchone()
        compat_ok = True
        compat_reason = "OK"
        try:
            migrate.check_compatible(c, writer=True)
        except Exception as exc:
            compat_ok = False
            compat_reason = redact_secrets(str(exc))[:200]
        schema_info = {
            "dbReachable": True,
            "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
            "schemaVersion": int(ctrl["schema_version"]) if ctrl else None,
            "minCompatibleReader": int(ctrl["min_compatible_reader"]) if ctrl else None,
            "minCompatibleWriter": int(ctrl["min_compatible_writer"]) if ctrl else None,
            "restoreIncarnation": int(ctrl["restore_incarnation"]) if ctrl else None,
            "dispatchPaused": bool(ctrl["dispatch_paused"]) if ctrl else None,
            "compatible": compat_ok,
            "reason": compat_reason,
        }
        has_ew = c.execute("SELECT to_regclass('agent.event_worker_health') AS tbl").fetchone()
        if has_ew and has_ew["tbl"] is not None:
            rows = c.execute(
                "SELECT worker_id, process_role, mode, started_at, last_poll_at, last_heartbeat_at,"
                " stopped_at, lag_seconds, pending_count, dead_letter_count, processed_count,"
                " error_count, last_error"
                " FROM agent.event_worker_health ORDER BY last_heartbeat_at DESC LIMIT 20"
            ).fetchall()
            ew_list: list[dict[str, Any]] = []
            for r in rows:
                mode = str(r["mode"])
                if mode == "running":
                    workers_info["runningCount"] += 1
                elif mode == "degraded":
                    workers_info["degradedCount"] += 1
                elif mode == "stopped":
                    workers_info["stoppedCount"] += 1
                ew_list.append(
                    {
                        "workerId": str(r["worker_id"]),
                        "processRole": str(r["process_role"]),
                        "mode": mode,
                        "startedAt": r["started_at"].isoformat() if r["started_at"] else None,
                        "lastPollAt": r["last_poll_at"].isoformat() if r["last_poll_at"] else None,
                        "lastHeartbeatAt": r["last_heartbeat_at"].isoformat() if r["last_heartbeat_at"] else None,
                        "stoppedAt": r["stopped_at"].isoformat() if r["stopped_at"] else None,
                        "lagSeconds": float(r["lag_seconds"]),
                        "pendingCount": int(r["pending_count"]),
                        "deadLetterCount": int(r["dead_letter_count"]),
                        "processedCount": int(r["processed_count"]),
                        "errorCount": int(r["error_count"]),
                        "lastError": redact_secrets(str(r["last_error"]))[:200] if r["last_error"] else None,
                    }
                )
            workers_info["eventWorkers"] = ew_list
    return schema_info, workers_info


def _build_recovery_hints(
    *,
    schema_info: dict[str, Any],
    resource_proj: dict[str, Any],
    model_health: dict[str, Any],
    features: list[dict[str, Any]],
) -> list[dict[str, str]]:
    hints: list[dict[str, str]] = []
    if not schema_info.get("compatible"):
        hints.append(
            {
                "component": "database",
                "state": "DEGRADED",
                "reason": str(schema_info.get("reason") or "DB_SCHEMA_INCOMPATIBLE"),
                "remediation": "管理者が `aiagent-ops upgrade` を実行してスキーマ互換性を回復してください。",
            }
        )
    if resource_proj.get("blocked") or resource_proj.get("draining"):
        reason = str(resource_proj.get("blockReason") or resource_proj.get("pressureLevel") or "PRESSURE")
        retry_s = resource_proj.get("recovery", {}).get("retryAfterSeconds")
        hints.append(
            {
                "component": "resources",
                "state": "DEGRADED",
                "reason": reason,
                "remediation": (
                    f"資源圧迫のため一時制限中です（約 {retry_s} 秒後に再試行するか、"
                    "管理者プロファイル/メモリ上限を確認してください）。"
                ),
            }
        )
    if not model_health.get("gatewayConnected"):
        reason = str(model_health.get("reason") or "MODEL_GATEWAY_UNWIRED")
        hints.append(
            {
                "component": "model_gateway",
                "state": str(model_health.get("status") or "UNWIRED"),
                "reason": reason,
                "remediation": _RECOVERY_HINTS.get(reason, "Model Gateway の接続設定と稼働状態を確認してください。"),
            }
        )
    for feat in features:
        st = str(feat.get("state") or "")
        if st in ("DISABLED", "UNWIRED", "DEGRADED"):
            reason = str(feat.get("reason") or st)
            remediation = _RECOVERY_HINTS.get(
                reason,
                f"機能 `{feat.get('feature')}` は現在 {st} ({reason}) です（設定フラグ: {feat.get('envFlag')}）。",
            )
            hints.append(
                {
                    "component": str(feat.get("feature")),
                    "state": st,
                    "reason": reason,
                    "remediation": remediation,
                }
            )
    return hints


async def build_system_status(
    db: Database,
    governor: ResourceGovernor,
    *,
    model_catalog_provider: Any = None,
    web_dist_dir: Path | None = None,
) -> dict[str, Any]:
    """Assemble secret-free Settings/Health projection from real component states."""
    prof = config.profile()
    try:
        schema_info, workers_info = await asyncio.to_thread(_collect_db_and_worker_status, db)
    except Exception as exc:
        schema_info = {
            "dbReachable": False,
            "appSchemaVersion": migrate.APP_SCHEMA_VERSION,
            "schemaVersion": None,
            "minCompatibleWriter": None,
            "restoreIncarnation": None,
            "dispatchPaused": None,
            "compatible": False,
            "reason": f"DB_CHECK_FAILED:{type(exc).__name__}",
        }
        workers_info = {"eventWorkers": [], "runningCount": 0, "degradedCount": 0, "stoppedCount": 0}

    resource_proj = governor.projection(role="api")
    model_health = await fetch_model_health(provider=model_catalog_provider)
    features = ops.evaluate_features(prof)
    if web_dist_dir is not None:
        web_ready = (web_dist_dir / "index.html").is_file()
        features.append(
            {
                "feature": "web_console_dist",
                "envFlag": "AIAGENT_WEB_DIST_DIR",
                "enabled": web_ready,
                "state": ("READY_FOR_ACTIVATION" if prof == "production" else "READY_DEV") if web_ready else "UNWIRED",
                "reason": "OK" if web_ready else "WEB_DIST_NOT_BUILT",
                "productionAllowed": True,
                "authorizesExecution": False,
            }
        )

    recovery_hints = _build_recovery_hints(
        schema_info=schema_info,
        resource_proj=resource_proj,
        model_health=model_health,
        features=features,
    )

    payload: dict[str, Any] = {
        "schemaVersion": "1.0",
        "profile": prof,
        "environmentLabel": ops.environment_label(prof),
        "isProduction": prof == "production",
        "authorizesExecution": False,
        "operatorControlsAvailable": False,
        "schema": schema_info,
        "resources": resource_proj,
        "models": model_health,
        "features": features,
        "step4Capabilities": capability_snapshot(),
        "workers": workers_info,
        "recoveryHints": recovery_hints,
    }
    ops.assert_secret_free_payload(payload)
    return payload


def build_preflight_and_cost_projection(
    *,
    profile: str,
    kvm_attested: bool,
    sentinel_reachable: bool,
    rls_enabled: bool,
    production_hard_off_intact: bool = True,
) -> dict[str, Any]:
    from aiagent_core.recovery_observability import ObservabilityCostTracer, evaluate_production_preflight

    preflight = evaluate_production_preflight(
        profile=profile,
        kvm_attested=kvm_attested,
        sentinel_reachable=sentinel_reachable,
        rls_enabled=rls_enabled,
        production_hard_off_intact=production_hard_off_intact,
    )
    return {
        "preflightPassed": preflight.passed,
        "environment": preflight.environment,
        "missingRequirements": list(preflight.missing_requirements),
        "costSummary": ObservabilityCostTracer().summary(),
    }
