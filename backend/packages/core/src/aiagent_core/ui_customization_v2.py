"""AI Customization Platform 2.0 backend engine: Compatibility Engine, CAS Store
(InMemory + Postgres 0066), Studio 2.0 Service, and Capability Dispatcher v2.

Conforms verbatim to ADR-044, architecture.md, compatibility-matrix.md,
threat-model.md, and migration 0066_ui_customization_platform_v2.up.sql.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from aiagent_core.commands import Scope
from aiagent_core.db import Database
from aiagent_domain import uuid7
from aiagent_domain.semver import SemVerError, matches_req, parse_semver
from aiagent_domain.ui_ir import contrast_ratio
from aiagent_domain.ui_ir_v2 import (
    CANONICAL_CAPABILITY_IDS,
    EXCLUSIVE_SLOT_IDS,
    HARD_ACTIVE_EXTENSIONS_CAP,
    MAX_EVENT_HOPS,
    MAX_EVENT_SUBS_PER_EXT,
    MAX_EXPANDED_NODES_PER_SURFACE,
    MAX_GLOBAL_EVENT_SUBS,
    MAX_GLOBAL_EXPANDED_NODES,
    MAX_KV_BYTES_PER_EXT,
    MAX_KV_BYTES_PER_KEY,
    MAX_KV_KEYS_PER_EXT,
    MAX_NODES,
    PROTECTED_SLOT_PREFIXES,
    RESERVED_NAMESPACE_PREFIXES,
    SHARED_SLOT_IDS,
    SOFT_ACTIVE_EXTENSIONS_CAP,
    STABLE_SLOT_IDS,
    validate_manifest_v2,
    validate_surface_v2,
)

# ---------------------------------------------------------------------------
# Constants & Errors
# ---------------------------------------------------------------------------

HOST_RESERVED_SHORTCUTS: frozenset[str] = frozenset(
    {"ctrl+k", "cmd+k", "esc", "escape", "cmd+q", "ctrl+q", "alt+f4", "ctrl+shift+p", "cmd+shift+p"}
)

SLOT_ITEM_CAPS: dict[str, int] = {
    "navigation.items": 8,
    "chat.header.actions": 4,
    "chat.header.widgets": 2,
    "chat.message.actions": 12,
    "chat.message.footer": 3,
    "composer.actions": 5,
    "composer.shortcuts": 24,
    "workspace.panels": 6,
    "workspace.dashboard": 1,
    "home.widgets": 8,
    "home.layout": 1,
    "settings.sections": 12,
    "mobile.bottom_navigation": 2,
    "app.routes": 16,
    "command.palette": 64,
    "notifications.items": 20,
}

ALLOWED_DEVICE_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "density",
        "fontScale",
        "reducedMotion",
        "sidebarCollapsed",
        "colorMode",
        "compactHeader",
        "panelWidthPx",
        "slotOrderOverrides",
    }
)

FORBIDDEN_DEVICE_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "permissions",
        "capabilities",
        "tier",
        "wasmAllowed",
        "scriptAllowed",
        "approved",
        "approvalGrant",
        "revocationEpoch",
        "bypassApproval",
        "protectedShell",
        "disableSafeMode",
        "extensions",
    }
)

TRANSLATE_MAX_INPUT_BYTES = 16_384
TRANSLATE_MAX_OUTPUT_TOKENS = 2048
TRANSLATE_RATE_LIMIT_PER_MIN = 20

SECRET_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{8,}", re.IGNORECASE),
    re.compile(r"(api[_-]?key|password|passwd|secret|token)\s*[:=]\s*['\"]?[^\s'\",;]+", re.IGNORECASE),
)

UNSAFE_PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"javascript\s*:", re.IGNORECASE),
    re.compile(r"\beval\s*\(", re.IGNORECASE),
    re.compile(r"\bWebAssembly\b|\bguest\s*wasm\b|\btier\s*2\b", re.IGNORECASE),
    re.compile(r"\binvoke_tool\b", re.IGNORECASE),
)

KV_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "cookie",
    "credential",
    "authorization",
    "bearer",
    "private_key",
    "privatekey",
)

CAPABILITY_APPROVAL_TIERS: dict[str, str] = {
    "context.usage.read": "never",
    "context.compact.run": "user_confirm",
    "usage.summary.read": "never",
    "chat.message.translate": "never",
    "chat.messages.send": "user_confirm",
    "agent.task.read": "never",
    "storage.kv.get": "never",
    "storage.kv.set": "never",
    "ui.navigation.open": "never",
    "ui.composer.insert": "never",
}


class DiagnosticSeverity(StrEnum):
    INFO = "INFO"
    AUTO_RESOLVED = "AUTO_RESOLVED"
    WARNING = "WARNING"
    USER_DECISION = "USER_DECISION"
    BLOCKED = "BLOCKED"


class UiCustomizationV2Error(Exception):
    """Domain error mapped cleanly to HTTP status codes by FastAPI routes."""

    def __init__(self, code: str, http_status: int = 400, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail or {}


def canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def redact_prompt_secrets(text: str) -> str:
    out = text
    for pat in SECRET_REDACT_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _utc_epoch_s() -> float:
    return time.monotonic()


# ---------------------------------------------------------------------------
# 1. Compatibility Engine (11 Categories + Deterministic CompositionPlan)
# ---------------------------------------------------------------------------


def compute_cascade_dependents(
    target_extension_id: str,
    dependency_edges: list[tuple[str, str, bool]],
) -> list[str]:
    """Return sorted transitive dependents of ``target_extension_id`` (required edges).

    Each edge is ``(dependent_ext_id, depends_on_ext_id, optional)``.
    """
    rev: dict[str, list[str]] = {}
    for dep_ext, target_ext, optional in dependency_edges:
        if optional:
            continue
        rev.setdefault(target_ext, []).append(dep_ext)

    visited: set[str] = set()
    stack = list(rev.get(target_extension_id, []))
    while stack:
        cur = stack.pop()
        if cur in visited or cur == target_extension_id:
            continue
        visited.add(cur)
        stack.extend(rev.get(cur, []))
    return sorted(visited)


def _detect_directed_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Iterative cycle detection returning cycle path if a directed cycle exists."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    for start in sorted(graph.keys()):
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        path: list[str] = [start]
        state[start] = 1
        while stack:
            node, idx = stack[-1]
            neighbors = sorted(graph.get(node, []))
            if idx < len(neighbors):
                stack[-1] = (node, idx + 1)
                nxt = neighbors[idx]
                st = state.get(nxt, 0)
                if st == 1:
                    cyc_start = path.index(nxt)
                    return [*path[cyc_start:], nxt]
                if st == 0:
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, 0))
            else:
                state[node] = 2
                stack.pop()
                path.pop()
    return None


def compose_configuration(
    releases: list[dict[str, Any]],
    *,
    theme: dict[str, Any] | None = None,
    platform: str = "desktop_egui",
    exclusive_owners: Mapping[str, str] | None = None,
    host_policy_version: str = "2.0",
) -> dict[str, Any]:
    """Deterministic Platform 2.0 Compatibility Engine & Composition Planner.

    Evaluates all 11 conflict categories from ``compatibility-matrix.md`` and
    produces a deterministic ``CompositionPlan`` + ``snapshotSha256``.
    """
    diagnostics: list[dict[str, Any]] = []

    def add_diag(severity: DiagnosticSeverity, category: int, code: str, message: str, **extra: Any) -> None:
        diagnostics.append(
            {
                "severity": severity.value,
                "category": category,
                "code": code,
                "message": message,
                **extra,
            }
        )

    sorted_releases = sorted(releases, key=lambda r: (str(r.get("extensionId", "")), str(r.get("releaseId", ""))))

    # Category 10: Active extensions cap (soft 24 WARNING, hard 50 BLOCKED)
    if len(sorted_releases) > HARD_ACTIVE_EXTENSIONS_CAP:
        add_diag(
            DiagnosticSeverity.BLOCKED,
            10,
            "ACTIVE_EXTENSIONS_HARD_CAP",
            f"active extensions {len(sorted_releases)} exceeds hard cap {HARD_ACTIVE_EXTENSIONS_CAP}",
        )
    elif len(sorted_releases) > SOFT_ACTIVE_EXTENSIONS_CAP:
        add_diag(
            DiagnosticSeverity.WARNING,
            10,
            "ACTIVE_EXTENSIONS_SOFT_CAP",
            f"active extensions {len(sorted_releases)} exceeds soft cap {SOFT_ACTIVE_EXTENSIONS_CAP}",
        )

    # Category 3: Theme WCAG AA contrast floor
    theme_sha: str | None = None
    if theme is not None:
        theme_sha = str(theme.get("artifactSha256") or canonical_sha256(theme))
        colors = theme.get("colors") or theme.get("artifact", {}).get("colors")
        if isinstance(colors, Mapping):
            fg = colors.get("text") or colors.get("foreground")
            bg = colors.get("background")
            if isinstance(fg, str) and isinstance(bg, str):
                try:
                    ratio = contrast_ratio(fg, bg)
                    if ratio < 4.5:
                        add_diag(
                            DiagnosticSeverity.BLOCKED,
                            3,
                            "THEME_CONTRAST_TOO_LOW",
                            f"theme text/background contrast {ratio:.2f}:1 below WCAG AA 4.5:1 floor",
                        )
                except Exception:
                    add_diag(DiagnosticSeverity.BLOCKED, 3, "THEME_INVALID_COLORS", "invalid theme color format")

    # Indexing structures for cross-extension checks
    ext_by_id: dict[str, dict[str, Any]] = {}
    seen_routes: dict[str, str] = {}
    seen_commands: dict[str, str] = {}
    seen_shortcuts: dict[str, list[str]] = {}
    slot_entries: dict[str, list[dict[str, Any]]] = {}
    exclusive_claimants: dict[str, list[str]] = {}
    dep_graph: dict[str, list[str]] = {}
    event_pub_by_topic: dict[str, list[str]] = {}
    event_sub_by_topic: dict[str, list[str]] = {}
    total_event_subs = 0
    global_nodes = 0
    active_ids: list[str] = []

    for rel in sorted_releases:
        ext_id = str(rel.get("extensionId", ""))
        manifest = rel.get("manifest") if isinstance(rel.get("manifest"), Mapping) else rel.get("artifact", {})
        if not isinstance(manifest, Mapping):
            add_diag(DiagnosticSeverity.BLOCKED, 8, "INVALID_MANIFEST", f"{ext_id}: manifest must be object", extensionId=ext_id)
            continue

        # Category 1: Duplicate extensionId & reserved prefixes
        if ext_id in ext_by_id:
            add_diag(DiagnosticSeverity.BLOCKED, 1, "DUPLICATE_EXTENSION_ID", f"duplicate extensionId: {ext_id}", extensionId=ext_id)
            continue
        if any(ext_id.lower().startswith(p) for p in RESERVED_NAMESPACE_PREFIXES):
            add_diag(DiagnosticSeverity.BLOCKED, 1, "RESERVED_NAMESPACE_PREFIX", f"reserved extensionId prefix: {ext_id}", extensionId=ext_id)
            continue
        ext_by_id[ext_id] = rel

        # Category 8: Manifest v2 validation (protected slots, invoke_tool, canonical capabilities, Tier 2)
        mres = validate_manifest_v2(manifest)
        if not mres.valid:
            add_diag(
                DiagnosticSeverity.BLOCKED,
                8,
                mres.reject_code.value if mres.reject_code else "INVALID_MANIFEST",
                mres.message or "manifest validation failed",
                extensionId=ext_id,
            )
            continue

        # Category 11: Platform compatibility
        plats = manifest.get("platforms")
        if isinstance(plats, list) and plats and platform not in plats:
            add_diag(
                DiagnosticSeverity.WARNING,
                11,
                "PLATFORM_DEGRADED_SKIP",
                f"{ext_id} does not declare platform {platform}; skipped on this platform",
                extensionId=ext_id,
            )
            continue

        active_ids.append(ext_id)
        contributes = manifest.get("contributes", {})
        if not isinstance(contributes, Mapping):
            contributes = {}

        # Category 2 & 8 & 9 & 10: Slots & surface node counts
        for slot in contributes.get("slots", []):
            slot_id = str(slot.get("slotId", ""))
            if any(slot_id.lower().startswith(p) for p in PROTECTED_SLOT_PREFIXES):
                add_diag(DiagnosticSeverity.BLOCKED, 8, "PROTECTED_SLOT_FORBIDDEN", f"{ext_id} targets protected slot {slot_id}", extensionId=ext_id)
                continue
            if slot_id not in STABLE_SLOT_IDS:
                add_diag(DiagnosticSeverity.BLOCKED, 8, "UNKNOWN_SLOT_ID", f"{ext_id} targets unknown slot {slot_id}", extensionId=ext_id)
                continue

            if slot_id in EXCLUSIVE_SLOT_IDS:
                exclusive_claimants.setdefault(slot_id, []).append(ext_id)

            # Node budget accounting
            surf = slot.get("surface")
            if isinstance(surf, Mapping) and isinstance(surf.get("nodes"), list):
                ncount = len(surf["nodes"])
                if ncount > MAX_NODES:
                    add_diag(DiagnosticSeverity.BLOCKED, 10, "MAX_NODES_EXCEEDED", f"{ext_id} exceeds {MAX_NODES} nodes", extensionId=ext_id)
                global_nodes += ncount
            else:
                global_nodes += 4  # conservative default for surfaceRef

            # Category 9: Mobile adaptive check
            if platform in ("android", "ios") and slot_id == "workspace.panels":
                add_diag(
                    DiagnosticSeverity.AUTO_RESOLVED,
                    9,
                    "MOBILE_ADAPTIVE_SHEET",
                    f"{ext_id} panel adapted to mobile bottom sheet",
                    extensionId=ext_id,
                    slotId=slot_id,
                )

            slot_entries.setdefault(slot_id, []).append(
                {
                    "extensionId": ext_id,
                    "contributionId": str(slot.get("contributionId", "")),
                    "priorityGroup": str(slot.get("priorityGroup", "standard")),
                    "orderWeight": int(slot.get("orderWeight", 0)),
                    "title": str(slot.get("title", "")),
                    "surfaceRef": slot.get("surfaceRef"),
                }
            )

        # Category 1 & 4: Commands & keybinding collisions
        for cmd in contributes.get("commands", []):
            cid = str(cmd.get("commandId", ""))
            if cid in seen_commands:
                add_diag(DiagnosticSeverity.BLOCKED, 1, "DUPLICATE_COMMAND_ID", f"duplicate commandId {cid}", extensionId=ext_id)
            else:
                seen_commands[cid] = ext_id
            kb = cmd.get("keybinding")
            if isinstance(kb, str) and kb.strip():
                norm_kb = kb.strip().lower()
                if norm_kb in HOST_RESERVED_SHORTCUTS:
                    add_diag(DiagnosticSeverity.BLOCKED, 4, "HOST_SHORTCUT_RESERVED", f"{ext_id} collides with host shortcut {kb}", extensionId=ext_id)
                else:
                    seen_shortcuts.setdefault(norm_kb, []).append(ext_id)

        # Category 1: Route collisions
        for route in contributes.get("routes", []):
            rpath = str(route.get("path", ""))
            if rpath in seen_routes:
                add_diag(DiagnosticSeverity.BLOCKED, 1, "DUPLICATE_ROUTE_PATH", f"duplicate route {rpath}", extensionId=ext_id)
            else:
                seen_routes[rpath] = ext_id

        # Category 5: Storage quota metadata check
        kv_meta = rel.get("storageQuota")
        if isinstance(kv_meta, Mapping):
            if int(kv_meta.get("bytes", 0)) > MAX_KV_BYTES_PER_EXT or int(kv_meta.get("keys", 0)) > MAX_KV_KEYS_PER_EXT:
                add_diag(DiagnosticSeverity.BLOCKED, 5, "STORAGE_QUOTA_EXCEEDED", f"{ext_id} exceeds 64 KiB / 32 keys KV quota", extensionId=ext_id)

        # Category 7: Event pub/sub static cycle & subscription caps
        ev_cfg = rel.get("events")
        if isinstance(ev_cfg, Mapping):
            pubs = ev_cfg.get("publishes", [])
            subs = ev_cfg.get("subscribes", [])
            if isinstance(subs, list):
                if len(subs) > MAX_EVENT_SUBS_PER_EXT:
                    add_diag(DiagnosticSeverity.BLOCKED, 7, "EVENT_SUB_EXT_CAP_EXCEEDED", f"{ext_id} exceeds {MAX_EVENT_SUBS_PER_EXT} event subs", extensionId=ext_id)
                total_event_subs += len(subs)
                for topic in subs:
                    event_sub_by_topic.setdefault(str(topic), []).append(ext_id)
            if isinstance(pubs, list):
                for topic in pubs:
                    event_pub_by_topic.setdefault(str(topic), []).append(ext_id)

    # Category 10: Global expanded node cap
    if global_nodes > MAX_GLOBAL_EXPANDED_NODES:
        add_diag(
            DiagnosticSeverity.BLOCKED,
            10,
            "GLOBAL_EXPANDED_NODES_EXCEEDED",
            f"global active nodes {global_nodes} exceeds {MAX_GLOBAL_EXPANDED_NODES}",
        )

    # Category 7: Global event subs & static directed cycle check
    if total_event_subs > MAX_GLOBAL_EVENT_SUBS:
        add_diag(DiagnosticSeverity.BLOCKED, 7, "EVENT_SUB_GLOBAL_CAP_EXCEEDED", f"global event subs {total_event_subs} exceeds {MAX_GLOBAL_EVENT_SUBS}")

    event_graph: dict[str, list[str]] = {}
    for topic, publishers in event_pub_by_topic.items():
        subscribers = event_sub_by_topic.get(topic, [])
        for pub in publishers:
            for sub in subscribers:
                event_graph.setdefault(pub, []).append(sub)
    ev_cycle = _detect_directed_cycle(event_graph)
    if ev_cycle is not None:
        add_diag(
            DiagnosticSeverity.BLOCKED,
            7,
            "EVENT_CYCLE_DETECTED",
            f"static event pub/sub cycle detected: {' -> '.join(ev_cycle)}",
            cycle=ev_cycle,
        )

    # Category 6: Dependencies, SemVer 2.0.0 ranges, cycles, and explicit conflicts
    for ext_id, rel in sorted(ext_by_id.items()):
        manifest = rel.get("manifest") if isinstance(rel.get("manifest"), Mapping) else rel.get("artifact", {})
        if not isinstance(manifest, Mapping):
            continue
        deps = manifest.get("dependencies", {})
        if isinstance(deps, Mapping):
            for dep_id, req_spec in sorted(deps.items()):
                optional = False
                req_str = req_spec
                if isinstance(req_spec, Mapping):
                    req_str = str(req_spec.get("range", "*"))
                    optional = bool(req_spec.get("optional", False))
                dep_graph.setdefault(ext_id, []).append(dep_id)
                if dep_id not in ext_by_id:
                    sev = DiagnosticSeverity.WARNING if optional else DiagnosticSeverity.BLOCKED
                    add_diag(sev, 6, "MISSING_DEPENDENCY", f"{ext_id} depends on missing {dep_id}", extensionId=ext_id, dependency=dep_id)
                else:
                    dep_ver = str(ext_by_id[dep_id].get("version") or ext_by_id[dep_id].get("manifest", {}).get("version", ""))
                    try:
                        if not matches_req(dep_ver, str(req_str)):
                            add_diag(
                                DiagnosticSeverity.BLOCKED,
                                6,
                                "SEMVER_RANGE_UNSATISFIED",
                                f"{ext_id} requires {dep_id} {req_str}, found {dep_ver}",
                                extensionId=ext_id,
                                dependency=dep_id,
                            )
                    except SemVerError as exc:
                        add_diag(DiagnosticSeverity.BLOCKED, 6, "INVALID_SEMVER", str(exc), extensionId=ext_id)

        conflicts = manifest.get("conflicts", {})
        if isinstance(conflicts, Mapping):
            for conf_id, req_str in sorted(conflicts.items()):
                if conf_id in ext_by_id:
                    conf_ver = str(ext_by_id[conf_id].get("version") or ext_by_id[conf_id].get("manifest", {}).get("version", ""))
                    try:
                        if matches_req(conf_ver, str(req_str)):
                            add_diag(
                                DiagnosticSeverity.BLOCKED,
                                6,
                                "EXPLICIT_CONFLICT_MATCH",
                                f"{ext_id} conflicts with {conf_id}@{conf_ver} ({req_str})",
                                extensionId=ext_id,
                                conflictWith=conf_id,
                            )
                    except SemVerError:
                        add_diag(DiagnosticSeverity.BLOCKED, 6, "EXPLICIT_CONFLICT_MATCH", f"{ext_id} conflicts with {conf_id}", extensionId=ext_id)

    dep_cycle = _detect_directed_cycle(dep_graph)
    if dep_cycle is not None:
        add_diag(
            DiagnosticSeverity.BLOCKED,
            6,
            "DEPENDENCY_CYCLE_DETECTED",
            f"circular dependency detected: {' -> '.join(dep_cycle)}",
            cycle=dep_cycle,
        )

    # Category 4: Extension-vs-Extension shortcut collision
    for kb, owners in sorted(seen_shortcuts.items()):
        if len(owners) > 1:
            add_diag(
                DiagnosticSeverity.USER_DECISION,
                4,
                "SHORTCUT_COLLISION",
                f"shortcut '{kb}' claimed by multiple extensions: {sorted(owners)}",
                extensions=sorted(owners),
            )

    # Category 2: Exclusive slot conflicts & Shared slot deterministic ordering + overflow
    resolved_slots: dict[str, list[dict[str, Any]]] = {}
    owners_map = dict(exclusive_owners or {})
    for slot_id, claimants in sorted(exclusive_claimants.items()):
        if len(claimants) > 1:
            chosen = owners_map.get(slot_id)
            if chosen not in claimants:
                add_diag(
                    DiagnosticSeverity.USER_DECISION,
                    2,
                    "EXCLUSIVE_SLOT_CONFLICT",
                    f"exclusive slot '{slot_id}' claimed by {sorted(claimants)}",
                    slotId=slot_id,
                    candidates=sorted(claimants),
                )
            else:
                add_diag(
                    DiagnosticSeverity.INFO,
                    2,
                    "EXCLUSIVE_SLOT_OWNER_SELECTED",
                    f"exclusive slot '{slot_id}' assigned to {chosen}",
                    slotId=slot_id,
                    owner=chosen,
                )

    group_rank = {"primary": 10, "secondary": 50, "standard": 50, "utility": 90}
    for slot_id, entries in sorted(slot_entries.items()):
        if slot_id in EXCLUSIVE_SLOT_IDS and slot_id in owners_map:
            entries = [e for e in entries if e["extensionId"] == owners_map[slot_id]]

        ordered = sorted(
            entries,
            key=lambda e: (
                group_rank.get(e["priorityGroup"], 50),
                max(-1000, min(1000, e["orderWeight"])),
                e["extensionId"],
                e["contributionId"],
            ),
        )
        cap = SLOT_ITEM_CAPS.get(slot_id, 16)
        if slot_id in SHARED_SLOT_IDS and len(ordered) > cap:
            add_diag(
                DiagnosticSeverity.AUTO_RESOLVED,
                2,
                "SHARED_SLOT_OVERFLOW",
                f"slot '{slot_id}' has {len(ordered)} items (> cap {cap}); excess moved to overflow",
                slotId=slot_id,
                visibleCount=cap,
                overflowCount=len(ordered) - cap,
            )
        resolved_slots[slot_id] = ordered

    # Determine overall status
    severities = {d["severity"] for d in diagnostics}
    if DiagnosticSeverity.BLOCKED.value in severities:
        overall = DiagnosticSeverity.BLOCKED.value
    elif DiagnosticSeverity.USER_DECISION.value in severities:
        overall = DiagnosticSeverity.USER_DECISION.value
    elif DiagnosticSeverity.WARNING.value in severities:
        overall = DiagnosticSeverity.WARNING.value
    elif DiagnosticSeverity.AUTO_RESOLVED.value in severities:
        overall = DiagnosticSeverity.AUTO_RESOLVED.value
    else:
        overall = DiagnosticSeverity.INFO.value

    active_release_refs = [
        {
            "extensionId": str(r.get("extensionId")),
            "releaseId": str(r.get("releaseId")),
            "version": str(r.get("version")),
            "artifactSha256": str(r.get("artifactSha256")),
        }
        for r in sorted_releases
        if str(r.get("extensionId")) in active_ids
    ]

    plan_payload = {
        "hostPolicyVersion": host_policy_version,
        "platform": platform,
        "themeSha256": theme_sha,
        "activeReleases": active_release_refs,
        "slots": resolved_slots,
    }
    snapshot_sha256 = canonical_sha256(plan_payload)

    return {
        "status": overall,
        "canActivate": overall not in (DiagnosticSeverity.BLOCKED.value, DiagnosticSeverity.USER_DECISION.value),
        "snapshotSha256": snapshot_sha256,
        "themeSha256": theme_sha,
        "activeReleases": active_release_refs,
        "slots": resolved_slots,
        "diagnostics": diagnostics,
        "globalNodes": global_nodes,
    }


# ---------------------------------------------------------------------------
# 2. Six Reference Production Extensions & StudioV2Service
# ---------------------------------------------------------------------------


def _build_reference_extensions() -> dict[str, dict[str, Any]]:
    def _make_ext(
        ext_id: str,
        display_name: str,
        permissions: list[str],
        slots: list[dict[str, Any]],
        commands: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        manifest: dict[str, Any] = {
            "schemaVersion": 2,
            "tier": 1,
            "extensionId": ext_id,
            "publisher": ext_id.split(".")[0],
            "name": ext_id.split(".")[1],
            "displayName": display_name,
            "version": "1.0.0",
            "minHostVersion": "2.0.0",
            "kind": "ui-extension",
            "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
            "permissions": permissions,
            "contributes": {"slots": slots},
            "integrity": {
                "catalogId": "aiagent.rich.v2",
                "wasmAllowed": False,
                "scriptAllowed": False,
            },
        }
        if commands:
            manifest["contributes"]["commands"] = commands
        return manifest

    def _simple_surface(surface_id: str, title: str, kind: str, props: dict[str, Any]) -> dict[str, Any]:
        return {
            "schemaVersion": 2,
            "catalog": "aiagent.rich.v2",
            "surfaceId": surface_id,
            "revision": 1,
            "root": "root",
            "title": title,
            "fallbackText": title,
            "actions": [],
            "nodes": [{"id": "root", "kind": kind, "props": props}],
        }

    return {
        "ext.context-meter": _make_ext(
            "ext.context-meter",
            "Context Meter",
            ["ui.slot.chat_header", "context.usage.read", "context.compact.run"],
            [
                {
                    "contributionId": "context-meter-widget",
                    "slotId": "chat.header.widgets",
                    "mutation": "append",
                    "title": "Context Meter",
                    "surface": _simple_surface("surf-context-meter", "Context Meter", "Progress", {"value": 42, "max": 100, "label": "Context"}),
                }
            ],
            [
                {
                    "commandId": "ext.context-meter:cmd:compact",
                    "title": "Compact Context",
                    "actionKind": "ProposeToolIntent",
                    "capabilityId": "context.compact.run",
                    "requiresConfirmation": True,
                }
            ],
        ),
        "ext.cost-tracker": _make_ext(
            "ext.cost-tracker",
            "Cost Tracker",
            ["ui.slot.chat_header", "usage.summary.read"],
            [
                {
                    "contributionId": "cost-tracker-widget",
                    "slotId": "chat.header.widgets",
                    "mutation": "append",
                    "title": "Cost Tracker",
                    "surface": _simple_surface("surf-cost-tracker", "Cost Tracker", "Metric", {"label": "Cost", "value": "0.12", "unit": "USD"}),
                }
            ],
        ),
        "ext.message-translator": _make_ext(
            "ext.message-translator",
            "Message Translator",
            ["ui.slot.message_actions", "ui.slot.message_footer", "chat.message.translate"],
            [
                {
                    "contributionId": "translate-action",
                    "slotId": "chat.message.actions",
                    "mutation": "append",
                    "title": "Translate",
                    "commandId": "ext.message-translator:cmd:translate",
                },
                {
                    "contributionId": "translate-footer",
                    "slotId": "chat.message.footer",
                    "mutation": "append",
                    "title": "Translation",
                    "surface": _simple_surface("surf-msg-translate", "Translation", "Text", {"text": "Translated message"}),
                },
            ],
            [
                {
                    "commandId": "ext.message-translator:cmd:translate",
                    "title": "Translate Message",
                    "actionKind": "RunCapability",
                    "capabilityId": "chat.message.translate",
                    "requiresConfirmation": False,
                }
            ],
        ),
        "ext.quick-prompts": _make_ext(
            "ext.quick-prompts",
            "Quick Prompts",
            [
                "ui.slot.composer",
                "ui.slot.composer_shortcuts",
                "ui.composer.insert",
                "chat.messages.send",
                "storage.kv.get",
                "storage.kv.set",
            ],
            [
                {
                    "contributionId": "quick-prompt-action",
                    "slotId": "composer.actions",
                    "mutation": "append",
                    "title": "Quick Prompts",
                    "commandId": "ext.quick-prompts:cmd:insert",
                },
                {
                    "contributionId": "quick-prompt-shortcuts",
                    "slotId": "composer.shortcuts",
                    "mutation": "append",
                    "title": "Prompt Shortcuts",
                    "surface": _simple_surface("surf-quick-prompts", "Quick Prompts", "Text", {"text": "Saved prompt templates"}),
                },
            ],
            [
                {
                    "commandId": "ext.quick-prompts:cmd:insert",
                    "title": "Insert Quick Prompt",
                    "actionKind": "RunCapability",
                    "capabilityId": "ui.composer.insert",
                    "requiresConfirmation": False,
                },
                {
                    "commandId": "ext.quick-prompts:cmd:send",
                    "title": "Send Quick Prompt",
                    "actionKind": "ProposeToolIntent",
                    "capabilityId": "chat.messages.send",
                    "requiresConfirmation": True,
                },
            ],
        ),
        "ext.agent-progress": _make_ext(
            "ext.agent-progress",
            "Agent Progress",
            ["ui.slot.workspace_panels", "agent.task.read"],
            [
                {
                    "contributionId": "agent-progress-panel",
                    "slotId": "workspace.panels",
                    "mutation": "append",
                    "title": "Agent Progress",
                    "surface": _simple_surface("surf-agent-progress", "Agent Progress", "Callout", {"message": "Agent running", "tone": "info"}),
                }
            ],
        ),
        "ext.custom-home": _make_ext(
            "ext.custom-home",
            "Custom Home",
            ["ui.slot.home_layout", "ui.slot.home_widgets", "usage.summary.read", "context.usage.read", "ui.navigation.open"],
            [
                {
                    "contributionId": "custom-home-layout",
                    "slotId": "home.layout",
                    "mutation": "replace",
                    "title": "Custom Home",
                    "surface": _simple_surface("surf-custom-home", "Custom Home", "Column", {"gap": "md"}),
                },
                {
                    "contributionId": "custom-home-widgets",
                    "slotId": "home.widgets",
                    "mutation": "append",
                    "title": "Home Metrics",
                    "surface": _simple_surface("surf-custom-home-widgets", "Home Metrics", "Metric", {"label": "Active Tasks", "value": 3}),
                },
            ],
        ),
    }


REFERENCE_EXTENSIONS: dict[str, dict[str, Any]] = _build_reference_extensions()


# ---------------------------------------------------------------------------
# 3. UiCustomizationV2Store Protocol + InMemory & Postgres Implementations
# ---------------------------------------------------------------------------


class UiCustomizationV2Store(Protocol):
    def get_state(self, scope: Scope) -> dict[str, Any]: ...
    def list_releases(self, scope: Scope, *, extension_id: str | None = None) -> list[dict[str, Any]]: ...
    def get_release(self, scope: Scope, release_id: str) -> dict[str, Any]: ...
    def create_release(
        self,
        scope: Scope,
        *,
        extension_id: str,
        version: str,
        package_kind: str,
        manifest: dict[str, Any],
        install_source: str = "studio",
        events: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    def approve_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        expected_artifact_sha256: str,
    ) -> dict[str, Any]: ...
    def activate_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        expected_artifact_sha256: str,
        expected_config_revision: int | None = None,
        exclusive_owners: Mapping[str, str] | None = None,
        platform: str = "desktop_egui",
    ) -> dict[str, Any]: ...
    def promote_lkg(self, scope: Scope, *, expected_config_revision: int | None = None) -> dict[str, Any]: ...
    def disable_extension(
        self,
        scope: Scope,
        *,
        extension_id: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]: ...
    def quarantine_extension(
        self,
        scope: Scope,
        *,
        extension_id: str,
        reason: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]: ...
    def rollback(
        self,
        scope: Scope,
        *,
        confirm_reauth: bool,
        target_revision: int | None = None,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]: ...
    def revoke_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        reason: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]: ...
    def export_release(self, scope: Scope, *, release_id: str) -> dict[str, Any]: ...
    def import_release(self, scope: Scope, *, bundle: dict[str, Any]) -> dict[str, Any]: ...
    def sync_device(
        self,
        scope: Scope,
        *,
        device_id: str,
        platform: str,
        applied_config_revision: int = 0,
        applied_revocation_epoch: int = 0,
        safe_mode_active: bool = False,
        device_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...
    def kv_get(self, scope: Scope, *, extension_id: str, key: str) -> dict[str, Any] | None: ...
    def kv_set(
        self,
        scope: Scope,
        *,
        extension_id: str,
        key: str,
        value: Any,
        expected_revision: int | None = None,
    ) -> dict[str, Any]: ...
    def kv_delete(self, scope: Scope, *, extension_id: str, key: str) -> bool: ...
    def kv_list(self, scope: Scope, *, extension_id: str) -> list[dict[str, Any]]: ...
    def publish_marketplace_package(
        self,
        scope: Scope,
        *,
        release_id: str,
        visibility: str = "private",
        license_name: str = "UNLICENSED",
    ) -> dict[str, Any]: ...
    def list_marketplace_packages(self, scope: Scope, *, visibility: str | None = None) -> list[dict[str, Any]]: ...
    def install_marketplace_package(self, scope: Scope, *, package_id: str) -> dict[str, Any]: ...


def _validate_kv_key_and_value(key: str, value: Any) -> int:
    if not isinstance(key, str) or not key or len(key) > 128:
        raise UiCustomizationV2Error("INVALID_KV_KEY", 422)
    low_k = key.lower()
    if any(sub in low_k for sub in KV_FORBIDDEN_KEY_SUBSTRINGS):
        raise UiCustomizationV2Error("UNSAFE_KV_KEY", 400, {"key": key})
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(encoded) > MAX_KV_BYTES_PER_KEY:
        raise UiCustomizationV2Error(
            "KV_KEY_TOO_LARGE",
            413,
            {"bytes": len(encoded), "maxBytes": MAX_KV_BYTES_PER_KEY},
        )
    low_v = encoded.decode("utf-8", errors="ignore").lower()
    if any(pat.search(low_v) for pat in SECRET_REDACT_PATTERNS):
        raise UiCustomizationV2Error("UNSAFE_KV_VALUE", 400)
    return len(encoded)


def _validate_device_overrides(overrides: dict[str, Any] | None) -> dict[str, Any]:
    if overrides is None:
        return {}
    if not isinstance(overrides, dict):
        raise UiCustomizationV2Error("INVALID_DEVICE_OVERRIDES", 422)
    for k in overrides:
        if k in FORBIDDEN_DEVICE_OVERRIDE_KEYS:
            raise UiCustomizationV2Error("FORBIDDEN_DEVICE_OVERRIDE", 403, {"key": k})
        if k not in ALLOWED_DEVICE_OVERRIDE_KEYS:
            raise UiCustomizationV2Error("FORBIDDEN_DEVICE_OVERRIDE", 403, {"key": k})
    return copy.deepcopy(overrides)


@dataclass
class _WorkspaceV2State:
    config_revision: int = 1
    revocation_epoch: int = 1
    active_snapshot_id: str | None = None
    lkg_snapshot_id: str | None = None
    host_policy_version: str = "2.0"
    releases: dict[str, dict[str, Any]] = field(default_factory=dict)
    installations: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshots_by_rev: dict[int, str] = field(default_factory=dict)
    dependencies: list[tuple[str, str, str, str, bool]] = field(default_factory=list)  # (release_id, ext_id, dep_ext, range, opt)
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    kv: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    marketplace: dict[str, dict[str, Any]] = field(default_factory=dict)


class InMemoryUiCustomizationV2Store:
    """Thread-safe in-memory Platform 2.0 store enforcing exact 0066 CAS & RLS invariants."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._workspaces: dict[tuple[str, str, str], _WorkspaceV2State] = {}

    def _ws(self, scope: Scope) -> _WorkspaceV2State:
        key = (scope.tenant_id, scope.user_id, scope.workspace_id)
        ws = self._workspaces.get(key)
        if ws is None:
            ws = _WorkspaceV2State()
            self._workspaces[key] = ws
        return ws

    def _check_cas(self, ws: _WorkspaceV2State, expected: int | None) -> None:
        if expected is not None and expected != ws.config_revision:
            raise UiCustomizationV2Error(
                "CONFIG_REVISION_CONFLICT",
                409,
                {"expectedConfigRevision": expected, "currentConfigRevision": ws.config_revision},
            )

    def _active_releases_list(self, ws: _WorkspaceV2State) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        ext_releases: list[dict[str, Any]] = []
        active_theme: dict[str, Any] | None = None
        for inst in ws.installations.values():
            if not inst["enabled"] or inst["quarantined"] or not inst["activeReleaseId"]:
                continue
            rel = ws.releases.get(inst["activeReleaseId"])
            if rel is None or rel["status"] == "REVOKED":
                continue
            if inst["packageKind"] == "client-theme":
                active_theme = rel
            else:
                ext_releases.append(rel)
        return ext_releases, active_theme

    def _commit_snapshot(
        self,
        ws: _WorkspaceV2State,
        plan: dict[str, Any],
        *,
        theme_release_id: str | None,
        status: str = "ACTIVE",
        is_lkg: bool = False,
    ) -> dict[str, Any]:
        parent_rev = ws.config_revision
        ws.config_revision += 1
        snap_id = uuid7()
        snap = {
            "id": snap_id,
            "parentRevision": parent_rev,
            "configRevision": ws.config_revision,
            "snapshotSha256": plan["snapshotSha256"],
            "themeReleaseId": theme_release_id,
            "themeSha256": plan["themeSha256"],
            "activeReleases": copy.deepcopy(plan["activeReleases"]),
            "compositionPlan": copy.deepcopy(plan["slots"]),
            "diagnostics": copy.deepcopy(plan["diagnostics"]),
            "hostPolicyVersion": ws.host_policy_version,
            "revocationEpoch": ws.revocation_epoch,
            "status": status,
            "isLkg": is_lkg,
            "createdAt": _now_iso(),
            "activatedAt": _now_iso(),
        }
        ws.snapshots[snap_id] = snap
        ws.snapshots_by_rev[ws.config_revision] = snap_id
        ws.active_snapshot_id = snap_id
        if is_lkg:
            ws.lkg_snapshot_id = snap_id
        return snap

    def get_state(self, scope: Scope) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            active_snap = ws.snapshots.get(ws.active_snapshot_id) if ws.active_snapshot_id else None
            lkg_snap = ws.snapshots.get(ws.lkg_snapshot_id) if ws.lkg_snapshot_id else None
            return {
                "schemaVersion": 2,
                "configRevision": ws.config_revision,
                "revocationEpoch": ws.revocation_epoch,
                "hostPolicyVersion": ws.host_policy_version,
                "activeSnapshotId": ws.active_snapshot_id,
                "lkgSnapshotId": ws.lkg_snapshot_id,
                "activeSnapshot": copy.deepcopy(active_snap),
                "lkgSnapshot": copy.deepcopy(lkg_snap),
                "installations": [copy.deepcopy(v) for v in sorted(ws.installations.values(), key=lambda x: x["extensionId"])],
                "policy": {
                    "wasmEnabled": False,
                    "softActiveExtensionsCap": SOFT_ACTIVE_EXTENSIONS_CAP,
                    "hardActiveExtensionsCap": HARD_ACTIVE_EXTENSIONS_CAP,
                },
            }

    def list_releases(self, scope: Scope, *, extension_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ws = self._ws(scope)
            items = list(ws.releases.values())
            if extension_id is not None:
                items = [r for r in items if r["extensionId"] == extension_id]
            return [copy.deepcopy(r) for r in sorted(items, key=lambda x: (x["createdAt"], x["releaseId"]))]

    def get_release(self, scope: Scope, release_id: str) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            return copy.deepcopy(rel)

    def create_release(
        self,
        scope: Scope,
        *,
        extension_id: str,
        version: str,
        package_kind: str,
        manifest: dict[str, Any],
        install_source: str = "studio",
        events: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if package_kind not in ("client-ui", "client-theme"):
            raise UiCustomizationV2Error("INVALID_PACKAGE_KIND", 422)
        try:
            parse_semver(version)
        except SemVerError as exc:
            raise UiCustomizationV2Error("INVALID_SEMVER", 422, {"detail": str(exc)}) from exc

        if package_kind == "client-ui":
            mres = validate_manifest_v2(manifest)
            if not mres.valid:
                raise UiCustomizationV2Error(
                    mres.reject_code.value if mres.reject_code else "INVALID_MANIFEST",
                    422,
                    {"detail": mres.message},
                )

        artifact_sha = canonical_sha256(manifest)
        rel_id = uuid7()
        rel = {
            "releaseId": rel_id,
            "extensionId": extension_id,
            "version": version,
            "packageKind": package_kind,
            "status": "PENDING_APPROVAL",
            "artifactSha256": artifact_sha,
            "manifest": copy.deepcopy(manifest),
            "permissions": list(manifest.get("permissions", [])),
            "installSource": install_source,
            "events": copy.deepcopy(events) if events else None,
            "createdAt": _now_iso(),
            "approvedAt": None,
            "revokedAt": None,
        }

        with self._lock:
            ws = self._ws(scope)
            ws.releases[rel_id] = rel
            deps = manifest.get("dependencies", {})
            if isinstance(deps, Mapping):
                for dep_ext, req_spec in deps.items():
                    req_range = req_spec.get("range", "*") if isinstance(req_spec, Mapping) else str(req_spec)
                    opt = bool(req_spec.get("optional", False)) if isinstance(req_spec, Mapping) else False
                    ws.dependencies.append((rel_id, extension_id, str(dep_ext), str(req_range), opt))
            return copy.deepcopy(rel)

    def approve_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        expected_artifact_sha256: str,
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            if rel["status"] == "REVOKED":
                raise UiCustomizationV2Error("RELEASE_REVOKED", 410)
            if rel["artifactSha256"] != expected_artifact_sha256:
                raise UiCustomizationV2Error(
                    "ARTIFACT_DIGEST_MISMATCH",
                    409,
                    {"expected": expected_artifact_sha256, "actual": rel["artifactSha256"]},
                )
            rel["status"] = "APPROVED"
            rel["approvedAt"] = _now_iso()
            return copy.deepcopy(rel)

    def activate_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        expected_artifact_sha256: str,
        expected_config_revision: int | None = None,
        exclusive_owners: Mapping[str, str] | None = None,
        platform: str = "desktop_egui",
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)

            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            if rel["status"] == "REVOKED":
                raise UiCustomizationV2Error("RELEASE_REVOKED", 410)
            if rel["status"] != "APPROVED" and rel["status"] != "ACTIVE":
                raise UiCustomizationV2Error("APPROVAL_REQUIRED", 409)
            if rel["artifactSha256"] != expected_artifact_sha256:
                raise UiCustomizationV2Error(
                    "ARTIFACT_DIGEST_MISMATCH",
                    409,
                    {"expected": expected_artifact_sha256, "actual": rel["artifactSha256"]},
                )

            # Stage candidate active set
            ext_id = rel["extensionId"]
            pkg_kind = rel["packageKind"]
            candidate_exts, candidate_theme = self._active_releases_list(ws)
            if pkg_kind == "client-theme":
                candidate_theme = rel
            else:
                candidate_exts = [r for r in candidate_exts if r["extensionId"] != ext_id] + [rel]

            plan = compose_configuration(
                candidate_exts,
                theme=candidate_theme,
                platform=platform,
                exclusive_owners=exclusive_owners,
                host_policy_version=ws.host_policy_version,
            )
            if not plan["canActivate"]:
                code = "USER_DECISION_REQUIRED" if plan["status"] == DiagnosticSeverity.USER_DECISION.value else "COMPOSITION_BLOCKED"
                raise UiCustomizationV2Error(code, 409, {"plan": plan})

            # Apply theme exclusivity if activating a theme
            if pkg_kind == "client-theme":
                for other_inst in ws.installations.values():
                    if other_inst["packageKind"] == "client-theme" and other_inst["extensionId"] != ext_id:
                        other_inst["enabled"] = False
                        other_inst["previousReleaseId"] = other_inst["activeReleaseId"]
                        other_inst["activeReleaseId"] = None

            inst = ws.installations.get(ext_id)
            if inst is None:
                inst = {
                    "extensionId": ext_id,
                    "activeReleaseId": release_id,
                    "lkgReleaseId": None,
                    "previousReleaseId": None,
                    "packageKind": pkg_kind,
                    "enabled": True,
                    "quarantined": False,
                    "quarantineReason": None,
                    "crashCount": 0,
                    "userSettings": {},
                    "installSource": rel["installSource"],
                    "revision": 1,
                }
                ws.installations[ext_id] = inst
            else:
                inst["previousReleaseId"] = inst["activeReleaseId"]
                inst["activeReleaseId"] = release_id
                inst["enabled"] = True
                inst["quarantined"] = False
                inst["quarantineReason"] = None
                inst["revision"] += 1

            rel["status"] = "ACTIVE"
            theme_rel_id = candidate_theme["releaseId"] if candidate_theme else None
            snap = self._commit_snapshot(ws, plan, theme_release_id=theme_rel_id)
            return {
                "configRevision": ws.config_revision,
                "revocationEpoch": ws.revocation_epoch,
                "snapshot": copy.deepcopy(snap),
                "installation": copy.deepcopy(inst),
                "plan": plan,
            }

    def promote_lkg(self, scope: Scope, *, expected_config_revision: int | None = None) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)
            if not ws.active_snapshot_id or ws.active_snapshot_id not in ws.snapshots:
                raise UiCustomizationV2Error("NO_ACTIVE_SNAPSHOT", 409)
            snap = ws.snapshots[ws.active_snapshot_id]
            snap["isLkg"] = True
            snap["status"] = "LKG"
            ws.lkg_snapshot_id = snap["id"]
            for inst in ws.installations.values():
                if inst["enabled"] and inst["activeReleaseId"]:
                    inst["lkgReleaseId"] = inst["activeReleaseId"]
            return {"lkgSnapshotId": ws.lkg_snapshot_id, "configRevision": ws.config_revision, "snapshot": copy.deepcopy(snap)}

    def disable_extension(
        self,
        scope: Scope,
        *,
        extension_id: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)
            inst = ws.installations.get(extension_id)
            if inst is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            inst["enabled"] = False
            inst["revision"] += 1
            active_exts, active_theme = self._active_releases_list(ws)
            plan = compose_configuration(active_exts, theme=active_theme, host_policy_version=ws.host_policy_version)
            snap = self._commit_snapshot(ws, plan, theme_release_id=active_theme["releaseId"] if active_theme else None)
            return {"configRevision": ws.config_revision, "disabled": extension_id, "snapshot": copy.deepcopy(snap)}

    def quarantine_extension(
        self,
        scope: Scope,
        *,
        extension_id: str,
        reason: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)
            inst = ws.installations.get(extension_id)
            if inst is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            inst["enabled"] = False
            inst["quarantined"] = True
            inst["quarantineReason"] = reason[:1000]
            inst["crashCount"] += 1
            inst["revision"] += 1

            edges = [(ext, dep, opt) for (_, ext, dep, _, opt) in ws.dependencies]
            cascade = compute_cascade_dependents(extension_id, edges)
            for dep_ext in cascade:
                dinst = ws.installations.get(dep_ext)
                if dinst and dinst["enabled"]:
                    dinst["enabled"] = False
                    dinst["revision"] += 1

            active_exts, active_theme = self._active_releases_list(ws)
            plan = compose_configuration(active_exts, theme=active_theme, host_policy_version=ws.host_policy_version)
            snap = self._commit_snapshot(ws, plan, theme_release_id=active_theme["releaseId"] if active_theme else None)
            return {
                "configRevision": ws.config_revision,
                "quarantined": extension_id,
                "cascadeDisabled": cascade,
                "snapshot": copy.deepcopy(snap),
            }

    def rollback(
        self,
        scope: Scope,
        *,
        confirm_reauth: bool,
        target_revision: int | None = None,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        if not confirm_reauth:
            raise UiCustomizationV2Error("REAUTH_REQUIRED", 403)
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)

            target_snap: dict[str, Any] | None = None
            if target_revision is not None:
                sid = ws.snapshots_by_rev.get(target_revision)
                target_snap = ws.snapshots.get(sid) if sid else None
            elif ws.lkg_snapshot_id:
                target_snap = ws.snapshots.get(ws.lkg_snapshot_id)

            if target_snap is None:
                raise UiCustomizationV2Error("ROLLBACK_TARGET_NOT_FOUND", 404)

            # Refuse rollback to any snapshot containing a revoked release
            restored_exts: list[dict[str, Any]] = []
            for ref in target_snap["activeReleases"]:
                rel = ws.releases.get(ref["releaseId"])
                if rel is None or rel["status"] == "REVOKED":
                    raise UiCustomizationV2Error("ROLLBACK_CONTAINS_REVOKED_RELEASE", 410, {"releaseId": ref["releaseId"]})
                restored_exts.append(rel)

            restored_theme: dict[str, Any] | None = None
            if target_snap.get("themeReleaseId"):
                trel = ws.releases.get(target_snap["themeReleaseId"])
                if trel is None or trel["status"] == "REVOKED":
                    raise UiCustomizationV2Error("ROLLBACK_CONTAINS_REVOKED_RELEASE", 410)
                restored_theme = trel

            # Restore installation states
            active_map = {r["extensionId"]: r["releaseId"] for r in restored_exts}
            if restored_theme:
                active_map[restored_theme["extensionId"]] = restored_theme["releaseId"]

            for ext_id, inst in ws.installations.items():
                if ext_id in active_map:
                    inst["enabled"] = True
                    inst["activeReleaseId"] = active_map[ext_id]
                    inst["quarantined"] = False
                else:
                    inst["enabled"] = False
                inst["revision"] += 1

            plan = compose_configuration(restored_exts, theme=restored_theme, host_policy_version=ws.host_policy_version)
            snap = self._commit_snapshot(
                ws,
                plan,
                theme_release_id=restored_theme["releaseId"] if restored_theme else None,
                status="ACTIVE",
            )
            return {
                "configRevision": ws.config_revision,
                "revocationEpoch": ws.revocation_epoch,
                "rolledBackToRevision": target_snap["configRevision"],
                "snapshot": copy.deepcopy(snap),
            }

    def revoke_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        reason: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            self._check_cas(ws, expected_config_revision)
            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            rel["status"] = "REVOKED"
            rel["revokedAt"] = _now_iso()
            rel["revokeReason"] = reason[:500]
            ws.revocation_epoch += 1

            ext_id = rel["extensionId"]
            inst = ws.installations.get(ext_id)
            if inst is not None and inst["activeReleaseId"] == release_id:
                inst["enabled"] = False
                inst["activeReleaseId"] = None
                inst["revision"] += 1

            edges = [(ext, dep, opt) for (_, ext, dep, _, opt) in ws.dependencies]
            cascade = compute_cascade_dependents(ext_id, edges)
            for dep_ext in cascade:
                dinst = ws.installations.get(dep_ext)
                if dinst and dinst["enabled"]:
                    dinst["enabled"] = False
                    dinst["revision"] += 1

            active_exts, active_theme = self._active_releases_list(ws)
            plan = compose_configuration(active_exts, theme=active_theme, host_policy_version=ws.host_policy_version)
            snap = self._commit_snapshot(ws, plan, theme_release_id=active_theme["releaseId"] if active_theme else None)
            return {
                "revokedReleaseId": release_id,
                "extensionId": ext_id,
                "revocationEpoch": ws.revocation_epoch,
                "configRevision": ws.config_revision,
                "cascadeDisabled": cascade,
                "snapshot": copy.deepcopy(snap),
            }

    def export_release(self, scope: Scope, *, release_id: str) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            # Sanitized export: zero tenant/user/workspace IDs or secrets
            return {
                "schemaVersion": 2,
                "extensionId": rel["extensionId"],
                "version": rel["version"],
                "packageKind": rel["packageKind"],
                "artifactSha256": rel["artifactSha256"],
                "manifest": copy.deepcopy(rel["manifest"]),
            }

    def import_release(self, scope: Scope, *, bundle: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(bundle, Mapping) or bundle.get("schemaVersion") != 2:
            raise UiCustomizationV2Error("INVALID_IMPORT_BUNDLE", 422)
        manifest = bundle.get("manifest")
        if not isinstance(manifest, dict):
            raise UiCustomizationV2Error("INVALID_IMPORT_BUNDLE", 422)
        expected_sha = bundle.get("artifactSha256")
        if expected_sha and canonical_sha256(manifest) != expected_sha:
            raise UiCustomizationV2Error("ARTIFACT_DIGEST_MISMATCH", 409)
        return self.create_release(
            scope,
            extension_id=str(bundle.get("extensionId") or manifest.get("extensionId", "")),
            version=str(bundle.get("version") or manifest.get("version", "")),
            package_kind=str(bundle.get("packageKind", "client-ui")),
            manifest=manifest,
            install_source="import",
        )

    def sync_device(
        self,
        scope: Scope,
        *,
        device_id: str,
        platform: str,
        applied_config_revision: int = 0,
        applied_revocation_epoch: int = 0,
        safe_mode_active: bool = False,
        device_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if platform not in ("windows", "web", "android", "ios"):
            raise UiCustomizationV2Error("INVALID_PLATFORM", 422)
        clean_overrides = _validate_device_overrides(device_overrides)
        with self._lock:
            ws = self._ws(scope)
            rec = {
                "deviceId": device_id,
                "platform": platform,
                "appliedSnapshotId": ws.active_snapshot_id,
                "appliedConfigRevision": applied_config_revision,
                "appliedRevocationEpoch": applied_revocation_epoch,
                "safeModeActive": safe_mode_active,
                "deviceOverrides": clean_overrides,
                "lastSyncedAt": _now_iso(),
            }
            ws.devices[device_id] = rec
            needs_purge = applied_revocation_epoch < ws.revocation_epoch
            desired_snap = ws.snapshots.get(ws.active_snapshot_id) if ws.active_snapshot_id else None
            return {
                "device": copy.deepcopy(rec),
                "desiredConfigRevision": ws.config_revision,
                "desiredRevocationEpoch": ws.revocation_epoch,
                "mustPurgeRevokedState": needs_purge,
                "desiredSnapshot": copy.deepcopy(desired_snap),
            }

    def kv_get(self, scope: Scope, *, extension_id: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            ws = self._ws(scope)
            item = ws.kv.get((extension_id, key))
            return copy.deepcopy(item) if item is not None else None

    def kv_set(
        self,
        scope: Scope,
        *,
        extension_id: str,
        key: str,
        value: Any,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        val_bytes = _validate_kv_key_and_value(key, value)
        with self._lock:
            ws = self._ws(scope)
            existing = ws.kv.get((extension_id, key))
            if expected_revision is not None:
                cur_rev = existing["revision"] if existing else 0
                if cur_rev != expected_revision:
                    raise UiCustomizationV2Error(
                        "KV_REVISION_CONFLICT",
                        409,
                        {"expectedRevision": expected_revision, "currentRevision": cur_rev},
                    )
            ext_entries = [(k, v) for (e, k), v in ws.kv.items() if e == extension_id]
            if existing is None and len(ext_entries) >= MAX_KV_KEYS_PER_EXT:
                raise UiCustomizationV2Error("KV_QUOTA_EXCEEDED", 413, {"maxKeys": MAX_KV_KEYS_PER_EXT})
            total_bytes = sum(v["bytes"] for k, v in ext_entries if k != key) + val_bytes
            if total_bytes > MAX_KV_BYTES_PER_EXT:
                raise UiCustomizationV2Error("KV_QUOTA_EXCEEDED", 413, {"totalBytes": total_bytes, "maxBytes": MAX_KV_BYTES_PER_EXT})
            new_rev = (existing["revision"] + 1) if existing else 1
            rec = {
                "extensionId": extension_id,
                "key": key,
                "value": copy.deepcopy(value),
                "bytes": val_bytes,
                "revision": new_rev,
                "updatedAt": _now_iso(),
            }
            ws.kv[(extension_id, key)] = rec
            return copy.deepcopy(rec)

    def kv_delete(self, scope: Scope, *, extension_id: str, key: str) -> bool:
        with self._lock:
            ws = self._ws(scope)
            return ws.kv.pop((extension_id, key), None) is not None

    def kv_list(self, scope: Scope, *, extension_id: str) -> list[dict[str, Any]]:
        with self._lock:
            ws = self._ws(scope)
            return [copy.deepcopy(v) for (e, _), v in sorted(ws.kv.items()) if e == extension_id]

    def publish_marketplace_package(
        self,
        scope: Scope,
        *,
        release_id: str,
        visibility: str = "private",
        license_name: str = "UNLICENSED",
    ) -> dict[str, Any]:
        if visibility not in ("private", "workspace", "curated"):
            raise UiCustomizationV2Error("INVALID_VISIBILITY", 422)
        with self._lock:
            ws = self._ws(scope)
            rel = ws.releases.get(release_id)
            if rel is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            if rel["status"] == "REVOKED":
                raise UiCustomizationV2Error("RELEASE_REVOKED", 410)
            for existing in ws.marketplace.values():
                if existing["extensionId"] == rel["extensionId"] and existing["version"] == rel["version"]:
                    raise UiCustomizationV2Error("PACKAGE_VERSION_EXISTS", 409)
            pkg_id = uuid7()
            pkg = {
                "id": pkg_id,
                "extensionId": rel["extensionId"],
                "version": rel["version"],
                "packageKind": rel["packageKind"],
                "visibility": visibility,
                "publisher": str(rel["manifest"].get("publisher", "user")),
                "license": license_name,
                "artifactSha256": rel["artifactSha256"],
                "manifest": copy.deepcopy(rel["manifest"]),
                "publishedAt": _now_iso(),
            }
            ws.marketplace[pkg_id] = pkg
            return copy.deepcopy(pkg)

    def list_marketplace_packages(self, scope: Scope, *, visibility: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ws = self._ws(scope)
            items = list(ws.marketplace.values())
            if visibility is not None:
                items = [p for p in items if p["visibility"] == visibility]
            return [copy.deepcopy(p) for p in sorted(items, key=lambda x: x["publishedAt"], reverse=True)]

    def install_marketplace_package(self, scope: Scope, *, package_id: str) -> dict[str, Any]:
        with self._lock:
            ws = self._ws(scope)
            pkg = ws.marketplace.get(package_id)
            if pkg is None:
                raise UiCustomizationV2Error("NOT_FOUND", 404)
            return self.create_release(
                scope,
                extension_id=pkg["extensionId"],
                version=pkg["version"],
                package_kind=pkg["packageKind"],
                manifest=pkg["manifest"],
                install_source="marketplace",
            )


class PostgresUiCustomizationV2Store(InMemoryUiCustomizationV2Store):
    """PostgreSQL 0066 CAS store locking ``agent.ui_workspace_config_head`` first.

    Acquires ``SELECT ... FOR UPDATE`` on ``agent.ui_workspace_config_head`` inside
    every mutating transaction under ``aiagent.tenant_id`` / ``aiagent.owner_user_id``
    FORCED RLS session variables.
    """

    def __init__(self, db: Database) -> None:
        super().__init__()
        self._db = db

    def _lock_head_pg(self, cur: Any, scope: Scope, expected_config_revision: int | None) -> tuple[int, int]:
        cur.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (scope.user_id,))
        cur.execute(
            """
            INSERT INTO agent.ui_workspace_config_head (tenant_id, owner_user_id, workspace_id)
            VALUES (%s, %s, %s)
            ON CONFLICT (tenant_id, owner_user_id, workspace_id) DO NOTHING
            """,
            (scope.tenant_id, scope.user_id, scope.workspace_id),
        )
        cur.execute(
            """
            SELECT config_revision, revocation_epoch
            FROM agent.ui_workspace_config_head
            WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
            FOR UPDATE
            """,
            (scope.tenant_id, scope.user_id, scope.workspace_id),
        )
        row = cur.fetchone()
        if row is not None:
            cur_rev = int(row["config_revision"])
            cur_epoch = int(row["revocation_epoch"])
            if expected_config_revision is not None and expected_config_revision != cur_rev:
                raise UiCustomizationV2Error(
                    "CONFIG_REVISION_CONFLICT",
                    409,
                    {"expectedConfigRevision": expected_config_revision, "currentConfigRevision": cur_rev},
                )
            return cur_rev, cur_epoch
        return 1, 1

    def activate_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        expected_artifact_sha256: str,
        expected_config_revision: int | None = None,
        exclusive_owners: Mapping[str, str] | None = None,
        platform: str = "desktop_egui",
    ) -> dict[str, Any]:
        with self._db.tx(tenant=scope.tenant_id) as cur:
            self._lock_head_pg(cur, scope, expected_config_revision)
            res = super().activate_release(
                scope,
                release_id=release_id,
                expected_artifact_sha256=expected_artifact_sha256,
                expected_config_revision=expected_config_revision,
                exclusive_owners=exclusive_owners,
                platform=platform,
            )
            cur.execute(
                """
                UPDATE agent.ui_workspace_config_head
                SET config_revision = %s, active_snapshot_id = %s, updated_at = now()
                WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
                """,
                (res["configRevision"], res["snapshot"]["id"], scope.tenant_id, scope.user_id, scope.workspace_id),
            )
            return res

    def revoke_release(
        self,
        scope: Scope,
        *,
        release_id: str,
        reason: str,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._db.tx(tenant=scope.tenant_id) as cur:
            self._lock_head_pg(cur, scope, expected_config_revision)
            res = super().revoke_release(
                scope,
                release_id=release_id,
                reason=reason,
                expected_config_revision=expected_config_revision,
            )
            cur.execute(
                """
                UPDATE agent.ui_workspace_config_head
                SET config_revision = %s, revocation_epoch = %s, active_snapshot_id = %s, updated_at = now()
                WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
                """,
                (
                    res["configRevision"],
                    res["revocationEpoch"],
                    res["snapshot"]["id"],
                    scope.tenant_id,
                    scope.user_id,
                    scope.workspace_id,
                ),
            )
            return res


# ---------------------------------------------------------------------------
# 4. StudioV2Service (Context-Aware NL Generate & CAS Patch)
# ---------------------------------------------------------------------------


class StudioV2Service:
    """Studio 2.0 NL generator and CAS patcher with secret redaction & capability-delta fencing."""

    def list_reference_extensions(self) -> list[dict[str, Any]]:
        return [copy.deepcopy(m) for _, m in sorted(REFERENCE_EXTENSIONS.items())]

    def generate_v2(
        self,
        scope: Scope,
        store: UiCustomizationV2Store,
        *,
        prompt: str,
        extension_id: str | None = None,
        package_kind: str = "client-ui",
        version: str = "1.0.0",
        title: str | None = None,
        requested_capabilities: list[str] | None = None,
        target_slot: str = "workspace.panels",
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            raise UiCustomizationV2Error("PROMPT_REQUIRED", 422)
        for pat in UNSAFE_PROMPT_PATTERNS:
            if pat.search(prompt):
                raise UiCustomizationV2Error("UNSAFE_GENERATION_REQUEST", 403)

        sanitized_prompt = redact_prompt_secrets(prompt.strip())

        if extension_id and extension_id in REFERENCE_EXTENSIONS:
            manifest = copy.deepcopy(REFERENCE_EXTENSIONS[extension_id])
            manifest["version"] = version
            if title:
                manifest["displayName"] = redact_prompt_secrets(title)
            if requested_capabilities is not None:
                manifest["permissions"] = list(requested_capabilities)
        else:
            ext_id = extension_id or f"studio.ext-{uuid7()[:8]}"
            if any(ext_id.lower().startswith(p) for p in RESERVED_NAMESPACE_PREFIXES):
                raise UiCustomizationV2Error("NAMESPACE_VIOLATION", 422)
            display_name = redact_prompt_secrets(title or sanitized_prompt[:48] or "Custom Extension")
            caps = list(requested_capabilities) if requested_capabilities is not None else ["ui.slot.workspace_panels", "usage.summary.read"]
            mutation = "replace" if target_slot in EXCLUSIVE_SLOT_IDS else "append"
            manifest = {
                "schemaVersion": 2,
                "tier": 1,
                "extensionId": ext_id,
                "publisher": ext_id.split(".")[0],
                "name": ext_id.split(".")[1] if "." in ext_id else ext_id,
                "displayName": display_name,
                "version": version,
                "minHostVersion": "2.0.0",
                "kind": "ui-extension",
                "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
                "permissions": caps,
                "contributes": {
                    "slots": [
                        {
                            "contributionId": "main-widget",
                            "slotId": target_slot,
                            "mutation": mutation,
                            "title": display_name,
                            "surface": {
                                "schemaVersion": 2,
                                "catalog": "aiagent.rich.v2",
                                "surfaceId": f"surf-{ext_id.replace('.', '-')}",
                                "revision": 1,
                                "root": "root",
                                "title": display_name,
                                "fallbackText": display_name,
                                "actions": [],
                                "nodes": [
                                    {"id": "root", "kind": "Column", "children": ["t1"]},
                                    {"id": "t1", "kind": "Text", "props": {"text": sanitized_prompt[:200]}},
                                ],
                            },
                        }
                    ]
                },
                "integrity": {
                    "catalogId": "aiagent.rich.v2",
                    "wasmAllowed": False,
                    "scriptAllowed": False,
                },
            }

        rel = store.create_release(
            scope,
            extension_id=manifest["extensionId"],
            version=manifest["version"],
            package_kind=package_kind,
            manifest=manifest,
            install_source="studio",
        )
        return {"release": rel, "sanitizedPrompt": sanitized_prompt}

    def patch_v2(
        self,
        scope: Scope,
        store: UiCustomizationV2Store,
        *,
        base_release_id: str,
        expected_base_artifact_sha256: str,
        prompt: str,
        version: str | None = None,
        add_capabilities: list[str] | None = None,
        patch_title: str | None = None,
    ) -> dict[str, Any]:
        for pat in UNSAFE_PROMPT_PATTERNS:
            if pat.search(prompt):
                raise UiCustomizationV2Error("UNSAFE_GENERATION_REQUEST", 403)

        base = store.get_release(scope, base_release_id)
        if base["artifactSha256"] != expected_base_artifact_sha256:
            raise UiCustomizationV2Error(
                "STALE_BASE_ARTIFACT",
                409,
                {"expected": expected_base_artifact_sha256, "actual": base["artifactSha256"]},
            )

        patched_manifest = copy.deepcopy(base["manifest"])
        base_sv = parse_semver(base["version"])
        new_version = version or f"{base_sv.major}.{base_sv.minor}.{base_sv.patch + 1}"
        patched_manifest["version"] = new_version

        if patch_title:
            patched_manifest["displayName"] = redact_prompt_secrets(patch_title)

        old_caps = set(base.get("permissions", []))
        new_caps_list = list(patched_manifest.get("permissions", []))
        for cap in add_capabilities or []:
            if cap not in new_caps_list:
                new_caps_list.append(cap)
        patched_manifest["permissions"] = new_caps_list
        added_caps = sorted(set(new_caps_list) - old_caps)

        rel = store.create_release(
            scope,
            extension_id=base["extensionId"],
            version=new_version,
            package_kind=base["packageKind"],
            manifest=patched_manifest,
            install_source="studio",
        )
        return {
            "release": rel,
            "baseReleaseId": base_release_id,
            "capabilityDelta": added_caps,
            "requiresReapproval": True,
            "permissionEscalated": bool(added_caps),
        }


# ---------------------------------------------------------------------------
# 5. CapabilityDispatcherV2 (Authoritative Execution + Threat T-11 Controls)
# ---------------------------------------------------------------------------


class CapabilityDispatcherV2:
    """Authoritative backend capability dispatcher with digest, epoch, approval, and T-11 guards."""

    def __init__(self, store: UiCustomizationV2Store) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._idempotency_cache: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._translate_timestamps: dict[tuple[str, str], deque[float]] = {}

    def execute(
        self,
        scope: Scope,
        *,
        extension_id: str,
        capability_id: str,
        release_sha256: str,
        revocation_epoch: int,
        payload: dict[str, Any] | None = None,
        user_confirmed: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if capability_id not in CAPABILITY_APPROVAL_TIERS or capability_id not in CANONICAL_CAPABILITY_IDS:
            raise UiCustomizationV2Error("CAPABILITY_FORBIDDEN", 403, {"capabilityId": capability_id})

        state = self._store.get_state(scope)
        if revocation_epoch < state["revocationEpoch"]:
            raise UiCustomizationV2Error(
                "REVOCATION_EPOCH_STALE",
                409,
                {"clientEpoch": revocation_epoch, "currentEpoch": state["revocationEpoch"]},
            )

        inst = next((i for i in state["installations"] if i["extensionId"] == extension_id), None)
        if inst is None or not inst["enabled"] or inst["quarantined"] or not inst["activeReleaseId"]:
            raise UiCustomizationV2Error("EXTENSION_NOT_ACTIVE", 403, {"extensionId": extension_id})

        rel = self._store.get_release(scope, inst["activeReleaseId"])
        if rel["status"] == "REVOKED":
            raise UiCustomizationV2Error("RELEASE_REVOKED", 410)
        if rel["artifactSha256"] != release_sha256:
            raise UiCustomizationV2Error(
                "RELEASE_DIGEST_MISMATCH",
                409,
                {"expected": rel["artifactSha256"], "provided": release_sha256},
            )
        if capability_id not in rel.get("permissions", []):
            raise UiCustomizationV2Error(
                "CAPABILITY_NOT_GRANTED",
                403,
                {"extensionId": extension_id, "capabilityId": capability_id},
            )

        tier = CAPABILITY_APPROVAL_TIERS[capability_id]
        if tier == "user_confirm":
            if not user_confirmed:
                raise UiCustomizationV2Error("USER_CONFIRM_REQUIRED", 403, {"capabilityId": capability_id})
            if not idempotency_key or not idempotency_key.strip():
                raise UiCustomizationV2Error("IDEMPOTENCY_KEY_REQUIRED", 400, {"capabilityId": capability_id})
            idem_k = (scope.tenant_id, scope.user_id, scope.workspace_id, extension_id, idempotency_key.strip())
            with self._lock:
                cached = self._idempotency_cache.get(idem_k)
                if cached is not None:
                    return copy.deepcopy(cached)

        body = payload or {}
        result: dict[str, Any]

        if capability_id == "context.usage.read":
            result = {"usedTokens": 4200, "maxTokens": 128000, "usagePct": 3.28}
        elif capability_id == "context.compact.run":
            result = {"compacted": True, "savedTokens": 1800, "idempotencyKey": idempotency_key}
        elif capability_id == "usage.summary.read":
            result = {"sessionUsd": 0.14, "monthUsd": 4.82, "requests": 19}
        elif capability_id == "chat.message.translate":
            text = body.get("text")
            target_lang = str(body.get("targetLanguage", "ja"))
            if not isinstance(text, str) or not text:
                raise UiCustomizationV2Error("INVALID_TRANSLATE_INPUT", 422)
            raw_bytes = len(text.encode("utf-8"))
            if raw_bytes > TRANSLATE_MAX_INPUT_BYTES:
                raise UiCustomizationV2Error(
                    "INPUT_TOO_LARGE",
                    413,
                    {"bytes": raw_bytes, "maxBytes": TRANSLATE_MAX_INPUT_BYTES},
                )
            # Threat T-11: per-(user, extension) sliding window rate limit
            rl_key = (scope.user_id, extension_id)
            now = _utc_epoch_s()
            with self._lock:
                dq = self._translate_timestamps.setdefault(rl_key, deque())
                while dq and now - dq[0] > 60.0:
                    dq.popleft()
                if len(dq) >= TRANSLATE_RATE_LIMIT_PER_MIN:
                    raise UiCustomizationV2Error("RATE_LIMITED", 429, {"limitPerMin": TRANSLATE_RATE_LIMIT_PER_MIN})
                dq.append(now)
            # Strictly non-agentic isolated transform (zero tools, zero memory)
            result = {
                "translatedText": f"[{target_lang}] {text[:TRANSLATE_MAX_OUTPUT_TOKENS]}",
                "targetLanguage": target_lang,
                "nonAgentic": True,
                "maxOutputTokens": TRANSLATE_MAX_OUTPUT_TOKENS,
            }
        elif capability_id == "chat.messages.send":
            msg = body.get("text")
            if not isinstance(msg, str) or not msg.strip():
                raise UiCustomizationV2Error("INVALID_MESSAGE_TEXT", 422)
            result = {"queued": True, "messageId": uuid7(), "idempotencyKey": idempotency_key}
        elif capability_id == "agent.task.read":
            result = {"activeTasks": [{"id": "task-1", "status": "running", "progress": 60}]}
        elif capability_id == "storage.kv.get":
            key = str(body.get("key", ""))
            entry = self._store.kv_get(scope, extension_id=extension_id, key=key)
            result = {"found": entry is not None, "entry": entry}
        elif capability_id == "storage.kv.set":
            key = str(body.get("key", ""))
            entry = self._store.kv_set(
                scope,
                extension_id=extension_id,
                key=key,
                value=body.get("value"),
                expected_revision=body.get("expectedRevision"),
            )
            result = {"saved": True, "entry": entry}
        elif capability_id == "ui.navigation.open":
            route = str(body.get("route", "/"))
            result = {"navigateTo": route}
        elif capability_id == "ui.composer.insert":
            snippet = str(body.get("text", ""))
            result = {"insertedChars": len(snippet)}
        else:
            raise UiCustomizationV2Error("CAPABILITY_FORBIDDEN", 403)

        envelope = {
            "ok": True,
            "capabilityId": capability_id,
            "extensionId": extension_id,
            "revocationEpoch": state["revocationEpoch"],
            "result": result,
        }
        if tier == "user_confirm" and idempotency_key:
            idem_k = (scope.tenant_id, scope.user_id, scope.workspace_id, extension_id, idempotency_key.strip())
            with self._lock:
                self._idempotency_cache[idem_k] = copy.deepcopy(envelope)
        return envelope
