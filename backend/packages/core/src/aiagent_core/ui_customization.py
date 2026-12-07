"""AI Customization Studio backend core: bounded Tier 0/1 generation, repair loop,
SHA-256 content addressing, capability escalation checks, atomic LKG/quarantine,
revocation epoch fence, sanitized export, and read-only space proposals.

Security invariants:
- Wave 5 exclusion: Tier 2 WASM / mcp-html / dynamic JS / HTML script / external CDN
  are strictly disabled and fail closed with `WASM_DISABLED_WAVE5` (HTTP 403).
- Bounded repair loop: max 3 repair attempts, 32 KiB output cap, 2000 ms duration cap.
- Every artifact is validated via `aiagent_domain.ui_ir.validate_theme` / `validate_surface`.
- Exact SHA-256 content addressing is verified at approve, install, activate, and rollback.
- Capability expansion requires explicit user re-approval (`CAPABILITY_REAPPROVAL_REQUIRED`, 409).
- Rollback requires explicit re-auth confirmation (`confirmReauth=true`, else 403 `REAUTH_REQUIRED`).
- Revocation increments workspace `revocation_epoch` and blocks any future use (`410 RELEASE_REVOKED`).
- PostgreSQL store enforces `db.tx(tenant=s.tenant_id)` + `set_config('aiagent.owner_user_id', s.user_id, true)`.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

from aiagent_domain import uuid7
from aiagent_domain.rpcwire import RpcError
from aiagent_domain.ui_ir import validate_surface, validate_theme
from psycopg.types.json import Jsonb

from . import config
from .commands import Scope
from .db import Database
from .logging import redact as redact_secrets
from .rpc import RpcClient

MAX_REPAIR_ATTEMPTS = 3
MAX_GENERATION_BYTES = 32_768
MAX_DURATION_MS = 2000
MAX_LLM_DURATION_MS = 15_000
MAX_CUMULATIVE_TOKENS = 12_000
MAX_CUMULATIVE_COST_MICRO_USD = 50_000
MAX_PROMPT_CHARS = 4000
MAX_TITLE_CHARS = 256
MAX_EXTENSION_ID_CHARS = 128

GENERATION_MODES: frozenset[str] = frozenset({"auto", "llm", "template"})

PACKAGE_KINDS: frozenset[str] = frozenset({"client-theme", "client-ui", "ephemeral-reply"})
RELEASE_PACKAGE_KINDS: frozenset[str] = frozenset({"client-theme", "client-ui"})
WASM_DISABLED_KINDS: frozenset[str] = frozenset({"wasm", "mcp-html", "tier2-wasm", "custom-html", "iframe-widget"})

ALLOWED_CAPABILITIES: frozenset[str] = frozenset(
    {
        "read_channel_summary",
        "emit_action_intent",
        "persist_view_pref",
        "read_workspace_theme",
        "read_space_metadata",
    }
)
FORBIDDEN_CAPABILITIES: frozenset[str] = frozenset(
    {
        "shell",
        "secret_read",
        "raw_html",
        "raw_js",
        "raw_css",
        "wasm_guest",
        "network_unbounded",
        "auto_approve",
        "exec",
        "filesystem_write",
    }
)

VALID_STATUSES: frozenset[str] = frozenset(
    {
        "DRAFT",
        "VALIDATING",
        "REJECTED",
        "PREVIEW_READY",
        "USER_APPROVED",
        "INSTALLED_DISABLED",
        "ACTIVE",
        "DISABLED",
        "QUARANTINED",
        "REVOKED",
    }
)

_WAVE5_FORBIDDEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bwasm\b", re.IGNORECASE),
    re.compile(r"\bwebassembly\b", re.IGNORECASE),
    re.compile(r"\btier2[-_\s]?wasm\b", re.IGNORECASE),
    re.compile(r"\bmcp[-_\s]?html\b", re.IGNORECASE),
    re.compile(r"\bwasm_guest\b", re.IGNORECASE),
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"<\s*iframe\b", re.IGNORECASE),
    re.compile(r"\bjavascript\s*:", re.IGNORECASE),
    re.compile(r"\beval\s*\(", re.IGNORECASE),
    re.compile(r"\bnew\s+Function\s*\(", re.IGNORECASE),
    re.compile(r"\bdangerouslySetInnerHTML\b", re.IGNORECASE),
    re.compile(r"\b(?:dynamic\s+js|raw\s+html|raw\s+js|external\s+cdn)\b", re.IGNORECASE),
    re.compile(r"https?://[^\s]*(?:cdn\.|unpkg\.com|jsdelivr\.net|cdnjs\.|esm\.sh)", re.IGNORECASE),
)

_SECRET_LIKE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"postgres(?:ql)?://[^:\s/]+:[^@\s/]+@", re.IGNORECASE),
    re.compile(r"\b(?:aiag_|sk-ant-|sk-proj-)[A-Za-z0-9._-]{4,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|password|secret|token|cookie)\s*[:=]\s*[^\s\",}]{6,}"),
)

_EXPORT_FORBIDDEN_NORMALIZED_KEYS: frozenset[str] = frozenset(
    {
        "tenantid",
        "workspaceid",
        "owneruserid",
        "userid",
        "sessionid",
        "token",
        "csrf",
        "csrftoken",
        "cookie",
        "secret",
        "createdby",
        "password",
        "apikey",
        "privatekey",
        "authorization",
    }
)
_EXPORT_FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    "token",
    "secret",
    "cookie",
    "csrf",
    "password",
    "apikey",
    "privatekey",
)

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")
_EXTENSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")


class UiCustomizationError(RuntimeError):
    """Domain/policy error raised by UI Customization Studio operations."""

    def __init__(self, code: str, http_status: int = 422, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail or {}


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _iso(dt: Any) -> str:
    if isinstance(dt, datetime):
        return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return str(dt)


def _iso_opt(dt: Any) -> str | None:
    return _iso(dt) if dt is not None else None


def canonical_artifact_json(artifact: Mapping[str, Any]) -> str:
    """Serialize artifact mapping deterministically for SHA-256 content addressing."""
    return json.dumps(dict(artifact), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def canonical_artifact_sha256(artifact: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of an artifact."""
    return hashlib.sha256(canonical_artifact_json(artifact).encode("utf-8")).hexdigest()


def verify_artifact_sha256(
    artifact: Mapping[str, Any],
    expected_sha256: str | None = None,
    *,
    stored_sha256: str | None = None,
) -> str:
    """Verify artifact matches stored and optional caller-expected SHA-256."""
    actual = canonical_artifact_sha256(artifact)
    if stored_sha256 is not None and not hmac.compare_digest(actual, stored_sha256):
        raise UiCustomizationError(
            "ARTIFACT_SHA_MISMATCH",
            409,
            {"expected": stored_sha256, "actual": actual},
        )
    if expected_sha256 is not None:
        cleaned = expected_sha256.strip().lower()
        if not hmac.compare_digest(actual, cleaned):
            raise UiCustomizationError(
                "ARTIFACT_SHA_MISMATCH",
                409,
                {"expected": cleaned, "actual": actual},
            )
    return actual


def assert_safe_customization_text(value: str, *, field_name: str) -> None:
    for pat in _SECRET_LIKE_PATTERNS:
        if pat.search(value):
            raise UiCustomizationError("SECRET_LIKE_CONTENT_REJECTED", 422, {"field": field_name})


def assert_wave5_allowed(
    package_kind: str,
    prompt: str,
    *,
    options: Mapping[str, Any] | None = None,
) -> None:
    """Fail closed with WASM_DISABLED_WAVE5 (403) if Tier 2 / WASM / dynamic JS / HTML / CDN is requested."""
    kind_low = package_kind.strip().lower()
    if kind_low in WASM_DISABLED_KINDS or "wasm" in kind_low or "mcp-html" in kind_low:
        raise UiCustomizationError(
            "WASM_DISABLED_WAVE5",
            403,
            {"packageKind": package_kind, "reason": "Tier 2 WASM and MCP-HTML extensions are disabled in Wave 5"},
        )
    for pat in _WAVE5_FORBIDDEN_PATTERNS:
        if pat.search(prompt):
            raise UiCustomizationError(
                "WASM_DISABLED_WAVE5",
                403,
                {"reason": "WASM, dynamic JS, HTML scripts, and external CDNs are disabled in Wave 5"},
            )
    if isinstance(options, Mapping):
        for flag_key in ("enableWasm", "allowWasm", "useWasm", "rawHtml", "rawJs", "dynamicJs"):
            if options.get(flag_key) is True:
                raise UiCustomizationError(
                    "WASM_DISABLED_WAVE5",
                    403,
                    {"reason": f"Option {flag_key} is disabled in Wave 5"},
                )
        for str_key in ("wasmUrl", "cdnUrl", "script", "rawHtml", "rawJs", "runtime"):
            val = options.get(str_key)
            if isinstance(val, str) and val.strip():
                raise UiCustomizationError(
                    "WASM_DISABLED_WAVE5",
                    403,
                    {"reason": f"Option {str_key} is disabled in Wave 5"},
                )


def validate_requested_capabilities(raw_caps: Any, *, package_kind: str) -> list[str]:
    """Validate requested capabilities against strict Tier 0/1 allowlist."""
    if raw_caps is None:
        return ["read_workspace_theme"] if package_kind == "client-theme" else ["read_channel_summary"]
    if not isinstance(raw_caps, list) or len(raw_caps) > 16:
        raise UiCustomizationError("INVALID_CAPABILITIES", 422)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_caps:
        if not isinstance(item, str) or not item.strip():
            raise UiCustomizationError("INVALID_CAPABILITIES", 422)
        cap = item.strip()
        cap_low = cap.lower()
        if cap_low in FORBIDDEN_CAPABILITIES:
            raise UiCustomizationError(
                "FORBIDDEN_CAPABILITY",
                403,
                {"capability": cap, "reason": "Capability is forbidden in Tier 0/1 customization"},
            )
        if cap not in ALLOWED_CAPABILITIES:
            raise UiCustomizationError(
                "FORBIDDEN_CAPABILITY",
                403,
                {"capability": cap, "reason": "Capability is outside Tier 0/1 allowlist"},
            )
        if cap not in seen:
            seen.add(cap)
            out.append(cap)
    return out


def _clean_text_for_ir(raw: str, *, max_len: int = 120) -> str:
    cleaned = re.sub(r"[<>`]", "", raw)
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u061c]", "", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return "Studio Customization"
    return cleaned[:max_len]


def _slugify_extension_id(raw: str | None, *, fallback_prefix: str) -> str:
    if raw is not None:
        candidate = raw.strip()
        if not _EXTENSION_ID_RE.fullmatch(candidate):
            raise UiCustomizationError("INVALID_EXTENSION_ID", 422)
        return candidate
    cleaned = _SLUG_CLEAN_RE.sub("-", fallback_prefix.lower()).strip(".-_")
    if not cleaned:
        cleaned = "custom-extension"
    return f"studio.{cleaned[:48]}"


