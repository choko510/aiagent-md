//! Typed Capability Registry v2, Multi-Step Action Engine with Per-Step Re-Verification,
//! Bounded Causal Event Bus v2, and Namespaced Extension KV Store.

use crate::compatibility::find_directed_cycle;
use client_theme::{
    ExtensionQuota, ExtensionUsageSample, ExtensionWatchdog, GlobalWatchdogBudget, WatchdogState,
};
use client_ui_model::{
    MAX_CHAIN_EVENTS, MAX_EVENT_HOPS, MAX_EVENT_SUBSCRIPTIONS_GLOBAL,
    MAX_EVENT_SUBSCRIPTIONS_PER_EXT, MAX_KV_KEYS_PER_EXT, MAX_KV_STORAGE_BYTES_PER_EXT,
    MAX_KV_VALUE_BYTES, has_reserved_prefix, sha256_hex,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::fmt;

pub const MAX_EVENTS_PER_SEC_PER_EXT: usize = 10;
pub const EVENT_DEDUP_RING_CAPACITY: usize = 256;

// =============================================================================
// 1. Canonical Capability Registry V2
// =============================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalTier {
    Never,
    UserConfirm,
    HostApprovalRecord,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CapabilitySpecV2 {
    pub id: String,
    pub description: String,
    pub approval_tier: ApprovalTier,
    pub mutates_state: bool,
    pub requires_idempotency_key: bool,
    pub non_agentic_utility: bool,
}

#[derive(Debug, Clone)]
pub struct CapabilityRegistryV2 {
    specs: BTreeMap<String, CapabilitySpecV2>,
}

impl Default for CapabilityRegistryV2 {
    fn default() -> Self {
        Self::new()
    }
}

impl CapabilityRegistryV2 {
    pub fn new() -> Self {
        let mut specs = BTreeMap::new();
        let entries = [
            (
                "context.usage.read",
                "Read current context window usage telemetry",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
            (
                "context.compact.run",
                "Request context compaction for the active task",
                ApprovalTier::UserConfirm,
                true,
                true,
                false,
            ),
            (
                "usage.summary.read",
                "Read workspace token and cost usage summary",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
            (
                "chat.message.translate",
                "Run non-agentic utility translation on a chat message",
                ApprovalTier::Never,
                false,
                false,
                true,
            ),
            (
                "chat.messages.send",
                "Send a chat message into the active conversation",
                ApprovalTier::UserConfirm,
                true,
                true,
                false,
            ),
            (
                "storage.kv.get",
                "Read namespaced extension KV state",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
            (
                "storage.kv.set",
                "Write namespaced extension KV state",
                ApprovalTier::Never,
                true,
                false,
                false,
            ),
            (
                "agent.task.read",
                "Read active agent task progress and steps",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
            (
                "ui.navigation.open",
                "Navigate within non-protected host routes",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
            (
                "ui.composer.insert",
                "Insert text into the chat composer draft",
                ApprovalTier::Never,
                false,
                false,
                false,
            ),
        ];

        for (id, desc, tier, mutates, idem, non_agentic) in entries {
            specs.insert(
                id.to_string(),
                CapabilitySpecV2 {
                    id: id.to_string(),
                    description: desc.to_string(),
                    approval_tier: tier,
                    mutates_state: mutates,
                    requires_idempotency_key: idem,
                    non_agentic_utility: non_agentic,
                },
            );
        }

        Self { specs }
    }

    /// Look up a canonical capability. Direct `invoke_tool` and unknown IDs fail closed (`None`).
    pub fn get(&self, capability_id: &str) -> Option<&CapabilitySpecV2> {
        let lower = capability_id.to_ascii_lowercase();
        if lower.contains("invoke_tool") || lower.contains("invoketool") {
            return None;
        }
        self.specs.get(capability_id)
    }

    pub fn all_ids(&self) -> Vec<&str> {
        self.specs.keys().map(String::as_str).collect()
    }
}

// =============================================================================
// 2. Multi-Step Action Engine with Per-Step Re-Verification & Intent Binding
// =============================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActionScope {
    pub tenant_id: String,
    pub owner_user_id: String,
    pub workspace_id: String,
}

impl ActionScope {
    pub fn canonical_hash(&self) -> String {
        sha256_hex(
            format!(
                "{}:{}:{}",
                self.tenant_id, self.owner_user_id, self.workspace_id
            )
            .as_bytes(),
        )
    }
}

/// Live authorization & fence state checked BEFORE EVERY step in a multi-step action.
#[derive(Debug, Clone)]
pub struct ActionExecutionContext {
    pub scope: ActionScope,
    pub session_epoch: u64,
    pub revocation_epoch: u64,
    pub logged_out: bool,
    pub enabled_extensions: BTreeSet<String>,
    /// Active release artifact SHA-256 per extension_id.
    pub active_release_hashes: BTreeMap<String, String>,
    /// Approved capabilities per extension_id.
    pub granted_capabilities: BTreeMap<String, BTreeSet<String>>,
}

/// Immutable approval digest binding a capability invocation to exact scope, release, payload, and epochs.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ApprovalIntentBinding {
    pub extension_id: String,
    pub release_sha256: String,
    pub capability_id: String,
    pub scope_hash: String,
    pub payload_sha256: String,
    pub approved_revocation_epoch: u64,
    pub approved_session_epoch: u64,
    pub binding_sha256: String,
}

impl ApprovalIntentBinding {
    pub fn create(
        extension_id: &str,
        release_sha256: &str,
        capability_id: &str,
        scope: &ActionScope,
        payload_canonical: &str,
        revocation_epoch: u64,
        session_epoch: u64,
    ) -> Self {
        let scope_hash = scope.canonical_hash();
        let payload_sha256 = sha256_hex(payload_canonical.as_bytes());
        let binding_sha256 = sha256_hex(
            format!(
                "{extension_id}|{release_sha256}|{capability_id}|{scope_hash}|{payload_sha256}|{revocation_epoch}|{session_epoch}"
            )
            .as_bytes(),
        );
        Self {
            extension_id: extension_id.to_string(),
            release_sha256: release_sha256.to_string(),
            capability_id: capability_id.to_string(),
            scope_hash,
            payload_sha256,
            approved_revocation_epoch: revocation_epoch,
            approved_session_epoch: session_epoch,
            binding_sha256,
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn verify(
        &self,
        extension_id: &str,
        release_sha256: &str,
        capability_id: &str,
        scope: &ActionScope,
        payload_canonical: &str,
        revocation_epoch: u64,
        session_epoch: u64,
    ) -> bool {
        let expected = Self::create(
            extension_id,
            release_sha256,
            capability_id,
            scope,
            payload_canonical,
            revocation_epoch,
            session_epoch,
        );
        self.binding_sha256 == expected.binding_sha256
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ActionStep {
    pub step_id: String,
    pub capability_id: String,
    pub payload_canonical: String,
    pub idempotency_key: Option<String>,
    pub approval_binding: Option<ApprovalIntentBinding>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MultiStepAction {
    pub action_id: String,
    pub extension_id: String,
    pub expected_release_sha256: String,
    pub expected_scope: ActionScope,
    pub expected_revocation_epoch: u64,
    pub expected_session_epoch: u64,
    pub steps: Vec<ActionStep>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StepExecutionResult {
    Ok(String),
    Failed(String),
    /// Network or gateway timeout where side-effect commit status is unknown (NO auto-retry).
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ActionDenyReason {
    LoggedOut,
    SessionEpochChanged,
    RevocationEpochChanged,
    ScopeMismatch,
    ExtensionDisabled,
    ReleaseDigestMismatch,
    UnknownOrForbiddenCapability,
    PermissionNotGranted,
    MissingIdempotencyKey,
    ApprovalBindingInvalid,
    AutoRetryForbiddenAfterOutcomeUnknown,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum ActionOutcome {
    Completed {
        step_outputs: Vec<String>,
    },
    AwaitingApproval {
        step_index: usize,
        required_binding: ApprovalIntentBinding,
    },
    Denied {
        step_index: usize,
        reason: ActionDenyReason,
    },
    Failed {
        step_index: usize,
        error: String,
    },
    OutcomeUnknown {
        step_index: usize,
        idempotency_key: Option<String>,
        retry_allowed: bool,
    },
}

#[derive(Debug, Clone, Default)]
pub struct ActionEngine {
    pub registry: CapabilityRegistryV2,
    pending_intents: BTreeMap<String, ApprovalIntentBinding>,
    /// Idempotency keys that ended in `OutcomeUnknown` — auto-retry is strictly forbidden.
    unknown_outcome_keys: BTreeSet<String>,
}

impl ActionEngine {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn pending_intent_count(&self) -> usize {
        self.pending_intents.len()
    }

    /// Executes a multi-step action, calling `ctx_provider(step_index)` before EVERY step to
    /// re-verify `(permission, scope, release_sha256, revocation_epoch, session_epoch)`.
    pub fn execute<C, E>(
        &mut self,
        action: &MultiStepAction,
        mut ctx_provider: C,
        mut executor: E,
    ) -> ActionOutcome
    where
        C: FnMut(usize) -> ActionExecutionContext,
        E: FnMut(usize, &ActionStep) -> StepExecutionResult,
    {
        let mut outputs = Vec::with_capacity(action.steps.len());

        for (idx, step) in action.steps.iter().enumerate() {
            let ctx = ctx_provider(idx);

            // Per-step fence & authorization checks.
            if ctx.logged_out {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::LoggedOut,
                };
            }
            if ctx.session_epoch != action.expected_session_epoch {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::SessionEpochChanged,
                };
            }
            if ctx.revocation_epoch != action.expected_revocation_epoch {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::RevocationEpochChanged,
                };
            }
            if ctx.scope != action.expected_scope {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::ScopeMismatch,
                };
            }
            if !ctx.enabled_extensions.contains(&action.extension_id) {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::ExtensionDisabled,
                };
            }
            let Some(live_sha) = ctx.active_release_hashes.get(&action.extension_id) else {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::ReleaseDigestMismatch,
                };
            };
            if live_sha != &action.expected_release_sha256 {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::ReleaseDigestMismatch,
                };
            }

            let Some(spec) = self.registry.get(&step.capability_id) else {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::UnknownOrForbiddenCapability,
                };
            };

            let granted = ctx
                .granted_capabilities
                .get(&action.extension_id)
                .is_some_and(|set| set.contains(&step.capability_id));
            if !granted {
                return ActionOutcome::Denied {
                    step_index: idx,
                    reason: ActionDenyReason::PermissionNotGranted,
                };
            }

            if spec.requires_idempotency_key {
                let Some(key) = step.idempotency_key.as_deref().filter(|k| !k.is_empty()) else {
                    return ActionOutcome::Denied {
                        step_index: idx,
                        reason: ActionDenyReason::MissingIdempotencyKey,
                    };
                };
                if self.unknown_outcome_keys.contains(key) {
                    return ActionOutcome::Denied {
                        step_index: idx,
                        reason: ActionDenyReason::AutoRetryForbiddenAfterOutcomeUnknown,
                    };
                }
            }

            if spec.approval_tier != ApprovalTier::Never {
                let required = ApprovalIntentBinding::create(
                    &action.extension_id,
                    &action.expected_release_sha256,
                    &step.capability_id,
                    &ctx.scope,
                    &step.payload_canonical,
                    ctx.revocation_epoch,
                    ctx.session_epoch,
                );
                match &step.approval_binding {
                    None => {
                        self.pending_intents
                            .insert(format!("{}:{}", action.action_id, step.step_id), required.clone());
                        return ActionOutcome::AwaitingApproval {
                            step_index: idx,
                            required_binding: required,
                        };
                    }
                    Some(binding) => {
                        if !binding.verify(
                            &action.extension_id,
                            &action.expected_release_sha256,
                            &step.capability_id,
                            &ctx.scope,
                            &step.payload_canonical,
                            ctx.revocation_epoch,
                            ctx.session_epoch,
                        ) {
                            return ActionOutcome::Denied {
                                step_index: idx,
                                reason: ActionDenyReason::ApprovalBindingInvalid,
                            };
                        }
                    }
                }
            }

            match executor(idx, step) {
                StepExecutionResult::Ok(out) => {
                    self.pending_intents
                        .remove(&format!("{}:{}", action.action_id, step.step_id));
                    outputs.push(out);
                }
                StepExecutionResult::Failed(err) => {
                    return ActionOutcome::Failed {
                        step_index: idx,
                        error: err,
                    };
                }
                StepExecutionResult::Unknown => {
                    if let Some(key) = &step.idempotency_key {
                        self.unknown_outcome_keys.insert(key.clone());
                    }
                    return ActionOutcome::OutcomeUnknown {
                        step_index: idx,
                        idempotency_key: step.idempotency_key.clone(),
                        retry_allowed: false,
                    };
                }
            }
        }

        ActionOutcome::Completed {
            step_outputs: outputs,
        }
    }

    /// Clears pending approval intents and unknown-outcome tracking on logout/account switch.
    pub fn purge_on_logout(&mut self) -> usize {
        let count = self.pending_intents.len() + self.unknown_outcome_keys.len();
        self.pending_intents.clear();
        self.unknown_outcome_keys.clear();
        count
    }
}

// =============================================================================
// 3. Bounded Causal Event Bus V2
// =============================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct BusEvent {
    pub topic: String,
    pub source_extension_id: String,
    pub dedup_key: String,
    pub payload: String,
    pub chain_id: String,
    pub hop_count: usize,
    pub timestamp_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EventBusError {
    ReservedTopic(String),
    SubscriptionLimitPerExtExceeded { extension_id: String, limit: usize },
    SubscriptionLimitGlobalExceeded { limit: usize },
    StaticCycleDetected(Vec<String>),
    MaxHopsExceeded { hops: usize, max: usize },
    MaxChainEventsExceeded { chain_id: String, max: usize },
    RateLimitExceeded { extension_id: String, limit: usize },
    GlobalRateLimitExceeded {
        global_rate: u32,
        limit: u32,
        throttled_extensions: Vec<String>,
    },
    ExtensionQuarantined { extension_id: String },
}

impl fmt::Display for EventBusError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ReservedTopic(t) => write!(f, "reserved event topic '{t}' is forbidden"),
            Self::SubscriptionLimitPerExtExceeded { extension_id, limit } => {
                write!(f, "extension '{extension_id}' exceeded {limit} event subscriptions")
            }
            Self::SubscriptionLimitGlobalExceeded { limit } => {
                write!(f, "global event subscriptions exceeded {limit}")
            }
            Self::StaticCycleDetected(c) => {
                write!(f, "static event cycle detected: {}", c.join(" -> "))
            }
            Self::MaxHopsExceeded { hops, max } => {
                write!(f, "event hop count {hops} exceeds MAX_EVENT_HOPS ({max})")
            }
            Self::MaxChainEventsExceeded { chain_id, max } => {
                write!(f, "causal chain '{chain_id}' exceeded MAX_CHAIN_EVENTS ({max})")
            }
            Self::RateLimitExceeded { extension_id, limit } => {
                write!(f, "extension '{extension_id}' exceeded {limit} events/sec rate limit")
            }
            Self::GlobalRateLimitExceeded {
                global_rate,
                limit,
                throttled_extensions,
            } => {
                write!(
                    f,
                    "global event rate {global_rate}/s exceeded {limit}/s cap (throttled: {})",
                    throttled_extensions.join(", ")
                )
            }
            Self::ExtensionQuarantined { extension_id } => {
                write!(
                    f,
                    "extension '{extension_id}' is quarantined by watchdog and cannot publish events"
                )
            }
        }
    }
}

impl std::error::Error for EventBusError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PublishOutcome {
    Delivered { subscribers: Vec<String> },
    Deduplicated,
    SuspendedCoalesced,
}

#[derive(Debug, Clone)]
pub struct EventBusV2 {
    /// extension_id -> published topics
    publishes: BTreeMap<String, BTreeSet<String>>,
    /// extension_id -> subscribed topics
    subscribes: BTreeMap<String, BTreeSet<String>>,
    /// topic -> subscribers
    topic_subscribers: BTreeMap<String, BTreeSet<String>>,
    /// Per-extension 1-second sliding window of publish timestamps (ms).
    rate_windows: BTreeMap<String, VecDeque<u64>>,
    /// Causal chain event counter (`chain_id` -> total events emitted in chain).
    chain_counts: BTreeMap<String, usize>,
    /// Bounded LRU dedup ring of `(topic, dedup_key)`.
    dedup_ring: VecDeque<(String, String)>,
    dedup_set: BTreeSet<(String, String)>,
    /// Visibility-aware suspension: when `false`, events coalesce into `coalesced_buffer`.
    visible: bool,
    coalesced_buffer: BTreeMap<(String, String), BusEvent>,
    /// Delivered queue for consumer polling.
    delivered_queue: VecDeque<(String, BusEvent)>,
    /// Live runtime watchdog enforcing per-extension 10/s and global 30/s fairness caps.
    watchdog: ExtensionWatchdog,
}

impl Default for EventBusV2 {
    fn default() -> Self {
        Self::new()
    }
}

impl EventBusV2 {
    pub fn new() -> Self {
        Self {
            publishes: BTreeMap::new(),
            subscribes: BTreeMap::new(),
            topic_subscribers: BTreeMap::new(),
            rate_windows: BTreeMap::new(),
            chain_counts: BTreeMap::new(),
            dedup_ring: VecDeque::new(),
            dedup_set: BTreeSet::new(),
            visible: true,
            coalesced_buffer: BTreeMap::new(),
            delivered_queue: VecDeque::new(),
            watchdog: ExtensionWatchdog::new(
                ExtensionQuota::default(),
                GlobalWatchdogBudget::default(),
            ),
        }
    }

    pub fn watchdog(&self) -> &ExtensionWatchdog {
        &self.watchdog
    }

    pub fn watchdog_mut(&mut self) -> &mut ExtensionWatchdog {
        &mut self.watchdog
    }

    pub fn total_subscriptions(&self) -> usize {
        self.subscribes.values().map(BTreeSet::len).sum()
    }

    /// Registers an extension's declared `publishes` and `subscribes` topics, enforcing caps
    /// and running static cycle detection (`A -> B -> A`).
    pub fn register_extension_topics(
        &mut self,
        extension_id: &str,
        publishes: &[String],
        subscribes: &[String],
    ) -> Result<(), EventBusError> {
        for t in publishes.iter().chain(subscribes.iter()) {
            if has_reserved_prefix(t) {
                return Err(EventBusError::ReservedTopic(t.clone()));
            }
        }
        if subscribes.len() > MAX_EVENT_SUBSCRIPTIONS_PER_EXT {
            return Err(EventBusError::SubscriptionLimitPerExtExceeded {
                extension_id: extension_id.to_string(),
                limit: MAX_EVENT_SUBSCRIPTIONS_PER_EXT,
            });
        }
        let existing_for_ext = self
            .subscribes
            .get(extension_id)
            .map_or(0, BTreeSet::len);
        let new_global = self.total_subscriptions() - existing_for_ext + subscribes.len();
        if new_global > MAX_EVENT_SUBSCRIPTIONS_GLOBAL {
            return Err(EventBusError::SubscriptionLimitGlobalExceeded {
                limit: MAX_EVENT_SUBSCRIPTIONS_GLOBAL,
            });
        }

        // Snapshot to rollback atomically if cycle detected.
        let prev_pub = self.publishes.clone();
        let prev_sub = self.subscribes.clone();
        let prev_topic = self.topic_subscribers.clone();

        // Remove old subscriptions for this extension.
        if let Some(old_subs) = self.subscribes.remove(extension_id) {
            for topic in old_subs {
                if let Some(set) = self.topic_subscribers.get_mut(&topic) {
                    set.remove(extension_id);
                }
            }
        }

        self.publishes.insert(
            extension_id.to_string(),
            publishes.iter().cloned().collect(),
        );
        self.subscribes.insert(
            extension_id.to_string(),
            subscribes.iter().cloned().collect(),
        );
        for topic in subscribes {
            self.topic_subscribers
                .entry(topic.clone())
                .or_default()
                .insert(extension_id.to_string());
        }

        if let Some(cycle) = self.detect_static_cycle() {
            self.publishes = prev_pub;
            self.subscribes = prev_sub;
            self.topic_subscribers = prev_topic;
            return Err(EventBusError::StaticCycleDetected(cycle));
        }

        Ok(())
    }

    pub fn detect_static_cycle(&self) -> Option<Vec<String>> {
        let mut adj: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        for (ext_id, pub_topics) in &self.publishes {
            let mut targets: BTreeSet<&str> = BTreeSet::new();
            for topic in pub_topics {
                if let Some(subs) = self.topic_subscribers.get(topic) {
                    for sub in subs {
                        targets.insert(sub.as_str());
                    }
                }
            }
            adj.insert(ext_id.as_str(), targets.into_iter().collect());
        }
        find_directed_cycle(&adj)
    }

    /// Sets viewport/tab visibility. Returning to visible flushes coalesced events.
    pub fn set_visible(&mut self, visible: bool) -> Vec<(String, BusEvent)> {
        self.visible = visible;
        self.watchdog.set_app_visibility(visible);
        if !visible {
            return Vec::new();
        }
        let mut flushed = Vec::new();
        let buffered = std::mem::take(&mut self.coalesced_buffer);
        for (_, ev) in buffered {
            if let Some(subs) = self.topic_subscribers.get(&ev.topic) {
                for sub in subs {
                    if sub != &ev.source_extension_id {
                        let pair = (sub.clone(), ev.clone());
                        self.delivered_queue.push_back(pair.clone());
                        flushed.push(pair);
                    }
                }
            }
        }
        flushed
    }

    /// Publishes an event enforcing `MAX_EVENT_HOPS`, `MAX_CHAIN_EVENTS`, `10/sec` rate cap,
    /// dedup ring, and visibility-aware coalescing.
    pub fn publish(&mut self, event: BusEvent) -> Result<PublishOutcome, EventBusError> {
        if has_reserved_prefix(&event.topic) {
            return Err(EventBusError::ReservedTopic(event.topic));
        }
        if event.hop_count > MAX_EVENT_HOPS {
            return Err(EventBusError::MaxHopsExceeded {
                hops: event.hop_count,
                max: MAX_EVENT_HOPS,
            });
        }

        // Fail closed if source extension is already quarantined by the live watchdog.
        if self
            .watchdog
            .records
            .get(&event.source_extension_id)
            .is_some_and(|r| r.state == WatchdogState::Quarantined)
        {
            return Err(EventBusError::ExtensionQuarantined {
                extension_id: event.source_extension_id,
            });
        }

        // Prune all 1000ms sliding windows and compute both per-extension and global rates.
        let mut global_rate: u32 = 0;
        for (ext_id, win) in &mut self.rate_windows {
            while let Some(&front) = win.front() {
                if event.timestamp_ms.saturating_sub(front) >= 1000 {
                    win.pop_front();
                } else {
                    break;
                }
            }
            let r = win.len() as u32;
            global_rate = global_rate.saturating_add(r);
            if let Some(rec) = self.watchdog.records.get_mut(ext_id) {
                rec.last_events_per_sec = r;
            }
        }

        let ext_rate = self
            .rate_windows
            .get(&event.source_extension_id)
            .map_or(0, VecDeque::len);
        if ext_rate >= MAX_EVENTS_PER_SEC_PER_EXT {
            let attempted_rate = (ext_rate + 1) as u32;
            self.watchdog.record_sample(
                &event.source_extension_id,
                ExtensionUsageSample {
                    events_per_sec: attempted_rate,
                    is_foreground: self.visible,
                    ..Default::default()
                },
            );
            return Err(EventBusError::RateLimitExceeded {
                extension_id: event.source_extension_id,
                limit: MAX_EVENTS_PER_SEC_PER_EXT,
            });
        }

        let global_cap = self.watchdog.global_budget.max_global_updates_per_sec;
        if global_rate >= global_cap {
            self.watchdog.record_sample(
                &event.source_extension_id,
                ExtensionUsageSample {
                    events_per_sec: (ext_rate + 1) as u32,
                    is_foreground: self.visible,
                    ..Default::default()
                },
            );
            let throttled = self.watchdog.enforce_global_fairness();
            return Err(EventBusError::GlobalRateLimitExceeded {
                global_rate: global_rate + 1,
                limit: global_cap,
                throttled_extensions: throttled,
            });
        }

        // Causal chain event ceiling (16 total events per chain).
        let chain_count = self.chain_counts.entry(event.chain_id.clone()).or_insert(0);
        if *chain_count >= MAX_CHAIN_EVENTS {
            return Err(EventBusError::MaxChainEventsExceeded {
                chain_id: event.chain_id,
                max: MAX_CHAIN_EVENTS,
            });
        }

        // Dedup check.
        let dedup_pair = (event.topic.clone(), event.dedup_key.clone());
        if self.dedup_set.contains(&dedup_pair) {
            return Ok(PublishOutcome::Deduplicated);
        }

        // Commit rate + watchdog sample + chain + dedup ring.
        let new_ext_rate = {
            let window = self
                .rate_windows
                .entry(event.source_extension_id.clone())
                .or_default();
            window.push_back(event.timestamp_ms);
            window.len() as u32
        };
        self.watchdog.record_sample(
            &event.source_extension_id,
            ExtensionUsageSample {
                events_per_sec: new_ext_rate,
                is_foreground: self.visible,
                ..Default::default()
            },
        );
        self.watchdog.enforce_global_fairness();
        *chain_count += 1;
        if self.dedup_ring.len() >= EVENT_DEDUP_RING_CAPACITY
            && let Some(evicted) = self.dedup_ring.pop_front()
        {
            self.dedup_set.remove(&evicted);
        }
        self.dedup_ring.push_back(dedup_pair.clone());
        self.dedup_set.insert(dedup_pair.clone());

        if !self.visible {
            self.coalesced_buffer.insert(dedup_pair, event);
            return Ok(PublishOutcome::SuspendedCoalesced);
        }

        let mut delivered = Vec::new();
        if let Some(subs) = self.topic_subscribers.get(&event.topic) {
            for sub in subs {
                if sub != &event.source_extension_id {
                    self.delivered_queue.push_back((sub.clone(), event.clone()));
                    delivered.push(sub.clone());
                }
            }
        }
        Ok(PublishOutcome::Delivered {
            subscribers: delivered,
        })
    }

    pub fn drain_delivered(&mut self) -> Vec<(String, BusEvent)> {
        self.delivered_queue.drain(..).collect()
    }

    /// Purges all Event Bus queues, LRU dedup ring, coalescing buffer, rate windows, and subscriptions.
    pub fn purge_on_logout(&mut self) -> usize {
        let count = self.delivered_queue.len()
            + self.coalesced_buffer.len()
            + self.dedup_ring.len()
            + self.chain_counts.len();
        self.publishes.clear();
        self.subscribes.clear();
        self.topic_subscribers.clear();
        self.rate_windows.clear();
        self.chain_counts.clear();
        self.dedup_ring.clear();
        self.dedup_set.clear();
        self.coalesced_buffer.clear();
        self.delivered_queue.clear();
        self.watchdog = ExtensionWatchdog::new(
            ExtensionQuota::default(),
            GlobalWatchdogBudget::default(),
        );
        count
    }
}

// =============================================================================
// 4. Namespaced Extension KV Store (64 KiB total / 32 keys / 16 KiB per key)
// =============================================================================

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct KvEntry {
    pub value_json: String,
    pub revision: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum KvError {
    CrossNamespaceDenied { caller: String, target: String },
    ValueTooLarge { bytes: usize, max: usize },
    KeyLimitExceeded { keys: usize, max: usize },
    TotalQuotaExceeded { bytes: usize, max: usize },
    CasRevisionConflict { expected: u64, actual: u64 },
}

impl fmt::Display for KvError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::CrossNamespaceDenied { caller, target } => {
                write!(f, "cross-namespace KV access denied: '{caller}' cannot access '{target}'")
            }
            Self::ValueTooLarge { bytes, max } => {
                write!(f, "KV value size {bytes} bytes exceeds {max} byte per-key cap")
            }
            Self::KeyLimitExceeded { keys, max } => {
                write!(f, "KV key count {keys} exceeds {max} keys per extension")
            }
            Self::TotalQuotaExceeded { bytes, max } => {
                write!(f, "KV total usage {bytes} bytes exceeds {max} byte per-extension quota")
            }
            Self::CasRevisionConflict { expected, actual } => {
                write!(f, "KV CAS conflict: expected revision {expected}, actual {actual}")
            }
        }
    }
}

