"""Unified Production Capability Gate & Fail-Closed Profile Resolution (CAMP-K / R2 & R16-06).

Consolidates production activation contracts for all gated capabilities
(SPEC-GAP-0108, SPEC-GAP-0109, SPEC-GAP-0115) without blanket-unlocking
unimplemented features or regressing already-enabled PR #172/#173/#175/#177
capabilities.

Design invariants (R16-06):
- Never trust a static ``production_ready`` boolean as runtime readiness.
  Every ``live_runtime_gated`` and ``gated_by_contract`` capability evaluates
  live environment flags and live runtime prerequisites (delegating to
  existing subsystem safety gates where applicable).
- ``intentional_safety_gate`` and ``unimplemented_or_pending_campaign``
  capabilities remain strictly fail-closed in ``production`` regardless of
  runtime probes or bare env self-assertions.
- Owning campaign assignments are cross-checked against the canonical
  SPEC-AUDIT-01 baseline (``development-campaigns.md`` / ``findings.json``).
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from aiagent_core import config as _core_config
from aiagent_core.config import PROFILES, ConfigError
from aiagent_core.config import profile as _config_profile

CapabilityCategory = Literal[
    "live_runtime_gated",
    "gated_by_contract",
    "intentional_safety_gate",
    "unimplemented_or_pending_campaign",
]

RuntimeProbe = Callable[[str, Mapping[str, str]], tuple[bool, str, tuple[str, ...]]]

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


@dataclass(frozen=True)
class ActivationContract:
    """Declarative production activation contract for a single capability."""

    feature_id: str
    category: CapabilityCategory
    disabled_reason: str
    required_gates: tuple[str, ...]
    owner_campaign: str
    description: str
    runtime_delegation: str = ""


@dataclass(frozen=True)
class CapabilityDecision:
    """Machine-readable admission decision returned by evaluate_capability()."""

    feature_id: str
    allowed: bool
    reason: str
    profile: str
    category: CapabilityCategory
    unmet_gates: tuple[str, ...]
    owner_campaign: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "featureId": self.feature_id,
            "allowed": self.allowed,
            "reason": self.reason,
            "profile": self.profile,
            "category": self.category,
            "unmetGates": list(self.unmet_gates),
            "ownerCampaign": self.owner_campaign,
        }


class CapabilityDeniedError(RuntimeError):
    """Raised by require_capability() / assert_capability_enabled() when admission is denied."""

    def __init__(self, decision: CapabilityDecision, *, http_status: int = 503) -> None:
        self.decision = decision
        self.feature_id = decision.feature_id
        self.reason = decision.reason
        self.profile = decision.profile
        self.unmet_gates = decision.unmet_gates
        self.http_status = http_status
        super().__init__(
            f"capability {decision.feature_id!r} denied in profile {decision.profile!r}: {decision.reason}"
        )


def resolve_effective_profile(
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Fail-closed profile resolver: defaults to 'production' when AIAGENT_PROFILE is unset."""
    if profile is not None:
        p = profile.strip().lower()
        if p not in PROFILES:
            raise ConfigError(f"unknown AIAGENT_PROFILE {profile!r}")
        return p
    return _config_profile(env)


def _effective_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return env if env is not None else os.environ