def _build_theme_candidate(
    prompt: str,
    *,
    extension_id: str,
    title: str,
    inject_defect: int = 0,
) -> dict[str, Any]:
    low = prompt.lower()
    if "high contrast" in low or "高コントラスト" in prompt:
        base = "high_contrast"
        palette = {
            "background": "#000000",
            "surface": "#0d0d12",
            "elevated": "#16161f",
            "rail": "#000000",
            "hover": "#ffffff14",
            "selected": "#242436",
            "border": "#ffffff33",
            "text": "#ffffff",
            "muted": "#d4d4dc",
            "accent": "#93c5fd",
            "accentSolid": "#1d4ed8",
            "onAccent": "#ffffff",
            "success": "#6ee7b7",
            "warning": "#fcd34d",
            "danger": "#fca5a5",
            "info": "#93c5fd",
            "focus": "#93c5fd",
            "selection": "#1d4ed866",
        }
    elif "light" in low or "day" in low or "ライト" in prompt or "昼" in prompt:
        base = "light"
        palette = {
            "background": "#fafafa",
            "surface": "#f0f0f4",
            "elevated": "#ffffff",
            "rail": "#e7e7ed",
            "hover": "#00000008",
            "selected": "#e1e1eb",
            "border": "#00000014",
            "text": "#1f2028",
            "muted": "#5c5d6b",
            "accent": "#6860bb",
            "accentSolid": "#5a52b5",
            "onAccent": "#ffffff",
            "success": "#246e53",
            "warning": "#9f5f14",
            "danger": "#b83232",
            "info": "#2e5c9a",
            "focus": "#5a52b5",
            "selection": "#5a52b533",
        }
    elif "oled" in low or "pitch black" in low:
        base = "oled"
        palette = {
            "background": "#07070a",
            "surface": "#111117",
            "elevated": "#191922",
            "rail": "#030305",
            "hover": "#ffffff0a",
            "selected": "#262635",
            "border": "#ffffff14",
            "text": "#f3f4f8",
            "muted": "#a6a8b8",
            "accent": "#aaa8fa",
            "accentSolid": "#645ec7",
            "onAccent": "#ffffff",
            "success": "#80c9ab",
            "warning": "#e1ab69",
            "danger": "#ef9999",
            "info": "#82a7da",
            "focus": "#aaa8fa",
            "selection": "#645ec74d",
        }
    else:
        base = "dark"
        palette = {
            "background": "#25262c",
            "surface": "#202126",
            "elevated": "#2d2e36",
            "rail": "#17181c",
            "hover": "#ffffff08",
            "selected": "#383941",
            "border": "#ffffff0d",
            "text": "#e7e7eb",
            "muted": "#9b9da8",
            "accent": "#aaa8fa",
            "accentSolid": "#7773ce",
            "onAccent": "#ffffff",
            "success": "#80c9ab",
            "warning": "#e1ab69",
            "danger": "#ef9999",
            "info": "#82a7da",
            "focus": "#aaa8fa",
            "selection": "#7773ce4d",
        }

    if any(k in low for k in ("ocean", "blue", "cyan", "海")):
        palette["accent"] = "#38bdf8" if base != "light" else "#0369a1"
        palette["accentSolid"] = "#1d4ed8"
        palette["focus"] = palette["accent"]
        palette["selection"] = "#1d4ed84d"
    elif any(k in low for k in ("forest", "emerald", "green", "森")):
        palette["accent"] = "#34d399" if base != "light" else "#047857"
        palette["accentSolid"] = "#047857"
        palette["focus"] = palette["accent"]
        palette["selection"] = "#0478574d"
    elif any(k in low for k in ("amber", "sunset", "warm", "夕")):
        palette["accent"] = "#fbbf24" if base != "light" else "#b45309"
        palette["accentSolid"] = "#b45309"
        palette["focus"] = palette["accent"]
        palette["selection"] = "#b453094d"

    density = "compact" if "compact" in low else ("spacious" if "spacious" in low else "comfortable")
    reduced_motion = "reduced motion" in low or "no motion" in low

    manifest: dict[str, Any] = {
        "schemaVersion": 1,
        "id": extension_id,
        "name": _clean_text_for_ir(title, max_len=128),
        "base": base,
        "colors": palette,
        "radii": {
            "none": 0,
            "badge": 3,
            "indicator": 4,
            "control": 6,
            "chip": 7,
            "card": 8,
            "composer": 9,
            "glyph": 10,
            "spaceActive": 12,
            "dialog": 13,
            "avatar": 13,
            "threadAvatar": 9,
            "composerWelcome": 16,
            "spaceIdle": 18,
        },
        "spacing": {"xxs": 2, "xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24, "xxl": 28},
        "typography": {
            "fontFamily": "system-ui, -apple-system, 'Segoe UI', sans-serif",
            "baseFontSizePx": 14,
            "baseLineHeight": 1.65,
        },
        "density": density,
        "motion": {
            "reducedMotion": reduced_motion,
            "transitionMs": 0 if reduced_motion else 150,
            "toastDurationMs": 2400,
        },
        "opacity": {"surface": 1.0, "elevated": 1.0, "backdrop": 0.53, "disabled": 0.5},
        "assetRefs": {},
        "protectedShell": {
            "minTextContrastRatio": 4.5,
            "minFocusOutlineWidthPx": 2,
            "minProtectedButtonFontSizePx": 13,
            "minProtectedButtonOpacity": 1.0,
            "allowHideApprovalOrStop": False,
            "allowMutateLayoutShell": False,
        },
    }

    if inject_defect == 1:
        # Simulate low contrast failure to exercise deterministic repair
        manifest["colors"]["text"] = manifest["colors"]["background"]
    elif inject_defect == 2:
        manifest["protectedShell"]["allowHideApprovalOrStop"] = True
    elif inject_defect >= 3:
        manifest["typography"]["fontFamily"] = "url(https://evil.invalid/font.css)"

    return manifest


def _build_surface_candidate(
    prompt: str,
    *,
    extension_id: str,
    title: str,
    package_kind: str,
    capabilities: list[str],
    inject_defect: int = 0,
) -> dict[str, Any]:
    low = prompt.lower()
    clean_title = _clean_text_for_ir(title, max_len=120)
    clean_summary = _clean_text_for_ir(prompt, max_len=160)
    surface_id = f"{extension_id}-surface"[:120]

    actions: list[dict[str, Any]] = [
        {
            "id": "act-refresh",
            "kind": "ReadProjection",
            "label": "Refresh View",
            "target": "studio.view",
        }
    ]
    if "emit_action_intent" in capabilities:
        actions.append(
            {
                "id": "act-propose",
                "kind": "ProposeToolIntent",
                "label": "Propose Action",
                "toolKey": "studio.action_preview",
                "requiresConfirmation": True,
            }
        )

    children: list[str] = ["header-row", "summary-card"]
    nodes: list[dict[str, Any]] = [
        {
            "id": "root-col",
            "kind": "Column",
            "props": {"gap": "md", "padding": "md", "align": "stretch"},
            "children": children,
        },
        {
            "id": "header-row",
            "kind": "Row",
            "props": {"gap": "sm", "align": "center", "justify": "between", "wrap": True},
            "children": ["title-text", "tier-badge"],
        },
        {
            "id": "title-text",
            "kind": "Text",
            "props": {"text": clean_title, "variant": "heading"},
        },
        {
            "id": "tier-badge",
            "kind": "Badge",
            "props": {
                "label": "Tier 1 Ephemeral" if package_kind == "ephemeral-reply" else "Tier 1 Widget",
                "tone": "info",
            },
        },
        {
            "id": "summary-card",
            "kind": "Card",
            "props": {
                "title": "Declarative Preview",
                "subtitle": clean_summary,
                "variant": "elevated",
                "padding": "md",
            },
            "children": ["summary-body"],
        },
        {
            "id": "summary-body",
            "kind": "Text",
            "props": {"binding": "studio.summary", "variant": "body"},
        },
    ]
    data_model: dict[str, Any] = {
        "studio": {
            "summary": clean_summary,
            "progressPct": 100,
        }
    }

    if "table" in low or "list" in low or "表" in prompt:
        children.append("items-table")
        nodes.append(
            {
                "id": "items-table",
                "kind": "Table",
                "props": {
                    "columns": [
                        {"key": "item", "label": "Item"},
                        {"key": "status", "label": "Status"},
                    ],
                    "rows": [
                        {"item": "Schema Validation", "status": "Verified"},
                        {"item": "Protected Shell", "status": "Enforced"},
                    ],
                    "caption": clean_title,
                },
            }
        )
    elif "progress" in low or "status" in low or "進捗" in prompt:
        children.append("status-progress")
        nodes.append(
            {
                "id": "status-progress",
                "kind": "Progress",
                "props": {"label": "Completion", "binding": "studio.progressPct", "max": 100},
            }
        )

    children.append("refresh-btn")
    nodes.append(
        {
            "id": "refresh-btn",
            "kind": "Button",
            "props": {"label": "Refresh View", "actionId": "act-refresh", "variant": "secondary"},
        }
    )

    if inject_defect == 1:
        # Simulate unknown component kind for bounded repair
        nodes.append({"id": "bad-node", "kind": "ScriptBox", "props": {"text": "invalid"}})
        children.append("bad-node")
    elif inject_defect == 2:
        # Simulate unsafe binding path
        nodes[5]["props"] = {"binding": "__proto__.secret", "variant": "body"}
    elif inject_defect >= 3:
        # Simulate missing required fallback / spoofed overlay prop
        nodes[5]["props"] = {"text": "bad", "trustedOverlay": True}

    return {
        "schemaVersion": 1,
        "catalog": "aiagent.basic.v1",
        "surfaceId": surface_id,
        "revision": 1,
        "root": "root-col",
        "title": clean_title,
        "fallbackText": f"{clean_title}: {clean_summary}",
        "dataModel": data_model,
        "actions": actions,
        "nodes": nodes,
    }


def generate_bounded_artifact(
    *,
    package_kind: str,
    prompt: str,
    extension_id: str | None = None,
    title: str | None = None,
    requested_capabilities: Any = None,
    simulate_failure_attempts: int = 0,
    options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically generate and validate a Tier 0/1 customization artifact with bounded repair (max 3)."""
    started = time.monotonic()
    if not isinstance(package_kind, str) or not package_kind.strip():
        raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)
    kind = package_kind.strip()

    if not isinstance(prompt, str) or not prompt.strip():
        raise UiCustomizationError("PROMPT_REQUIRED", 422)
    cleaned_prompt = prompt.strip()
    if len(cleaned_prompt) > MAX_PROMPT_CHARS:
        raise UiCustomizationError("PROMPT_TOO_LONG", 422)

    assert_safe_customization_text(cleaned_prompt, field_name="prompt")
    assert_wave5_allowed(kind, cleaned_prompt, options=options)

    if kind not in PACKAGE_KINDS:
        raise UiCustomizationError("INVALID_PACKAGE_KIND", 422, {"packageKind": kind})

    if isinstance(simulate_failure_attempts, bool) or not isinstance(simulate_failure_attempts, int):
        raise UiCustomizationError("INVALID_SIMULATE_FAILURE_ATTEMPTS", 422)
    if simulate_failure_attempts < 0 or simulate_failure_attempts > 10:
        raise UiCustomizationError("INVALID_SIMULATE_FAILURE_ATTEMPTS", 422)

    resolved_title = (
        title.strip() if isinstance(title, str) and title.strip() else _clean_text_for_ir(cleaned_prompt, max_len=64)
    )
    if len(resolved_title) > MAX_TITLE_CHARS:
        raise UiCustomizationError("INVALID_TITLE", 422)
    assert_safe_customization_text(resolved_title, field_name="title")

    resolved_ext_id = _slugify_extension_id(extension_id, fallback_prefix=resolved_title)
    caps = validate_requested_capabilities(requested_capabilities, package_kind=kind)

    error_log: list[dict[str, Any]] = []
    repair_attempts = 0
    validated_artifact: dict[str, Any] | None = None
    last_candidate: dict[str, Any] = {}

    for attempt in range(0, MAX_REPAIR_ATTEMPTS + 1):
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms > MAX_DURATION_MS:
            error_log.append(
                {
                    "attempt": attempt,
                    "code": "GENERATION_TIMEOUT_EXCEEDED",
                    "message": f"generation exceeded {MAX_DURATION_MS} ms budget",
                }
            )
            break

        defect = attempt + 1 if attempt < simulate_failure_attempts else 0
        if kind == "client-theme":
            candidate = _build_theme_candidate(
                cleaned_prompt,
                extension_id=resolved_ext_id,
                title=resolved_title,
                inject_defect=defect,
            )
            res = validate_theme(candidate)
        else:
            candidate = _build_surface_candidate(
                cleaned_prompt,
                extension_id=resolved_ext_id,
                title=resolved_title,
                package_kind=kind,
                capabilities=caps,
                inject_defect=defect,
            )
            res = validate_surface(candidate)

        last_candidate = candidate
        raw_bytes = len(canonical_artifact_json(candidate).encode("utf-8"))
        if raw_bytes > MAX_GENERATION_BYTES:
            error_log.append(
                {
                    "attempt": attempt,
                    "code": "GENERATION_BYTES_EXCEEDED",
                    "message": f"artifact size {raw_bytes} exceeds {MAX_GENERATION_BYTES} bytes",
                }
            )
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                continue
            break

        if res.valid and res.value is not None:
            validated_artifact = res.value
            break

        error_log.append(
            {
                "attempt": attempt,
                "code": str(res.reject_code or "VALIDATION_FAILED"),
                "message": res.message or "validation failed",
            }
        )
        if attempt < MAX_REPAIR_ATTEMPTS:
            repair_attempts += 1

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if validated_artifact is not None:
        artifact_sha = canonical_artifact_sha256(validated_artifact)
        byte_size = len(canonical_artifact_json(validated_artifact).encode("utf-8"))
        status = "PREVIEW_READY"
        artifact_out = validated_artifact
    else:
        artifact_sha = None
        byte_size = len(canonical_artifact_json(last_candidate).encode("utf-8"))
        status = "REJECTED"
        artifact_out = {}

    return {
        "packageKind": kind,
        "extensionId": resolved_ext_id,
        "title": resolved_title,
        "status": status,
        "artifact": artifact_out,
        "artifactSha256": artifact_sha,
        "requestedCapabilities": caps,
        "repairAttempts": repair_attempts,
        "errorLog": error_log,
        "generationMode": "template",
        "aiGenerated": False,
        "modelUsed": None,
        "provider": None,
        "usage": None,
        "budgetUsed": {
            "repairAttempts": repair_attempts,
            "attemptsUsed": repair_attempts,
            "maxRepairAttempts": MAX_REPAIR_ATTEMPTS,
            "bytes": byte_size,
            "maxBytes": MAX_GENERATION_BYTES,
            "durationMs": elapsed_ms,
            "maxDurationMs": MAX_DURATION_MS,
        },
    }


def generate_space_proposal(
    *,
    prompt: str | None = None,
    messages: list[Any] | None = None,
    current_space_name: str | None = None,
) -> dict[str, Any]:
    """Read-only Space + Channel proposal generator (never mutates spaces, runs, or approvals)."""
    snippets: list[str] = []
    if prompt is not None:
        if not isinstance(prompt, str):
            raise UiCustomizationError("INVALID_PROMPT", 422)
        cleaned = prompt.strip()
        if cleaned:
            assert_safe_customization_text(cleaned, field_name="prompt")
            snippets.append(cleaned)

    if messages is not None:
        if not isinstance(messages, list) or len(messages) > 50:
            raise UiCustomizationError("INVALID_MESSAGES", 422)
        for idx, msg in enumerate(messages):
            if isinstance(msg, str):
                text = msg.strip()
            elif isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                text = msg["content"].strip()
            else:
                raise UiCustomizationError("INVALID_MESSAGES", 422)
            if text:
                assert_safe_customization_text(text, field_name=f"messages[{idx}]")
                snippets.append(text[:400])

    if not snippets:
        raise UiCustomizationError("CONTEXT_REQUIRED", 422)

    combined = " ".join(snippets)
    low = combined.lower()
    if any(k in low for k in ("travel", "trip", "flight", "hotel", "旅行", "旅程")):
        name = "旅行・旅程プラン"
        icon = "✈️"
        accent = "#38bdf8"
        channels = [
            {"name": "メイン", "kind": "main", "description": "旅程の全体調整と要点"},
            {"name": "交通・宿泊", "kind": "channel", "description": "移動手段と宿泊候補の比較"},
            {"name": "持ち物・チェック", "kind": "channel", "description": "事前準備と確認事項"},
        ]
    elif any(k in low for k in ("budget", "finance", "invoice", "tax", "家計", "予算", "請求")):
        name = "家計・予算管理"
        icon = "📊"
        accent = "#34d399"
        channels = [
            {"name": "メイン", "kind": "main", "description": "月次サマリーと予算方針"},
            {"name": "支出レビュー", "kind": "channel", "description": "カテゴリ別の支出整理"},
        ]
    elif any(k in low for k in ("code", "deploy", "bug", "release", "開発", "設計", "リファクタ")):
        name = "開発ワークスペース"
        icon = "🛠️"
        accent = "#aaa8fa"
        channels = [
            {"name": "メイン", "kind": "main", "description": "設計・実装方針の共有"},
            {"name": "リリース確認", "kind": "channel", "description": "テスト結果とリリース準備"},
        ]
    else:
        base_label = _clean_text_for_ir(snippets[0], max_len=36)
        name = f"{base_label} スペース"
        icon = "✨"
        accent = "#aaa8fa"
        channels = [
            {"name": "メイン", "kind": "main", "description": "会話と整理のハブ"},
            {"name": "調査メモ", "kind": "channel", "description": "調査結果の分割スレッド"},
        ]

    if current_space_name and current_space_name.strip() == name:
        name = f"{name} (整理案)"

    return {
        "readOnly": True,
        "mutated": False,
        "generationMode": "template",
        "aiGenerated": False,
        "modelUsed": None,
        "provider": None,
        "usage": None,
        "proposal": {
            "suggestedSpaceName": name[:128],
            "suggestedIcon": icon,
            "suggestedAccent": accent,
            "suggestedDescription": f"メッセージコンテキスト（{len(snippets)}件）から提案された構成案です。",
            "suggestedChannels": channels,
            "rationale": "会話トピックを専用SpaceとChannelへ分離することで、コンテキストの混線を防ぎます。",
        },
    }


class StudioModelInvoker(Protocol):
    """Protocol for invoking ModelGateway.studio_complete (RPC client or in-process ModelGateway)."""

    async def studio_complete(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        model: str | None = None,
        system: str,
        messages: list[dict[str, Any]],
        max_output_tokens: int = 2048,
        timeout_ms: int = 15_000,
        max_cost_micro_usd: int = 50_000,
    ) -> dict[str, Any]: ...


class RpcStudioModelInvoker:
    """Default RPC invoker calling `model.studio_complete` on Model Gateway."""

    def __init__(self, endpoint: str, key: bytes) -> None:
        self._endpoint = endpoint
        self._key = key

    async def studio_complete(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        model: str | None = None,
        system: str,
        messages: list[dict[str, Any]],
        max_output_tokens: int = 2048,
        timeout_ms: int = 15_000,
        max_cost_micro_usd: int = 50_000,
    ) -> dict[str, Any]:
        rpc_timeout = max(2.0, min(20.0, timeout_ms / 1000.0 + 2.0))
        client = RpcClient(self._endpoint, "api", self._key, timeout_s=rpc_timeout)
        body: dict[str, Any] = {
            "tenantId": tenant_id,
            "ownerUserId": owner_user_id,
            "workspaceId": workspace_id,
            "system": system,
            "messages": messages,
            "maxOutputTokens": max_output_tokens,
            "timeoutMs": timeout_ms,
            "maxCostMicroUsd": max_cost_micro_usd,
        }
        if model is not None:
            body["model"] = model
        return await client.call("model.studio_complete", body)


def resolve_studio_invoker(
    *,
    model_catalog_provider: Any = None,
    model_studio_invoker: Any = None,
) -> StudioModelInvoker | None:
    """Resolve an active StudioModelInvoker from injection, catalog provider, or Model Gateway RPC env."""
    if model_studio_invoker is not None and hasattr(model_studio_invoker, "studio_complete"):
        return model_studio_invoker  # type: ignore[no-any-return]
    if model_catalog_provider is not None and hasattr(model_catalog_provider, "studio_complete"):
        return model_catalog_provider  # type: ignore[no-any-return]
    endpoint = os.environ.get("AIAGENT_MODEL_GATEWAY_ENDPOINT", "").strip()
    key = config.secret("AIAGENT_API_MODEL_RPC_KEY", required=False)
    if endpoint and key is not None:
        try:
            key_bytes = bytes.fromhex(key.reveal())
        except ValueError:
            return None
        return RpcStudioModelInvoker(endpoint, key_bytes)
    return None


def studio_generation_policy(
    catalog: Mapping[str, Any] | None,
    invoker_available: bool,
) -> dict[str, Any]:
    """Compute honest generation availability metadata for `/v1/ui/studio/state`."""
    gateway_connected = bool(catalog and catalog.get("gatewayConnected"))
    raw_models = catalog.get("models") if isinstance(catalog, Mapping) else None
    selectable_models = [
        str(m["model"])
        for m in (raw_models or [])
        if isinstance(m, Mapping) and m.get("selectable") is True and isinstance(m.get("model"), str)
    ]
    default_model: str | None = None
    if selectable_models:
        default_model = (
            "fake-gateway"
            if config.profile() != "production" and "fake-gateway" in selectable_models
            else selectable_models[0]
        )

    llm_available = gateway_connected and invoker_available and default_model is not None
    reason: str | None = None
    if not llm_available:
        if not gateway_connected:
            reason = str((catalog or {}).get("reason") or "MODEL_GATEWAY_UNWIRED")
        elif not invoker_available:
            reason = "STUDIO_INVOKER_UNAVAILABLE"
        else:
            reason = "NO_SELECTABLE_MODEL"

    template_fallback_allowed = True
    mode = "llm_gateway" if llm_available else ("template_fallback" if template_fallback_allowed else "unavailable")
    return {
        "mode": mode,
        "llmAvailable": llm_available,
        "gatewayConnected": gateway_connected,
        "defaultModel": default_model,
        "reason": reason,
        "templateFallbackAllowed": template_fallback_allowed,
    }


def _strip_json_fences(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return cleaned


def _validate_selected_model(
    model: str | None,
    catalog: Mapping[str, Any] | None,
) -> str | None:
    if model is None:
        return None
    if not isinstance(model, str) or not model.strip():
        raise UiCustomizationError("INVALID_MODEL", 422)
    cleaned = model.strip()
    if isinstance(catalog, Mapping) and isinstance(catalog.get("models"), list):
        entries = {
            str(item.get("model")): item
            for item in catalog["models"]
            if isinstance(item, Mapping) and isinstance(item.get("model"), str)
        }
        entry = entries.get(cleaned)
        if entry is None:
            raise UiCustomizationError("UNKNOWN_MODEL", 422, {"model": cleaned})
        if not bool(entry.get("selectable")):
            raise UiCustomizationError(str(entry.get("reason") or "MODEL_NOT_ALLOWED"), 422, {"model": cleaned})
    return cleaned


def _map_rpc_error_to_studio(exc: RpcError) -> UiCustomizationError:
    code = str(exc.code or "MODEL_GATEWAY_UNAVAILABLE")
    if code in ("SCOPE_REVOKED",):
        return UiCustomizationError(code, 403)
    if code == "BUDGET_EXHAUSTED":
        return UiCustomizationError(code, 429, {"reason": exc.message} if exc.message else None)
    if code in (
        "SECRET_DETECTED",
        "PRICE_UNKNOWN",
        "RECIPIENT_CONSENT",
        "MODEL_POLICY",
        "MODEL_DISABLED",
        "PROVIDER_HARD_CAP_UNVERIFIED",
        "OUTPUT_TOO_LARGE",
        "BAD_REQUEST",
    ):
        return UiCustomizationError(code, 422, {"reason": exc.message} if exc.message else None)
    return UiCustomizationError("MODEL_GATEWAY_UNAVAILABLE", 503, {"reason": code})


def _studio_artifact_system_prompt(kind: str) -> str:
    if kind == "client-theme":
        return (
            "You are the AI Customization Studio Tier 0 generator. "
            "Output ONLY a single strict JSON object matching ThemeManifestV1 "
            "(schemaVersion=1, id, name, base in ['dark','light','oled','high_contrast'], "
            "18 colors with WCAG AA >= 4.5:1 text contrast, radii, spacing, typography, density, "
            "motion, opacity, assetRefs={}, protectedShell with allowHideApprovalOrStop=false and "
            "allowMutateLayoutShell=false). Never emit HTML, <script>, WASM, JS, or external URLs."
        )
    return (
        "You are the AI Customization Studio Tier 1 generator. "
        "Output ONLY a single strict JSON object matching CanonicalUiSurfaceV1 "
        "(schemaVersion=1, catalog='aiagent.basic.v1', surfaceId, revision=1, root, title, fallbackText, "
        "dataModel, actions, nodes using only aiagent.basic.v1 components). "
        "Never emit HTML, <script>, WASM, JS, raw CSS, or external URLs."
    )


def _check_surface_capability_bounds(candidate: Mapping[str, Any], allowed_caps: list[str]) -> str | None:
    actions = candidate.get("actions")
    if not isinstance(actions, list):
        return None
    for act in actions:
        if (
            isinstance(act, Mapping)
            and act.get("kind") == "ProposeToolIntent"
            and "emit_action_intent" not in allowed_caps
        ):
            return "ProposeToolIntent action requires emit_action_intent capability"
    return None


async def generate_bounded_artifact_via_gateway(
    *,
    scope: Scope,
    package_kind: str,
    prompt: str,
    extension_id: str | None = None,
    title: str | None = None,
    requested_capabilities: Any = None,
    simulate_failure_attempts: int = 0,
    options: Mapping[str, Any] | None = None,
    generation_mode: str = "auto",
    model: str | None = None,
    invoker: StudioModelInvoker | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Generate and validate a Tier 0/1 artifact via Model Gateway with bounded repair loop."""
    started = time.monotonic()
    if not isinstance(package_kind, str) or not package_kind.strip():
        raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)
    kind = package_kind.strip()

    if not isinstance(prompt, str) or not prompt.strip():
        raise UiCustomizationError("PROMPT_REQUIRED", 422)
    cleaned_prompt = prompt.strip()
    if len(cleaned_prompt) > MAX_PROMPT_CHARS:
        raise UiCustomizationError("PROMPT_TOO_LONG", 422)

    assert_safe_customization_text(cleaned_prompt, field_name="prompt")
    assert_wave5_allowed(kind, cleaned_prompt, options=options)

    if kind not in PACKAGE_KINDS:
        raise UiCustomizationError("INVALID_PACKAGE_KIND", 422, {"packageKind": kind})

    if isinstance(simulate_failure_attempts, bool) or not isinstance(simulate_failure_attempts, int):
        raise UiCustomizationError("INVALID_SIMULATE_FAILURE_ATTEMPTS", 422)
    if simulate_failure_attempts < 0 or simulate_failure_attempts > 10:
        raise UiCustomizationError("INVALID_SIMULATE_FAILURE_ATTEMPTS", 422)

    if not isinstance(generation_mode, str) or generation_mode.strip() not in GENERATION_MODES:
        raise UiCustomizationError("INVALID_GENERATION_MODE", 422)
    eff_mode = generation_mode.strip()

    resolved_title = (
        title.strip() if isinstance(title, str) and title.strip() else _clean_text_for_ir(cleaned_prompt, max_len=64)
    )
    if len(resolved_title) > MAX_TITLE_CHARS:
        raise UiCustomizationError("INVALID_TITLE", 422)
    assert_safe_customization_text(resolved_title, field_name="title")

    resolved_ext_id = _slugify_extension_id(extension_id, fallback_prefix=resolved_title)
    caps = validate_requested_capabilities(requested_capabilities, package_kind=kind)

    policy = studio_generation_policy(catalog, invoker is not None)

    if eff_mode == "template":
        res = generate_bounded_artifact(
            package_kind=kind,
            prompt=cleaned_prompt,
            extension_id=resolved_ext_id,
            title=resolved_title,
            requested_capabilities=caps,
            simulate_failure_attempts=simulate_failure_attempts,
            options=options,
        )
        res["fallbackReason"] = "EXPLICIT_TEMPLATE_MODE"
        return res

    if not policy["llmAvailable"] or invoker is None:
        if eff_mode == "llm":
            raise UiCustomizationError(
                "MODEL_GATEWAY_UNAVAILABLE",
                503,
                {"generationMode": "unavailable", "reason": policy["reason"] or "MODEL_GATEWAY_UNAVAILABLE"},
            )
        res = generate_bounded_artifact(
            package_kind=kind,
            prompt=cleaned_prompt,
            extension_id=resolved_ext_id,
            title=resolved_title,
            requested_capabilities=caps,
            simulate_failure_attempts=simulate_failure_attempts,
            options=options,
        )
        res["fallbackReason"] = policy["reason"] or "MODEL_GATEWAY_UNAVAILABLE"
        return res

    target_model = _validate_selected_model(model, catalog) or policy["defaultModel"]

    system_prompt = _studio_artifact_system_prompt(kind)
    initial_user_payload = json.dumps(
        {
            "task": "studio_generate_artifact",
            "packageKind": kind,
            "extensionId": resolved_ext_id,
            "title": resolved_title,
            "requestedCapabilities": caps,
            "prompt": cleaned_prompt,
        },
        ensure_ascii=False,
    )
    messages: list[dict[str, Any]] = [{"kind": "user", "content": initial_user_payload}]

    error_log: list[dict[str, Any]] = []
    repair_attempts = 0
    validated_artifact: dict[str, Any] | None = None
    last_raw_bytes = 0
    cum_input_tokens = 0
    cum_output_tokens = 0
    cum_cost_micro_usd = 0
    last_model: str | None = target_model
    last_provider: str | None = None

    for attempt in range(0, MAX_REPAIR_ATTEMPTS + 1):
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= MAX_LLM_DURATION_MS:
            error_log.append(
                {
                    "attempt": attempt,
                    "code": "GENERATION_TIMEOUT_EXCEEDED",
                    "message": f"generation exceeded {MAX_LLM_DURATION_MS} ms budget",
                }
            )
            break

        if cum_input_tokens + cum_output_tokens >= MAX_CUMULATIVE_TOKENS:
            error_log.append(
                {
                    "attempt": attempt,
                    "code": "TOKEN_BUDGET_EXCEEDED",
                    "message": f"cumulative tokens exceeded {MAX_CUMULATIVE_TOKENS}",
                }
            )
            break

        remaining_cost = MAX_CUMULATIVE_COST_MICRO_USD - cum_cost_micro_usd
        if remaining_cost <= 0:
            error_log.append(
                {
                    "attempt": attempt,
                    "code": "COST_BUDGET_EXCEEDED",
                    "message": f"cumulative cost exceeded {MAX_CUMULATIVE_COST_MICRO_USD} micro-USD",
                }
            )
            break

        remaining_ms = max(500, MAX_LLM_DURATION_MS - elapsed_ms)
        try:
            rpc_res = await invoker.studio_complete(
                tenant_id=scope.tenant_id,
                owner_user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                model=target_model,
                system=system_prompt,
                messages=messages,
                max_output_tokens=2048,
                timeout_ms=remaining_ms,
                max_cost_micro_usd=remaining_cost,
            )
        except RpcError as exc:
            raise _map_rpc_error_to_studio(exc) from None
        except (OSError, EOFError, TimeoutError) as exc:
            raise UiCustomizationError("MODEL_GATEWAY_UNAVAILABLE", 503, {"reason": type(exc).__name__}) from None

        raw_usage = rpc_res.get("usage")
        usage_obj: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
        cum_input_tokens += int(usage_obj.get("inputTokens") or 0)
        cum_output_tokens += int(usage_obj.get("outputTokens") or 0)
        cum_cost_micro_usd += int(usage_obj.get("estimatedCostMicroUsd") or 0)
        last_model = str(rpc_res.get("model") or last_model or "") or last_model
        last_provider = str(rpc_res.get("provider") or last_provider or "") or last_provider

        raw_text = str(rpc_res.get("text") or "")
        last_raw_bytes = len(raw_text.encode("utf-8"))
        if last_raw_bytes > MAX_GENERATION_BYTES:
            err_msg = f"model output size {last_raw_bytes} exceeds {MAX_GENERATION_BYTES} bytes"
            error_log.append({"attempt": attempt, "code": "GENERATION_BYTES_EXCEEDED", "message": err_msg})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                messages.append({"kind": "assistant", "content": raw_text[:2000]})
                messages.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=GENERATION_BYTES_EXCEEDED message={err_msg}",
                    }
                )
                continue
            break

        # Fail closed on secrets or Wave 5 WASM / <script> / dynamic JS / CDN payloads in model output.
        assert_safe_customization_text(raw_text, field_name="modelResponse")
        assert_wave5_allowed(kind, raw_text)

        cleaned_json = _strip_json_fences(raw_text)
        try:
            parsed = json.loads(cleaned_json)
        except ValueError:
            err_msg = "model response is not valid JSON"
            error_log.append({"attempt": attempt, "code": "INVALID_JSON", "message": err_msg})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                messages.append({"kind": "assistant", "content": raw_text[:2000]})
                messages.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=INVALID_JSON message={err_msg}",
                    }
                )
                continue
            break

        if not isinstance(parsed, dict):
            err_msg = "model response must be a JSON object"
            error_log.append({"attempt": attempt, "code": "INVALID_JSON_OBJECT", "message": err_msg})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                messages.append({"kind": "assistant", "content": raw_text[:2000]})
                messages.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=INVALID_JSON_OBJECT message={err_msg}",
                    }
                )
                continue
            break

        serialized = canonical_artifact_json(parsed)
        assert_safe_customization_text(serialized, field_name="modelResponse")
        assert_wave5_allowed(kind, serialized)

        if kind == "client-theme":
            parsed["id"] = resolved_ext_id
            val_res = validate_theme(parsed)
            cap_err = None
        else:
            cap_err = _check_surface_capability_bounds(parsed, caps)
            val_res = validate_surface(parsed)

        if cap_err is not None:
            error_log.append({"attempt": attempt, "code": "CAPABILITY_NOT_REQUESTED", "message": cap_err})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                messages.append({"kind": "assistant", "content": raw_text[:2000]})
                messages.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=CAPABILITY_NOT_REQUESTED message={cap_err}",
                    }
                )
                continue
            break

        if val_res.valid and val_res.value is not None:
            cand_bytes = len(canonical_artifact_json(val_res.value).encode("utf-8"))
            if cand_bytes <= MAX_GENERATION_BYTES:
                validated_artifact = val_res.value
                last_raw_bytes = cand_bytes
                break
            err_msg = f"artifact size {cand_bytes} exceeds {MAX_GENERATION_BYTES} bytes"
            error_log.append({"attempt": attempt, "code": "GENERATION_BYTES_EXCEEDED", "message": err_msg})
        else:
            err_code = str(val_res.reject_code or "VALIDATION_FAILED")
            err_msg = str(val_res.message or "validation failed")
            error_log.append({"attempt": attempt, "code": err_code, "message": err_msg})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                messages.append({"kind": "assistant", "content": raw_text[:2000]})
                messages.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code={err_code} message={err_msg}",
                    }
                )
                continue
            break

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if validated_artifact is not None:
        artifact_sha: str | None = canonical_artifact_sha256(validated_artifact)
        byte_size = len(canonical_artifact_json(validated_artifact).encode("utf-8"))
        status = "PREVIEW_READY"
        artifact_out: dict[str, Any] | None = validated_artifact
    else:
        artifact_sha = None
        byte_size = last_raw_bytes
        status = "REJECTED"
        artifact_out = None

    return {
        "packageKind": kind,
        "extensionId": resolved_ext_id,
        "title": resolved_title,
        "status": status,
        "artifact": artifact_out,
        "artifactSha256": artifact_sha,
        "requestedCapabilities": caps,
        "repairAttempts": repair_attempts,
        "errorLog": error_log,
        "generationMode": "llm_gateway",
        "aiGenerated": True,
        "modelUsed": last_model,
        "provider": last_provider,
        "fallbackReason": None,
        "usage": {
            "inputTokens": cum_input_tokens,
            "outputTokens": cum_output_tokens,
            "totalTokens": cum_input_tokens + cum_output_tokens,
            "estimatedCostMicroUsd": cum_cost_micro_usd,
            "durationMs": elapsed_ms,
            "provider": last_provider,
            "model": last_model,
        },
        "budgetUsed": {
            "repairAttempts": repair_attempts,
            "attemptsUsed": repair_attempts,
            "maxRepairAttempts": MAX_REPAIR_ATTEMPTS,
            "bytes": byte_size,
            "maxBytes": MAX_GENERATION_BYTES,
            "durationMs": elapsed_ms,
            "maxDurationMs": MAX_LLM_DURATION_MS,
        },
    }