impl std::error::Error for KvError {}

#[derive(Debug, Clone, Default)]
pub struct ExtensionKvStore {
    /// extension_id -> (storage_key -> KvEntry)
    namespaces: BTreeMap<String, BTreeMap<String, KvEntry>>,
}

impl ExtensionKvStore {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn get(
        &self,
        caller_extension_id: &str,
        target_namespace: &str,
        key: &str,
    ) -> Result<Option<&KvEntry>, KvError> {
        if caller_extension_id != target_namespace {
            return Err(KvError::CrossNamespaceDenied {
                caller: caller_extension_id.to_string(),
                target: target_namespace.to_string(),
            });
        }
        Ok(self
            .namespaces
            .get(target_namespace)
            .and_then(|ns| ns.get(key)))
    }

    pub fn set(
        &mut self,
        caller_extension_id: &str,
        target_namespace: &str,
        key: &str,
        value_json: String,
        expected_revision: Option<u64>,
    ) -> Result<u64, KvError> {
        if caller_extension_id != target_namespace {
            return Err(KvError::CrossNamespaceDenied {
                caller: caller_extension_id.to_string(),
                target: target_namespace.to_string(),
            });
        }
        let val_bytes = value_json.len();
        if val_bytes > MAX_KV_VALUE_BYTES {
            return Err(KvError::ValueTooLarge {
                bytes: val_bytes,
                max: MAX_KV_VALUE_BYTES,
            });
        }

        let ns = self
            .namespaces
            .entry(target_namespace.to_string())
            .or_default();

        let existing = ns.get(key);
        let current_rev = existing.map_or(0, |e| e.revision);
        if let Some(expected) = expected_revision
            && expected != current_rev
        {
            return Err(KvError::CasRevisionConflict {
                expected,
                actual: current_rev,
            });
        }

        let is_new_key = existing.is_none();
        if is_new_key && ns.len() >= MAX_KV_KEYS_PER_EXT {
            return Err(KvError::KeyLimitExceeded {
                keys: ns.len() + 1,
                max: MAX_KV_KEYS_PER_EXT,
            });
        }

        let current_total: usize = ns.values().map(|e| e.value_json.len()).sum();
        let prev_key_bytes = existing.map_or(0, |e| e.value_json.len());
        let next_total = current_total - prev_key_bytes + val_bytes;
        if next_total > MAX_KV_STORAGE_BYTES_PER_EXT {
            return Err(KvError::TotalQuotaExceeded {
                bytes: next_total,
                max: MAX_KV_STORAGE_BYTES_PER_EXT,
            });
        }

        let next_rev = current_rev + 1;
        ns.insert(
            key.to_string(),
            KvEntry {
                value_json,
                revision: next_rev,
            },
        );
        Ok(next_rev)
    }

    pub fn delete(
        &mut self,
        caller_extension_id: &str,
        target_namespace: &str,
        key: &str,
    ) -> Result<bool, KvError> {
        if caller_extension_id != target_namespace {
            return Err(KvError::CrossNamespaceDenied {
                caller: caller_extension_id.to_string(),
                target: target_namespace.to_string(),
            });
        }
        Ok(self
            .namespaces
            .get_mut(target_namespace)
            .and_then(|ns| ns.remove(key))
            .is_some())
    }

    pub fn total_entries(&self) -> usize {
        self.namespaces.values().map(BTreeMap::len).sum()
    }

    /// Purges all cached extension KV entries on logout/account switch.
    pub fn purge_on_logout(&mut self) -> usize {
        let count = self.total_entries();
        self.namespaces.clear();
        count
    }
}