def _has_secret_in_env(env: Mapping[str, str], name: str) -> bool:
    """Check whether a secret env var or its *_FILE counterpart is non-empty without leaking its value."""
    direct = env.get(name, "").strip()
    if direct:
        return True
    file_path = env.get(f"{name}_FILE", "").strip()
    if not file_path:
        return False
    try:
        path = Path(file_path)
        return path.is_file() and bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def _read_secret_value(env: Mapping[str, str], name: str) -> str:
    direct = env.get(name, "").strip()
    if direct:
        return direct
    file_path = env.get(f"{name}_FILE", "").strip()
    if not file_path:
        return ""
    try:
        path = Path(file_path)
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _evaluate_x_connector_v2_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Live runtime probe mirroring X Connector 2.0 fail-closed Vault + Sentinel egress gates (PR #172)."""
    raw_enabled = env.get("AIAGENT_X_CONNECTOR_ENABLED", "").strip().lower()
    if raw_enabled in _FALSY:
        return False, "X_CONNECTOR_V2_DISABLED", ("x_connector_enabled",)
    if eff_profile != "production":
        return True, "ok", ()
    satisfied = gates_satisfied or {}
    unmet: list[str] = []
    vault_ok = bool(satisfied.get("x_vault_key_configured")) or (
        _has_secret_in_env(env, "AIAGENT_CONNECTOR_KEYS") or _has_secret_in_env(env, "AIAGENT_CONNECTOR_KEY")
    )
    if not vault_ok:
        unmet.append("x_vault_key_configured")
    egress_ok = bool(satisfied.get("sentinel_egress_proxy_configured")) or bool(
        env.get("AIAGENT_EGRESS_PROXY", "").strip()
    )
    if not egress_ok:
        unmet.append("sentinel_egress_proxy_configured")
    if unmet:
        return False, "X_CONNECTOR_V2_UNAVAILABLE", tuple(unmet)
    return True, "ok", ()


def _evaluate_kanaria_asr_worker_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Live runtime probe mirroring aiagent_multimodal.limits.asr_worker_production_ready() (PR #175)."""
    raw_enabled = env.get("AIAGENT_ASR_ENABLED", "").strip().lower()
    if eff_profile != "production":
        if raw_enabled in _FALSY:
            return False, "KANARIA_ASR_DISABLED", ("asr_enabled",)
        return True, "ok", ()
    satisfied = gates_satisfied or {}
    unmet: list[str] = []
    if not (bool(satisfied.get("asr_enabled")) or raw_enabled in {"1", "true"}):
        unmet.append("asr_enabled")
    if not (
        bool(satisfied.get("asr_worker_mode")) or env.get("AIAGENT_ASR_EXECUTION_MODE", "").strip().lower() == "worker"
    ):
        unmet.append("asr_worker_mode")
    if not (
        bool(satisfied.get("asr_worker_endpoint_configured"))
        or bool(env.get("AIAGENT_ASR_WORKER_ENDPOINT", "").strip())
    ):
        unmet.append("asr_worker_endpoint_configured")
    key_ok = bool(satisfied.get("asr_worker_rpc_key_valid"))
    if not key_ok:
        raw_key = _read_secret_value(env, "AIAGENT_API_ASR_RPC_KEY")
        if raw_key:
            try:
                key_ok = len(bytes.fromhex(raw_key)) >= 32
            except ValueError:
                key_ok = False
    if not key_ok:
        unmet.append("asr_worker_rpc_key_valid")
    if unmet:
        return False, "KANARIA_ASR_UNAVAILABLE", tuple(unmet)
    return True, "ok", ()


def _evaluate_universal_connectivity_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Live runtime probe validating edge origin, trusted proxy CIDRs, allowed hosts, and production TLS (PR #177)."""
    satisfied = gates_satisfied or {}
    if not bool(satisfied.get("connectivity_origin_and_proxy_config_valid")):
        try:
            origin = _core_config.public_origin(env)
            _core_config.allowed_hosts(env)
            _core_config.trusted_proxy_cidrs(env)
        except ConfigError:
            return False, "CONNECTIVITY_CONFIG_INVALID", ("connectivity_origin_and_proxy_config_valid",)
    else:
        origin = env.get("AIAGENT_PUBLIC_ORIGIN", "").strip() or None

    if eff_profile == "production" and origin and not bool(satisfied.get("production_tls_origin_valid")):
        parsed = urlsplit(origin)
        host = (parsed.hostname or "").strip().lower()
        if parsed.scheme.lower() != "https" and host not in _LOOPBACK_HOSTS:
            return False, "CONNECTIVITY_TLS_REQUIRED", ("production_tls_origin_valid",)
    return True, "ok", ()


def _evaluate_device_control_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Delegate live device control readiness to aiagent_gateways.device_gates.evaluate_device_production_gates()."""
    if gates_satisfied is not None:
        required = CAPABILITY_CONTRACTS["device_control"].required_gates
        unmet = tuple(g for g in required if not gates_satisfied.get(g, False))
        if unmet:
            return False, "DEVICE_PRODUCTION_DISABLED", unmet
        return True, "ok", ()
    try:
        from aiagent_gateways.device_gates import evaluate_device_production_gates

        status = evaluate_device_production_gates(profile=eff_profile, env=env)
        return status.allowed, status.reason, status.remaining_gates
    except ImportError:
        return False, "DEVICE_PRODUCTION_DISABLED", CAPABILITY_CONTRACTS["device_control"].required_gates


def _evaluate_memory_semantic_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Delegate live Mem0 semantic memory readiness to aiagent_core.config.semantic_memory_availability_decision()."""
    if gates_satisfied is not None:
        required = CAPABILITY_CONTRACTS["memory_semantic"].required_gates
        unmet = tuple(g for g in required if not gates_satisfied.get(g, False))
        if unmet:
            return False, "MEMORY_SEMANTIC_PRODUCTION_DISABLED", unmet
        return True, "ok", ()
    env_dict = dict(env)
    allowed, reason = _core_config.semantic_memory_availability_decision(profile=eff_profile, env=env_dict)
    if allowed:
        return True, reason, ()
    if reason == "MEMORY_SEMANTIC_PRODUCTION_PRECONDITIONS_UNMET":
        _ok, missing = _core_config.verify_mem0_production_preconditions(env=env_dict)
        return False, reason, missing or ("production_mem0_activation_context",)
    if eff_profile == "production":
        return False, "MEMORY_SEMANTIC_PRODUCTION_DISABLED", ("production_mem0_activation_context",)
    return False, reason, ("memory_semantic_enabled",)


_INVALID_CELL_IDS = frozenset({"", "0", "false", "no", "off", "none", "null", "default", "true", "1"})


def verify_isolated_worker_attestation(raw: str | None) -> tuple[bool, tuple[str, ...]]:
    """Verify structured non-root, no-network, resource-bounded isolated worker/parser attestation.

    Rejects empty strings, bare boolean self-assertions (e.g. "1" or "true"), and any
    attestation missing a worker cell identifier or any confinement claim (SPEC-GAP-0066).
    """
    text = (raw or "").strip()
    if not text or text.lower() in _TRUTHY or text.lower() in _FALSY:
        return False, ("worker_cell_id", "non_root", "no_network", "resource_bounded")

    parsed: dict[str, Any] = {}
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except (ValueError, TypeError):
            return False, ("worker_cell_id", "non_root", "no_network", "resource_bounded")
        if not isinstance(loaded, dict):
            return False, ("worker_cell_id", "non_root", "no_network", "resource_bounded")
        parsed = loaded
    else:
        for token in text.replace(";", ",").split(","):
            part = token.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            parsed[k.strip()] = v.strip()

    normalized: dict[str, Any] = {
        str(k).strip().lower().replace("_", "").replace("-", ""): v for k, v in parsed.items()
    }

    def _is_true_claim(val: Any) -> bool:
        if isinstance(val, bool):
            return val is True
        if isinstance(val, int):
            return val == 1
        if isinstance(val, str):
            return val.strip().lower() in _TRUTHY
        return False

    cell_raw = (
        normalized.get("cellid")
        or normalized.get("workercell")
        or normalized.get("sandboxid")
        or normalized.get("attestationid")
        or ""
    )
    cell_str = str(cell_raw).strip() if isinstance(cell_raw, str) else ""
    unmet: list[str] = []
    if not cell_str or cell_str.lower() in _INVALID_CELL_IDS:
        unmet.append("worker_cell_id")
    if not _is_true_claim(normalized.get("nonroot")):
        unmet.append("non_root")
    if not _is_true_claim(normalized.get("nonetwork")):
        unmet.append("no_network")
    if not _is_true_claim(normalized.get("resourcebounded")):
        unmet.append("resource_bounded")
    if unmet:
        return False, tuple(unmet)
    return True, ()


def _evaluate_artifact_generation_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Live runtime probe mirroring aiagent_artifact_generation.contracts.artgen_availability_decision()."""
    enabled = env.get("AIAGENT_ARTIFACT_GEN_ENABLED", "0").strip().lower() in _TRUTHY
    if eff_profile != "production":
        if not enabled:
            return False, "ARTGEN_DISABLED", ("artifact_gen_enabled",)
        return True, "OK", ()
    if gates_satisfied is not None:
        required = CAPABILITY_CONTRACTS["artifact_generation"].required_gates
        unmet = tuple(g for g in required if not gates_satisfied.get(g, False))
        if unmet:
            return False, "ARTGEN_PRODUCTION_DISABLED", unmet
        return True, "OK_ISOLATED_WORKER", ()
    unmet_live: list[str] = []
    if not enabled:
        unmet_live.append("artifact_gen_enabled")
    isolated_flag = env.get("AIAGENT_ARTIFACT_GEN_ISOLATED_WORKER", "").strip().lower() in _TRUTHY
    attested_ok, _attested_unmet = verify_isolated_worker_attestation(
        env.get("AIAGENT_ARTIFACT_GEN_WORKER_ATTESTATION", "")
    )
    if not (isolated_flag and attested_ok):
        unmet_live.append("isolated_worker_attested")
    if unmet_live:
        return False, "ARTGEN_PRODUCTION_DISABLED", tuple(unmet_live)
    return True, "OK_ISOLATED_WORKER", ()


def _evaluate_multimodal_general_live(
    eff_profile: str,
    env: Mapping[str, str],
    gates_satisfied: Mapping[str, bool] | None,
) -> tuple[bool, str, tuple[str, ...]]:
    """Live runtime probe mirroring aiagent_multimodal.limits.mmi_availability_decision()."""
    tool_raw = env.get("AIAGENT_MULTIMODAL_TOOL_ENABLED")
    if tool_raw is not None and tool_raw.strip() != "1":
        return False, "MMI_TOOL_DISABLED", ("multimodal_tool_enabled",)
    if eff_profile != "production":
        return True, "OK", ()
    if gates_satisfied is not None:
        required = CAPABILITY_CONTRACTS["multimodal_general"].required_gates
        unmet = tuple(g for g in required if not gates_satisfied.get(g, False))
        if unmet:
            return False, "MMI_PRODUCTION_DISABLED", unmet
        return True, "ok", ()
    isolated_parser = env.get("AIAGENT_MULTIMODAL_ISOLATED_PARSER", "").strip().lower() in _TRUTHY
    parser_attested, _parser_unmet = verify_isolated_worker_attestation(
        env.get("AIAGENT_MULTIMODAL_PARSER_ATTESTATION", "")
    )
    if isolated_parser and parser_attested:
        return True, "OK_ISOLATED_PARSER", ()
    asr_ok, _asr_reason, _asr_unmet = _evaluate_kanaria_asr_worker_live(eff_profile, env, None)
    if asr_ok:
        return True, "OK_ASR_WORKER_ONLY", ()
    return False, "MMI_PRODUCTION_DISABLED", ("isolated_parser_sandbox_or_asr_worker_rpc",)


CAPABILITY_CONTRACTS: dict[str, ActivationContract] = {
    # --- Intentional permanent safety gates in production ---
    "fake_embedding": ActivationContract(
        feature_id="fake_embedding",
        category="intentional_safety_gate",
        disabled_reason="FAKE_EMBEDDING_PRODUCTION_DISABLED",
        required_gates=("non_production_profile",),
        owner_campaign="CAMP-K",
        description="Deterministic fake embedding provider is forbidden in production.",
        runtime_delegation="aiagent_gateways.model_gateway + aiagent_gateways.memory_indexer",
    ),
    "fault_injection": ActivationContract(
        feature_id="fault_injection",
        category="intentional_safety_gate",
        disabled_reason="FAULT_INJECTION_PRODUCTION_DISABLED",
        required_gates=("test_profile_only",),
        owner_campaign="CAMP-K",
        description="AIAGENT_FAULT process termination is restricted strictly to AIAGENT_PROFILE=test.",
        runtime_delegation="aiagent_core.fault_injection.maybe_fault + validate_fault_injection_config",
    ),
    "memory_autosave": ActivationContract(
        feature_id="memory_autosave",
        category="intentional_safety_gate",
        disabled_reason="MEMORY_AUTOSAVE_PRODUCTION_DISABLED",
        required_gates=("explicit_consent_and_privacy_contract",),
        owner_campaign="CAMP-B",
        description="Unconsented background memory autosave remains gated in production (SPEC-AUDIT-01: CAMP-B).",
        runtime_delegation="aiagent_core.config.semantic_autosave_availability_decision",
    ),
    # --- Gated by explicit production activation contracts (live runtime evaluated) ---
    "device_control": ActivationContract(
        feature_id="device_control",
        category="gated_by_contract",
        disabled_reason="DEVICE_PRODUCTION_DISABLED",
        required_gates=("device_enabled", "device_production_gates_met", "device_gateway_wired"),
        owner_campaign="CAMP-J",
        description="Native device execution gated by evaluate_device_production_gates() (PR #173/#177; SPEC-AUDIT-01: CAMP-J).",
        runtime_delegation="aiagent_gateways.device_gates.evaluate_device_production_gates",
    ),
    "memory_semantic": ActivationContract(
        feature_id="memory_semantic",
        category="gated_by_contract",
        disabled_reason="MEMORY_SEMANTIC_PRODUCTION_DISABLED",
        required_gates=("production_mem0_activation_context",),
        owner_campaign="CAMP-B",
        description="Semantic Mem0 memory requires live opt-in + 16 server preconditions (SPEC-AUDIT-01: CAMP-B).",
        runtime_delegation="aiagent_core.config.semantic_memory_availability_decision + aiagent_memory.managed_mem0.evaluate_conditional_production_activation",
    ),
    "multimodal_general": ActivationContract(
        feature_id="multimodal_general",
        category="gated_by_contract",
        disabled_reason="MMI_PRODUCTION_DISABLED",
        required_gates=("isolated_parser_sandbox_or_asr_worker_rpc",),
        owner_campaign="CAMP-G",
        description="General MMI parsing gated; Kanaria audio/video ASR worker RPC enabled via PR #175 (SPEC-AUDIT-01: CAMP-G).",
        runtime_delegation="aiagent_multimodal.limits.mmi_availability_decision",
    ),
    # --- Shipped subsystems from merged PRs (evaluated live against runtime prerequisites, never static True) ---
    "x_connector_v2": ActivationContract(
        feature_id="x_connector_v2",
        category="live_runtime_gated",
        disabled_reason="X_CONNECTOR_V2_UNAVAILABLE",
        required_gates=("x_vault_key_configured", "sentinel_egress_proxy_configured"),
        owner_campaign="CAMP-H",
        description="X Connector 2.0 / TwiFork / Sentinel authority (PR #172; SPEC-AUDIT-01: CAMP-H).",
        runtime_delegation="aiagent_connectors.x_v2.composition.resolve_x_vault_crypto + SentinelEgressPolicy",
    ),
    "kanaria_asr_worker": ActivationContract(
        feature_id="kanaria_asr_worker",
        category="live_runtime_gated",
        disabled_reason="KANARIA_ASR_UNAVAILABLE",
        required_gates=(
            "asr_enabled",
            "asr_worker_mode",
            "asr_worker_endpoint_configured",
            "asr_worker_rpc_key_valid",
        ),
        owner_campaign="CAMP-G",
        description="Kanaria ASR / audio-video worker RPC & low-memory control (PR #175; SPEC-AUDIT-01: CAMP-G).",
        runtime_delegation="aiagent_multimodal.limits.asr_worker_production_ready",
    ),
    "universal_connectivity": ActivationContract(
        feature_id="universal_connectivity",
        category="live_runtime_gated",
        disabled_reason="CONNECTIVITY_UNAVAILABLE",
        required_gates=("connectivity_origin_and_proxy_config_valid", "production_tls_origin_valid"),
        owner_campaign="CAMP-J",
        description="Universal Connectivity / Device Gateway / Remote Access TLS (PR #177; SPEC-AUDIT-01: CAMP-J).",
        runtime_delegation="aiagent_core.config.{public_origin,allowed_hosts,trusted_proxy_cidrs} + aiagent_api.connectivity",
    ),
    # --- Unimplemented or pending domain campaigns (MUST remain closed in production) ---
    "artifact_generation": ActivationContract(
        feature_id="artifact_generation",
        category="gated_by_contract",
        disabled_reason="ARTGEN_PRODUCTION_DISABLED",
        required_gates=("artifact_gen_enabled", "isolated_worker_attested"),
        owner_campaign="CAMP-G",
        description="Artifact generation requires AIAGENT_ARTIFACT_GEN_ENABLED=1 and attested non-root/no-network/resource-bounded isolated worker confinement in production (CAMP-G / SPEC-GAP-0066).",
        runtime_delegation="aiagent_artifact_generation.contracts.artgen_availability_decision",
    ),
    "browser_live_observe": ActivationContract(
        feature_id="browser_live_observe",
        category="unimplemented_or_pending_campaign",
        disabled_reason="BROWSER_LIVE_OBSERVE_PRODUCTION_DISABLED",
        required_gates=("camp_d_browser_isolation_closure",),
        owner_campaign="CAMP-D",
        description="Browser live observe remains production-disabled until CAMP-D.",
        runtime_delegation="aiagent_browser.live_observe.browser_live_observe_availability_decision",
    ),
    "change_intelligence": ActivationContract(
        feature_id="change_intelligence",
        category="unimplemented_or_pending_campaign",
        disabled_reason="CHANGE_INTELLIGENCE_PRODUCTION_DISABLED",
        required_gates=("camp_h_change_intelligence_closure",),
        owner_campaign="CAMP-H",
        description="Change intelligence remains production-disabled until CAMP-H (SPEC-GAP-0057).",
        runtime_delegation="aiagent_api.change_routes.change_intelligence_availability_decision",
    ),
    "connectors_generic": ActivationContract(
        feature_id="connectors_generic",
        category="unimplemented_or_pending_campaign",
        disabled_reason="CONNECTORS_PRODUCTION_DISABLED",
        required_gates=("camp_f_connector_hardening",),
        owner_campaign="CAMP-F",
        description="Generic connectors remain production-disabled until CAMP-F (SPEC-GAP-0044; X Connector 2.0 is separate).",
        runtime_delegation="aiagent_connectors.service.connector_availability_decision",
    ),
    "event_ingestion": ActivationContract(
        feature_id="event_ingestion",
        category="unimplemented_or_pending_campaign",
        disabled_reason="EVENT_INGESTION_PRODUCTION_DISABLED",
        required_gates=("camp_h_event_ingestion_closure",),
        owner_campaign="CAMP-H",
        description="Event ingestion remains production-disabled until CAMP-H (SPEC-GAP-0051/0057).",
        runtime_delegation="aiagent_event_ingestion.contracts.event_ingestion_availability_decision",
    ),
    "intelligence": ActivationContract(
        feature_id="intelligence",
        category="unimplemented_or_pending_campaign",
        disabled_reason="INTELLIGENCE_PRODUCTION_DISABLED",
        required_gates=("camp_c_intelligence_closure",),
        owner_campaign="CAMP-C",
        description="Intelligence subsystem remains production-disabled until CAMP-C (SPEC-GAP-0055/0056).",
        runtime_delegation="aiagent_intelligence.contracts.intelligence_availability_decision",
    ),
    "marketplace": ActivationContract(
        feature_id="marketplace",
        category="unimplemented_or_pending_campaign",
        disabled_reason="MARKETPLACE_PRODUCTION_DISABLED",
        required_gates=("camp_i_marketplace_closure",),
        owner_campaign="CAMP-I",
        description="Marketplace remains production-disabled until CAMP-I (SPEC-GAP-0088/0092).",
        runtime_delegation="aiagent_api.marketplace_routes.marketplace_availability_decision",
    ),
    "mcp_vault": ActivationContract(
        feature_id="mcp_vault",
        category="unimplemented_or_pending_campaign",
        disabled_reason="MCP_VAULT_PRODUCTION_DISABLED",
        required_gates=("camp_f_mcp_vault_closure",),
        owner_campaign="CAMP-F",
        description="MCP Vault remains production-disabled until CAMP-F (SPEC-GAP-0054).",
        runtime_delegation="aiagent_gateways.mcp_executor.mcp_vault_availability_decision + aiagent_api.mcp_registry",
    ),
    "watch_auto_dispatch": ActivationContract(
        feature_id="watch_auto_dispatch",
        category="unimplemented_or_pending_campaign",
        disabled_reason="WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED",
        required_gates=("camp_h_watch_runner_closure",),
        owner_campaign="CAMP-H",
        description="Watch auto-dispatch remains production-disabled until CAMP-H (SPEC-GAP-0057; relay wiring tracked in CAMP-J SPEC-GAP-0098).",
        runtime_delegation="aiagent_automation.watch_runner.watch_auto_dispatch_availability_decision",
    ),
    "web_extraction": ActivationContract(
        feature_id="web_extraction",
        category="unimplemented_or_pending_campaign",
        disabled_reason="WEB_EXTRACTION_PRODUCTION_DISABLED",
        required_gates=("camp_d_web_extraction_closure",),
        owner_campaign="CAMP-D",
        description="Web extraction remains production-disabled until CAMP-D (SPEC-GAP-0039).",
        runtime_delegation="aiagent_web_extraction.service.web_extraction_availability_decision",
    ),
}

_LIVE_EVALUATORS: dict[
    str,
    Callable[[str, Mapping[str, str], Mapping[str, bool] | None], tuple[bool, str, tuple[str, ...]]],
] = {
    "x_connector_v2": _evaluate_x_connector_v2_live,
    "kanaria_asr_worker": _evaluate_kanaria_asr_worker_live,
    "universal_connectivity": _evaluate_universal_connectivity_live,
    "device_control": _evaluate_device_control_live,
    "memory_semantic": _evaluate_memory_semantic_live,
    "multimodal_general": _evaluate_multimodal_general_live,
    "artifact_generation": _evaluate_artifact_generation_live,
}


def evaluate_capability(
    feature_id: str,
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
    gates_satisfied: Mapping[str, bool] | None = None,
    runtime_probe: RuntimeProbe | None = None,
) -> CapabilityDecision:
    """Evaluate a capability against its ActivationContract using live runtime checks and fail-closed defaults."""
    eff_env = _effective_env(env)
    eff_profile = resolve_effective_profile(profile=profile, env=eff_env)
    contract = CAPABILITY_CONTRACTS.get(feature_id)
    if contract is None:
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=False,
            reason="UNKNOWN_CAPABILITY_FAIL_CLOSED",
            profile=eff_profile,
            category="intentional_safety_gate",
            unmet_gates=("registered_capability_contract",),
            owner_campaign="CAMP-K",
        )

    probe_result: tuple[bool, str, tuple[str, ...]] | None = None
    if runtime_probe is not None:
        probe_result = runtime_probe(eff_profile, eff_env)

    # Live-runtime-gated capabilities (PR #172/#175/#177) ALWAYS evaluate live env/prerequisites, never static True.
    if contract.category == "live_runtime_gated":
        evaluator = _LIVE_EVALUATORS[feature_id]
        allowed, reason, unmet = evaluator(eff_profile, eff_env, gates_satisfied)
        if not allowed:
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=reason,
                profile=eff_profile,
                category=contract.category,
                unmet_gates=unmet,
                owner_campaign=contract.owner_campaign,
            )
        if probe_result is not None and not probe_result[0]:
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=probe_result[1],
                profile=eff_profile,
                category=contract.category,
                unmet_gates=probe_result[2] or contract.required_gates,
                owner_campaign=contract.owner_campaign,
            )
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=True,
            reason=probe_result[1] if probe_result is not None else reason,
            profile=eff_profile,
            category=contract.category,
            unmet_gates=(),
            owner_campaign=contract.owner_campaign,
        )

    if eff_profile != "production":
        if feature_id == "fault_injection" and eff_profile != "test":
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=contract.disabled_reason,
                profile=eff_profile,
                category=contract.category,
                unmet_gates=contract.required_gates,
                owner_campaign=contract.owner_campaign,
            )
        if probe_result is not None:
            if not probe_result[0]:
                return CapabilityDecision(
                    feature_id=feature_id,
                    allowed=False,
                    reason=probe_result[1],
                    profile=eff_profile,
                    category=contract.category,
                    unmet_gates=probe_result[2] or ("runtime_prerequisite_unmet",),
                    owner_campaign=contract.owner_campaign,
                )
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=True,
                reason=probe_result[1],
                profile=eff_profile,
                category=contract.category,
                unmet_gates=(),
                owner_campaign=contract.owner_campaign,
            )
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=True,
            reason="ok",
            profile=eff_profile,
            category=contract.category,
            unmet_gates=(),
            owner_campaign=contract.owner_campaign,
        )

    # Production profile: strict fail-closed enforcement for intentional safety gates and pending campaigns.
    # Even if a runtime_probe claims allowed=True, production remains unconditionally fail-closed.
    if contract.category in ("intentional_safety_gate", "unimplemented_or_pending_campaign"):
        if probe_result is not None and not probe_result[0]:
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=probe_result[1],
                profile=eff_profile,
                category=contract.category,
                unmet_gates=probe_result[2] or contract.required_gates,
                owner_campaign=contract.owner_campaign,
            )
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=False,
            reason=contract.disabled_reason,
            profile=eff_profile,
            category=contract.category,
            unmet_gates=contract.required_gates,
            owner_campaign=contract.owner_campaign,
        )

    # gated_by_contract in production: delegate to live evaluator (or explicit gates_satisfied) + optional probe.
    live_evaluator = _LIVE_EVALUATORS.get(feature_id)
    if live_evaluator is not None:
        allowed, reason, unmet = live_evaluator(eff_profile, eff_env, gates_satisfied)
        if not allowed:
            if probe_result is not None and not probe_result[0]:
                return CapabilityDecision(
                    feature_id=feature_id,
                    allowed=False,
                    reason=probe_result[1],
                    profile=eff_profile,
                    category=contract.category,
                    unmet_gates=probe_result[2] or unmet or contract.required_gates,
                    owner_campaign=contract.owner_campaign,
                )
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=reason,
                profile=eff_profile,
                category=contract.category,
                unmet_gates=unmet or contract.required_gates,
                owner_campaign=contract.owner_campaign,
            )
        if probe_result is not None and not probe_result[0]:
            return CapabilityDecision(
                feature_id=feature_id,
                allowed=False,
                reason=probe_result[1],
                profile=eff_profile,
                category=contract.category,
                unmet_gates=probe_result[2] or contract.required_gates,
                owner_campaign=contract.owner_campaign,
            )
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=True,
            reason=probe_result[1] if probe_result is not None else reason,
            profile=eff_profile,
            category=contract.category,
            unmet_gates=(),
            owner_campaign=contract.owner_campaign,
        )

    satisfied = gates_satisfied or {}
    unmet = tuple(g for g in contract.required_gates if not satisfied.get(g, False))
    if unmet:
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=False,
            reason=contract.disabled_reason,
            profile=eff_profile,
            category=contract.category,
            unmet_gates=unmet,
            owner_campaign=contract.owner_campaign,
        )
    return CapabilityDecision(
        feature_id=feature_id,
        allowed=True,
        reason="ok",
        profile=eff_profile,
        category=contract.category,
        unmet_gates=(),
        owner_campaign=contract.owner_campaign,
    )


def require_capability(
    feature_id: str,
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
    gates_satisfied: Mapping[str, bool] | None = None,
    runtime_probe: RuntimeProbe | None = None,
    http_status: int = 503,
) -> CapabilityDecision:
    """Evaluate a capability and raise CapabilityDeniedError if admission is denied."""
    decision = evaluate_capability(
        feature_id,
        profile=profile,
        env=env,
        gates_satisfied=gates_satisfied,
        runtime_probe=runtime_probe,
    )
    if not decision.allowed:
        raise CapabilityDeniedError(decision, http_status=http_status)
    return decision


def assert_capability_enabled(
    feature_id: str,
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
    gates_satisfied: Mapping[str, bool] | None = None,
    runtime_probe: RuntimeProbe | None = None,
) -> CapabilityDecision:
    """Assert that a capability is enabled in the current runtime context or raise CapabilityDeniedError."""
    return require_capability(
        feature_id,
        profile=profile,
        env=env,
        gates_satisfied=gates_satisfied,
        runtime_probe=runtime_probe,
    )


def capability_matrix(
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return the complete machine-readable capability matrix for the effective profile and live env."""
    eff_env = _effective_env(env)
    eff_profile = resolve_effective_profile(profile=profile, env=eff_env)
    return [
        evaluate_capability(fid, profile=eff_profile, env=eff_env).to_dict() for fid in sorted(CAPABILITY_CONTRACTS)
    ]
