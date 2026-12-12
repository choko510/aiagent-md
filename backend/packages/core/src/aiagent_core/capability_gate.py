"""Unified Production Capability Gate & Fail-Closed Profile Resolution (CAMP-K / R2).

Consolidates production activation contracts for all gated capabilities
(SPEC-GAP-0108, SPEC-GAP-0109, SPEC-GAP-0115) without blanket-unlocking
unimplemented features or regressing already-enabled PR #172/#173/#175/#177
capabilities.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from aiagent_core.config import PROFILES, ConfigError
from aiagent_core.config import profile as _config_profile

CapabilityCategory = Literal[
    "production_ready",
    "gated_by_contract",
    "intentional_safety_gate",
    "unimplemented_or_pending_campaign",
]


@dataclass(frozen=True)
class ActivationContract:
    """Declarative production activation contract for a single capability."""

    feature_id: str
    category: CapabilityCategory
    disabled_reason: str
    required_gates: tuple[str, ...]
    owner_campaign: str
    description: str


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


CAPABILITY_CONTRACTS: dict[str, ActivationContract] = {
    # --- Intentional permanent safety gates in production ---
    "fake_embedding": ActivationContract(
        feature_id="fake_embedding",
        category="intentional_safety_gate",
        disabled_reason="FAKE_EMBEDDING_PRODUCTION_DISABLED",
        required_gates=("non_production_profile",),
        owner_campaign="CAMP-K",
        description="Deterministic fake embedding provider is forbidden in production.",
    ),
    "fault_injection": ActivationContract(
        feature_id="fault_injection",
        category="intentional_safety_gate",
        disabled_reason="FAULT_INJECTION_PRODUCTION_DISABLED",
        required_gates=("test_profile_only",),
        owner_campaign="CAMP-K",
        description="AIAGENT_FAULT process termination is restricted strictly to AIAGENT_PROFILE=test.",
    ),
    "memory_autosave": ActivationContract(
        feature_id="memory_autosave",
        category="intentional_safety_gate",
        disabled_reason="MEMORY_AUTOSAVE_PRODUCTION_DISABLED",
        required_gates=("explicit_consent_and_privacy_contract",),
        owner_campaign="CAMP-C",
        description="Unconsented background memory autosave remains gated in production.",
    ),
    # --- Gated by explicit production activation contracts (preserved from PR #172/#173/#175/#177) ---
    "device_control": ActivationContract(
        feature_id="device_control",
        category="gated_by_contract",
        disabled_reason="DEVICE_PRODUCTION_DISABLED",
        required_gates=("device_enabled", "device_production_gates_met", "device_gateway_wired"),
        owner_campaign="CAMP-B",
        description="Native device execution gated by evaluate_device_production_gates() (PR #170/#173/#177).",
    ),
    "memory_semantic": ActivationContract(
        feature_id="memory_semantic",
        category="gated_by_contract",
        disabled_reason="MEMORY_SEMANTIC_PRODUCTION_DISABLED",
        required_gates=("production_mem0_activation_context",),
        owner_campaign="CAMP-C",
        description="Semantic Mem0 memory requires explicit ProductionMem0ActivationContext.",
    ),
    "multimodal_general": ActivationContract(
        feature_id="multimodal_general",
        category="gated_by_contract",
        disabled_reason="MMI_PRODUCTION_DISABLED",
        required_gates=("isolated_parser_sandbox_or_asr_worker_rpc",),
        owner_campaign="CAMP-H",
        description="General MMI parsing gated; Kanaria audio/video ASR worker RPC enabled via PR #175.",
    ),
    # --- Production-ready subsystems delivered by merged PRs (protected from regression) ---
    "x_connector_v2": ActivationContract(
        feature_id="x_connector_v2",
        category="production_ready",
        disabled_reason="X_CONNECTOR_V2_UNAVAILABLE",
        required_gates=(),
        owner_campaign="PR-172",
        description="X Connector 2.0 / TwiFork / Sentinel authority (PR #172).",
    ),
    "kanaria_asr_worker": ActivationContract(
        feature_id="kanaria_asr_worker",
        category="production_ready",
        disabled_reason="KANARIA_ASR_UNAVAILABLE",
        required_gates=(),
        owner_campaign="PR-175",
        description="Kanaria ASR / audio-video worker RPC & low-memory control (PR #175).",
    ),
    "universal_connectivity": ActivationContract(
        feature_id="universal_connectivity",
        category="production_ready",
        disabled_reason="CONNECTIVITY_UNAVAILABLE",
        required_gates=(),
        owner_campaign="PR-177",
        description="Universal Connectivity / Device Gateway / Remote Access TLS (PR #177).",
    ),
    # --- Unimplemented or pending domain campaigns (MUST remain closed in production) ---
    "artifact_generation": ActivationContract(
        feature_id="artifact_generation",
        category="unimplemented_or_pending_campaign",
        disabled_reason="ARTGEN_PRODUCTION_DISABLED",
        required_gates=("camp_h_sandbox_and_qa_closure",),
        owner_campaign="CAMP-H",
        description="Artifact generation remains production-disabled until CAMP-H completes sandbox/QA gates.",
    ),
    "browser_live_observe": ActivationContract(
        feature_id="browser_live_observe",
        category="unimplemented_or_pending_campaign",
        disabled_reason="BROWSER_LIVE_OBSERVE_PRODUCTION_DISABLED",
        required_gates=("camp_d_browser_isolation_closure",),
        owner_campaign="CAMP-D",
        description="Browser live observe remains production-disabled until CAMP-D.",
    ),
    "change_intelligence": ActivationContract(
        feature_id="change_intelligence",
        category="unimplemented_or_pending_campaign",
        disabled_reason="CHANGE_INTELLIGENCE_PRODUCTION_DISABLED",
        required_gates=("camp_f_automation_closure",),
        owner_campaign="CAMP-F",
        description="Change intelligence remains production-disabled until CAMP-F.",
    ),
    "connectors_generic": ActivationContract(
        feature_id="connectors_generic",
        category="unimplemented_or_pending_campaign",
        disabled_reason="CONNECTORS_PRODUCTION_DISABLED",
        required_gates=("camp_e_connector_hardening",),
        owner_campaign="CAMP-E",
        description="Generic connectors remain production-disabled until CAMP-E (X Connector 2.0 is separate).",
    ),
    "event_ingestion": ActivationContract(
        feature_id="event_ingestion",
        category="unimplemented_or_pending_campaign",
        disabled_reason="EVENT_INGESTION_PRODUCTION_DISABLED",
        required_gates=("camp_f_event_ingestion_closure",),
        owner_campaign="CAMP-F",
        description="Event ingestion remains production-disabled until CAMP-F.",
    ),
    "intelligence": ActivationContract(
        feature_id="intelligence",
        category="unimplemented_or_pending_campaign",
        disabled_reason="INTELLIGENCE_PRODUCTION_DISABLED",
        required_gates=("camp_f_intelligence_closure",),
        owner_campaign="CAMP-F",
        description="Intelligence subsystem remains production-disabled until CAMP-F.",
    ),
    "marketplace": ActivationContract(
        feature_id="marketplace",
        category="unimplemented_or_pending_campaign",
        disabled_reason="MARKETPLACE_PRODUCTION_DISABLED",
        required_gates=("camp_g_marketplace_closure",),
        owner_campaign="CAMP-G",
        description="Marketplace remains production-disabled until CAMP-G.",
    ),
    "mcp_vault": ActivationContract(
        feature_id="mcp_vault",
        category="unimplemented_or_pending_campaign",
        disabled_reason="MCP_VAULT_PRODUCTION_DISABLED",
        required_gates=("camp_g_mcp_vault_closure",),
        owner_campaign="CAMP-G",
        description="MCP Vault remains production-disabled until CAMP-G.",
    ),
    "watch_auto_dispatch": ActivationContract(
        feature_id="watch_auto_dispatch",
        category="unimplemented_or_pending_campaign",
        disabled_reason="WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED",
        required_gates=("camp_f_watch_runner_closure",),
        owner_campaign="CAMP-F",
        description="Watch auto-dispatch remains production-disabled until CAMP-F.",
    ),
    "web_extraction": ActivationContract(
        feature_id="web_extraction",
        category="unimplemented_or_pending_campaign",
        disabled_reason="WEB_EXTRACTION_PRODUCTION_DISABLED",
        required_gates=("camp_d_web_extraction_closure",),
        owner_campaign="CAMP-D",
        description="Web extraction remains production-disabled until CAMP-D.",
    ),
}


def evaluate_capability(
    feature_id: str,
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
    gates_satisfied: Mapping[str, bool] | None = None,
) -> CapabilityDecision:
    """Evaluate a capability against its ActivationContract with fail-closed profile defaults."""
    eff_profile = resolve_effective_profile(profile=profile, env=env)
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

    if contract.category == "production_ready":
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=True,
            reason="ok",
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
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=True,
            reason="ok",
            profile=eff_profile,
            category=contract.category,
            unmet_gates=(),
            owner_campaign=contract.owner_campaign,
        )

    # Production profile: strict fail-closed enforcement
    if contract.category in ("intentional_safety_gate", "unimplemented_or_pending_campaign"):
        return CapabilityDecision(
            feature_id=feature_id,
            allowed=False,
            reason=contract.disabled_reason,
            profile=eff_profile,
            category=contract.category,
            unmet_gates=contract.required_gates,
            owner_campaign=contract.owner_campaign,
        )

    # gated_by_contract: allowed only if every required gate is explicitly satisfied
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


def capability_matrix(
    *,
    profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return the complete machine-readable capability matrix for the effective profile."""
    eff_profile = resolve_effective_profile(profile=profile, env=env)
    return [
        evaluate_capability(fid, profile=eff_profile).to_dict()
        for fid in sorted(CAPABILITY_CONTRACTS)
    ]
