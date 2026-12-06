"""FastAPI routes & PostgreSQL/in-memory stores for Spaces V8 UI backend (`/v1/ui/*`).

Security invariants:
- Tenant, owner user, and workspace are derived EXCLUSIVELY from the authenticated `scope_dep`
  (`Scope(tenant_id, user_id, workspace_id)`). Request bodies/queries can never override scope.
- UX `Space` != security `workspace_id`: every row is strictly bound to `(tenant_id, owner_user_id, workspace_id)`.
- Every PostgreSQL transaction runs via `db.tx(tenant=s.tenant_id)` and sets
  `set_config('aiagent.owner_user_id', s.user_id, true)` so FORCED RLS is satisfied.
- Cross-tenant / cross-owner / missing resources always fail closed with 404.
- `DELETE /v1/ui/chats/{chat_id}` and `DELETE /v1/ui/spaces/{space_id}` soft-delete UI views ONLY and
  NEVER delete authoritative `agent.tasks`, `agent.runs`, `agent.approval_records`, or `agent.side_effect_records`.
- Any `uiSurface` attached to a message MUST pass `aiagent_domain.ui_ir.validate_surface` before persistence.
- Space proposal acceptance copies ONLY authorized message references (`task_id=NULL, run_id=NULL`) and NEVER
  copies or re-executes Runs, Approvals, or Side Effects.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Protocol

from aiagent_automation.change_adapters import redact_source_url
from aiagent_automation.change_intelligence import parse_utc_iso
from aiagent_automation.watch import DailyWatch, next_watch_run
from aiagent_core import commands
from aiagent_core.commands import CommandError, Scope
from aiagent_core.db import Database
from aiagent_core.logging import redact as redact_secrets
from aiagent_domain import uuid7
from aiagent_domain.ui_ir import validate_surface
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from psycopg import IntegrityError
from psycopg.types.json import Jsonb

from aiagent_api.model_routes import validate_requested_model

_MAX_META_BODY_BYTES = 64 * 1024
_MAX_MSG_BODY_BYTES = 512 * 1024
_MAX_TITLE_LEN = 256
_MAX_NAME_LEN = 128
_MAX_DESC_LEN = 2000
_MAX_NOTE_BODY_LEN = 20000
_MAX_MSG_CONTENT_LEN = 40000
_MAX_IDEM_LEN = 128

_ACTIVE_RUN_STATES = frozenset(
    {
        "QUEUED",
        "CREATED",
        "CLAIMED",
        "RUNNING",
        "WAITING_APPROVAL",
        "WAITING_INPUT",
        "PAUSED",
        "WAITING_RECONCILIATION",
        "CANCELLING",
    }
)
_COMPLETED_RUN_STATES = frozenset({"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED", "EXPIRED", "BUDGET_EXHAUSTED"})

_SECRET_LIKE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"postgres(?:ql)?://[^:\s/]+:[^@\s/]+@", re.IGNORECASE),
    re.compile(r"\b(?:aiag_|sk-ant-|sk-proj-)[A-Za-z0-9._-]{4,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token|cookie)\s*[:=]\s*[^\s\",}]{6,}"),
)


class UiSpacesError(RuntimeError):
    def __init__(self, code: str, http_status: int = 422, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail or {}


def _to_http_exception(exc: UiSpacesError) -> HTTPException:
    payload: dict[str, Any] = {"error": exc.code, **exc.detail}
    return HTTPException(exc.http_status, detail=payload)


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _iso(dt: Any) -> str:
    if isinstance(dt, datetime):
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(dt)


def _iso_opt(dt: Any) -> str | None:
    return _iso(dt) if dt is not None else None


def _parse_uuid(raw: Any, *, field_name: str = "id", not_found_on_path: bool = False) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise UiSpacesError(
            "NOT_FOUND" if not_found_on_path else f"INVALID_{field_name.upper()}", 404 if not_found_on_path else 422
        )
    try:
        return str(uuid.UUID(raw.strip())).lower()
    except ValueError as exc:
        if not_found_on_path:
            raise UiSpacesError("NOT_FOUND", 404) from exc
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422) from exc


def _parse_optional_uuid(raw: Any, *, field_name: str) -> str | None:
    if raw is None:
        return None
    return _parse_uuid(raw, field_name=field_name, not_found_on_path=False)


def _parse_uuid_list(raw: Any, *, field_name: str, max_items: int = 32) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > max_items:
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        uid = _parse_uuid(item, field_name=field_name)
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _require_str(raw: Any, *, field_name: str, min_len: int = 1, max_len: int = _MAX_NAME_LEN) -> str:
    if not isinstance(raw, str):
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    cleaned = raw.strip()
    if len(cleaned) < min_len or len(cleaned) > max_len:
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    return cleaned


def _optional_str(raw: Any, *, field_name: str, max_len: int, allow_empty: bool = True) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    cleaned = raw.strip()
    if not allow_empty and not cleaned:
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    if len(cleaned) > max_len:
        raise UiSpacesError(f"INVALID_{field_name.upper()}", 422)
    return cleaned


def _optional_bool(body: dict[str, Any], key: str) -> bool | None:
    if key not in body or body[key] is None:
        return None
    if type(body[key]) is not bool:
        raise UiSpacesError(f"INVALID_{key.upper()}", 422)
    return bool(body[key])


def _strict_bool(body: dict[str, Any], key: str, *, default: bool = False) -> bool:
    if key not in body or body[key] is None:
        return default
    if type(body[key]) is not bool:
        raise UiSpacesError(f"INVALID_{key.upper()}", 422)
    return bool(body[key])


def _optional_revision(body: dict[str, Any], key: str = "expectedRevision") -> int | None:
    if key not in body or body[key] is None:
        return None
    val = body[key]
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise UiSpacesError("INVALID_EXPECTED_REVISION", 422)
    return int(val)


def _assert_safe_user_text(value: str, *, field_name: str) -> None:
    for pat in _SECRET_LIKE_PATTERNS:
        if pat.search(value):
            raise UiSpacesError(
                "SECRET_LIKE_CONTENT_REJECTED",
                422,
                detail={"field": field_name},
            )


def _escape_like(q: str) -> str:
    escaped = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"%{escaped}%"


async def _parse_json_dict(
    request: Request, *, max_bytes: int = _MAX_META_BODY_BYTES, allow_empty: bool = False
) -> dict[str, Any]:
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(413, detail={"error": "BODY_TOO_LARGE"})
    if not raw:
        if allow_empty:
            return {}
        raise HTTPException(422, detail={"error": "INVALID_JSON"})
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise HTTPException(422, detail={"error": "INVALID_JSON"}) from None
    if not isinstance(parsed, dict):
        raise HTTPException(422, detail={"error": "INVALID_REQUEST"})
    return parsed


def _space_to_chat_dto(row: dict[str, Any], *, default_channel_id: str | None) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": "personal",
        "title": str(row["name"]),
        "icon": row.get("icon"),
        "accent": row.get("accent"),
        "description": str(row.get("description") or ""),
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
        "revision": int(row["revision"]),
        "defaultChannelId": default_channel_id,
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _space_dto(row: dict[str, Any], *, default_channel_id: str | None, channel_count: int = 1) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": "space",
        "name": str(row["name"]),
        "icon": row.get("icon"),
        "accent": row.get("accent"),
        "description": str(row.get("description") or ""),
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
        "revision": int(row["revision"]),
        "defaultChannelId": default_channel_id,
        "channelCount": int(channel_count),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _channel_dto(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "spaceId": str(row["space_id"]),
        "kind": str(row["kind"]),
        "name": str(row["name"]),
        "description": str(row.get("description") or ""),
        "originChannelId": str(row["origin_channel_id"]) if row.get("origin_channel_id") else None,
        "originMessageId": str(row["origin_message_id"]) if row.get("origin_message_id") else None,
        "isDefault": bool(row["is_default"]),
        "pinned": bool(row["pinned"]),
        "archived": bool(row["archived"]),
        "revision": int(row["revision"]),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _thread_dto(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "spaceId": str(row["space_id"]),
        "channelId": str(row["channel_id"]),
        "originMessageId": str(row["origin_message_id"]) if row.get("origin_message_id") else None,
        "title": str(row["title"]),
        "revision": int(row["revision"]),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _message_dto(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "spaceId": str(row["space_id"]),
        "channelId": str(row["channel_id"]),
        "threadId": str(row["thread_id"]) if row.get("thread_id") else None,
        "role": str(row["role"]),
        "content": str(row["content"]),
        "taskId": str(row["task_id"]) if row.get("task_id") else None,
        "runId": str(row["run_id"]) if row.get("run_id") else None,
        "artifactIds": [str(x) for x in (row.get("artifact_ids_json") or [])],
        "uiSurface": dict(row["ui_surface_json"]) if isinstance(row.get("ui_surface_json"), dict) else None,
        "proposalId": str(row["proposal_id"]) if row.get("proposal_id") else None,
        "idempotencyKey": row.get("idempotency_key"),
        "createdAt": _iso(row["created_at"]),
    }


def _note_dto(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "scopeKind": str(row["scope_kind"]),
        "scopeId": str(row["scope_id"]),
        "sourceMessageId": str(row["source_message_id"]) if row.get("source_message_id") else None,
        "title": str(row["title"]),
        "body": str(row["body"]),
        "shareScope": str(row["share_scope"]),
        "revision": int(row["revision"]),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _proposal_dto(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "sourceChannelId": str(row["source_channel_id"]),
        "idempotencyKey": str(row["idempotency_key"]),
        "title": str(row["title"]),
        "payload": dict(row.get("payload_json") or {}),
        "status": str(row["status"]),
        "createdSpaceId": str(row["created_space_id"]) if row.get("created_space_id") else None,
        "createdAt": _iso(row["created_at"]),
        "resolvedAt": _iso_opt(row.get("resolved_at")),
    }


def _origin_from_space_kind(
    space_kind: str | None, space_id: str | None, channel_id: str | None, thread_id: str | None
) -> dict[str, str | None]:
    if not space_id:
        return {"spaceId": None, "channelId": None, "chatId": None, "threadId": None}
    if space_kind == "personal":
        return {"spaceId": None, "channelId": channel_id, "chatId": space_id, "threadId": thread_id}
    return {"spaceId": space_id, "channelId": channel_id, "chatId": None, "threadId": thread_id}


def _sanitize_proposal_payload(
    raw_payload: Any, *, title: str, description: str, icon: str | None, accent: str | None, message_ids: list[str]
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "title": title,
        "description": description,
        "icon": icon,
        "accent": accent,
        "messageIds": list(message_ids),
    }
    if isinstance(raw_payload, dict):
        # Never carry execution directives (runs, approvals, effects, taskId) into a proposal.
        forbidden = {"runs", "runId", "taskId", "approvals", "approvalIds", "effects", "sideEffects"}
        for k, v in raw_payload.items():
            if k in forbidden or k in out:
                continue
            if isinstance(v, (str, int, float, bool)) or v is None:
                if isinstance(v, str):
                    _assert_safe_user_text(v, field_name=f"payload.{k}")
                out[str(k)[:64]] = v
    return out


def _compute_next_watch_iso(row: dict[str, Any], s: Scope, eval_now: datetime) -> str | None:
    src_cfg = dict(row.get("source_config_json") or {})
    if not bool(row.get("active")) or row.get("start_utc") is None:
        return None
    start_raw = row["start_utc"]
    start_iso = start_raw.isoformat().replace("+00:00", "Z") if isinstance(start_raw, datetime) else str(start_raw)
    exp_dt = parse_utc_iso(str(src_cfg["expiresAt"]), field_name="expiresAt") if src_cfg.get("expiresAt") else None
    iv_raw = src_cfg.get("intervalMinutes")
    iv_m = int(iv_raw) if isinstance(iv_raw, int) and not isinstance(iv_raw, bool) else None
    dw = DailyWatch(
        watch_id=str(row["watch_id"]),
        tenant_id=s.tenant_id,
        revision=int(row["revision"]),
        timezone_id=str(row["timezone_id"]),
        local_hour=int(row.get("local_hour", 9)),
        local_minute=int(row.get("local_minute", 0)),
        start_utc=start_iso,
        max_occurrences=int(row["max_occurrences"]),
    )
    nxt = next_watch_run(dw, eval_now, interval_minutes=iv_m, expires_at=exp_dt)
    return nxt.isoformat().replace("+00:00", "Z") if nxt else None


class UiSpacesStore(Protocol):
    def list_chats(self, s: Scope, *, q: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]: ...
    def create_chat(
        self, s: Scope, *, title: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> dict[str, Any]: ...
    def update_chat(
        self,
        s: Scope,
        chat_id: str,
        *,
        title: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]: ...
    def delete_chat(self, s: Scope, chat_id: str) -> None: ...

    def list_spaces(
        self, s: Scope, *, q: str | None = None, include_archived: bool = False
    ) -> list[dict[str, Any]]: ...
    def create_space(
        self, s: Scope, *, name: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]: ...
    def update_space(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]: ...
    def delete_space(self, s: Scope, space_id: str) -> None: ...

    def list_channels(self, s: Scope, space_id: str, *, include_archived: bool = False) -> list[dict[str, Any]]: ...
    def create_channel(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str,
        description: str,
        origin_channel_id: str | None,
        origin_message_id: str | None,
        pinned: bool,
    ) -> dict[str, Any]: ...
    def update_channel(
        self,
        s: Scope,
        channel_id: str,
        *,
        name: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        deleted: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]: ...

    def ensure_channel_scope(self, s: Scope, channel_id: str) -> dict[str, Any]: ...
    def ensure_thread_scope(self, s: Scope, thread_id: str) -> dict[str, Any]: ...
    def find_message_by_idempotency(self, s: Scope, channel_id: str, idempotency_key: str) -> dict[str, Any] | None: ...
    def list_channel_messages(self, s: Scope, channel_id: str, *, limit: int = 100) -> list[dict[str, Any]]: ...
    def create_message(
        self,
        s: Scope,
        *,
        channel_id: str,
        thread_id: str | None,
        role: str,
        content: str,
        artifact_ids: list[str],
        ui_surface: dict[str, Any] | None,
        idempotency_key: str | None,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]: ...

    def list_threads(self, s: Scope, channel_id: str) -> list[dict[str, Any]]: ...
    def create_thread(
        self, s: Scope, channel_id: str, *, title: str, origin_message_id: str | None
    ) -> dict[str, Any]: ...
    def list_thread_messages(self, s: Scope, thread_id: str, *, limit: int = 100) -> list[dict[str, Any]]: ...

    def list_notes(
        self, s: Scope, *, scope_kind: str | None, scope_id: str | None, q: str | None = None
    ) -> list[dict[str, Any]]: ...
    def create_note(
        self,
        s: Scope,
        *,
        scope_kind: str,
        scope_id: str,
        source_message_id: str | None,
        title: str,
        body: str,
        share_scope: str,
    ) -> dict[str, Any]: ...
    def update_note(
        self,
        s: Scope,
        note_id: str,
        *,
        title: str | None,
        body: str | None,
        share_scope: str | None,
        expected_revision: int | None,
    ) -> dict[str, Any]: ...
    def delete_note(self, s: Scope, note_id: str) -> None: ...

    def create_proposal(
        self,
        s: Scope,
        channel_id: str,
        *,
        idempotency_key: str,
        title: str,
        payload: dict[str, Any],
        message_ids: list[str],
    ) -> tuple[dict[str, Any], bool]: ...
    def accept_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]: ...
    def dismiss_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]: ...

    def list_activity(self, s: Scope, *, filter_kind: str = "all", limit: int = 100) -> dict[str, Any]: ...
    def list_artifacts(
        self, s: Scope, *, scope_kind: str | None = None, scope_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]: ...


class PostgresUiSpacesStore:
    """PostgreSQL store enforcing `db.tx(tenant=s.tenant_id)` + `set_config('aiagent.owner_user_id', s.user_id, true)`."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _begin_owner_tx(self, s: Scope) -> Any:
        return self._db.tx(tenant=s.tenant_id)

    @staticmethod
    def _set_owner(c: Any, s: Scope) -> None:
        c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (s.user_id,))

    def _verify_scope_target(self, c: Any, s: Scope, scope_kind: str, scope_id: str) -> None:
        if scope_kind == "personal_chat":
            row = c.execute(
                "SELECT 1 FROM agent.ui_spaces WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='personal' AND deleted_at IS NULL",
                (scope_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
        elif scope_kind == "space":
            row = c.execute(
                "SELECT 1 FROM agent.ui_spaces WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='space' AND deleted_at IS NULL",
                (scope_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
        elif scope_kind == "channel":
            row = c.execute(
                "SELECT 1 FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (scope_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
        elif scope_kind == "thread":
            row = c.execute(
                "SELECT 1 FROM agent.ui_threads th"
                " JOIN agent.ui_channels ch ON ch.id=th.channel_id"
                " JOIN agent.ui_spaces sp ON sp.id=th.space_id"
                " WHERE th.id=%s AND th.tenant_id=%s AND th.owner_user_id=%s AND th.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (scope_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
        else:
            raise UiSpacesError("INVALID_SCOPE_KIND", 422)
        if row is None:
            raise UiSpacesError("NOT_FOUND", 404)

    def _default_channel_map(self, c: Any, s: Scope, space_ids: list[str]) -> dict[str, str]:
        if not space_ids:
            return {}
        rows = c.execute(
            "SELECT space_id, id FROM agent.ui_channels"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
            " AND space_id = ANY(%s::uuid[]) AND is_default=true AND deleted_at IS NULL",
            (s.tenant_id, s.user_id, s.workspace_id, space_ids),
        ).fetchall()
        return {str(r["space_id"]): str(r["id"]) for r in rows}

    def list_chats(self, s: Scope, *, q: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
        where = [
            "tenant_id=%s",
            "owner_user_id=%s",
            "workspace_id=%s",
            "kind='personal'",
            "deleted_at IS NULL",
        ]
        params: list[Any] = [s.tenant_id, s.user_id, s.workspace_id]
        if not include_archived:
            where.append("archived=false")
        if q:
            pat = _escape_like(q)
            where.append("(name ILIKE %s ESCAPE '!' OR description ILIKE %s ESCAPE '!')")
            params.extend([pat, pat])
        sql = (
            "SELECT id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at"
            f" FROM agent.ui_spaces WHERE {' AND '.join(where)}"
            " ORDER BY pinned DESC, updated_at DESC, created_at DESC"
        )
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rows = c.execute(sql, tuple(params)).fetchall()
            ch_map = self._default_channel_map(c, s, [str(r["id"]) for r in rows])
            return [_space_to_chat_dto(r, default_channel_id=ch_map.get(str(r["id"]))) for r in rows]

    def create_chat(
        self, s: Scope, *, title: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> dict[str, Any]:
        chat_id = uuid7()
        ch_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            row = c.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name, icon, accent, description, pinned)"
                " VALUES (%s,%s,%s,%s,'personal',%s,%s,%s,%s,%s)"
                " RETURNING id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at",
                (chat_id, s.tenant_id, s.user_id, s.workspace_id, title, icon, accent, description, pinned),
            ).fetchone()
            c.execute(
                "INSERT INTO agent.ui_channels (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
                " VALUES (%s,%s,%s,%s,%s,'main','メイン',true)",
                (ch_id, chat_id, s.tenant_id, s.user_id, s.workspace_id),
            )
            assert row is not None
            return _space_to_chat_dto(row, default_channel_id=ch_id)

    def update_chat(
        self,
        s: Scope,
        chat_id: str,
        *,
        title: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "SELECT id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at"
                " FROM agent.ui_spaces"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='personal' AND deleted_at IS NULL FOR UPDATE",
                (chat_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if expected_revision is not None and int(cur["revision"]) != expected_revision:
                raise UiSpacesError("REVISION_CONFLICT", 409)
            row = c.execute(
                "UPDATE agent.ui_spaces SET name=%s, icon=%s, accent=%s, description=%s, pinned=%s, archived=%s,"
                " revision=revision+1, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at",
                (
                    title if title is not None else cur["name"],
                    icon if icon is not None else cur["icon"],
                    accent if accent is not None else cur["accent"],
                    description if description is not None else cur["description"],
                    pinned if pinned is not None else cur["pinned"],
                    archived if archived is not None else cur["archived"],
                    chat_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                ),
            ).fetchone()
            ch_map = self._default_channel_map(c, s, [chat_id])
            assert row is not None
            return _space_to_chat_dto(row, default_channel_id=ch_map.get(chat_id))

    def delete_chat(self, s: Scope, chat_id: str) -> None:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "UPDATE agent.ui_spaces SET deleted_at=now(), updated_at=now(), revision=revision+1"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='personal' AND deleted_at IS NULL"
                " RETURNING id",
                (chat_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            c.execute(
                "UPDATE agent.ui_channels SET deleted_at=now(), updated_at=now(), revision=revision+1"
                " WHERE space_id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL",
                (chat_id, s.tenant_id, s.user_id, s.workspace_id),
            )

    def list_spaces(self, s: Scope, *, q: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
        where = [
            "tenant_id=%s",
            "owner_user_id=%s",
            "workspace_id=%s",
            "kind='space'",
            "deleted_at IS NULL",
        ]
        params: list[Any] = [s.tenant_id, s.user_id, s.workspace_id]
        if not include_archived:
            where.append("archived=false")
        if q:
            pat = _escape_like(q)
            where.append("(name ILIKE %s ESCAPE '!' OR description ILIKE %s ESCAPE '!')")
            params.extend([pat, pat])
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rows = c.execute(
                "SELECT id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at"
                f" FROM agent.ui_spaces WHERE {' AND '.join(where)}"
                " ORDER BY pinned DESC, updated_at DESC, created_at DESC",
                tuple(params),
            ).fetchall()
            space_ids = [str(r["id"]) for r in rows]
            ch_map = self._default_channel_map(c, s, space_ids)
            counts: dict[str, int] = {}
            if space_ids:
                cnt_rows = c.execute(
                    "SELECT space_id, count(*) AS cnt FROM agent.ui_channels"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND space_id = ANY(%s::uuid[]) AND deleted_at IS NULL GROUP BY space_id",
                    (s.tenant_id, s.user_id, s.workspace_id, space_ids),
                ).fetchall()
                counts = {str(r["space_id"]): int(r["cnt"]) for r in cnt_rows}
            return [
                _space_dto(r, default_channel_id=ch_map.get(str(r["id"])), channel_count=counts.get(str(r["id"]), 0))
                for r in rows
            ]

    def create_space(
        self, s: Scope, *, name: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        space_id = uuid7()
        ch_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            s_row = c.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name, icon, accent, description, pinned)"
                " VALUES (%s,%s,%s,%s,'space',%s,%s,%s,%s,%s)"
                " RETURNING id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at",
                (space_id, s.tenant_id, s.user_id, s.workspace_id, name, icon, accent, description, pinned),
            ).fetchone()
            ch_row = c.execute(
                "INSERT INTO agent.ui_channels (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, is_default)"
                " VALUES (%s,%s,%s,%s,%s,'main','メイン',true)"
                " RETURNING id, space_id, kind, name, description, origin_channel_id, origin_message_id, is_default, pinned, archived, revision, created_at, updated_at",
                (ch_id, space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert s_row is not None and ch_row is not None
            return _space_dto(s_row, default_channel_id=ch_id, channel_count=1), _channel_dto(ch_row)

    def update_space(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "SELECT id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at"
                " FROM agent.ui_spaces"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='space' AND deleted_at IS NULL FOR UPDATE",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if expected_revision is not None and int(cur["revision"]) != expected_revision:
                raise UiSpacesError("REVISION_CONFLICT", 409)
            row = c.execute(
                "UPDATE agent.ui_spaces SET name=%s, icon=%s, accent=%s, description=%s, pinned=%s, archived=%s,"
                " revision=revision+1, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at",
                (
                    name if name is not None else cur["name"],
                    icon if icon is not None else cur["icon"],
                    accent if accent is not None else cur["accent"],
                    description if description is not None else cur["description"],
                    pinned if pinned is not None else cur["pinned"],
                    archived if archived is not None else cur["archived"],
                    space_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                ),
            ).fetchone()
            ch_map = self._default_channel_map(c, s, [space_id])
            cnt_row = c.execute(
                "SELECT count(*) AS cnt FROM agent.ui_channels WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND space_id=%s AND deleted_at IS NULL",
                (s.tenant_id, s.user_id, s.workspace_id, space_id),
            ).fetchone()
            assert row is not None
            return _space_dto(
                row, default_channel_id=ch_map.get(space_id), channel_count=int(cnt_row["cnt"]) if cnt_row else 0
            )

    def delete_space(self, s: Scope, space_id: str) -> None:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "UPDATE agent.ui_spaces SET deleted_at=now(), updated_at=now(), revision=revision+1"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND kind='space' AND deleted_at IS NULL"
                " RETURNING id",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            c.execute(
                "UPDATE agent.ui_channels SET deleted_at=now(), updated_at=now(), revision=revision+1"
                " WHERE space_id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            )

    def list_channels(self, s: Scope, space_id: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            sp = c.execute(
                "SELECT id FROM agent.ui_spaces WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if sp is None:
                raise UiSpacesError("NOT_FOUND", 404)
            arch_sql = "" if include_archived else " AND archived=false"
            rows = c.execute(
                "SELECT id, space_id, kind, name, description, origin_channel_id, origin_message_id,"
                " is_default, pinned, archived, revision, created_at, updated_at"
                " FROM agent.ui_channels"
                f" WHERE space_id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL{arch_sql}"
                " ORDER BY is_default DESC, pinned DESC, created_at ASC",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            return [_channel_dto(r) for r in rows]

    def create_channel(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str,
        description: str,
        origin_channel_id: str | None,
        origin_message_id: str | None,
        pinned: bool,
    ) -> dict[str, Any]:
        ch_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            sp = c.execute(
                "SELECT kind FROM agent.ui_spaces WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL",
                (space_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if sp is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if sp["kind"] != "space":
                raise UiSpacesError("PERSONAL_CHAT_SINGLE_CHANNEL", 409)
            if origin_channel_id is not None:
                oc = c.execute(
                    "SELECT 1 FROM agent.ui_channels WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND deleted_at IS NULL",
                    (origin_channel_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if oc is None:
                    raise UiSpacesError("NOT_FOUND", 404)
            if origin_message_id is not None:
                om = c.execute(
                    "SELECT 1 FROM agent.ui_messages WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (origin_message_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if om is None:
                    raise UiSpacesError("NOT_FOUND", 404)
            row = c.execute(
                "INSERT INTO agent.ui_channels"
                " (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, description, origin_channel_id, origin_message_id, is_default, pinned)"
                " VALUES (%s,%s,%s,%s,%s,'channel',%s,%s,%s,%s,false,%s)"
                " RETURNING id, space_id, kind, name, description, origin_channel_id, origin_message_id, is_default, pinned, archived, revision, created_at, updated_at",
                (
                    ch_id,
                    space_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    name,
                    description,
                    origin_channel_id,
                    origin_message_id,
                    pinned,
                ),
            ).fetchone()
            assert row is not None
            return _channel_dto(row)

    def update_channel(
        self,
        s: Scope,
        channel_id: str,
        *,
        name: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        deleted: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "SELECT ch.id, ch.space_id, ch.kind, ch.name, ch.description, ch.origin_channel_id,"
                " ch.origin_message_id, ch.is_default, ch.pinned, ch.archived, ch.revision, ch.created_at, ch.updated_at"
                " FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL FOR UPDATE OF ch",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if (bool(cur["is_default"]) or cur["kind"] == "main") and (archived is True or deleted is True):
                raise UiSpacesError("DEFAULT_CHANNEL_PROTECTED", 409)
            if expected_revision is not None and int(cur["revision"]) != expected_revision:
                raise UiSpacesError("REVISION_CONFLICT", 409)
            row = c.execute(
                "UPDATE agent.ui_channels SET name=%s, description=%s, pinned=%s, archived=%s,"
                " deleted_at=CASE WHEN %s THEN now() ELSE deleted_at END,"
                " revision=revision+1, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING id, space_id, kind, name, description, origin_channel_id, origin_message_id, is_default, pinned, archived, revision, created_at, updated_at",
                (
                    name if name is not None else cur["name"],
                    description if description is not None else cur["description"],
                    pinned if pinned is not None else cur["pinned"],
                    archived if archived is not None else cur["archived"],
                    bool(deleted),
                    channel_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                ),
            ).fetchone()
            assert row is not None
            return _channel_dto(row)

    def ensure_channel_scope(self, s: Scope, channel_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            row = c.execute(
                "SELECT ch.id, ch.space_id, ch.kind, ch.name, ch.is_default"
                " FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if row is None:
                raise UiSpacesError("NOT_FOUND", 404)
            return dict(row)

    def ensure_thread_scope(self, s: Scope, thread_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            row = c.execute(
                "SELECT th.id, th.space_id, th.channel_id, th.origin_message_id, th.title"
                " FROM agent.ui_threads th"
                " JOIN agent.ui_channels ch ON ch.id=th.channel_id"
                " JOIN agent.ui_spaces sp ON sp.id=th.space_id"
                " WHERE th.id=%s AND th.tenant_id=%s AND th.owner_user_id=%s AND th.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (thread_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if row is None:
                raise UiSpacesError("NOT_FOUND", 404)
            return dict(row)

    def find_message_by_idempotency(self, s: Scope, channel_id: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            row = c.execute(
                "SELECT id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at"
                " FROM agent.ui_messages"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND channel_id=%s AND idempotency_key=%s",
                (s.tenant_id, s.user_id, s.workspace_id, channel_id, idempotency_key),
            ).fetchone()
            return _message_dto(row) if row is not None else None

    def list_channel_messages(self, s: Scope, channel_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 500))
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            ch = c.execute(
                "SELECT 1 FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if ch is None:
                raise UiSpacesError("NOT_FOUND", 404)
            rows = c.execute(
                "SELECT id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at"
                " FROM agent.ui_messages"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND channel_id=%s AND thread_id IS NULL"
                " ORDER BY created_at ASC, id ASC LIMIT %s",
                (s.tenant_id, s.user_id, s.workspace_id, channel_id, bounded),
            ).fetchall()
            return [_message_dto(r) for r in rows]

    def create_message(
        self,
        s: Scope,
        *,
        channel_id: str,
        thread_id: str | None,
        role: str,
        content: str,
        artifact_ids: list[str],
        ui_surface: dict[str, Any] | None,
        idempotency_key: str | None,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        msg_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            ch = c.execute(
                "SELECT ch.space_id FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if ch is None:
                raise UiSpacesError("NOT_FOUND", 404)
            space_id = str(ch["space_id"])
            if thread_id is not None:
                th = c.execute(
                    "SELECT 1 FROM agent.ui_threads WHERE id=%s AND channel_id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (thread_id, channel_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if th is None:
                    raise UiSpacesError("NOT_FOUND", 404)
            if idempotency_key is not None:
                existing = c.execute(
                    "SELECT id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                    " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at"
                    " FROM agent.ui_messages"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND channel_id=%s AND idempotency_key=%s",
                    (s.tenant_id, s.user_id, channel_id, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if (
                        str(existing["content"]) != content
                        or existing.get("thread_id") != thread_id
                        or str(existing["role"]) != role
                    ):
                        raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409)
                    return _message_dto(existing), True
            try:
                row = c.execute(
                    "INSERT INTO agent.ui_messages"
                    " (id, space_id, channel_id, thread_id, tenant_id, owner_user_id, workspace_id, role, content,"
                    " task_id, run_id, artifact_ids_json, ui_surface_json, idempotency_key)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " RETURNING id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                    " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at",
                    (
                        msg_id,
                        space_id,
                        channel_id,
                        thread_id,
                        s.tenant_id,
                        s.user_id,
                        s.workspace_id,
                        role,
                        content,
                        task_id,
                        run_id,
                        Jsonb(artifact_ids),
                        Jsonb(ui_surface) if ui_surface is not None else None,
                        idempotency_key,
                    ),
                ).fetchone()
            except IntegrityError:
                if idempotency_key is None:
                    raise
                existing = c.execute(
                    "SELECT id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                    " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at"
                    " FROM agent.ui_messages"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND channel_id=%s AND idempotency_key=%s",
                    (s.tenant_id, s.user_id, channel_id, idempotency_key),
                ).fetchone()
                if existing is None:
                    raise
                if str(existing["content"]) != content or existing.get("thread_id") != thread_id:
                    raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409) from None
                return _message_dto(existing), True
            c.execute(
                "UPDATE agent.ui_spaces SET updated_at=now() WHERE id=%s AND tenant_id=%s", (space_id, s.tenant_id)
            )
            c.execute(
                "UPDATE agent.ui_channels SET updated_at=now() WHERE id=%s AND tenant_id=%s", (channel_id, s.tenant_id)
            )
            assert row is not None
            return _message_dto(row), False

    def list_threads(self, s: Scope, channel_id: str) -> list[dict[str, Any]]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            ch = c.execute(
                "SELECT 1 FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if ch is None:
                raise UiSpacesError("NOT_FOUND", 404)
            rows = c.execute(
                "SELECT id, space_id, channel_id, origin_message_id, title, revision, created_at, updated_at"
                " FROM agent.ui_threads"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND channel_id=%s"
                " ORDER BY created_at ASC, id ASC",
                (s.tenant_id, s.user_id, s.workspace_id, channel_id),
            ).fetchall()
            return [_thread_dto(r) for r in rows]

    def create_thread(self, s: Scope, channel_id: str, *, title: str, origin_message_id: str | None) -> dict[str, Any]:
        thread_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            ch = c.execute(
                "SELECT ch.space_id FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if ch is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if origin_message_id is not None:
                om = c.execute(
                    "SELECT 1 FROM agent.ui_messages WHERE id=%s AND channel_id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (origin_message_id, channel_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if om is None:
                    raise UiSpacesError("NOT_FOUND", 404)
            row = c.execute(
                "INSERT INTO agent.ui_threads (id, space_id, channel_id, tenant_id, owner_user_id, workspace_id, origin_message_id, title)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
                " RETURNING id, space_id, channel_id, origin_message_id, title, revision, created_at, updated_at",
                (
                    thread_id,
                    ch["space_id"],
                    channel_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    origin_message_id,
                    title,
                ),
            ).fetchone()
            assert row is not None
            return _thread_dto(row)

    def list_thread_messages(self, s: Scope, thread_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 500))
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            th = c.execute(
                "SELECT 1 FROM agent.ui_threads th"
                " JOIN agent.ui_channels ch ON ch.id=th.channel_id"
                " JOIN agent.ui_spaces sp ON sp.id=th.space_id"
                " WHERE th.id=%s AND th.tenant_id=%s AND th.owner_user_id=%s AND th.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (thread_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if th is None:
                raise UiSpacesError("NOT_FOUND", 404)
            rows = c.execute(
                "SELECT id, space_id, channel_id, thread_id, role, content, task_id, run_id,"
                " artifact_ids_json, ui_surface_json, proposal_id, idempotency_key, created_at"
                " FROM agent.ui_messages"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND thread_id=%s"
                " ORDER BY created_at ASC, id ASC LIMIT %s",
                (s.tenant_id, s.user_id, s.workspace_id, thread_id, bounded),
            ).fetchall()
            return [_message_dto(r) for r in rows]

    def list_notes(
        self, s: Scope, *, scope_kind: str | None, scope_id: str | None, q: str | None = None
    ) -> list[dict[str, Any]]:
        where = ["tenant_id=%s", "owner_user_id=%s", "workspace_id=%s"]
        params: list[Any] = [s.tenant_id, s.user_id, s.workspace_id]
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            if scope_kind is not None and scope_id is not None:
                self._verify_scope_target(c, s, scope_kind, scope_id)
                where.extend(["scope_kind=%s", "scope_id=%s"])
                params.extend([scope_kind, scope_id])
            if q:
                pat = _escape_like(q)
                where.append("(title ILIKE %s ESCAPE '!' OR body ILIKE %s ESCAPE '!')")
                params.extend([pat, pat])
            rows = c.execute(
                "SELECT id, scope_kind, scope_id, source_message_id, title, body, share_scope, revision, created_at, updated_at"
                f" FROM agent.ui_notes WHERE {' AND '.join(where)} ORDER BY updated_at DESC, created_at DESC",
                tuple(params),
            ).fetchall()
            return [_note_dto(r) for r in rows]

    def create_note(
        self,
        s: Scope,
        *,
        scope_kind: str,
        scope_id: str,
        source_message_id: str | None,
        title: str,
        body: str,
        share_scope: str,
    ) -> dict[str, Any]:
        note_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            self._verify_scope_target(c, s, scope_kind, scope_id)
            if source_message_id is not None:
                om = c.execute(
                    "SELECT 1 FROM agent.ui_messages WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (source_message_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if om is None:
                    raise UiSpacesError("NOT_FOUND", 404)
            row = c.execute(
                "INSERT INTO agent.ui_notes (id, tenant_id, owner_user_id, workspace_id, scope_kind, scope_id, source_message_id, title, body, share_scope)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " RETURNING id, scope_kind, scope_id, source_message_id, title, body, share_scope, revision, created_at, updated_at",
                (
                    note_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    scope_kind,
                    scope_id,
                    source_message_id,
                    title,
                    body,
                    share_scope,
                ),
            ).fetchone()
            assert row is not None
            return _note_dto(row)

    def update_note(
        self,
        s: Scope,
        note_id: str,
        *,
        title: str | None,
        body: str | None,
        share_scope: str | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "SELECT id, scope_kind, scope_id, source_message_id, title, body, share_scope, revision, created_at, updated_at"
                " FROM agent.ui_notes WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s FOR UPDATE",
                (note_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if expected_revision is not None and int(cur["revision"]) != expected_revision:
                raise UiSpacesError("REVISION_CONFLICT", 409)
            row = c.execute(
                "UPDATE agent.ui_notes SET title=%s, body=%s, share_scope=%s, revision=revision+1, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING id, scope_kind, scope_id, source_message_id, title, body, share_scope, revision, created_at, updated_at",
                (
                    title if title is not None else cur["title"],
                    body if body is not None else cur["body"],
                    share_scope if share_scope is not None else cur["share_scope"],
                    note_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                ),
            ).fetchone()
            assert row is not None
            return _note_dto(row)

    def delete_note(self, s: Scope, note_id: str) -> None:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            cur = c.execute(
                "DELETE FROM agent.ui_notes WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s RETURNING id",
                (note_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if cur is None:
                raise UiSpacesError("NOT_FOUND", 404)

    def create_proposal(
        self,
        s: Scope,
        channel_id: str,
        *,
        idempotency_key: str,
        title: str,
        payload: dict[str, Any],
        message_ids: list[str],
    ) -> tuple[dict[str, Any], bool]:
        prop_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            ch = c.execute(
                "SELECT 1 FROM agent.ui_channels ch JOIN agent.ui_spaces sp ON sp.id=ch.space_id"
                " WHERE ch.id=%s AND ch.tenant_id=%s AND ch.owner_user_id=%s AND ch.workspace_id=%s"
                " AND ch.deleted_at IS NULL AND sp.deleted_at IS NULL",
                (channel_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if ch is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if message_ids:
                owned_msgs = c.execute(
                    "SELECT id FROM agent.ui_messages WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND channel_id=%s AND id = ANY(%s::uuid[])",
                    (s.tenant_id, s.user_id, s.workspace_id, channel_id, message_ids),
                ).fetchall()
                if len(owned_msgs) != len(message_ids):
                    raise UiSpacesError("NOT_FOUND", 404)
            existing = c.execute(
                "SELECT id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at"
                " FROM agent.ui_space_proposals WHERE tenant_id=%s AND owner_user_id=%s AND idempotency_key=%s",
                (s.tenant_id, s.user_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["source_channel_id"]) != channel_id
                    or str(existing["title"]) != title
                    or dict(existing.get("payload_json") or {}) != payload
                ):
                    raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409)
                return _proposal_dto(existing), True
            try:
                row = c.execute(
                    "INSERT INTO agent.ui_space_proposals (id, tenant_id, owner_user_id, workspace_id, source_channel_id, idempotency_key, title, payload_json)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
                    " RETURNING id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at",
                    (
                        prop_id,
                        s.tenant_id,
                        s.user_id,
                        s.workspace_id,
                        channel_id,
                        idempotency_key,
                        title,
                        Jsonb(payload),
                    ),
                ).fetchone()
            except IntegrityError:
                existing = c.execute(
                    "SELECT id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at"
                    " FROM agent.ui_space_proposals WHERE tenant_id=%s AND owner_user_id=%s AND idempotency_key=%s",
                    (s.tenant_id, s.user_id, idempotency_key),
                ).fetchone()
                if existing is None:
                    raise
                if (
                    str(existing["source_channel_id"]) != channel_id
                    or str(existing["title"]) != title
                    or dict(existing.get("payload_json") or {}) != payload
                ):
                    raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409) from None
                return _proposal_dto(existing), True
            assert row is not None
            return _proposal_dto(row), False

    def accept_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            prop = c.execute(
                "SELECT id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at"
                " FROM agent.ui_space_proposals WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s FOR UPDATE",
                (proposal_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if prop is None:
                raise UiSpacesError("NOT_FOUND", 404)
            status = str(prop["status"])
            if status == "dismissed":
                raise UiSpacesError("PROPOSAL_ALREADY_DISMISSED", 409)
            if status == "accepted" and prop.get("created_space_id") is not None:
                sp_id = str(prop["created_space_id"])
                sp_row = c.execute(
                    "SELECT id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at"
                    " FROM agent.ui_spaces WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (sp_id, s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                ch_row = c.execute(
                    "SELECT id FROM agent.ui_channels WHERE space_id=%s AND tenant_id=%s AND owner_user_id=%s AND is_default=true LIMIT 1",
                    (sp_id, s.tenant_id, s.user_id),
                ).fetchone()
                def_ch = str(ch_row["id"]) if ch_row else None
                return {
                    "proposal": _proposal_dto(prop),
                    "createdSpaceId": sp_id,
                    "defaultChannelId": def_ch,
                    "space": _space_dto(sp_row, default_channel_id=def_ch) if sp_row else None,
                    "idempotentReplay": True,
                }
            payload = dict(prop.get("payload_json") or {})
            sp_id = uuid7()
            ch_id = uuid7()
            s_row = c.execute(
                "INSERT INTO agent.ui_spaces (id, tenant_id, owner_user_id, workspace_id, kind, name, icon, accent, description)"
                " VALUES (%s,%s,%s,%s,'space',%s,%s,%s,%s)"
                " RETURNING id, name, icon, accent, description, pinned, archived, revision, created_at, updated_at",
                (
                    sp_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    str(prop["title"])[:_MAX_NAME_LEN],
                    payload.get("icon"),
                    payload.get("accent"),
                    str(payload.get("description") or "")[:_MAX_DESC_LEN],
                ),
            ).fetchone()
            c.execute(
                "INSERT INTO agent.ui_channels (id, space_id, tenant_id, owner_user_id, workspace_id, kind, name, origin_channel_id, is_default)"
                " VALUES (%s,%s,%s,%s,%s,'main','メイン',%s,true)",
                (ch_id, sp_id, s.tenant_id, s.user_id, s.workspace_id, prop["source_channel_id"]),
            )
            raw_msg_ids = payload.get("messageIds") or []
            msg_ids = [str(m) for m in raw_msg_ids if isinstance(m, str)]
            if msg_ids:
                src_rows = c.execute(
                    "SELECT id, role, content, artifact_ids_json, ui_surface_json"
                    " FROM agent.ui_messages"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND id = ANY(%s::uuid[])"
                    " ORDER BY created_at ASC, id ASC",
                    (s.tenant_id, s.user_id, s.workspace_id, msg_ids),
                ).fetchall()
                for src in src_rows:
                    # Strictly copy message text/safe UI refs ONLY; NEVER copy task_id/run_id/approvals/effects.
                    c.execute(
                        "INSERT INTO agent.ui_messages"
                        " (id, space_id, channel_id, thread_id, tenant_id, owner_user_id, workspace_id, role, content,"
                        " task_id, run_id, artifact_ids_json, ui_surface_json, proposal_id)"
                        " VALUES (%s,%s,%s,NULL,%s,%s,%s,%s,%s,NULL,NULL,%s,%s,%s)",
                        (
                            uuid7(),
                            sp_id,
                            ch_id,
                            s.tenant_id,
                            s.user_id,
                            s.workspace_id,
                            src["role"],
                            src["content"],
                            Jsonb(list(src.get("artifact_ids_json") or [])),
                            Jsonb(src["ui_surface_json"]) if isinstance(src.get("ui_surface_json"), dict) else None,
                            proposal_id,
                        ),
                    )
            upd_prop = c.execute(
                "UPDATE agent.ui_space_proposals SET status='accepted', created_space_id=%s, resolved_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s"
                " RETURNING id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at",
                (sp_id, proposal_id, s.tenant_id, s.user_id),
            ).fetchone()
            assert upd_prop is not None and s_row is not None
            return {
                "proposal": _proposal_dto(upd_prop),
                "createdSpaceId": sp_id,
                "defaultChannelId": ch_id,
                "space": _space_dto(s_row, default_channel_id=ch_id, channel_count=1),
                "idempotentReplay": False,
            }

    def dismiss_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            prop = c.execute(
                "SELECT id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at"
                " FROM agent.ui_space_proposals WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s FOR UPDATE",
                (proposal_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            if prop is None:
                raise UiSpacesError("NOT_FOUND", 404)
            if str(prop["status"]) == "accepted":
                raise UiSpacesError("PROPOSAL_ALREADY_ACCEPTED", 409)
            if str(prop["status"]) == "dismissed":
                return _proposal_dto(prop)
            upd = c.execute(
                "UPDATE agent.ui_space_proposals SET status='dismissed', resolved_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s"
                " RETURNING id, source_channel_id, idempotency_key, title, payload_json, status, created_space_id, created_at, resolved_at",
                (proposal_id, s.tenant_id, s.user_id),
            ).fetchone()
            assert upd is not None
            return _proposal_dto(upd)

    def list_activity(self, s: Scope, *, filter_kind: str = "all", limit: int = 100) -> dict[str, Any]:
        bounded = max(1, min(limit, 200))
        eval_now = _now_utc()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            origin_rows = c.execute(
                "SELECT DISTINCT ON (m.task_id) m.task_id, m.space_id, m.channel_id, m.thread_id, sp.kind AS space_kind"
                " FROM agent.ui_messages m"
                " JOIN agent.ui_channels ch ON ch.id=m.channel_id"
                " JOIN agent.ui_spaces sp ON sp.id=m.space_id"
                " WHERE m.tenant_id=%s AND m.owner_user_id=%s AND m.workspace_id=%s AND m.task_id IS NOT NULL"
                " AND sp.deleted_at IS NULL AND ch.deleted_at IS NULL"
                " ORDER BY m.task_id, m.created_at DESC",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            origin_by_task = {
                str(r["task_id"]): _origin_from_space_kind(
                    str(r["space_kind"]) if r.get("space_kind") else None,
                    str(r["space_id"]) if r.get("space_id") else None,
                    str(r["channel_id"]) if r.get("channel_id") else None,
                    str(r["thread_id"]) if r.get("thread_id") else None,
                )
                for r in origin_rows
            }

            unknown_rows = c.execute(
                "SELECT ti.task_id, count(*) AS cnt FROM agent.tool_intents ti"
                " JOIN agent.tasks t ON t.tenant_id=ti.tenant_id AND t.id=ti.task_id"
                " WHERE ti.tenant_id=%s AND t.owner_user_id=%s AND t.workspace_id=%s"
                " AND ti.status_code IN ('UNKNOWN','SENDING') GROUP BY ti.task_id",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            unknown_tasks = {str(r["task_id"]): int(r["cnt"]) for r in unknown_rows}

            task_rows = c.execute(
                "SELECT t.id, t.status_code, t.profile_code, t.goal_revision, t.active_run_id, t.deadline_at,"
                " t.created_at, t.updated_at, r.status_code AS run_state, r.lease_expires_at, r.error_code,"
                " r.started_at, r.ended_at, gr.goal_text"
                " FROM agent.tasks t"
                " LEFT JOIN agent.runs r ON r.tenant_id=t.tenant_id AND r.id=t.active_run_id"
                " LEFT JOIN agent.task_goal_revisions gr ON gr.tenant_id=t.tenant_id AND gr.task_id=t.id AND gr.revision=t.goal_revision"
                " WHERE t.tenant_id=%s AND t.owner_user_id=%s AND t.workspace_id=%s"
                " ORDER BY t.updated_at DESC LIMIT %s",
                (s.tenant_id, s.user_id, s.workspace_id, bounded),
            ).fetchall()

            approval_rows = c.execute(
                "SELECT a.id, a.task_id, a.run_id, a.tool_key, a.safe_summary, a.decision_code,"
                " a.goal_revision, a.expires_at, a.requested_at, a.decided_at, a.record_version,"
                " t.goal_revision AS task_goal_revision"
                " FROM agent.approval_records a"
                " JOIN agent.tasks t ON t.tenant_id=a.tenant_id AND t.id=a.task_id"
                " WHERE a.tenant_id=%s AND a.owner_user_id=%s AND t.workspace_id=%s"
                " ORDER BY a.requested_at DESC LIMIT %s",
                (s.tenant_id, s.user_id, s.workspace_id, bounded),
            ).fetchall()

            watch_rows = c.execute(
                "SELECT watch_id, timezone_id, local_hour, local_minute, start_utc, max_occurrences,"
                " revision, active, created_at, target_url, source_config_json, profile_code, auto_dispatch_enabled, updated_at"
                " FROM agent.automation_watches"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " ORDER BY created_at DESC LIMIT %s",
                (s.tenant_id, s.user_id, s.workspace_id, bounded),
            ).fetchall()

        return _project_activity_items(
            s=s,
            filter_kind=filter_kind,
            eval_now=eval_now,
            task_rows=task_rows,
            approval_rows=approval_rows,
            watch_rows=watch_rows,
            origin_by_task=origin_by_task,
            unknown_tasks=unknown_tasks,
            limit=bounded,
        )

    def list_artifacts(
        self, s: Scope, *, scope_kind: str | None = None, scope_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            msg_where = [
                "m.tenant_id=%s",
                "m.owner_user_id=%s",
                "m.workspace_id=%s",
                "sp.deleted_at IS NULL",
                "ch.deleted_at IS NULL",
            ]
            msg_params: list[Any] = [s.tenant_id, s.user_id, s.workspace_id]
            if scope_kind is not None and scope_id is not None:
                self._verify_scope_target(c, s, scope_kind, scope_id)
                col = {
                    "personal_chat": "m.space_id",
                    "space": "m.space_id",
                    "channel": "m.channel_id",
                    "thread": "m.thread_id",
                }[scope_kind]
                msg_where.append(f"{col}=%s")
                msg_params.append(scope_id)

            msg_rows = c.execute(
                "SELECT m.id, m.space_id, m.channel_id, m.thread_id, m.task_id, m.artifact_ids_json, sp.kind AS space_kind"
                " FROM agent.ui_messages m"
                " JOIN agent.ui_channels ch ON ch.id=m.channel_id"
                " JOIN agent.ui_spaces sp ON sp.id=m.space_id"
                f" WHERE {' AND '.join(msg_where)}",
                tuple(msg_params),
            ).fetchall()

            linked_artifact_ids: set[str] = set()
            linked_task_ids: set[str] = set()
            origin_by_artifact: dict[str, dict[str, Any]] = {}
            origin_by_task: dict[str, dict[str, Any]] = {}
            for mr in msg_rows:
                origin = {
                    **_origin_from_space_kind(
                        str(mr["space_kind"]),
                        str(mr["space_id"]),
                        str(mr["channel_id"]),
                        str(mr["thread_id"]) if mr.get("thread_id") else None,
                    ),
                    "messageId": str(mr["id"]),
                }
                if mr.get("task_id"):
                    tid = str(mr["task_id"])
                    linked_task_ids.add(tid)
                    origin_by_task.setdefault(tid, origin)
                for aid in mr.get("artifact_ids_json") or []:
                    if isinstance(aid, str):
                        try:
                            norm_aid = str(uuid.UUID(aid)).lower()
                        except ValueError:
                            continue
                        linked_artifact_ids.add(norm_aid)
                        origin_by_artifact.setdefault(norm_aid, origin)

            if scope_kind is not None and not linked_artifact_ids and not linked_task_ids:
                return []

            items: list[dict[str, Any]] = []
            art_id_list = sorted(linked_artifact_ids)
            task_id_list = sorted(linked_task_ids)

            if scope_kind is None:
                gen_rows = c.execute(
                    "SELECT id, task_id, run_id, format, mime_type, file_name, byte_length, status, created_at, expires_at"
                    " FROM agent.generated_artifacts"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " ORDER BY created_at DESC LIMIT %s",
                    (s.tenant_id, s.user_id, s.workspace_id, bounded),
                ).fetchall()
            else:
                gen_rows = c.execute(
                    "SELECT id, task_id, run_id, format, mime_type, file_name, byte_length, status, created_at, expires_at"
                    " FROM agent.generated_artifacts"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND (id = ANY(%s::uuid[]) OR (task_id IS NOT NULL AND task_id = ANY(%s::uuid[])))"
                    " ORDER BY created_at DESC LIMIT %s",
                    (s.tenant_id, s.user_id, s.workspace_id, art_id_list, task_id_list, bounded),
                ).fetchall()
            for r in gen_rows:
                aid = str(r["id"])
                task_id_val = str(r["task_id"]) if r.get("task_id") else None
                origin = (
                    origin_by_artifact.get(aid)
                    or (origin_by_task.get(task_id_val) if task_id_val else None)
                    or {
                        "spaceId": None,
                        "channelId": None,
                        "chatId": None,
                        "threadId": None,
                        "messageId": None,
                    }
                )
                items.append(
                    {
                        "id": aid,
                        "artifactKind": "generated",
                        "title": str(r["file_name"]),
                        "format": str(r["format"]),
                        "mimeType": str(r["mime_type"]),
                        "byteLength": int(r["byte_length"]),
                        "status": str(r["status"]),
                        "taskId": task_id_val,
                        "runId": str(r["run_id"]) if r.get("run_id") else None,
                        "createdAt": _iso(r["created_at"]),
                        "expiresAt": _iso_opt(r.get("expires_at")),
                        **origin,
                    }
                )

            if scope_kind is None or art_id_list:
                if scope_kind is None:
                    mmi_rows = c.execute(
                        "SELECT id, original_filename, declared_media_type, detected_format, byte_length, quarantine_state, created_at, expires_at"
                        " FROM agent.mmi_artifacts"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " ORDER BY created_at DESC LIMIT %s",
                        (s.tenant_id, s.user_id, s.workspace_id, bounded),
                    ).fetchall()
                else:
                    mmi_rows = c.execute(
                        "SELECT id, original_filename, declared_media_type, detected_format, byte_length, quarantine_state, created_at, expires_at"
                        " FROM agent.mmi_artifacts"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " AND id = ANY(%s::uuid[])"
                        " ORDER BY created_at DESC LIMIT %s",
                        (s.tenant_id, s.user_id, s.workspace_id, art_id_list, bounded),
                    ).fetchall()
                for r in mmi_rows:
                    aid = str(r["id"])
                    origin = origin_by_artifact.get(aid) or {
                        "spaceId": None,
                        "channelId": None,
                        "chatId": None,
                        "threadId": None,
                        "messageId": None,
                    }
                    items.append(
                        {
                            "id": aid,
                            "artifactKind": "mmi",
                            "title": str(r["original_filename"]),
                            "format": str(r["detected_format"]),
                            "mimeType": str(r["declared_media_type"]),
                            "byteLength": int(r["byte_length"]),
                            "status": str(r["quarantine_state"]),
                            "taskId": None,
                            "runId": None,
                            "createdAt": _iso(r["created_at"]),
                            "expiresAt": _iso_opt(r.get("expires_at")),
                            **origin,
                        }
                    )

                if scope_kind is None:
                    wex_rows = c.execute(
                        "SELECT id, provenance_kind, source_kind, base_url, status_code, content_type, byte_length, created_at"
                        " FROM agent.web_extraction_artifacts"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " ORDER BY created_at DESC LIMIT %s",
                        (s.tenant_id, s.user_id, s.workspace_id, bounded),
                    ).fetchall()
                else:
                    wex_rows = c.execute(
                        "SELECT id, provenance_kind, source_kind, base_url, status_code, content_type, byte_length, created_at"
                        " FROM agent.web_extraction_artifacts"
                        " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " AND id = ANY(%s::uuid[])"
                        " ORDER BY created_at DESC LIMIT %s",
                        (s.tenant_id, s.user_id, s.workspace_id, art_id_list, bounded),
                    ).fetchall()
                for r in wex_rows:
                    aid = str(r["id"])
                    origin = origin_by_artifact.get(aid) or {
                        "spaceId": None,
                        "channelId": None,
                        "chatId": None,
                        "threadId": None,
                        "messageId": None,
                    }
                    items.append(
                        {
                            "id": aid,
                            "artifactKind": "web_extraction",
                            "title": redact_source_url(str(r["base_url"])) or "web-snapshot",
                            "format": str(r["source_kind"]),
                            "mimeType": str(r["content_type"]),
                            "byteLength": int(r["byte_length"]),
                            "status": str(r["provenance_kind"]),
                            "taskId": None,
                            "runId": None,
                            "createdAt": _iso(r["created_at"]),
                            "expiresAt": None,
                            **origin,
                        }
                    )

            items.sort(key=lambda x: str(x["createdAt"]), reverse=True)
            return items[:bounded]


def _project_activity_items(
    *,
    s: Scope,
    filter_kind: str,
    eval_now: datetime,
    task_rows: list[dict[str, Any]],
    approval_rows: list[dict[str, Any]],
    watch_rows: list[dict[str, Any]],
    origin_by_task: dict[str, dict[str, str | None]],
    unknown_tasks: dict[str, int],
    limit: int,
) -> dict[str, Any]:
    pending_approvals_count = 0
    running_runs_count = 0
    active_watches_count = 0

    run_items: list[dict[str, Any]] = []
    for t in task_rows:
        tid = str(t["id"])
        run_state = str(t.get("run_state") or t["status_code"])
        unknown_cnt = unknown_tasks.get(tid, 0)
        reconciliation_required = (
            unknown_cnt > 0
            or run_state == "WAITING_RECONCILIATION"
            or str(t["status_code"]) == "WAITING_RECONCILIATION"
        )
        effective_status = (
            "WAITING_RECONCILIATION" if reconciliation_required and run_state in _COMPLETED_RUN_STATES else run_state
        )
        lease_exp = t.get("lease_expires_at")
        stale = bool(
            effective_status in ("CLAIMED", "RUNNING")
            and isinstance(lease_exp, datetime)
            and lease_exp.astimezone(UTC) < eval_now
        )
        deadline_at = t.get("deadline_at")
        err_code = str(t.get("error_code") or "")
        timed_out = bool(
            effective_status == "EXPIRED"
            or "TIMEOUT" in err_code.upper()
            or (
                effective_status in _ACTIVE_RUN_STATES
                and isinstance(deadline_at, datetime)
                and deadline_at.astimezone(UTC) < eval_now
            )
        )
        is_running = effective_status in _ACTIVE_RUN_STATES or reconciliation_required
        if is_running:
            running_runs_count += 1
        origin = origin_by_task.get(tid) or {"spaceId": None, "channelId": None, "chatId": None, "threadId": None}
        goal_text = redact_secrets(str(t.get("goal_text") or "")).strip()
        run_items.append(
            {
                "id": str(t.get("active_run_id") or tid),
                "kind": "run",
                "taskId": tid,
                "runId": str(t["active_run_id"]) if t.get("active_run_id") else None,
                "title": " ".join(goal_text.split())[:160] or f"Task {tid[:8]}",
                "status": effective_status,
                "taskState": str(t["status_code"]),
                "profile": str(t.get("profile_code") or "default"),
                "reconciliationRequired": reconciliation_required,
                "unknownEffectCount": unknown_cnt,
                "stale": stale,
                "timedOut": timed_out,
                "errorCode": err_code or None,
                "createdAt": _iso(t["created_at"]),
                "updatedAt": _iso(t["updated_at"]),
                **origin,
            }
        )

    approval_items: list[dict[str, Any]] = []
    for a in approval_rows:
        tid = str(a["task_id"])
        decision = str(a["decision_code"])
        exp_at = a.get("expires_at")
        expired = bool(decision == "EXPIRED" or (isinstance(exp_at, datetime) and exp_at.astimezone(UTC) < eval_now))
        stale_goal = bool(int(a["goal_revision"]) != int(a["task_goal_revision"]))
        if decision == "PENDING" and not expired and not stale_goal:
            pending_approvals_count += 1
        origin = origin_by_task.get(tid) or {"spaceId": None, "channelId": None, "chatId": None, "threadId": None}
        approval_items.append(
            {
                "id": str(a["id"]),
                "kind": "approval",
                "taskId": tid,
                "runId": str(a["run_id"]),
                "toolKey": str(a["tool_key"]),
                "title": redact_secrets(str(a.get("safe_summary") or a["tool_key"])),
                "status": "EXPIRED" if (decision == "PENDING" and expired) else decision,
                "decision": decision,
                "expired": expired,
                "staleGoal": stale_goal,
                "recordVersion": str(a["record_version"]),
                "expiresAt": _iso_opt(exp_at),
                "createdAt": _iso(a["requested_at"]),
                "updatedAt": _iso(a.get("decided_at") or a["requested_at"]),
                **origin,
            }
        )

    watch_items: list[dict[str, Any]] = []
    for w in watch_rows:
        src_cfg = dict(w.get("source_config_json") or {})
        lifecycle = str(src_cfg.get("lifecycleState") or ("active" if bool(w.get("active")) else "paused"))
        if bool(w.get("active")) and lifecycle != "retired":
            active_watches_count += 1
        watch_id = str(w["watch_id"])
        watch_items.append(
            {
                "id": watch_id,
                "kind": "watch",
                "watchId": watch_id,
                "title": redact_source_url(w.get("target_url")) or f"Watch {watch_id[:8]}",
                "status": lifecycle,
                "active": bool(w.get("active")),
                "lifecycleState": lifecycle,
                "targetUrl": redact_source_url(w.get("target_url")),
                "nextRunUtc": _compute_next_watch_iso(w, s, eval_now),
                "profile": str(w.get("profile_code") or "default"),
                "autoDispatchEnabled": bool(w.get("auto_dispatch_enabled", False)),
                "createdAt": _iso(w["created_at"]),
                "updatedAt": _iso(w.get("updated_at") or w["created_at"]),
                "spaceId": None,
                "channelId": None,
                "chatId": None,
                "threadId": None,
            }
        )

    if filter_kind == "running":
        selected = [x for x in run_items if x["status"] in _ACTIVE_RUN_STATES or x["reconciliationRequired"]]
    elif filter_kind == "watch":
        selected = watch_items
    elif filter_kind == "approval":
        selected = [x for x in approval_items if x["decision"] == "PENDING" or x["status"] == "EXPIRED"]
    elif filter_kind == "completed":
        selected = [x for x in run_items if x["status"] in _COMPLETED_RUN_STATES and not x["reconciliationRequired"]]
    else:
        selected = run_items + approval_items + watch_items

    selected.sort(key=lambda x: str(x["updatedAt"]), reverse=True)
    return {
        "schemaVersion": "1.0",
        "filter": filter_kind,
        "badgeCounts": {
            "pendingApprovals": pending_approvals_count,
            "runningRuns": running_runs_count,
            "activeWatches": active_watches_count,
        },
        "items": selected[:limit],
    }


class InMemoryUiSpacesStore:
    """In-memory store matching PostgreSQL invariants 1:1 for fast unit/API tests."""

    def __init__(self) -> None:
        self.spaces: dict[str, dict[str, Any]] = {}
        self.channels: dict[str, dict[str, Any]] = {}
        self.threads: dict[str, dict[str, Any]] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self.notes: dict[str, dict[str, Any]] = {}
        self.proposals: dict[str, dict[str, Any]] = {}
        # Authoritative tables for tests (activity & artifacts projections; never deleted by UI actions)
        self.tasks: list[dict[str, Any]] = []
        self.approval_records: list[dict[str, Any]] = []
        self.tool_intents: list[dict[str, Any]] = []
        self.watches: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []

    @staticmethod
    def _owned(row: dict[str, Any], s: Scope) -> bool:
        return bool(
            row["tenant_id"] == s.tenant_id
            and row["owner_user_id"] == s.user_id
            and row["workspace_id"] == s.workspace_id
        )

    def _default_channel_for(self, space_id: str) -> str | None:
        for ch in self.channels.values():
            if ch["space_id"] == space_id and ch["is_default"] and ch["deleted_at"] is None:
                return str(ch["id"])
        return None

    def _verify_scope_target(self, s: Scope, scope_kind: str, scope_id: str) -> None:
        if scope_kind == "personal_chat":
            sp = self.spaces.get(scope_id)
            if sp is None or not self._owned(sp, s) or sp["kind"] != "personal" or sp["deleted_at"] is not None:
                raise UiSpacesError("NOT_FOUND", 404)
        elif scope_kind == "space":
            sp = self.spaces.get(scope_id)
            if sp is None or not self._owned(sp, s) or sp["kind"] != "space" or sp["deleted_at"] is not None:
                raise UiSpacesError("NOT_FOUND", 404)
        elif scope_kind == "channel":
            ch = self.channels.get(scope_id)
            sp = self.spaces.get(ch["space_id"]) if ch else None
            if (
                ch is None
                or sp is None
                or not self._owned(ch, s)
                or ch["deleted_at"] is not None
                or sp["deleted_at"] is not None
            ):
                raise UiSpacesError("NOT_FOUND", 404)
        elif scope_kind == "thread":
            th = self.threads.get(scope_id)
            ch = self.channels.get(th["channel_id"]) if th else None
            sp = self.spaces.get(th["space_id"]) if th else None
            if (
                th is None
                or ch is None
                or sp is None
                or not self._owned(th, s)
                or ch["deleted_at"] is not None
                or sp["deleted_at"] is not None
            ):
                raise UiSpacesError("NOT_FOUND", 404)
        else:
            raise UiSpacesError("INVALID_SCOPE_KIND", 422)

    def list_chats(self, s: Scope, *, q: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
        ql = q.lower() if q else None
        rows = [
            sp
            for sp in self.spaces.values()
            if self._owned(sp, s)
            and sp["kind"] == "personal"
            and sp["deleted_at"] is None
            and (include_archived or not sp["archived"])
            and (ql is None or ql in sp["name"].lower() or ql in sp["description"].lower())
        ]
        rows.sort(key=lambda r: (r["pinned"], r["updated_at"], r["created_at"]), reverse=True)
        return [_space_to_chat_dto(r, default_channel_id=self._default_channel_for(r["id"])) for r in rows]

    def create_chat(
        self, s: Scope, *, title: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> dict[str, Any]:
        now = _now_utc()
        chat_id = uuid7()
        ch_id = uuid7()
        sp = {
            "id": chat_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "kind": "personal",
            "name": title,
            "icon": icon,
            "accent": accent,
            "description": description,
            "pinned": pinned,
            "archived": False,
            "revision": 1,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        ch = {
            "id": ch_id,
            "space_id": chat_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "kind": "main",
            "name": "メイン",
            "description": "",
            "origin_channel_id": None,
            "origin_message_id": None,
            "is_default": True,
            "pinned": False,
            "archived": False,
            "revision": 1,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        self.spaces[chat_id] = sp
        self.channels[ch_id] = ch
        return _space_to_chat_dto(sp, default_channel_id=ch_id)

    def update_chat(
        self,
        s: Scope,
        chat_id: str,
        *,
        title: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        sp = self.spaces.get(chat_id)
        if sp is None or not self._owned(sp, s) or sp["kind"] != "personal" or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        if expected_revision is not None and sp["revision"] != expected_revision:
            raise UiSpacesError("REVISION_CONFLICT", 409)
        if title is not None:
            sp["name"] = title
        if icon is not None:
            sp["icon"] = icon
        if accent is not None:
            sp["accent"] = accent
        if description is not None:
            sp["description"] = description
        if pinned is not None:
            sp["pinned"] = pinned
        if archived is not None:
            sp["archived"] = archived
        sp["revision"] += 1
        sp["updated_at"] = _now_utc()
        return _space_to_chat_dto(sp, default_channel_id=self._default_channel_for(chat_id))

    def delete_chat(self, s: Scope, chat_id: str) -> None:
        sp = self.spaces.get(chat_id)
        if sp is None or not self._owned(sp, s) or sp["kind"] != "personal" or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        now = _now_utc()
        sp["deleted_at"] = now
        sp["updated_at"] = now
        sp["revision"] += 1
        for ch in self.channels.values():
            if ch["space_id"] == chat_id and ch["deleted_at"] is None:
                ch["deleted_at"] = now
                ch["updated_at"] = now
                ch["revision"] += 1

    def list_spaces(self, s: Scope, *, q: str | None = None, include_archived: bool = False) -> list[dict[str, Any]]:
        ql = q.lower() if q else None
        rows = [
            sp
            for sp in self.spaces.values()
            if self._owned(sp, s)
            and sp["kind"] == "space"
            and sp["deleted_at"] is None
            and (include_archived or not sp["archived"])
            and (ql is None or ql in sp["name"].lower() or ql in sp["description"].lower())
        ]
        rows.sort(key=lambda r: (r["pinned"], r["updated_at"], r["created_at"]), reverse=True)
        return [
            _space_dto(
                r,
                default_channel_id=self._default_channel_for(r["id"]),
                channel_count=sum(
                    1 for ch in self.channels.values() if ch["space_id"] == r["id"] and ch["deleted_at"] is None
                ),
            )
            for r in rows
        ]

    def create_space(
        self, s: Scope, *, name: str, icon: str | None, accent: str | None, description: str, pinned: bool
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        now = _now_utc()
        space_id = uuid7()
        ch_id = uuid7()
        sp = {
            "id": space_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "kind": "space",
            "name": name,
            "icon": icon,
            "accent": accent,
            "description": description,
            "pinned": pinned,
            "archived": False,
            "revision": 1,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        ch = {
            "id": ch_id,
            "space_id": space_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "kind": "main",
            "name": "メイン",
            "description": "",
            "origin_channel_id": None,
            "origin_message_id": None,
            "is_default": True,
            "pinned": False,
            "archived": False,
            "revision": 1,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        self.spaces[space_id] = sp
        self.channels[ch_id] = ch
        return _space_dto(sp, default_channel_id=ch_id, channel_count=1), _channel_dto(ch)

    def update_space(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str | None,
        icon: str | None,
        accent: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        sp = self.spaces.get(space_id)
        if sp is None or not self._owned(sp, s) or sp["kind"] != "space" or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        if expected_revision is not None and sp["revision"] != expected_revision:
            raise UiSpacesError("REVISION_CONFLICT", 409)
        if name is not None:
            sp["name"] = name
        if icon is not None:
            sp["icon"] = icon
        if accent is not None:
            sp["accent"] = accent
        if description is not None:
            sp["description"] = description
        if pinned is not None:
            sp["pinned"] = pinned
        if archived is not None:
            sp["archived"] = archived
        sp["revision"] += 1
        sp["updated_at"] = _now_utc()
        cnt = sum(1 for ch in self.channels.values() if ch["space_id"] == space_id and ch["deleted_at"] is None)
        return _space_dto(sp, default_channel_id=self._default_channel_for(space_id), channel_count=cnt)

    def delete_space(self, s: Scope, space_id: str) -> None:
        sp = self.spaces.get(space_id)
        if sp is None or not self._owned(sp, s) or sp["kind"] != "space" or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        now = _now_utc()
        sp["deleted_at"] = now
        sp["updated_at"] = now
        sp["revision"] += 1
        for ch in self.channels.values():
            if ch["space_id"] == space_id and ch["deleted_at"] is None:
                ch["deleted_at"] = now
                ch["updated_at"] = now
                ch["revision"] += 1

    def list_channels(self, s: Scope, space_id: str, *, include_archived: bool = False) -> list[dict[str, Any]]:
        sp = self.spaces.get(space_id)
        if sp is None or not self._owned(sp, s) or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        rows = [
            ch
            for ch in self.channels.values()
            if ch["space_id"] == space_id
            and self._owned(ch, s)
            and ch["deleted_at"] is None
            and (include_archived or not ch["archived"])
        ]
        rows.sort(key=lambda r: (not r["is_default"], not r["pinned"], r["created_at"]))
        return [_channel_dto(r) for r in rows]

    def create_channel(
        self,
        s: Scope,
        space_id: str,
        *,
        name: str,
        description: str,
        origin_channel_id: str | None,
        origin_message_id: str | None,
        pinned: bool,
    ) -> dict[str, Any]:
        sp = self.spaces.get(space_id)
        if sp is None or not self._owned(sp, s) or sp["deleted_at"] is not None:
            raise UiSpacesError("NOT_FOUND", 404)
        if sp["kind"] != "space":
            raise UiSpacesError("PERSONAL_CHAT_SINGLE_CHANNEL", 409)
        if origin_channel_id is not None:
            oc = self.channels.get(origin_channel_id)
            if oc is None or not self._owned(oc, s) or oc["deleted_at"] is not None:
                raise UiSpacesError("NOT_FOUND", 404)
        if origin_message_id is not None:
            om = self.messages.get(origin_message_id)
            if om is None or not self._owned(om, s):
                raise UiSpacesError("NOT_FOUND", 404)
        now = _now_utc()
        ch_id = uuid7()
        ch = {
            "id": ch_id,
            "space_id": space_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "kind": "channel",
            "name": name,
            "description": description,
            "origin_channel_id": origin_channel_id,
            "origin_message_id": origin_message_id,
            "is_default": False,
            "pinned": pinned,
            "archived": False,
            "revision": 1,
            "deleted_at": None,
            "created_at": now,
            "updated_at": now,
        }
        self.channels[ch_id] = ch
        return _channel_dto(ch)

    def update_channel(
        self,
        s: Scope,
        channel_id: str,
        *,
        name: str | None,
        description: str | None,
        pinned: bool | None,
        archived: bool | None,
        deleted: bool | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        ch = self.channels.get(channel_id)
        sp = self.spaces.get(ch["space_id"]) if ch else None
        if (
            ch is None
            or sp is None
            or not self._owned(ch, s)
            or ch["deleted_at"] is not None
            or sp["deleted_at"] is not None
        ):
            raise UiSpacesError("NOT_FOUND", 404)
        if (ch["is_default"] or ch["kind"] == "main") and (archived is True or deleted is True):
            raise UiSpacesError("DEFAULT_CHANNEL_PROTECTED", 409)
        if expected_revision is not None and ch["revision"] != expected_revision:
            raise UiSpacesError("REVISION_CONFLICT", 409)
        if name is not None:
            ch["name"] = name
        if description is not None:
            ch["description"] = description
        if pinned is not None:
            ch["pinned"] = pinned
        if archived is not None:
            ch["archived"] = archived
        if deleted is True:
            ch["deleted_at"] = _now_utc()
        ch["revision"] += 1
        ch["updated_at"] = _now_utc()
        return _channel_dto(ch)

    def ensure_channel_scope(self, s: Scope, channel_id: str) -> dict[str, Any]:
        ch = self.channels.get(channel_id)
        sp = self.spaces.get(ch["space_id"]) if ch else None
        if (
            ch is None
            or sp is None
            or not self._owned(ch, s)
            or ch["deleted_at"] is not None
            or sp["deleted_at"] is not None
        ):
            raise UiSpacesError("NOT_FOUND", 404)
        return dict(ch)

    def ensure_thread_scope(self, s: Scope, thread_id: str) -> dict[str, Any]:
        th = self.threads.get(thread_id)
        ch = self.channels.get(th["channel_id"]) if th else None
        sp = self.spaces.get(th["space_id"]) if th else None
        if (
            th is None
            or ch is None
            or sp is None
            or not self._owned(th, s)
            or ch["deleted_at"] is not None
            or sp["deleted_at"] is not None
        ):
            raise UiSpacesError("NOT_FOUND", 404)
        return dict(th)

    def find_message_by_idempotency(self, s: Scope, channel_id: str, idempotency_key: str) -> dict[str, Any] | None:
        for m in self.messages.values():
            if self._owned(m, s) and m["channel_id"] == channel_id and m.get("idempotency_key") == idempotency_key:
                return _message_dto(m)
        return None

    def list_channel_messages(self, s: Scope, channel_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        self.ensure_channel_scope(s, channel_id)
        bounded = max(1, min(limit, 500))
        rows = [
            m
            for m in self.messages.values()
            if self._owned(m, s) and m["channel_id"] == channel_id and m["thread_id"] is None
        ]
        rows.sort(key=lambda r: (r["created_at"], r["id"]))
        return [_message_dto(r) for r in rows[:bounded]]

    def create_message(
        self,
        s: Scope,
        *,
        channel_id: str,
        thread_id: str | None,
        role: str,
        content: str,
        artifact_ids: list[str],
        ui_surface: dict[str, Any] | None,
        idempotency_key: str | None,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        ch = self.ensure_channel_scope(s, channel_id)
        if thread_id is not None:
            th = self.ensure_thread_scope(s, thread_id)
            if th["channel_id"] != channel_id:
                raise UiSpacesError("NOT_FOUND", 404)
        if idempotency_key is not None:
            for existing in self.messages.values():
                if (
                    existing["tenant_id"] == s.tenant_id
                    and existing["owner_user_id"] == s.user_id
                    and existing["channel_id"] == channel_id
                    and existing.get("idempotency_key") == idempotency_key
                ):
                    if existing["content"] != content or existing["thread_id"] != thread_id or existing["role"] != role:
                        raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409)
                    return _message_dto(existing), True
        now = _now_utc()
        msg_id = uuid7()
        row = {
            "id": msg_id,
            "space_id": ch["space_id"],
            "channel_id": channel_id,
            "thread_id": thread_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "role": role,
            "content": content,
            "task_id": task_id,
            "run_id": run_id,
            "artifact_ids_json": list(artifact_ids),
            "ui_surface_json": ui_surface,
            "proposal_id": None,
            "idempotency_key": idempotency_key,
            "created_at": now,
        }
        self.messages[msg_id] = row
        self.spaces[ch["space_id"]]["updated_at"] = now
        self.channels[channel_id]["updated_at"] = now
        return _message_dto(row), False

    def list_threads(self, s: Scope, channel_id: str) -> list[dict[str, Any]]:
        self.ensure_channel_scope(s, channel_id)
        rows = [th for th in self.threads.values() if self._owned(th, s) and th["channel_id"] == channel_id]
        rows.sort(key=lambda r: (r["created_at"], r["id"]))
        return [_thread_dto(r) for r in rows]

    def create_thread(self, s: Scope, channel_id: str, *, title: str, origin_message_id: str | None) -> dict[str, Any]:
        ch = self.ensure_channel_scope(s, channel_id)
        if origin_message_id is not None:
            om = self.messages.get(origin_message_id)
            if om is None or not self._owned(om, s) or om["channel_id"] != channel_id:
                raise UiSpacesError("NOT_FOUND", 404)
        now = _now_utc()
        tid = uuid7()
        th = {
            "id": tid,
            "space_id": ch["space_id"],
            "channel_id": channel_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "origin_message_id": origin_message_id,
            "title": title,
            "revision": 1,
            "created_at": now,
            "updated_at": now,
        }
        self.threads[tid] = th
        return _thread_dto(th)

    def list_thread_messages(self, s: Scope, thread_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        self.ensure_thread_scope(s, thread_id)
        bounded = max(1, min(limit, 500))
        rows = [m for m in self.messages.values() if self._owned(m, s) and m["thread_id"] == thread_id]
        rows.sort(key=lambda r: (r["created_at"], r["id"]))
        return [_message_dto(r) for r in rows[:bounded]]

    def list_notes(
        self, s: Scope, *, scope_kind: str | None, scope_id: str | None, q: str | None = None
    ) -> list[dict[str, Any]]:
        if scope_kind is not None and scope_id is not None:
            self._verify_scope_target(s, scope_kind, scope_id)
        ql = q.lower() if q else None
        rows = [
            n
            for n in self.notes.values()
            if self._owned(n, s)
            and (scope_kind is None or (n["scope_kind"] == scope_kind and n["scope_id"] == scope_id))
            and (ql is None or ql in n["title"].lower() or ql in n["body"].lower())
        ]
        rows.sort(key=lambda r: (r["updated_at"], r["created_at"]), reverse=True)
        return [_note_dto(r) for r in rows]

    def create_note(
        self,
        s: Scope,
        *,
        scope_kind: str,
        scope_id: str,
        source_message_id: str | None,
        title: str,
        body: str,
        share_scope: str,
    ) -> dict[str, Any]:
        self._verify_scope_target(s, scope_kind, scope_id)
        if source_message_id is not None:
            om = self.messages.get(source_message_id)
            if om is None or not self._owned(om, s):
                raise UiSpacesError("NOT_FOUND", 404)
        now = _now_utc()
        nid = uuid7()
        note = {
            "id": nid,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "scope_kind": scope_kind,
            "scope_id": scope_id,
            "source_message_id": source_message_id,
            "title": title,
            "body": body,
            "share_scope": share_scope,
            "revision": 1,
            "created_at": now,
            "updated_at": now,
        }
        self.notes[nid] = note
        return _note_dto(note)

    def update_note(
        self,
        s: Scope,
        note_id: str,
        *,
        title: str | None,
        body: str | None,
        share_scope: str | None,
        expected_revision: int | None,
    ) -> dict[str, Any]:
        n = self.notes.get(note_id)
        if n is None or not self._owned(n, s):
            raise UiSpacesError("NOT_FOUND", 404)
        if expected_revision is not None and n["revision"] != expected_revision:
            raise UiSpacesError("REVISION_CONFLICT", 409)
        if title is not None:
            n["title"] = title
        if body is not None:
            n["body"] = body
        if share_scope is not None:
            n["share_scope"] = share_scope
        n["revision"] += 1
        n["updated_at"] = _now_utc()
        return _note_dto(n)

    def delete_note(self, s: Scope, note_id: str) -> None:
        n = self.notes.get(note_id)
        if n is None or not self._owned(n, s):
            raise UiSpacesError("NOT_FOUND", 404)
        del self.notes[note_id]

    def create_proposal(
        self,
        s: Scope,
        channel_id: str,
        *,
        idempotency_key: str,
        title: str,
        payload: dict[str, Any],
        message_ids: list[str],
    ) -> tuple[dict[str, Any], bool]:
        self.ensure_channel_scope(s, channel_id)
        for mid in message_ids:
            om = self.messages.get(mid)
            if om is None or not self._owned(om, s) or om["channel_id"] != channel_id:
                raise UiSpacesError("NOT_FOUND", 404)
        for existing in self.proposals.values():
            if (
                existing["tenant_id"] == s.tenant_id
                and existing["owner_user_id"] == s.user_id
                and existing["idempotency_key"] == idempotency_key
            ):
                if (
                    existing["source_channel_id"] != channel_id
                    or existing["title"] != title
                    or dict(existing.get("payload_json") or {}) != payload
                ):
                    raise UiSpacesError("IDEMPOTENCY_KEY_REUSED", 409)
                return _proposal_dto(existing), True
        pid = uuid7()
        row = {
            "id": pid,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "source_channel_id": channel_id,
            "idempotency_key": idempotency_key,
            "title": title,
            "payload_json": payload,
            "status": "pending",
            "created_space_id": None,
            "created_at": _now_utc(),
            "resolved_at": None,
        }
        self.proposals[pid] = row
        return _proposal_dto(row), False

    def accept_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]:
        prop = self.proposals.get(proposal_id)
        if prop is None or not self._owned(prop, s):
            raise UiSpacesError("NOT_FOUND", 404)
        if prop["status"] == "dismissed":
            raise UiSpacesError("PROPOSAL_ALREADY_DISMISSED", 409)
        if prop["status"] == "accepted" and prop.get("created_space_id"):
            sp_id = str(prop["created_space_id"])
            sp = self.spaces.get(sp_id)
            def_ch = self._default_channel_for(sp_id)
            return {
                "proposal": _proposal_dto(prop),
                "createdSpaceId": sp_id,
                "defaultChannelId": def_ch,
                "space": _space_dto(sp, default_channel_id=def_ch) if sp else None,
                "idempotentReplay": True,
            }
        payload = dict(prop.get("payload_json") or {})
        space_dto, ch_dto = self.create_space(
            s,
            name=str(prop["title"])[:_MAX_NAME_LEN],
            icon=payload.get("icon"),
            accent=payload.get("accent"),
            description=str(payload.get("description") or "")[:_MAX_DESC_LEN],
            pinned=False,
        )
        sp_id = str(space_dto["id"])
        ch_id = str(ch_dto["id"])
        self.channels[ch_id]["origin_channel_id"] = prop["source_channel_id"]
        raw_msg_ids = payload.get("messageIds") or []
        src_msgs = [
            self.messages[mid]
            for mid in raw_msg_ids
            if isinstance(mid, str) and mid in self.messages and self._owned(self.messages[mid], s)
        ]
        src_msgs.sort(key=lambda r: (r["created_at"], r["id"]))
        now = _now_utc()
        for src in src_msgs:
            # Copy ONLY message content & safe UI refs; NEVER copy task_id/run_id/approvals/effects.
            cid = uuid7()
            self.messages[cid] = {
                "id": cid,
                "space_id": sp_id,
                "channel_id": ch_id,
                "thread_id": None,
                "tenant_id": s.tenant_id,
                "owner_user_id": s.user_id,
                "workspace_id": s.workspace_id,
                "role": src["role"],
                "content": src["content"],
                "task_id": None,
                "run_id": None,
                "artifact_ids_json": list(src.get("artifact_ids_json") or []),
                "ui_surface_json": src.get("ui_surface_json"),
                "proposal_id": proposal_id,
                "idempotency_key": None,
                "created_at": now,
            }
        prop["status"] = "accepted"
        prop["created_space_id"] = sp_id
        prop["resolved_at"] = now
        return {
            "proposal": _proposal_dto(prop),
            "createdSpaceId": sp_id,
            "defaultChannelId": ch_id,
            "space": space_dto,
            "idempotentReplay": False,
        }

    def dismiss_proposal(self, s: Scope, proposal_id: str) -> dict[str, Any]:
        prop = self.proposals.get(proposal_id)
        if prop is None or not self._owned(prop, s):
            raise UiSpacesError("NOT_FOUND", 404)
        if prop["status"] == "accepted":
            raise UiSpacesError("PROPOSAL_ALREADY_ACCEPTED", 409)
        if prop["status"] == "dismissed":
            return _proposal_dto(prop)
        prop["status"] = "dismissed"
        prop["resolved_at"] = _now_utc()
        return _proposal_dto(prop)

    def list_activity(self, s: Scope, *, filter_kind: str = "all", limit: int = 100) -> dict[str, Any]:
        bounded = max(1, min(limit, 200))
        eval_now = _now_utc()
        origin_by_task: dict[str, dict[str, str | None]] = {}
        msgs = sorted(
            [m for m in self.messages.values() if self._owned(m, s) and m.get("task_id")],
            key=lambda m: m["created_at"],
            reverse=True,
        )
        for m in msgs:
            tid = str(m["task_id"])
            if tid not in origin_by_task:
                sp = self.spaces.get(m["space_id"])
                ch = self.channels.get(m["channel_id"])
                if sp is None or ch is None or sp["deleted_at"] is not None or ch["deleted_at"] is not None:
                    continue
                origin_by_task[tid] = _origin_from_space_kind(
                    str(sp["kind"]),
                    str(m["space_id"]),
                    str(m["channel_id"]),
                    str(m["thread_id"]) if m.get("thread_id") else None,
                )
        unknown_tasks: dict[str, int] = {}
        for ti in self.tool_intents:
            if ti.get("tenant_id") == s.tenant_id and ti.get("status_code") in ("UNKNOWN", "SENDING"):
                tid = str(ti["task_id"])
                unknown_tasks[tid] = unknown_tasks.get(tid, 0) + 1
        task_rows = [t for t in self.tasks if self._owned(t, s)]
        task_by_id = {str(t["id"]): t for t in task_rows}
        approval_rows = []
        for a in self.approval_records:
            if a.get("tenant_id") == s.tenant_id and a.get("owner_user_id") == s.user_id:
                t = task_by_id.get(str(a["task_id"]))
                if t is not None:
                    approval_rows.append({**a, "task_goal_revision": t.get("goal_revision", 1)})
        watch_rows = [w for w in self.watches if self._owned(w, s)]
        return _project_activity_items(
            s=s,
            filter_kind=filter_kind,
            eval_now=eval_now,
            task_rows=task_rows,
            approval_rows=approval_rows,
            watch_rows=watch_rows,
            origin_by_task=origin_by_task,
            unknown_tasks=unknown_tasks,
            limit=bounded,
        )

    def list_artifacts(
        self, s: Scope, *, scope_kind: str | None = None, scope_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        if scope_kind is not None and scope_id is not None:
            self._verify_scope_target(s, scope_kind, scope_id)
        linked_aids: set[str] = set()
        linked_tids: set[str] = set()
        origin_by_aid: dict[str, dict[str, Any]] = {}
        origin_by_tid: dict[str, dict[str, Any]] = {}
        for m in self.messages.values():
            if not self._owned(m, s):
                continue
            sp = self.spaces.get(m["space_id"])
            if sp is None or sp["deleted_at"] is not None:
                continue
            if scope_kind is not None:
                target_val = {
                    "personal_chat": m["space_id"],
                    "space": m["space_id"],
                    "channel": m["channel_id"],
                    "thread": m.get("thread_id"),
                }[scope_kind]
                if target_val != scope_id:
                    continue
            origin = {
                **_origin_from_space_kind(
                    str(sp["kind"]),
                    str(m["space_id"]),
                    str(m["channel_id"]),
                    str(m["thread_id"]) if m.get("thread_id") else None,
                ),
                "messageId": str(m["id"]),
            }
            if m.get("task_id"):
                tid = str(m["task_id"])
                linked_tids.add(tid)
                origin_by_tid.setdefault(tid, origin)
            for aid in m.get("artifact_ids_json") or []:
                linked_aids.add(str(aid))
                origin_by_aid.setdefault(str(aid), origin)
        if scope_kind is not None and not linked_aids and not linked_tids:
            return []
        items: list[dict[str, Any]] = []
        for art in self.artifacts:
            if not self._owned(art, s):
                continue
            aid = str(art["id"])
            task_id_val = str(art["task_id"]) if art.get("task_id") else None
            if (
                scope_kind is not None
                and aid not in linked_aids
                and (task_id_val is None or task_id_val not in linked_tids)
            ):
                continue
            origin = (
                origin_by_aid.get(aid)
                or (origin_by_tid.get(task_id_val) if task_id_val else None)
                or {
                    "spaceId": None,
                    "channelId": None,
                    "chatId": None,
                    "threadId": None,
                    "messageId": None,
                }
            )
            items.append(
                {
                    "id": aid,
                    "artifactKind": str(art.get("artifact_kind", "generated")),
                    "title": str(art.get("title") or art.get("file_name") or aid),
                    "format": str(art.get("format") or "bin"),
                    "mimeType": str(art.get("mime_type") or "application/octet-stream"),
                    "byteLength": int(art.get("byte_length") or 0),
                    "status": str(art.get("status") or "verified"),
                    "taskId": task_id_val,
                    "runId": str(art["run_id"]) if art.get("run_id") else None,
                    "createdAt": _iso(art["created_at"]),
                    "expiresAt": _iso_opt(art.get("expires_at")),
                    **origin,
                }
            )
        items.sort(key=lambda x: str(x["createdAt"]), reverse=True)
        return items[:bounded]


def build_ui_spaces_router(
    get_db: Callable[[], Database],
    scope_dep: Callable[..., Any],
    *,
    store: UiSpacesStore | None = None,
    model_catalog_provider: Any = None,
    task_dispatcher: Callable[..., dict[str, str]] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v1/ui", tags=["ui-spaces"])
    S = Annotated[Scope, Depends(scope_dep)]  # type: ignore[valid-type]

    def _store() -> UiSpacesStore:
        if store is not None:
            return store
        return PostgresUiSpacesStore(get_db())

    def _run_store(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None

    async def _dispatch_message_task(
        s: Scope,
        *,
        channel_id: str,
        content: str,
        profile: str,
        selected_model: str | None,
        idempotency_key: str | None,
    ) -> tuple[str | None, str | None, dict[str, str] | None]:
        task_idem = f"ui-msg:{s.user_id}:{channel_id}:{idempotency_key}" if idempotency_key else None
        try:
            if task_dispatcher is not None:
                res = await asyncio.to_thread(
                    task_dispatcher,
                    s,
                    content,
                    profile=profile,
                    model=selected_model,
                    idempotency_key=task_idem,
                )
            else:
                res = await asyncio.to_thread(
                    commands.submit_task,
                    get_db(),
                    s,
                    content,
                    profile=profile,
                    model=selected_model,
                    idempotency_key=task_idem,
                )
            return str(res["taskId"]), str(res["runId"]) if res.get("runId") else None, None
        except CommandError as exc:
            return None, None, {"code": exc.code, "message": exc.detail or exc.code}
        except Exception as exc:
            return None, None, {"code": "TASK_DISPATCH_UNAVAILABLE", "message": type(exc).__name__}

    async def _handle_post_message(
        *,
        s: Scope,
        channel_id: str,
        thread_id: str | None,
        body: dict[str, Any],
        header_idem_key: str | None,
    ) -> dict[str, Any]:
        raw_idem = body.get("idempotencyKey") if body.get("idempotencyKey") is not None else header_idem_key
        idem_key = _optional_str(raw_idem, field_name="idempotencyKey", max_len=_MAX_IDEM_LEN, allow_empty=False)

        role = str(body.get("role") or "user").strip().lower()
        if role not in ("user", "assistant", "system"):
            raise HTTPException(422, detail={"error": "INVALID_ROLE"})

        raw_content = body.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content.strip()
        else:
            raise HTTPException(422, detail={"error": "INVALID_CONTENT"})
        if len(content) > _MAX_MSG_CONTENT_LEN:
            raise HTTPException(422, detail={"error": "CONTENT_TOO_LONG"})

        raw_surface = body.get("uiSurface")
        validated_surface: dict[str, Any] | None = None
        if raw_surface is not None:
            if not isinstance(raw_surface, dict):
                raise HTTPException(422, detail={"error": "INVALID_UI_SURFACE"})
            v_res = validate_surface(raw_surface)
            if not v_res.valid or v_res.value is None:
                raise HTTPException(
                    422,
                    detail={
                        "error": "INVALID_UI_SURFACE",
                        "rejectCode": str(v_res.reject_code),
                        "message": v_res.message or "invalid uiSurface",
                    },
                )
            validated_surface = v_res.value

        if not content and validated_surface is None:
            raise HTTPException(422, detail={"error": "CONTENT_REQUIRED"})

        try:
            artifact_ids = _parse_uuid_list(body.get("artifactIds"), field_name="artifactIds")
            dispatch_task = _strict_bool(body, "dispatchTask", default=False)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None

        profile = str(body.get("profile") or "default").strip().lower()
        if not profile or len(profile) > 64:
            raise HTTPException(422, detail={"error": "INVALID_PROFILE"})

        raw_model = body.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            raise HTTPException(422, detail={"error": "INVALID_MODEL"})

        st = _store()
        await asyncio.to_thread(_run_store, lambda: st.ensure_channel_scope(s, channel_id))
        if thread_id is not None:
            await asyncio.to_thread(_run_store, lambda: st.ensure_thread_scope(s, thread_id))

        if idem_key is not None:
            existing = await asyncio.to_thread(
                _run_store, lambda: st.find_message_by_idempotency(s, channel_id, idem_key)
            )
            if existing is not None:
                if existing["content"] != content or existing["threadId"] != thread_id or existing["role"] != role:
                    raise HTTPException(409, detail={"error": "IDEMPOTENCY_KEY_REUSED"})
                return {"schemaVersion": "1.0", "message": existing, "replayed": True, "taskDispatchError": None}

        selected_model: str | None = None
        if raw_model is not None:
            selected_model = await validate_requested_model(raw_model, s.tenant_id, provider=model_catalog_provider)

        task_id: str | None = None
        run_id: str | None = None
        dispatch_error: dict[str, str] | None = None
        if dispatch_task:
            if not content:
                raise HTTPException(422, detail={"error": "CONTENT_REQUIRED_FOR_DISPATCH"})
            if len(content) > 20000:
                raise HTTPException(422, detail={"error": "CONTENT_TOO_LONG_FOR_DISPATCH"})
            task_id, run_id, dispatch_error = await _dispatch_message_task(
                s,
                channel_id=channel_id,
                content=content,
                profile=profile,
                selected_model=selected_model,
                idempotency_key=idem_key,
            )

        msg_dto, replayed = await asyncio.to_thread(
            _run_store,
            lambda: st.create_message(
                s,
                channel_id=channel_id,
                thread_id=thread_id,
                role=role,
                content=content,
                artifact_ids=artifact_ids,
                ui_surface=validated_surface,
                idempotency_key=idem_key,
                task_id=task_id,
                run_id=run_id,
            ),
        )
        return {
            "schemaVersion": "1.0",
            "message": msg_dto,
            "replayed": replayed,
            "taskDispatchError": dispatch_error if not replayed else None,
        }

    # ------------------------------------------------------------------ Personal Chats
    @router.get("/chats")
    async def list_chats(s: S, q: str | None = None, includeArchived: bool = False) -> dict[str, Any]:
        search_q = q.strip() if isinstance(q, str) and q.strip() else None
        items = await asyncio.to_thread(
            _run_store, lambda: _store().list_chats(s, q=search_q, include_archived=includeArchived)
        )
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/chats", status_code=201)
    async def create_chat(request: Request, s: S) -> dict[str, Any]:
        body = await _parse_json_dict(request, allow_empty=True)
        try:
            raw_title = body.get("title") if "title" in body else body.get("name")
            title = _require_str(
                raw_title if raw_title is not None else "新しいチャット", field_name="title", max_len=_MAX_NAME_LEN
            )
            icon = _optional_str(body.get("icon"), field_name="icon", max_len=32)
            accent = _optional_str(body.get("accent"), field_name="accent", max_len=64)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN) or ""
            pinned = _strict_bool(body, "pinned", default=False)
            _assert_safe_user_text(title, field_name="title")
            _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        chat = await asyncio.to_thread(
            _run_store,
            lambda: _store().create_chat(s, title=title, icon=icon, accent=accent, description=desc, pinned=pinned),
        )
        return {"schemaVersion": "1.0", "chat": chat}

    @router.patch("/chats/{chat_id}")
    async def update_chat(chat_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            cid = _parse_uuid(chat_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            raw_title = body.get("title") if "title" in body else body.get("name")
            title = _optional_str(raw_title, field_name="title", max_len=_MAX_NAME_LEN, allow_empty=False)
            icon = _optional_str(body.get("icon"), field_name="icon", max_len=32)
            accent = _optional_str(body.get("accent"), field_name="accent", max_len=64)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN)
            pinned = _optional_bool(body, "pinned")
            archived = _optional_bool(body, "archived")
            expected_rev = _optional_revision(body)
            if title is not None:
                _assert_safe_user_text(title, field_name="title")
            if desc is not None:
                _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        chat = await asyncio.to_thread(
            _run_store,
            lambda: _store().update_chat(
                s,
                cid,
                title=title,
                icon=icon,
                accent=accent,
                description=desc,
                pinned=pinned,
                archived=archived,
                expected_revision=expected_rev,
            ),
        )
        return {"schemaVersion": "1.0", "chat": chat}

    @router.delete("/chats/{chat_id}")
    async def delete_chat(chat_id: str, s: S) -> dict[str, Any]:
        try:
            cid = _parse_uuid(chat_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        await asyncio.to_thread(_run_store, lambda: _store().delete_chat(s, cid))
        return {"schemaVersion": "1.0", "deleted": True, "chatId": cid}

    # ------------------------------------------------------------------ Spaces & Channels
    @router.get("/spaces")
    async def list_spaces(s: S, q: str | None = None, includeArchived: bool = False) -> dict[str, Any]:
        search_q = q.strip() if isinstance(q, str) and q.strip() else None
        items = await asyncio.to_thread(
            _run_store, lambda: _store().list_spaces(s, q=search_q, include_archived=includeArchived)
        )
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/spaces", status_code=201)
    async def create_space(request: Request, s: S) -> dict[str, Any]:
        body = await _parse_json_dict(request)
        try:
            name = _require_str(body.get("name"), field_name="name", max_len=_MAX_NAME_LEN)
            icon = _optional_str(body.get("icon"), field_name="icon", max_len=32)
            accent = _optional_str(body.get("accent"), field_name="accent", max_len=64)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN) or ""
            pinned = _strict_bool(body, "pinned", default=False)
            _assert_safe_user_text(name, field_name="name")
            _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        space, default_channel = await asyncio.to_thread(
            _run_store,
            lambda: _store().create_space(s, name=name, icon=icon, accent=accent, description=desc, pinned=pinned),
        )
        return {"schemaVersion": "1.0", "space": space, "defaultChannel": default_channel}

    @router.patch("/spaces/{space_id}")
    async def update_space(space_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            sid = _parse_uuid(space_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            name = _optional_str(body.get("name"), field_name="name", max_len=_MAX_NAME_LEN, allow_empty=False)
            icon = _optional_str(body.get("icon"), field_name="icon", max_len=32)
            accent = _optional_str(body.get("accent"), field_name="accent", max_len=64)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN)
            pinned = _optional_bool(body, "pinned")
            archived = _optional_bool(body, "archived")
            expected_rev = _optional_revision(body)
            if name is not None:
                _assert_safe_user_text(name, field_name="name")
            if desc is not None:
                _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        space = await asyncio.to_thread(
            _run_store,
            lambda: _store().update_space(
                s,
                sid,
                name=name,
                icon=icon,
                accent=accent,
                description=desc,
                pinned=pinned,
                archived=archived,
                expected_revision=expected_rev,
            ),
        )
        return {"schemaVersion": "1.0", "space": space}

    @router.delete("/spaces/{space_id}")
    async def delete_space(space_id: str, s: S) -> dict[str, Any]:
        try:
            sid = _parse_uuid(space_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        await asyncio.to_thread(_run_store, lambda: _store().delete_space(s, sid))
        return {"schemaVersion": "1.0", "deleted": True, "spaceId": sid}

    @router.get("/spaces/{space_id}/channels")
    async def list_channels(space_id: str, s: S, includeArchived: bool = False) -> dict[str, Any]:
        try:
            sid = _parse_uuid(space_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        items = await asyncio.to_thread(
            _run_store, lambda: _store().list_channels(s, sid, include_archived=includeArchived)
        )
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/spaces/{space_id}/channels", status_code=201)
    async def create_channel(space_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            sid = _parse_uuid(space_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            name = _require_str(body.get("name"), field_name="name", max_len=_MAX_NAME_LEN)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN) or ""
            origin_ch = _parse_optional_uuid(body.get("originChannelId"), field_name="originChannelId")
            origin_msg = _parse_optional_uuid(body.get("originMessageId"), field_name="originMessageId")
            pinned = _strict_bool(body, "pinned", default=False)
            _assert_safe_user_text(name, field_name="name")
            _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        ch = await asyncio.to_thread(
            _run_store,
            lambda: _store().create_channel(
                s,
                sid,
                name=name,
                description=desc,
                origin_channel_id=origin_ch,
                origin_message_id=origin_msg,
                pinned=pinned,
            ),
        )
        return {"schemaVersion": "1.0", "channel": ch}

    @router.patch("/channels/{channel_id}")
    async def update_channel(channel_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            name = _optional_str(body.get("name"), field_name="name", max_len=_MAX_NAME_LEN, allow_empty=False)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN)
            pinned = _optional_bool(body, "pinned")
            archived = _optional_bool(body, "archived")
            deleted = _optional_bool(body, "deleted")
            expected_rev = _optional_revision(body)
            if name is not None:
                _assert_safe_user_text(name, field_name="name")
            if desc is not None:
                _assert_safe_user_text(desc, field_name="description")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        ch = await asyncio.to_thread(
            _run_store,
            lambda: _store().update_channel(
                s,
                chid,
                name=name,
                description=desc,
                pinned=pinned,
                archived=archived,
                deleted=deleted,
                expected_revision=expected_rev,
            ),
        )
        return {"schemaVersion": "1.0", "channel": ch}

    @router.delete("/channels/{channel_id}")
    async def delete_channel(channel_id: str, s: S) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        await asyncio.to_thread(
            _run_store,
            lambda: _store().update_channel(
                s, chid, name=None, description=None, pinned=None, archived=None, deleted=True, expected_revision=None
            ),
        )
        return {"schemaVersion": "1.0", "deleted": True, "channelId": chid}

    # ------------------------------------------------------------------ Messages & Threads
    @router.get("/channels/{channel_id}/messages")
    async def list_channel_messages(channel_id: str, s: S, limit: int = 100) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        items = await asyncio.to_thread(_run_store, lambda: _store().list_channel_messages(s, chid, limit=limit))
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/channels/{channel_id}/messages", status_code=201)
    async def post_channel_message(
        channel_id: str,
        request: Request,
        s: S,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        body = await _parse_json_dict(request, max_bytes=_MAX_MSG_BODY_BYTES)
        return await _handle_post_message(
            s=s, channel_id=chid, thread_id=None, body=body, header_idem_key=idempotency_key
        )

    @router.get("/channels/{channel_id}/threads")
    async def list_threads(channel_id: str, s: S) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        items = await asyncio.to_thread(_run_store, lambda: _store().list_threads(s, chid))
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/channels/{channel_id}/threads", status_code=201)
    async def create_thread(channel_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            title = _require_str(body.get("title"), field_name="title", max_len=_MAX_TITLE_LEN)
            origin_msg = _parse_optional_uuid(body.get("originMessageId"), field_name="originMessageId")
            _assert_safe_user_text(title, field_name="title")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        th = await asyncio.to_thread(
            _run_store, lambda: _store().create_thread(s, chid, title=title, origin_message_id=origin_msg)
        )
        return {"schemaVersion": "1.0", "thread": th}

    @router.get("/threads/{thread_id}/messages")
    async def list_thread_messages(thread_id: str, s: S, limit: int = 100) -> dict[str, Any]:
        try:
            thid = _parse_uuid(thread_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        items = await asyncio.to_thread(_run_store, lambda: _store().list_thread_messages(s, thid, limit=limit))
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/threads/{thread_id}/messages", status_code=201)
    async def post_thread_message(
        thread_id: str,
        request: Request,
        s: S,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        try:
            thid = _parse_uuid(thread_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        th = await asyncio.to_thread(_run_store, lambda: _store().ensure_thread_scope(s, thid))
        body = await _parse_json_dict(request, max_bytes=_MAX_MSG_BODY_BYTES)
        return await _handle_post_message(
            s=s, channel_id=str(th["channel_id"]), thread_id=thid, body=body, header_idem_key=idempotency_key
        )

    # ------------------------------------------------------------------ Notes
    @router.get("/notes")
    async def list_notes(
        s: S,
        scopeKind: str | None = None,
        scopeId: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        if (scopeKind is None) != (scopeId is None):
            raise HTTPException(422, detail={"error": "SCOPE_KIND_AND_ID_REQUIRED_TOGETHER"})
        sk: str | None = None
        sid: str | None = None
        if scopeKind is not None and scopeId is not None:
            sk = scopeKind.strip()
            if sk not in ("personal_chat", "space", "channel", "thread"):
                raise HTTPException(422, detail={"error": "INVALID_SCOPE_KIND"})
            try:
                sid = _parse_uuid(scopeId, field_name="scopeId")
            except UiSpacesError as exc:
                raise _to_http_exception(exc) from None
        search_q = q.strip() if isinstance(q, str) and q.strip() else None
        items = await asyncio.to_thread(
            _run_store, lambda: _store().list_notes(s, scope_kind=sk, scope_id=sid, q=search_q)
        )
        return {"schemaVersion": "1.0", "items": items}

    @router.post("/notes", status_code=201)
    async def create_note(request: Request, s: S) -> dict[str, Any]:
        body = await _parse_json_dict(request)
        try:
            scope_kind = str(body.get("scopeKind") or "").strip()
            if scope_kind not in ("personal_chat", "space", "channel", "thread"):
                raise UiSpacesError("INVALID_SCOPE_KIND", 422)
            scope_id = _parse_uuid(body.get("scopeId"), field_name="scopeId")
            source_msg = _parse_optional_uuid(body.get("sourceMessageId"), field_name="sourceMessageId")
            title = _require_str(body.get("title"), field_name="title", max_len=_MAX_TITLE_LEN)
            note_body = _optional_str(body.get("body"), field_name="body", max_len=_MAX_NOTE_BODY_LEN)
            if note_body is None:
                raise UiSpacesError("INVALID_BODY", 422)
            share_scope = str(body.get("shareScope") or "private").strip()
            if share_scope not in ("private", "space", "channel"):
                raise UiSpacesError("INVALID_SHARE_SCOPE", 422)
            _assert_safe_user_text(title, field_name="title")
            _assert_safe_user_text(note_body, field_name="body")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        note = await asyncio.to_thread(
            _run_store,
            lambda: _store().create_note(
                s,
                scope_kind=scope_kind,
                scope_id=scope_id,
                source_message_id=source_msg,
                title=title,
                body=note_body,
                share_scope=share_scope,
            ),
        )
        return {"schemaVersion": "1.0", "note": note}

    @router.patch("/notes/{note_id}")
    async def update_note(note_id: str, request: Request, s: S) -> dict[str, Any]:
        try:
            nid = _parse_uuid(note_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            title = _optional_str(body.get("title"), field_name="title", max_len=_MAX_TITLE_LEN, allow_empty=False)
            note_body = _optional_str(body.get("body"), field_name="body", max_len=_MAX_NOTE_BODY_LEN)
            share_scope: str | None = None
            if "shareScope" in body and body["shareScope"] is not None:
                share_scope = str(body["shareScope"]).strip()
                if share_scope not in ("private", "space", "channel"):
                    raise UiSpacesError("INVALID_SHARE_SCOPE", 422)
            expected_rev = _optional_revision(body)
            if title is not None:
                _assert_safe_user_text(title, field_name="title")
            if note_body is not None:
                _assert_safe_user_text(note_body, field_name="body")
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        note = await asyncio.to_thread(
            _run_store,
            lambda: _store().update_note(
                s, nid, title=title, body=note_body, share_scope=share_scope, expected_revision=expected_rev
            ),
        )
        return {"schemaVersion": "1.0", "note": note}

    @router.delete("/notes/{note_id}")
    async def delete_note(note_id: str, s: S) -> dict[str, Any]:
        try:
            nid = _parse_uuid(note_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        await asyncio.to_thread(_run_store, lambda: _store().delete_note(s, nid))
        return {"schemaVersion": "1.0", "deleted": True, "noteId": nid}

    # ------------------------------------------------------------------ Space Proposals
    @router.post("/channels/{channel_id}/proposals", status_code=201)
    async def create_proposal(
        channel_id: str,
        request: Request,
        s: S,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> dict[str, Any]:
        try:
            chid = _parse_uuid(channel_id, not_found_on_path=True)
            body = await _parse_json_dict(request)
            raw_idem = body.get("idempotencyKey") if body.get("idempotencyKey") is not None else idempotency_key
            idem_key = (
                _optional_str(raw_idem, field_name="idempotencyKey", max_len=_MAX_IDEM_LEN, allow_empty=False)
                or f"prop:{uuid7()}"
            )
            title = _require_str(body.get("title"), field_name="title", max_len=_MAX_TITLE_LEN)
            desc = _optional_str(body.get("description"), field_name="description", max_len=_MAX_DESC_LEN) or ""
            icon = _optional_str(body.get("icon"), field_name="icon", max_len=32)
            accent = _optional_str(body.get("accent"), field_name="accent", max_len=64)
            msg_ids = _parse_uuid_list(body.get("messageIds"), field_name="messageIds")
            _assert_safe_user_text(title, field_name="title")
            _assert_safe_user_text(desc, field_name="description")
            payload = _sanitize_proposal_payload(
                body.get("payload"), title=title, description=desc, icon=icon, accent=accent, message_ids=msg_ids
            )
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        prop, replayed = await asyncio.to_thread(
            _run_store,
            lambda: _store().create_proposal(
                s, chid, idempotency_key=idem_key, title=title, payload=payload, message_ids=msg_ids
            ),
        )
        return {"schemaVersion": "1.0", "proposal": prop, "replayed": replayed}

    @router.post("/proposals/{proposal_id}/accept")
    async def accept_proposal(proposal_id: str, s: S) -> dict[str, Any]:
        try:
            pid = _parse_uuid(proposal_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        res = await asyncio.to_thread(_run_store, lambda: _store().accept_proposal(s, pid))
        return {"schemaVersion": "1.0", **res}

    @router.post("/proposals/{proposal_id}/dismiss")
    async def dismiss_proposal(proposal_id: str, s: S) -> dict[str, Any]:
        try:
            pid = _parse_uuid(proposal_id, not_found_on_path=True)
        except UiSpacesError as exc:
            raise _to_http_exception(exc) from None
        prop = await asyncio.to_thread(_run_store, lambda: _store().dismiss_proposal(s, pid))
        return {"schemaVersion": "1.0", "proposal": prop}

    # ------------------------------------------------------------------ Activity & Artifacts
    @router.get("/activity")
    async def get_activity(s: S, filter: str = "all", limit: int = 100) -> dict[str, Any]:
        flt = filter.strip().lower()
        if flt not in ("all", "running", "watch", "approval", "completed"):
            raise HTTPException(422, detail={"error": "INVALID_ACTIVITY_FILTER"})
        return await asyncio.to_thread(_run_store, lambda: _store().list_activity(s, filter_kind=flt, limit=limit))

    @router.get("/artifacts")
    async def get_artifacts(
        s: S,
        scopeKind: str | None = None,
        scopeId: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        if (scopeKind is None) != (scopeId is None):
            raise HTTPException(422, detail={"error": "SCOPE_KIND_AND_ID_REQUIRED_TOGETHER"})
        sk: str | None = None
        sid: str | None = None
        if scopeKind is not None and scopeId is not None:
            sk = scopeKind.strip()
            if sk not in ("personal_chat", "space", "channel", "thread"):
                raise HTTPException(422, detail={"error": "INVALID_SCOPE_KIND"})
            try:
                sid = _parse_uuid(scopeId, field_name="scopeId")
            except UiSpacesError as exc:
                raise _to_http_exception(exc) from None
        items = await asyncio.to_thread(
            _run_store, lambda: _store().list_artifacts(s, scope_kind=sk, scope_id=sid, limit=limit)
        )
        return {"schemaVersion": "1.0", "items": items}

    return router