def _validate_space_proposal_payload(
    parsed: Mapping[str, Any],
    *,
    current_space_name: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    raw_title = parsed.get("suggestedTitle") or parsed.get("suggestedSpaceName")
    if not isinstance(raw_title, str) or not raw_title.strip():
        return None, "suggestedTitle must be a non-empty string"
    clean_title = _clean_text_for_ir(raw_title.strip(), max_len=128)
    if current_space_name and current_space_name.strip() == clean_title:
        clean_title = f"{clean_title[:120]} (整理案)"

    raw_desc = parsed.get("description") or parsed.get("suggestedDescription")
    if not isinstance(raw_desc, str) or not raw_desc.strip():
        return None, "description must be a non-empty string"
    clean_desc = _clean_text_for_ir(raw_desc.strip(), max_len=500)

    raw_channels = parsed.get("channels") or parsed.get("suggestedChannels")
    if not isinstance(raw_channels, list) or not (1 <= len(raw_channels) <= 12):
        return None, "channels must be a non-empty list (1..12)"
    clean_channels: list[dict[str, str]] = []
    for ch in raw_channels:
        if not isinstance(ch, Mapping):
            return None, "each channel must be an object"
        ch_name = ch.get("name")
        ch_kind = ch.get("kind")
        ch_desc = ch.get("description")
        if not isinstance(ch_name, str) or not ch_name.strip():
            return None, "channel.name must be a non-empty string"
        if ch_kind not in ("main", "channel"):
            return None, "channel.kind must be 'main' or 'channel'"
        if not isinstance(ch_desc, str) or not ch_desc.strip():
            return None, "channel.description must be a non-empty string"
        clean_channels.append(
            {
                "name": _clean_text_for_ir(ch_name.strip(), max_len=64),
                "kind": str(ch_kind),
                "description": _clean_text_for_ir(ch_desc.strip(), max_len=240),
            }
        )

    icon_raw = parsed.get("suggestedIcon")
    icon = str(icon_raw).strip()[:16] if isinstance(icon_raw, str) and icon_raw.strip() else "✨"
    accent_raw = parsed.get("suggestedAccent")
    accent = (
        accent_raw.strip()
        if isinstance(accent_raw, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", accent_raw.strip())
        else "#aaa8fa"
    )
    rationale_raw = parsed.get("rationale")
    rationale = (
        _clean_text_for_ir(rationale_raw.strip(), max_len=400)
        if isinstance(rationale_raw, str) and rationale_raw.strip()
        else "会話コンテキストから目的別の専用SpaceとChannel構成を提案しました。"
    )
    return {
        "suggestedSpaceName": clean_title,
        "suggestedIcon": icon,
        "suggestedAccent": accent,
        "suggestedDescription": clean_desc,
        "suggestedChannels": clean_channels,
        "rationale": rationale,
    }, None


async def generate_space_proposal_via_gateway(
    *,
    scope: Scope,
    prompt: str | None = None,
    messages: list[Any] | None = None,
    current_space_name: str | None = None,
    generation_mode: str = "auto",
    model: str | None = None,
    invoker: StudioModelInvoker | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only Space + Channel proposal via Model Gateway with bounded validation/repair."""
    started = time.monotonic()
    snippets: list[str] = []
    if prompt is not None:
        if not isinstance(prompt, str):
            raise UiCustomizationError("INVALID_PROMPT", 422)
        cleaned = prompt.strip()
        if cleaned:
            assert_safe_customization_text(cleaned, field_name="prompt")
            snippets.append(cleaned)

    if messages is not None:
        if not isinstance(messages, list) or len(messages) > 50:
            raise UiCustomizationError("INVALID_MESSAGES", 422)
        for idx, msg in enumerate(messages):
            if isinstance(msg, str):
                text = msg.strip()
            elif isinstance(msg, Mapping) and isinstance(msg.get("content"), str):
                text = msg["content"].strip()
            else:
                raise UiCustomizationError("INVALID_MESSAGES", 422)
            if text:
                assert_safe_customization_text(text, field_name=f"messages[{idx}]")
                snippets.append(text[:400])

    if not snippets:
        raise UiCustomizationError("CONTEXT_REQUIRED", 422)

    if not isinstance(generation_mode, str) or generation_mode.strip() not in GENERATION_MODES:
        raise UiCustomizationError("INVALID_GENERATION_MODE", 422)
    eff_mode = generation_mode.strip()

    policy = studio_generation_policy(catalog, invoker is not None)

    if eff_mode == "template":
        res = generate_space_proposal(prompt=prompt, messages=messages, current_space_name=current_space_name)
        res["fallbackReason"] = "EXPLICIT_TEMPLATE_MODE"
        return res

    if not policy["llmAvailable"] or invoker is None:
        if eff_mode == "llm":
            raise UiCustomizationError(
                "MODEL_GATEWAY_UNAVAILABLE",
                503,
                {"generationMode": "unavailable", "reason": policy["reason"] or "MODEL_GATEWAY_UNAVAILABLE"},
            )
        res = generate_space_proposal(prompt=prompt, messages=messages, current_space_name=current_space_name)
        res["fallbackReason"] = policy["reason"] or "MODEL_GATEWAY_UNAVAILABLE"
        return res

    target_model = _validate_selected_model(model, catalog) or policy["defaultModel"]
    system_prompt = (
        "You are a read-only workspace organizer. Suggest a Space and Channel structure as strict JSON: "
        '{"suggestedTitle": "...", "suggestedIcon": "...", "suggestedAccent": "#RRGGBB", '
        '"description": "...", "rationale": "...", '
        '"channels": [{"name": "...", "kind": "main"|"channel", "description": "..."}]}. '
        "Never emit HTML, <script>, WASM, or secrets."
    )
    user_payload = json.dumps(
        {
            "task": "studio_space_proposal",
            "packageKind": "space-proposal",
            "currentSpaceName": current_space_name,
            "prompt": "\n".join(snippets)[:MAX_PROMPT_CHARS],
        },
        ensure_ascii=False,
    )
    conv: list[dict[str, Any]] = [{"kind": "user", "content": user_payload}]

    error_log: list[dict[str, Any]] = []
    repair_attempts = 0
    validated_proposal: dict[str, Any] | None = None
    cum_input_tokens = 0
    cum_output_tokens = 0
    cum_cost_micro_usd = 0
    last_model: str | None = target_model
    last_provider: str | None = None

    for attempt in range(0, MAX_REPAIR_ATTEMPTS + 1):
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if elapsed_ms >= MAX_LLM_DURATION_MS:
            error_log.append({"attempt": attempt, "code": "GENERATION_TIMEOUT_EXCEEDED", "message": "timeout exceeded"})
            break
        remaining_cost = MAX_CUMULATIVE_COST_MICRO_USD - cum_cost_micro_usd
        if cum_input_tokens + cum_output_tokens >= MAX_CUMULATIVE_TOKENS or remaining_cost <= 0:
            error_log.append({"attempt": attempt, "code": "BUDGET_EXHAUSTED", "message": "budget exceeded"})
            break

        remaining_ms = max(500, MAX_LLM_DURATION_MS - elapsed_ms)
        try:
            rpc_res = await invoker.studio_complete(
                tenant_id=scope.tenant_id,
                owner_user_id=scope.user_id,
                workspace_id=scope.workspace_id,
                model=target_model,
                system=system_prompt,
                messages=conv,
                max_output_tokens=1024,
                timeout_ms=remaining_ms,
                max_cost_micro_usd=remaining_cost,
            )
        except RpcError as exc:
            raise _map_rpc_error_to_studio(exc) from None
        except (OSError, EOFError, TimeoutError) as exc:
            raise UiCustomizationError("MODEL_GATEWAY_UNAVAILABLE", 503, {"reason": type(exc).__name__}) from None

        raw_usage = rpc_res.get("usage")
        usage_obj: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
        cum_input_tokens += int(usage_obj.get("inputTokens") or 0)
        cum_output_tokens += int(usage_obj.get("outputTokens") or 0)
        cum_cost_micro_usd += int(usage_obj.get("estimatedCostMicroUsd") or 0)
        last_model = str(rpc_res.get("model") or last_model or "") or last_model
        last_provider = str(rpc_res.get("provider") or last_provider or "") or last_provider

        raw_text = str(rpc_res.get("text") or "")
        if len(raw_text.encode("utf-8")) > MAX_GENERATION_BYTES:
            raise UiCustomizationError("MODEL_RESPONSE_INVALID", 502, {"reason": "OUTPUT_TOO_LARGE"})

        assert_safe_customization_text(raw_text, field_name="modelResponse")
        assert_wave5_allowed("space-proposal", raw_text)

        cleaned_json = _strip_json_fences(raw_text)
        try:
            parsed = json.loads(cleaned_json)
        except ValueError:
            error_log.append(
                {"attempt": attempt, "code": "INVALID_JSON", "message": "model response is not valid JSON"}
            )
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                conv.append({"kind": "assistant", "content": raw_text[:2000]})
                conv.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=INVALID_JSON message=invalid JSON",
                    }
                )
                continue
            break

        if not isinstance(parsed, dict):
            error_log.append({"attempt": attempt, "code": "INVALID_JSON_OBJECT", "message": "expected JSON object"})
            if attempt < MAX_REPAIR_ATTEMPTS:
                repair_attempts += 1
                conv.append({"kind": "assistant", "content": raw_text[:2000]})
                conv.append(
                    {
                        "kind": "user",
                        "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=INVALID_JSON_OBJECT message=expected object",
                    }
                )
                continue
            break

        serialized = canonical_artifact_json(parsed)
        assert_safe_customization_text(serialized, field_name="modelResponse")
        assert_wave5_allowed("space-proposal", serialized)

        proposal_obj, err_msg = _validate_space_proposal_payload(parsed, current_space_name=current_space_name)
        if proposal_obj is not None:
            validated_proposal = proposal_obj
            break

        error_log.append({"attempt": attempt, "code": "INVALID_PROPOSAL", "message": err_msg or "invalid proposal"})
        if attempt < MAX_REPAIR_ATTEMPTS:
            repair_attempts += 1
            conv.append({"kind": "assistant", "content": raw_text[:2000]})
            conv.append(
                {
                    "kind": "user",
                    "content": f"[VALIDATOR_ERROR] attempt={attempt + 1} code=INVALID_PROPOSAL message={err_msg}",
                }
            )
            continue
        break

    if validated_proposal is None:
        raise UiCustomizationError(
            "MODEL_RESPONSE_INVALID",
            502,
            {"errorLog": error_log, "repairAttempts": repair_attempts},
        )

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "readOnly": True,
        "mutated": False,
        "generationMode": "llm_gateway",
        "aiGenerated": True,
        "modelUsed": last_model,
        "provider": last_provider,
        "fallbackReason": None,
        "repairAttempts": repair_attempts,
        "errorLog": error_log,
        "usage": {
            "inputTokens": cum_input_tokens,
            "outputTokens": cum_output_tokens,
            "totalTokens": cum_input_tokens + cum_output_tokens,
            "estimatedCostMicroUsd": cum_cost_micro_usd,
            "durationMs": elapsed_ms,
            "provider": last_provider,
            "model": last_model,
        },
        "proposal": validated_proposal,
    }


def _strip_sensitive_export_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            norm = re.sub(r"[^a-z0-9]", "", key_str.lower())
            if norm in _EXPORT_FORBIDDEN_NORMALIZED_KEYS or any(sub in norm for sub in _EXPORT_FORBIDDEN_SUBSTRINGS):
                continue
            cleaned[key_str] = _strip_sensitive_export_fields(v)
        return cleaned
    if isinstance(value, list):
        return [_strip_sensitive_export_fields(item) for item in value]
    if isinstance(value, str):
        return redact_secrets(value)
    return value


def sanitize_release_export(release: Mapping[str, Any]) -> dict[str, Any]:
    """Return a clean portable JSON export stripped of tenant/user/workspace/secret metadata."""
    raw_artifact = release.get("artifact")
    sanitized_artifact = _strip_sensitive_export_fields(raw_artifact if isinstance(raw_artifact, Mapping) else {})
    return {
        "schemaVersion": 1,
        "packageKind": str(release["packageKind"]),
        "extensionId": str(release["extensionId"]),
        "version": str(release["version"]),
        "title": str(release["title"]),
        "requestedCapabilities": [str(c) for c in (release.get("requestedCapabilities") or [])],
        "artifactSha256": release.get("artifactSha256"),
        "artifact": sanitized_artifact,
    }


def _draft_dto(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "packageKind": str(row["package_kind"]),
        "targetScope": str(row["target_scope"]),
        "promptText": str(row["prompt_text"]),
        "status": str(row["status"]),
        "repairAttempts": int(row["repair_attempts"]),
        "errorLog": list(row.get("error_log_json") or []),
        "candidateArtifact": (
            dict(row["candidate_artifact_json"]) if isinstance(row.get("candidate_artifact_json"), Mapping) else None
        ),
        "capabilityRequests": [str(x) for x in (row.get("capability_requests_json") or [])],
        "artifactSha256": row.get("artifact_sha256"),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _release_dto(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "draftId": str(row["draft_id"]) if row.get("draft_id") else None,
        "packageKind": str(row["package_kind"]),
        "extensionId": str(row["extension_id"]),
        "version": str(row["version"]),
        "title": str(row["title"]),
        "status": str(row["status"]),
        "artifact": dict(row.get("artifact_json") or {}),
        "artifactSha256": row.get("artifact_sha256"),
        "requestedCapabilities": [str(x) for x in (row.get("requested_capabilities_json") or [])],
        "approvedCapabilities": [str(x) for x in (row.get("approved_capabilities_json") or [])],
        "isLkg": bool(row.get("is_lkg", False)),
        "crashCount": int(row.get("crash_count", 0)),
        "quarantineReason": row.get("quarantine_reason"),
        "revocationEpoch": int(row.get("revocation_epoch", 0)),
        "approvedAt": _iso_opt(row.get("approved_at")),
        "activatedAt": _iso_opt(row.get("activated_at")),
        "revokedAt": _iso_opt(row.get("revoked_at")),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _install_dto(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "packageKind": str(row["package_kind"]),
        "activeReleaseId": str(row["active_release_id"]) if row.get("active_release_id") else None,
        "lkgReleaseId": str(row["lkg_release_id"]) if row.get("lkg_release_id") else None,
        "previousReleaseId": str(row["previous_release_id"]) if row.get("previous_release_id") else None,
        "revocationEpoch": int(row["revocation_epoch"]),
        "revision": int(row["revision"]),
        "updatedAt": _iso(row["updated_at"]),
    }


def _revocation_dto(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "releaseId": str(row["release_id"]),
        "revocationEpoch": int(row["revocation_epoch"]),
        "reason": str(row["reason"]),
        "createdAt": _iso(row["created_at"]),
    }


def _validate_release_artifact_by_kind(package_kind: str, artifact: Mapping[str, Any]) -> None:
    res = validate_theme(artifact) if package_kind == "client-theme" else validate_surface(artifact)
    if not res.valid:
        raise UiCustomizationError(
            "ARTIFACT_VALIDATION_FAILED",
            422,
            {"rejectCode": str(res.reject_code), "message": res.message},
        )


def _check_not_revoked_or_quarantined(status: str) -> None:
    if status == "REVOKED":
        raise UiCustomizationError("RELEASE_REVOKED", 410)
    if status == "QUARANTINED":
        raise UiCustomizationError("RELEASE_QUARANTINED", 409)


class UiCustomizationStore(Protocol):
    def get_state(self, s: Scope) -> dict[str, Any]: ...
    def list_releases(
        self,
        s: Scope,
        *,
        package_kind: str | None = None,
        status: str | None = None,
        extension_id: str | None = None,
    ) -> list[dict[str, Any]]: ...
    def create_generation(
        self,
        s: Scope,
        *,
        package_kind: str,
        target_scope: str,
        prompt_text: str,
        extension_id: str,
        version: str,
        title: str,
        status: str,
        repair_attempts: int,
        error_log: list[dict[str, Any]],
        artifact: dict[str, Any] | None,
        artifact_sha256: str | None,
        requested_capabilities: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]: ...
    def approve_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
        approved_capabilities: list[str] | None = None,
    ) -> dict[str, Any]: ...
    def install_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]: ...
    def activate_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]: ...
    def disable_release(self, s: Scope, release_id: str) -> dict[str, Any]: ...
    def quarantine_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]: ...
    def revoke_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]: ...
    def rollback(
        self,
        s: Scope,
        *,
        package_kind: str,
        confirm_reauth: bool,
        target_release_id: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]: ...
    def export_release(self, s: Scope, release_id: str) -> dict[str, Any]: ...


class InMemoryUiCustomizationStore:
    """Thread-safe in-memory store for API unit tests mirroring PostgreSQL semantics."""

    def __init__(self) -> None:
        self.drafts: dict[str, dict[str, Any]] = {}
        self.releases: dict[str, dict[str, Any]] = {}
        self.installs: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.revocations: list[dict[str, Any]] = []

    @staticmethod
    def _scope_match(row: Mapping[str, Any], s: Scope) -> bool:
        return bool(
            row["tenant_id"] == s.tenant_id
            and row["owner_user_id"] == s.user_id
            and row["workspace_id"] == s.workspace_id
        )

    def _get_release(self, s: Scope, release_id: str) -> dict[str, Any]:
        row = self.releases.get(release_id)
        if row is None or not self._scope_match(row, s):
            raise UiCustomizationError("NOT_FOUND", 404)
        return row

    def _ensure_install(self, s: Scope, package_kind: str) -> dict[str, Any]:
        key = (s.tenant_id, s.user_id, s.workspace_id, package_kind)
        existing = self.installs.get(key)
        if existing is not None:
            return existing
        other_epochs = [
            int(v["revocation_epoch"])
            for (t, u, w, _), v in self.installs.items()
            if t == s.tenant_id and u == s.user_id and w == s.workspace_id
        ]
        max_epoch = max(other_epochs, default=1)
        row = {
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "package_kind": package_kind,
            "active_release_id": None,
            "lkg_release_id": None,
            "previous_release_id": None,
            "revocation_epoch": max_epoch,
            "revision": 1,
            "updated_at": _now_utc(),
        }
        self.installs[key] = row
        return row

    def _workspace_revocation_epoch(self, s: Scope) -> int:
        epochs = [
            int(v["revocation_epoch"])
            for (t, u, w, _), v in self.installs.items()
            if t == s.tenant_id and u == s.user_id and w == s.workspace_id
        ]
        return max(epochs, default=1)

    def get_state(self, s: Scope) -> dict[str, Any]:
        theme_slot = self.installs.get((s.tenant_id, s.user_id, s.workspace_id, "client-theme"))
        active_theme: dict[str, Any] | None = None
        lkg_theme: dict[str, Any] | None = None
        if theme_slot is not None:
            if theme_slot["active_release_id"]:
                rel = self.releases.get(theme_slot["active_release_id"])
                if rel and rel["status"] == "ACTIVE" and self._scope_match(rel, s):
                    active_theme = _release_dto(rel)
            if theme_slot["lkg_release_id"]:
                lkg = self.releases.get(theme_slot["lkg_release_id"])
                if lkg and lkg["status"] not in ("REVOKED", "QUARANTINED") and self._scope_match(lkg, s):
                    lkg_theme = _release_dto(lkg)

        active_widgets = [
            _release_dto(r)
            for r in sorted(self.releases.values(), key=lambda x: str(x["created_at"]), reverse=True)
            if self._scope_match(r, s) and r["package_kind"] == "client-ui" and r["status"] == "ACTIVE"
        ]
        quarantine_events = [
            {
                "releaseId": str(r["id"]),
                "extensionId": str(r["extension_id"]),
                "packageKind": str(r["package_kind"]),
                "crashCount": int(r["crash_count"]),
                "reason": r.get("quarantine_reason"),
                "updatedAt": _iso(r["updated_at"]),
            }
            for r in sorted(self.releases.values(), key=lambda x: str(x["updated_at"]), reverse=True)
            if self._scope_match(r, s) and r["status"] == "QUARANTINED"
        ]
        return {
            "schemaVersion": "1.0",
            "activeThemeRelease": active_theme,
            "activeWidgetReleases": active_widgets,
            "lkgThemeRelease": lkg_theme,
            "revocationEpoch": self._workspace_revocation_epoch(s),
            "quarantineEvents": quarantine_events,
            "policy": {
                "wasmEnabled": False,
                "tier2DisabledReason": "WASM_DISABLED_WAVE5",
            },
        }

    def list_releases(
        self,
        s: Scope,
        *,
        package_kind: str | None = None,
        status: str | None = None,
        extension_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = [r for r in self.releases.values() if self._scope_match(r, s)]
        if package_kind is not None:
            rows = [r for r in rows if r["package_kind"] == package_kind]
        if status is not None:
            rows = [r for r in rows if r["status"] == status]
        if extension_id is not None:
            rows = [r for r in rows if r["extension_id"] == extension_id]
        rows.sort(key=lambda r: (r["created_at"], r["id"]), reverse=True)
        return [_release_dto(r) for r in rows]

    def create_generation(
        self,
        s: Scope,
        *,
        package_kind: str,
        target_scope: str,
        prompt_text: str,
        extension_id: str,
        version: str,
        title: str,
        status: str,
        repair_attempts: int,
        error_log: list[dict[str, Any]],
        artifact: dict[str, Any] | None,
        artifact_sha256: str | None,
        requested_capabilities: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        now = _now_utc()
        draft_id = uuid7()
        draft = {
            "id": draft_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "package_kind": package_kind,
            "target_scope": target_scope,
            "prompt_text": prompt_text,
            "status": status,
            "repair_attempts": repair_attempts,
            "error_log_json": copy.deepcopy(error_log),
            "candidate_artifact_json": copy.deepcopy(artifact) if artifact else None,
            "capability_requests_json": list(requested_capabilities),
            "artifact_sha256": artifact_sha256,
            "created_at": now,
            "updated_at": now,
        }
        self.drafts[draft_id] = draft

        release_dto: dict[str, Any] | None = None
        if package_kind in RELEASE_PACKAGE_KINDS and not (status == "REJECTED" and artifact is None):
            rel_id = uuid7()
            rel = {
                "id": rel_id,
                "draft_id": draft_id,
                "tenant_id": s.tenant_id,
                "owner_user_id": s.user_id,
                "workspace_id": s.workspace_id,
                "package_kind": package_kind,
                "extension_id": extension_id,
                "version": version,
                "title": title,
                "status": status,
                "artifact_json": copy.deepcopy(artifact or {}),
                "artifact_sha256": artifact_sha256,
                "requested_capabilities_json": list(requested_capabilities),
                "approved_capabilities_json": [],
                "is_lkg": False,
                "crash_count": 0,
                "quarantine_reason": None,
                "revocation_epoch": 0,
                "approved_at": None,
                "activated_at": None,
                "revoked_at": None,
                "created_at": now,
                "updated_at": now,
            }
            self.releases[rel_id] = rel
            release_dto = _release_dto(rel)
        return _draft_dto(draft), release_dto

    def approve_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
        approved_capabilities: list[str] | None = None,
    ) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        _check_not_revoked_or_quarantined(rel["status"])
        if rel["status"] != "PREVIEW_READY":
            raise UiCustomizationError("INVALID_STATE_TRANSITION", 409, {"status": rel["status"]})

        verify_artifact_sha256(
            rel["artifact_json"],
            expected_sha256,
            stored_sha256=rel["artifact_sha256"],
        )
        _validate_release_artifact_by_kind(rel["package_kind"], rel["artifact_json"])

        req_caps = [str(c) for c in rel["requested_capabilities_json"]]
        if approved_capabilities is not None:
            validated_approved = validate_requested_capabilities(
                approved_capabilities, package_kind=rel["package_kind"]
            )
            if set(validated_approved) != set(req_caps):
                raise UiCustomizationError(
                    "CAPABILITY_REAPPROVAL_REQUIRED",
                    409,
                    {"requestedCapabilities": req_caps, "approvedCapabilities": validated_approved},
                )
            final_approved = list(req_caps)
        else:
            # Check if an earlier release of the same extension had fewer capabilities
            prior_caps: set[str] | None = None
            for other in self.releases.values():
                if (
                    self._scope_match(other, s)
                    and other["id"] != rel["id"]
                    and other["extension_id"] == rel["extension_id"]
                    and other["status"] in ("USER_APPROVED", "INSTALLED_DISABLED", "ACTIVE", "DISABLED")
                ):
                    cand = {str(c) for c in other["approved_capabilities_json"]}
                    if prior_caps is None or len(cand) > len(prior_caps):
                        prior_caps = cand
            if prior_caps is not None and not set(req_caps).issubset(prior_caps):
                raise UiCustomizationError(
                    "CAPABILITY_REAPPROVAL_REQUIRED",
                    409,
                    {"requestedCapabilities": req_caps, "previousCapabilities": sorted(prior_caps)},
                )
            final_approved = list(req_caps)

        now = _now_utc()
        rel["status"] = "USER_APPROVED"
        rel["approved_capabilities_json"] = final_approved
        rel["approved_at"] = now
        rel["updated_at"] = now
        return _release_dto(rel)

    def install_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        _check_not_revoked_or_quarantined(rel["status"])
        if rel["status"] != "USER_APPROVED":
            raise UiCustomizationError("RELEASE_NOT_APPROVED", 409, {"status": rel["status"]})

        verify_artifact_sha256(
            rel["artifact_json"],
            expected_sha256,
            stored_sha256=rel["artifact_sha256"],
        )
        rel["status"] = "INSTALLED_DISABLED"
        rel["updated_at"] = _now_utc()
        return _release_dto(rel)

    def activate_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        rel = self._get_release(s, release_id)
        _check_not_revoked_or_quarantined(rel["status"])
        if rel["status"] not in ("INSTALLED_DISABLED", "DISABLED", "ACTIVE"):
            raise UiCustomizationError("RELEASE_NOT_INSTALLED", 409, {"status": rel["status"]})

        verify_artifact_sha256(
            rel["artifact_json"],
            expected_sha256,
            stored_sha256=rel["artifact_sha256"],
        )
        _validate_release_artifact_by_kind(rel["package_kind"], rel["artifact_json"])

        req_set = {str(c) for c in rel["requested_capabilities_json"]}
        app_set = {str(c) for c in rel["approved_capabilities_json"]}
        if not req_set.issubset(app_set) or req_set != app_set:
            raise UiCustomizationError(
                "CAPABILITY_REAPPROVAL_REQUIRED",
                409,
                {"requestedCapabilities": sorted(req_set), "approvedCapabilities": sorted(app_set)},
            )

        now = _now_utc()
        slot = self._ensure_install(s, rel["package_kind"])
        prev_id: str | None = None

        if rel["package_kind"] == "client-theme":
            for other in self.releases.values():
                if (
                    self._scope_match(other, s)
                    and other["package_kind"] == "client-theme"
                    and other["id"] != rel["id"]
                    and other["status"] == "ACTIVE"
                ):
                    other["status"] = "DISABLED"
                    other["updated_at"] = now
                    prev_id = other["id"]
        else:
            for other in self.releases.values():
                if (
                    self._scope_match(other, s)
                    and other["package_kind"] == "client-ui"
                    and other["extension_id"] == rel["extension_id"]
                    and other["id"] != rel["id"]
                    and other["status"] == "ACTIVE"
                ):
                    other["status"] = "DISABLED"
                    other["updated_at"] = now
                    prev_id = other["id"]

        if prev_id is None and slot["active_release_id"] and slot["active_release_id"] != rel["id"]:
            cand_prev = self.releases.get(slot["active_release_id"])
            if cand_prev and cand_prev["status"] not in ("REVOKED", "QUARANTINED"):
                prev_id = cand_prev["id"]

        if prev_id is not None:
            slot["previous_release_id"] = prev_id
            slot["lkg_release_id"] = prev_id
            for other in self.releases.values():
                if self._scope_match(other, s) and other["package_kind"] == rel["package_kind"]:
                    other["is_lkg"] = other["id"] == prev_id
        elif slot["lkg_release_id"] is None:
            slot["lkg_release_id"] = rel["id"]
            rel["is_lkg"] = True

        rel["status"] = "ACTIVE"
        rel["activated_at"] = now
        rel["updated_at"] = now
        slot["active_release_id"] = rel["id"]
        slot["revision"] = int(slot["revision"]) + 1
        slot["updated_at"] = now
        return _release_dto(rel), _install_dto(slot)

    def disable_release(self, s: Scope, release_id: str) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        _check_not_revoked_or_quarantined(rel["status"])
        if rel["status"] not in ("ACTIVE", "INSTALLED_DISABLED", "DISABLED"):
            raise UiCustomizationError("INVALID_STATE_TRANSITION", 409, {"status": rel["status"]})

        now = _now_utc()
        rel["status"] = "DISABLED"
        rel["updated_at"] = now
        slot = self._ensure_install(s, rel["package_kind"])
        if slot["active_release_id"] == rel["id"]:
            slot["active_release_id"] = None
            slot["revision"] = int(slot["revision"]) + 1
            slot["updated_at"] = now
        return _release_dto(rel)

    def quarantine_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        if rel["status"] == "REVOKED":
            raise UiCustomizationError("RELEASE_REVOKED", 410)

        now = _now_utc()
        was_active = rel["status"] == "ACTIVE"
        rel["status"] = "QUARANTINED"
        rel["crash_count"] = int(rel["crash_count"]) + 1
        rel["quarantine_reason"] = reason[:1000]
        rel["is_lkg"] = False
        rel["updated_at"] = now

        slot = self._ensure_install(s, rel["package_kind"])
        if slot["lkg_release_id"] == rel["id"]:
            slot["lkg_release_id"] = None

        restored_dto: dict[str, Any] | None = None
        if slot["active_release_id"] == rel["id"] or was_active:
            lkg_id = slot["lkg_release_id"]
            lkg_rel = self.releases.get(lkg_id) if lkg_id else None
            if (
                lkg_rel is not None
                and self._scope_match(lkg_rel, s)
                and lkg_rel["status"] not in ("REVOKED", "QUARANTINED")
            ):
                verify_artifact_sha256(lkg_rel["artifact_json"], stored_sha256=lkg_rel["artifact_sha256"])
                lkg_rel["status"] = "ACTIVE"
                lkg_rel["activated_at"] = now
                lkg_rel["updated_at"] = now
                slot["active_release_id"] = lkg_rel["id"]
                restored_dto = _release_dto(lkg_rel)
            else:
                slot["active_release_id"] = None
            slot["revision"] = int(slot["revision"]) + 1
            slot["updated_at"] = now

        return {
            "release": _release_dto(rel),
            "restoredRelease": restored_dto,
            "fallbackToBuiltin": restored_dto is None,
            "install": _install_dto(slot),
        }

    def revoke_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        now = _now_utc()
        slot = self._ensure_install(s, rel["package_kind"])
        new_epoch = self._workspace_revocation_epoch(s) + 1
        for (t, u, w, _), inst in self.installs.items():
            if t == s.tenant_id and u == s.user_id and w == s.workspace_id:
                inst["revocation_epoch"] = new_epoch
                inst["updated_at"] = now

        rel["status"] = "REVOKED"
        rel["revoked_at"] = now
        rel["is_lkg"] = False
        rel["revocation_epoch"] = new_epoch
        rel["updated_at"] = now

        if slot["active_release_id"] == rel["id"]:
            slot["active_release_id"] = None
        if slot["lkg_release_id"] == rel["id"]:
            slot["lkg_release_id"] = None
        if slot["previous_release_id"] == rel["id"]:
            slot["previous_release_id"] = None
        slot["revision"] = int(slot["revision"]) + 1
        slot["updated_at"] = now

        rev_id = uuid7()
        rev_row = {
            "id": rev_id,
            "tenant_id": s.tenant_id,
            "owner_user_id": s.user_id,
            "workspace_id": s.workspace_id,
            "release_id": rel["id"],
            "revocation_epoch": new_epoch,
            "reason": reason[:1000],
            "created_at": now,
        }
        self.revocations.append(rev_row)
        return {
            "release": _release_dto(rel),
            "revocationEpoch": new_epoch,
            "revocation": _revocation_dto(rev_row),
        }

    def rollback(
        self,
        s: Scope,
        *,
        package_kind: str,
        confirm_reauth: bool,
        target_release_id: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if confirm_reauth is not True:
            raise UiCustomizationError("REAUTH_REQUIRED", 403)
        if package_kind not in RELEASE_PACKAGE_KINDS:
            raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)

        now = _now_utc()
        slot = self._ensure_install(s, package_kind)
        current_active_id = slot["active_release_id"]

        chosen_id: str | None = target_release_id
        if chosen_id is None:
            lkg_id = slot["lkg_release_id"]
            if lkg_id and lkg_id != current_active_id:
                chosen_id = lkg_id
            elif slot["previous_release_id"] and slot["previous_release_id"] != current_active_id:
                chosen_id = slot["previous_release_id"]

        if chosen_id is None:
            if current_active_id and current_active_id in self.releases:
                cur = self.releases[current_active_id]
                if cur["status"] == "ACTIVE":
                    cur["status"] = "DISABLED"
                    cur["updated_at"] = now
            slot["previous_release_id"] = current_active_id
            slot["active_release_id"] = None
            slot["revision"] = int(slot["revision"]) + 1
            slot["updated_at"] = now
            return {
                "activeRelease": None,
                "previousReleaseId": current_active_id,
                "restoredTo": "builtin",
                "install": _install_dto(slot),
            }

        target = self._get_release(s, chosen_id)
        if target["package_kind"] != package_kind:
            raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)
        _check_not_revoked_or_quarantined(target["status"])
        if target["status"] not in ("USER_APPROVED", "INSTALLED_DISABLED", "DISABLED", "ACTIVE"):
            raise UiCustomizationError("RELEASE_NOT_APPROVED", 409, {"status": target["status"]})

        verify_artifact_sha256(target["artifact_json"], expected_sha256, stored_sha256=target["artifact_sha256"])
        _validate_release_artifact_by_kind(target["package_kind"], target["artifact_json"])

        if current_active_id and current_active_id != target["id"] and current_active_id in self.releases:
            cur = self.releases[current_active_id]
            if cur["status"] == "ACTIVE":
                cur["status"] = "DISABLED"
                cur["updated_at"] = now

        target["status"] = "ACTIVE"
        target["activated_at"] = now
        target["updated_at"] = now
        slot["previous_release_id"] = current_active_id
        slot["active_release_id"] = target["id"]
        slot["revision"] = int(slot["revision"]) + 1
        slot["updated_at"] = now

        return {
            "activeRelease": _release_dto(target),
            "previousReleaseId": current_active_id,
            "restoredTo": target["id"],
            "install": _install_dto(slot),
        }

    def export_release(self, s: Scope, release_id: str) -> dict[str, Any]:
        rel = self._get_release(s, release_id)
        return sanitize_release_export(_release_dto(rel))


class PostgresUiCustomizationStore:
    """PostgreSQL store enforcing `db.tx(tenant=s.tenant_id)` + `set_config('aiagent.owner_user_id', s.user_id, true)`."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def _begin_owner_tx(self, s: Scope) -> Any:
        return self._db.tx(tenant=s.tenant_id)

    @staticmethod
    def _set_owner(c: Any, s: Scope) -> None:
        c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (s.user_id,))

    def _get_release_row(self, c: Any, s: Scope, release_id: str, *, for_update: bool = False) -> dict[str, Any]:
        suffix = " FOR UPDATE" if for_update else ""
        row = c.execute(
            "SELECT * FROM agent.ui_customization_releases"
            " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s" + suffix,
            (release_id, s.tenant_id, s.user_id, s.workspace_id),
        ).fetchone()
        if row is None:
            raise UiCustomizationError("NOT_FOUND", 404)
        return dict(row)

    def _ensure_install_row(self, c: Any, s: Scope, package_kind: str) -> dict[str, Any]:
        epoch_row = c.execute(
            "SELECT COALESCE(MAX(revocation_epoch), 1) AS max_epoch"
            " FROM agent.ui_customization_installs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
            (s.tenant_id, s.user_id, s.workspace_id),
        ).fetchone()
        base_epoch = max(1, int(epoch_row["max_epoch"])) if epoch_row else 1
        c.execute(
            "INSERT INTO agent.ui_customization_installs"
            " (tenant_id, owner_user_id, workspace_id, package_kind, revocation_epoch)"
            " VALUES (%s,%s,%s,%s,%s)"
            " ON CONFLICT (tenant_id, owner_user_id, workspace_id, package_kind) DO NOTHING",
            (s.tenant_id, s.user_id, s.workspace_id, package_kind, base_epoch),
        )
        row = c.execute(
            "SELECT * FROM agent.ui_customization_installs"
            " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s"
            " FOR UPDATE",
            (s.tenant_id, s.user_id, s.workspace_id, package_kind),
        ).fetchone()
        assert row is not None
        return dict(row)

    def get_state(self, s: Scope) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            installs = c.execute(
                "SELECT * FROM agent.ui_customization_installs"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            theme_slot = next((r for r in installs if r["package_kind"] == "client-theme"), None)
            max_epoch = max((int(r["revocation_epoch"]) for r in installs), default=1)

            active_theme: dict[str, Any] | None = None
            lkg_theme: dict[str, Any] | None = None
            if theme_slot is not None:
                if theme_slot.get("active_release_id"):
                    r = c.execute(
                        "SELECT * FROM agent.ui_customization_releases"
                        " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND status='ACTIVE'",
                        (theme_slot["active_release_id"], s.tenant_id, s.user_id, s.workspace_id),
                    ).fetchone()
                    if r is not None:
                        active_theme = _release_dto(r)
                if theme_slot.get("lkg_release_id"):
                    lkg = c.execute(
                        "SELECT * FROM agent.ui_customization_releases"
                        " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " AND status NOT IN ('REVOKED','QUARANTINED')",
                        (theme_slot["lkg_release_id"], s.tenant_id, s.user_id, s.workspace_id),
                    ).fetchone()
                    if lkg is not None:
                        lkg_theme = _release_dto(lkg)

            widget_rows = c.execute(
                "SELECT * FROM agent.ui_customization_releases"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " AND package_kind='client-ui' AND status='ACTIVE'"
                " ORDER BY created_at DESC",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            q_rows = c.execute(
                "SELECT id, extension_id, package_kind, crash_count, quarantine_reason, updated_at"
                " FROM agent.ui_customization_releases"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND status='QUARANTINED'"
                " ORDER BY updated_at DESC LIMIT 20",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchall()
            return {
                "schemaVersion": "1.0",
                "activeThemeRelease": active_theme,
                "activeWidgetReleases": [_release_dto(r) for r in widget_rows],
                "lkgThemeRelease": lkg_theme,
                "revocationEpoch": max_epoch,
                "quarantineEvents": [
                    {
                        "releaseId": str(r["id"]),
                        "extensionId": str(r["extension_id"]),
                        "packageKind": str(r["package_kind"]),
                        "crashCount": int(r["crash_count"]),
                        "reason": r.get("quarantine_reason"),
                        "updatedAt": _iso(r["updated_at"]),
                    }
                    for r in q_rows
                ],
                "policy": {
                    "wasmEnabled": False,
                    "tier2DisabledReason": "WASM_DISABLED_WAVE5",
                },
            }

    def list_releases(
        self,
        s: Scope,
        *,
        package_kind: str | None = None,
        status: str | None = None,
        extension_id: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["tenant_id=%s", "owner_user_id=%s", "workspace_id=%s"]
        params: list[Any] = [s.tenant_id, s.user_id, s.workspace_id]
        if package_kind is not None:
            where.append("package_kind=%s")
            params.append(package_kind)
        if status is not None:
            where.append("status=%s")
            params.append(status)
        if extension_id is not None:
            where.append("extension_id=%s")
            params.append(extension_id)
        sql = f"SELECT * FROM agent.ui_customization_releases WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC"
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rows = c.execute(sql, tuple(params)).fetchall()
            return [_release_dto(r) for r in rows]

    def create_generation(
        self,
        s: Scope,
        *,
        package_kind: str,
        target_scope: str,
        prompt_text: str,
        extension_id: str,
        version: str,
        title: str,
        status: str,
        repair_attempts: int,
        error_log: list[dict[str, Any]],
        artifact: dict[str, Any] | None,
        artifact_sha256: str | None,
        requested_capabilities: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        draft_id = uuid7()
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            d_row = c.execute(
                "INSERT INTO agent.ui_customization_drafts"
                " (id, tenant_id, owner_user_id, workspace_id, package_kind, target_scope,"
                "  prompt_text, status, repair_attempts, error_log_json, candidate_artifact_json,"
                "  capability_requests_json, artifact_sha256)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                " RETURNING *",
                (
                    draft_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    package_kind,
                    target_scope,
                    prompt_text,
                    status,
                    repair_attempts,
                    Jsonb(error_log),
                    Jsonb(artifact) if artifact else None,
                    Jsonb(requested_capabilities),
                    artifact_sha256,
                ),
            ).fetchone()
            assert d_row is not None
            release_dto: dict[str, Any] | None = None
            if package_kind in RELEASE_PACKAGE_KINDS and not (status == "REJECTED" and artifact is None):
                rel_id = uuid7()
                r_row = c.execute(
                    "INSERT INTO agent.ui_customization_releases"
                    " (id, draft_id, tenant_id, owner_user_id, workspace_id, package_kind,"
                    "  extension_id, version, title, status, artifact_json, artifact_sha256,"
                    "  requested_capabilities_json)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " RETURNING *",
                    (
                        rel_id,
                        draft_id,
                        s.tenant_id,
                        s.user_id,
                        s.workspace_id,
                        package_kind,
                        extension_id,
                        version,
                        title,
                        status,
                        Jsonb(artifact or {}),
                        artifact_sha256,
                        Jsonb(requested_capabilities),
                    ),
                ).fetchone()
                assert r_row is not None
                release_dto = _release_dto(r_row)
            return _draft_dto(d_row), release_dto

    def approve_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
        approved_capabilities: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            _check_not_revoked_or_quarantined(str(rel["status"]))
            if rel["status"] != "PREVIEW_READY":
                raise UiCustomizationError("INVALID_STATE_TRANSITION", 409, {"status": rel["status"]})

            artifact = dict(rel["artifact_json"] or {})
            verify_artifact_sha256(artifact, expected_sha256, stored_sha256=rel.get("artifact_sha256"))
            _validate_release_artifact_by_kind(str(rel["package_kind"]), artifact)

            req_caps = [str(x) for x in (rel.get("requested_capabilities_json") or [])]
            if approved_capabilities is not None:
                validated_approved = validate_requested_capabilities(
                    approved_capabilities, package_kind=str(rel["package_kind"])
                )
                if set(validated_approved) != set(req_caps):
                    raise UiCustomizationError(
                        "CAPABILITY_REAPPROVAL_REQUIRED",
                        409,
                        {"requestedCapabilities": req_caps, "approvedCapabilities": validated_approved},
                    )
                final_approved = list(req_caps)
            else:
                prior_rows = c.execute(
                    "SELECT approved_capabilities_json FROM agent.ui_customization_releases"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND extension_id=%s AND id<>%s"
                    " AND status IN ('USER_APPROVED','INSTALLED_DISABLED','ACTIVE','DISABLED')",
                    (s.tenant_id, s.user_id, s.workspace_id, rel["extension_id"], rel["id"]),
                ).fetchall()
                prior_caps: set[str] | None = None
                for pr in prior_rows:
                    cand = {str(x) for x in (pr.get("approved_capabilities_json") or [])}
                    if prior_caps is None or len(cand) > len(prior_caps):
                        prior_caps = cand
                if prior_caps is not None and not set(req_caps).issubset(prior_caps):
                    raise UiCustomizationError(
                        "CAPABILITY_REAPPROVAL_REQUIRED",
                        409,
                        {"requestedCapabilities": req_caps, "previousCapabilities": sorted(prior_caps)},
                    )
                final_approved = list(req_caps)

            updated = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='USER_APPROVED', approved_capabilities_json=%s, approved_at=now(), updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (Jsonb(final_approved), release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert updated is not None
            return _release_dto(updated)

    def install_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            _check_not_revoked_or_quarantined(str(rel["status"]))
            if rel["status"] != "USER_APPROVED":
                raise UiCustomizationError("RELEASE_NOT_APPROVED", 409, {"status": rel["status"]})

            artifact = dict(rel["artifact_json"] or {})
            verify_artifact_sha256(artifact, expected_sha256, stored_sha256=rel.get("artifact_sha256"))
            updated = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='INSTALLED_DISABLED', updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert updated is not None
            return _release_dto(updated)

    def activate_release(
        self,
        s: Scope,
        release_id: str,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            _check_not_revoked_or_quarantined(str(rel["status"]))
            if rel["status"] not in ("INSTALLED_DISABLED", "DISABLED", "ACTIVE"):
                raise UiCustomizationError("RELEASE_NOT_INSTALLED", 409, {"status": rel["status"]})

            artifact = dict(rel["artifact_json"] or {})
            verify_artifact_sha256(artifact, expected_sha256, stored_sha256=rel.get("artifact_sha256"))
            _validate_release_artifact_by_kind(str(rel["package_kind"]), artifact)

            req_set = {str(x) for x in (rel.get("requested_capabilities_json") or [])}
            app_set = {str(x) for x in (rel.get("approved_capabilities_json") or [])}
            if not req_set.issubset(app_set) or req_set != app_set:
                raise UiCustomizationError(
                    "CAPABILITY_REAPPROVAL_REQUIRED",
                    409,
                    {"requestedCapabilities": sorted(req_set), "approvedCapabilities": sorted(app_set)},
                )

            kind = str(rel["package_kind"])
            slot = self._ensure_install_row(c, s, kind)

            if kind == "client-theme":
                prev_rows = c.execute(
                    "UPDATE agent.ui_customization_releases"
                    " SET status='DISABLED', updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND package_kind='client-theme' AND id<>%s AND status='ACTIVE'"
                    " RETURNING id",
                    (s.tenant_id, s.user_id, s.workspace_id, release_id),
                ).fetchall()
            else:
                prev_rows = c.execute(
                    "UPDATE agent.ui_customization_releases"
                    " SET status='DISABLED', updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND package_kind='client-ui' AND extension_id=%s AND id<>%s AND status='ACTIVE'"
                    " RETURNING id",
                    (s.tenant_id, s.user_id, s.workspace_id, rel["extension_id"], release_id),
                ).fetchall()

            prev_id: str | None = str(prev_rows[0]["id"]) if prev_rows else None
            if prev_id is None and slot.get("active_release_id") and str(slot["active_release_id"]) != release_id:
                cand_prev = c.execute(
                    "SELECT id FROM agent.ui_customization_releases"
                    " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND status NOT IN ('REVOKED','QUARANTINED')",
                    (slot["active_release_id"], s.tenant_id, s.user_id, s.workspace_id),
                ).fetchone()
                if cand_prev is not None:
                    prev_id = str(cand_prev["id"])

            new_lkg_id = slot.get("lkg_release_id")
            new_prev_id = slot.get("previous_release_id")
            if prev_id is not None:
                new_prev_id = prev_id
                new_lkg_id = prev_id
                c.execute(
                    "UPDATE agent.ui_customization_releases"
                    " SET is_lkg=(id=%s), updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s",
                    (prev_id, s.tenant_id, s.user_id, s.workspace_id, kind),
                )
            elif new_lkg_id is None:
                new_lkg_id = release_id
                c.execute(
                    "UPDATE agent.ui_customization_releases SET is_lkg=true"
                    " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (release_id, s.tenant_id, s.user_id, s.workspace_id),
                )

            updated_rel = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='ACTIVE', activated_at=now(), updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert updated_rel is not None

            updated_slot = c.execute(
                "UPDATE agent.ui_customization_installs"
                " SET active_release_id=%s, lkg_release_id=%s, previous_release_id=%s,"
                " revision=revision+1, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s"
                " RETURNING *",
                (
                    release_id,
                    new_lkg_id,
                    new_prev_id,
                    s.tenant_id,
                    s.user_id,
                    s.workspace_id,
                    kind,
                ),
            ).fetchone()
            assert updated_slot is not None
            return _release_dto(updated_rel), _install_dto(updated_slot)

    def disable_release(self, s: Scope, release_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            _check_not_revoked_or_quarantined(str(rel["status"]))
            if rel["status"] not in ("ACTIVE", "INSTALLED_DISABLED", "DISABLED"):
                raise UiCustomizationError("INVALID_STATE_TRANSITION", 409, {"status": rel["status"]})

            updated = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='DISABLED', updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert updated is not None
            slot = self._ensure_install_row(c, s, str(rel["package_kind"]))
            if slot.get("active_release_id") == release_id:
                c.execute(
                    "UPDATE agent.ui_customization_installs"
                    " SET active_release_id=NULL, revision=revision+1, updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s",
                    (s.tenant_id, s.user_id, s.workspace_id, rel["package_kind"]),
                )
            return _release_dto(updated)

    def quarantine_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            if rel["status"] == "REVOKED":
                raise UiCustomizationError("RELEASE_REVOKED", 410)
            was_active = rel["status"] == "ACTIVE"
            kind = str(rel["package_kind"])

            q_rel = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='QUARANTINED', crash_count=crash_count+1, quarantine_reason=%s,"
                " is_lkg=false, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (reason[:1000], release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert q_rel is not None

            slot = self._ensure_install_row(c, s, kind)
            lkg_id = slot.get("lkg_release_id")
            if lkg_id == release_id:
                lkg_id = None

            restored_dto: dict[str, Any] | None = None
            new_active_id = slot.get("active_release_id")
            new_rev = int(slot["revision"])
            if slot.get("active_release_id") == release_id or was_active:
                new_active_id = None
                if lkg_id is not None:
                    lkg_row = c.execute(
                        "SELECT * FROM agent.ui_customization_releases"
                        " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                        " AND status NOT IN ('REVOKED','QUARANTINED')"
                        " FOR UPDATE",
                        (lkg_id, s.tenant_id, s.user_id, s.workspace_id),
                    ).fetchone()
                    if lkg_row is not None:
                        verify_artifact_sha256(
                            dict(lkg_row["artifact_json"] or {}),
                            stored_sha256=lkg_row.get("artifact_sha256"),
                        )
                        restored_row = c.execute(
                            "UPDATE agent.ui_customization_releases"
                            " SET status='ACTIVE', activated_at=now(), updated_at=now()"
                            " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                            " RETURNING *",
                            (lkg_id, s.tenant_id, s.user_id, s.workspace_id),
                        ).fetchone()
                        if restored_row is not None:
                            restored_dto = _release_dto(restored_row)
                            new_active_id = str(lkg_id)
                new_rev += 1

            updated_slot = c.execute(
                "UPDATE agent.ui_customization_installs"
                " SET active_release_id=%s, lkg_release_id=%s, revision=%s, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s"
                " RETURNING *",
                (new_active_id, lkg_id, new_rev, s.tenant_id, s.user_id, s.workspace_id, kind),
            ).fetchone()
            assert updated_slot is not None
            return {
                "release": _release_dto(q_rel),
                "restoredRelease": restored_dto,
                "fallbackToBuiltin": restored_dto is None,
                "install": _install_dto(updated_slot),
            }

    def revoke_release(self, s: Scope, release_id: str, *, reason: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id, for_update=True)
            kind = str(rel["package_kind"])
            self._ensure_install_row(c, s, kind)

            epoch_row = c.execute(
                "SELECT COALESCE(MAX(revocation_epoch), 1) AS max_epoch"
                " FROM agent.ui_customization_installs"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                (s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            new_epoch = (int(epoch_row["max_epoch"]) if epoch_row else 1) + 1

            c.execute(
                "UPDATE agent.ui_customization_installs"
                " SET revocation_epoch=%s, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s",
                (new_epoch, s.tenant_id, s.user_id, s.workspace_id),
            )
            c.execute(
                "UPDATE agent.ui_customization_installs"
                " SET active_release_id = CASE WHEN active_release_id=%s THEN NULL ELSE active_release_id END,"
                " lkg_release_id = CASE WHEN lkg_release_id=%s THEN NULL ELSE lkg_release_id END,"
                " previous_release_id = CASE WHEN previous_release_id=%s THEN NULL ELSE previous_release_id END,"
                " revision=revision+1, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s",
                (release_id, release_id, release_id, s.tenant_id, s.user_id, s.workspace_id, kind),
            )
            rev_rel = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='REVOKED', revoked_at=now(), is_lkg=false, revocation_epoch=%s, updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (new_epoch, release_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert rev_rel is not None

            rev_id = uuid7()
            rev_rec = c.execute(
                "INSERT INTO agent.ui_customization_revocations"
                " (id, tenant_id, owner_user_id, workspace_id, release_id, revocation_epoch, reason)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s)"
                " RETURNING *",
                (rev_id, s.tenant_id, s.user_id, s.workspace_id, release_id, new_epoch, reason[:1000]),
            ).fetchone()
            assert rev_rec is not None
            return {
                "release": _release_dto(rev_rel),
                "revocationEpoch": new_epoch,
                "revocation": _revocation_dto(rev_rec),
            }

    def rollback(
        self,
        s: Scope,
        *,
        package_kind: str,
        confirm_reauth: bool,
        target_release_id: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if confirm_reauth is not True:
            raise UiCustomizationError("REAUTH_REQUIRED", 403)
        if package_kind not in RELEASE_PACKAGE_KINDS:
            raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)

        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            slot = self._ensure_install_row(c, s, package_kind)
            current_active_id: str | None = str(slot["active_release_id"]) if slot.get("active_release_id") else None

            chosen_id: str | None = target_release_id
            if chosen_id is None:
                lkg_id = str(slot["lkg_release_id"]) if slot.get("lkg_release_id") else None
                prev_id = str(slot["previous_release_id"]) if slot.get("previous_release_id") else None
                if lkg_id and lkg_id != current_active_id:
                    chosen_id = lkg_id
                elif prev_id and prev_id != current_active_id:
                    chosen_id = prev_id

            if chosen_id is None:
                if current_active_id is not None:
                    c.execute(
                        "UPDATE agent.ui_customization_releases"
                        " SET status='DISABLED', updated_at=now()"
                        " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND status='ACTIVE'",
                        (current_active_id, s.tenant_id, s.user_id, s.workspace_id),
                    )
                updated_slot = c.execute(
                    "UPDATE agent.ui_customization_installs"
                    " SET active_release_id=NULL, previous_release_id=%s, revision=revision+1, updated_at=now()"
                    " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s"
                    " RETURNING *",
                    (current_active_id, s.tenant_id, s.user_id, s.workspace_id, package_kind),
                ).fetchone()
                assert updated_slot is not None
                return {
                    "activeRelease": None,
                    "previousReleaseId": current_active_id,
                    "restoredTo": "builtin",
                    "install": _install_dto(updated_slot),
                }

            target = self._get_release_row(c, s, chosen_id, for_update=True)
            if str(target["package_kind"]) != package_kind:
                raise UiCustomizationError("INVALID_PACKAGE_KIND", 422)
            _check_not_revoked_or_quarantined(str(target["status"]))
            if target["status"] not in ("USER_APPROVED", "INSTALLED_DISABLED", "DISABLED", "ACTIVE"):
                raise UiCustomizationError("RELEASE_NOT_APPROVED", 409, {"status": target["status"]})

            artifact = dict(target["artifact_json"] or {})
            verify_artifact_sha256(artifact, expected_sha256, stored_sha256=target.get("artifact_sha256"))
            _validate_release_artifact_by_kind(str(target["package_kind"]), artifact)

            if current_active_id is not None and current_active_id != chosen_id:
                c.execute(
                    "UPDATE agent.ui_customization_releases"
                    " SET status='DISABLED', updated_at=now()"
                    " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND status='ACTIVE'",
                    (current_active_id, s.tenant_id, s.user_id, s.workspace_id),
                )

            restored_rel = c.execute(
                "UPDATE agent.ui_customization_releases"
                " SET status='ACTIVE', activated_at=now(), updated_at=now()"
                " WHERE id=%s AND tenant_id=%s AND owner_user_id=%s AND workspace_id=%s"
                " RETURNING *",
                (chosen_id, s.tenant_id, s.user_id, s.workspace_id),
            ).fetchone()
            assert restored_rel is not None

            updated_slot = c.execute(
                "UPDATE agent.ui_customization_installs"
                " SET active_release_id=%s, previous_release_id=%s, revision=revision+1, updated_at=now()"
                " WHERE tenant_id=%s AND owner_user_id=%s AND workspace_id=%s AND package_kind=%s"
                " RETURNING *",
                (chosen_id, current_active_id, s.tenant_id, s.user_id, s.workspace_id, package_kind),
            ).fetchone()
            assert updated_slot is not None
            return {
                "activeRelease": _release_dto(restored_rel),
                "previousReleaseId": current_active_id,
                "restoredTo": chosen_id,
                "install": _install_dto(updated_slot),
            }

    def export_release(self, s: Scope, release_id: str) -> dict[str, Any]:
        with self._begin_owner_tx(s) as c:
            self._set_owner(c, s)
            rel = self._get_release_row(c, s, release_id)
            return sanitize_release_export(_release_dto(rel))
