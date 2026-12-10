//! Authenticated WSS `DISPATCH` / `RECEIPT_QUERY` handler binding server
//! `CLOUD_GRANT` + `START_PERMIT` envelopes to `authority_gate` and DPAPI receipt signing.

use crate::authority_gate::{
    enforce_and_execute, DispatchReceiptPayload, DriverActionIntent, DriverExecutionOutcome,
    DriverOperation, DriverRuntimeStatus, DriverScopeBinding, EffectFencePort, GateError,
    SignedDriverEnvelope, WindowBinding,
};
use crate::project_adb::TrustedProjectRoot;
use crate::runtime::RealDriverContext;
use aiagent_device_core::identity::DeviceIdentity;
use aiagent_device_core::protocol::{hex_digest, Epoch};
use aiagent_device_exec::{CancelToken, ScopedWorkspaceCache};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

const MAX_CACHED_RECEIPTS: usize = 512;

fn decode_hex_exact<const N: usize>(hex_str: &str) -> Result<[u8; N], GateError> {
    if hex_str.len() != N * 2 {
        return Err(GateError::Invalid("INVALID_HEX_LENGTH"));
    }
    let mut out = [0u8; N];
    for (i, b) in out.iter_mut().enumerate() {
        *b = u8::from_str_radix(&hex_str[i * 2..i * 2 + 2], 16)
            .map_err(|_| GateError::Invalid("INVALID_HEX"))?;
    }
    Ok(out)
}

fn parse_signed_envelope(val: Option<&Value>) -> Result<SignedDriverEnvelope, GateError> {
    let obj = val
        .and_then(Value::as_object)
        .ok_or(GateError::Invalid("MISSING_ENVELOPE"))?;
    let payload = obj
        .get("payload")
        .and_then(Value::as_str)
        .ok_or(GateError::Invalid("MISSING_ENVELOPE_PAYLOAD"))?;
    let sig_hex = obj
        .get("signatureHex")
        .and_then(Value::as_str)
        .ok_or(GateError::Invalid("MISSING_ENVELOPE_SIG"))?;
    let signature = decode_hex_exact::<64>(sig_hex)?;
    Ok(SignedDriverEnvelope {
        raw_payload: payload.as_bytes().to_vec(),
        signature,
    })
}

fn non_empty_str<'a>(v: &'a Value, key: &str) -> Result<&'a str, GateError> {
    v.get(key)
        .and_then(Value::as_str)
        .filter(|s| {
            !s.is_empty() && s.len() <= 256 && s.trim() == *s && !s.chars().any(char::is_control)
        })
        .ok_or(GateError::Invalid("INVALID_DISPATCH_FIELD"))
}

/// Lock-free live control handle for cancelling in-flight native work and updating
/// runtime liveness flags (`Local Stop`, `Revoke`, `Disconnect`, `Pause`) even while
/// a dispatch call is actively executing on another thread.
#[derive(Clone)]
pub struct GatewayControlHandle {
    live_cancel: Arc<Mutex<CancelToken>>,
    live_cache: Arc<Mutex<Arc<ScopedWorkspaceCache>>>,
    stopped: Arc<AtomicBool>,
    revoked: Arc<AtomicBool>,
    online: Arc<AtomicBool>,
    paused: Arc<AtomicBool>,
    user_paused: Arc<AtomicBool>,
}

impl GatewayControlHandle {
    fn from_parts(status: &DriverRuntimeStatus, ctx: &RealDriverContext) -> Self {
        Self {
            live_cancel: Arc::new(Mutex::new(ctx.cancel_token.clone())),
            live_cache: Arc::new(Mutex::new(Arc::clone(&ctx.workspace_cache))),
            stopped: Arc::new(AtomicBool::new(status.stopped || status.emergency_stopped)),
            revoked: Arc::new(AtomicBool::new(status.revoked)),
            online: Arc::new(AtomicBool::new(status.online)),
            paused: Arc::new(AtomicBool::new(status.paused)),
            user_paused: Arc::new(AtomicBool::new(status.paused)),
        }
    }

    /// Immediately cancels any in-flight native execution, purges the active workspace cache,
    /// and latches the live stopped flag without blocking on the dispatch mutex.
    pub fn trigger_local_stop(&self) {
        self.stopped.store(true, Ordering::SeqCst);
        self.paused.store(true, Ordering::SeqCst);
        if let Ok(tok) = self.live_cancel.lock() {
            tok.cancel();
        }
        if let Ok(cache) = self.live_cache.lock() {
            cache.invalidate_all();
        }
    }

    /// Immediately cancels any in-flight native execution, purges the active workspace cache,
    /// and latches the permanent revoked flag without blocking on the dispatch mutex.
    pub fn trigger_revoke(&self) {
        self.revoked.store(true, Ordering::SeqCst);
        self.stopped.store(true, Ordering::SeqCst);
        self.paused.store(true, Ordering::SeqCst);
        self.online.store(false, Ordering::SeqCst);
        if let Ok(tok) = self.live_cancel.lock() {
            tok.cancel();
        }
        if let Ok(cache) = self.live_cache.lock() {
            cache.invalidate_all();
        }
    }

    /// Immediately cancels any in-flight native execution, purges the active workspace cache,
    /// and marks the gateway link offline without blocking on the dispatch mutex.
    pub fn trigger_disconnect(&self) {
        self.online.store(false, Ordering::SeqCst);
        self.paused.store(true, Ordering::SeqCst);
        if let Ok(tok) = self.live_cancel.lock() {
            tok.cancel();
        }
        if let Ok(cache) = self.live_cache.lock() {
            cache.invalidate_all();
        }
    }

    /// Updates the live pause flag; pausing immediately cancels in-flight native work
    /// and invalidates the active workspace cache. Unpausing is refused while stopped,
    /// revoked, or offline.
    pub fn set_paused(&self, paused: bool) {
        if paused {
            self.user_paused.store(true, Ordering::SeqCst);
            self.paused.store(true, Ordering::SeqCst);
            if let Ok(tok) = self.live_cancel.lock() {
                tok.cancel();
            }
            if let Ok(cache) = self.live_cache.lock() {
                cache.invalidate_all();
            }
        } else if let Ok(_guard) = self.live_cancel.lock() {
            self.user_paused.store(false, Ordering::SeqCst);
            if self.online.load(Ordering::SeqCst)
                && !self.stopped.load(Ordering::SeqCst)
                && !self.revoked.load(Ordering::SeqCst)
            {
                self.paused.store(false, Ordering::SeqCst);
            }
        }
    }

    /// Atomically swaps in a fresh `CancelToken` and clears `paused` only if the handle
    /// is still online and neither stopped nor revoked under the cancel lock.
    fn try_resume_with_token(&self, token: CancelToken) -> bool {
        if let Ok(mut guard) = self.live_cancel.lock() {
            if !self.online.load(Ordering::SeqCst)
                || self.stopped.load(Ordering::SeqCst)
                || self.revoked.load(Ordering::SeqCst)
            {
                guard.cancel();
                self.paused.store(true, Ordering::SeqCst);
                return false;
            }
            *guard = token;
            self.user_paused.store(false, Ordering::SeqCst);
            self.paused.store(false, Ordering::SeqCst);
            true
        } else {
            false
        }
    }

    pub fn is_user_paused(&self) -> bool {
        self.user_paused.load(Ordering::SeqCst)
    }

    pub fn live_cancel_token(&self) -> CancelToken {
        self.live_cancel
            .lock()
            .map(|t| t.clone())
            .unwrap_or_else(|_| {
                let c = CancelToken::new();
                c.cancel();
                c
            })
    }

    /// Returns true only when the authenticated gateway link is online and not paused,
    /// stopped, revoked, or cancelled.
    pub fn is_online_and_active(&self) -> bool {
        let not_cancelled = self
            .live_cancel
            .lock()
            .map(|t| !t.is_cancelled())
            .unwrap_or(false);
        self.online.load(Ordering::SeqCst)
            && !self.stopped.load(Ordering::SeqCst)
            && !self.revoked.load(Ordering::SeqCst)
            && !self.paused.load(Ordering::SeqCst)
            && not_cancelled
    }

    pub fn is_cancelled(&self) -> bool {
        self.live_cancel
            .lock()
            .map(|t| t.is_cancelled())
            .unwrap_or(true)
    }

    pub fn is_stopped(&self) -> bool {
        self.stopped.load(Ordering::SeqCst)
    }

    pub fn is_revoked(&self) -> bool {
        self.revoked.load(Ordering::SeqCst)
    }

    pub fn is_stopped_or_revoked(&self) -> bool {
        self.is_stopped() || self.is_revoked()
    }

    pub fn is_paused(&self) -> bool {
        self.paused.load(Ordering::SeqCst)
    }

    pub fn is_online(&self) -> bool {
        self.online.load(Ordering::SeqCst)
    }

    fn swap_cache(&self, cache: Arc<ScopedWorkspaceCache>) {
        if let Ok(mut guard) = self.live_cache.lock() {
            *guard = cache;
        }
    }
}

/// Identity and receipt-signing interface required by `GatewayDispatchHandler`.
/// Implemented for `DeviceIdentity` in production and by test signers in cross-platform E2E tests.
pub trait DispatchIdentity {
    fn device_id(&self) -> &str;
    fn owner_user_id(&self) -> &str;
    fn tenant_id(&self) -> &str;
    fn device_identity_id(&self) -> &str;
    fn os_user_sid(&self) -> &str;
    fn revocation_generation(&self) -> u64;
    fn sign_receipt_bytes(&self, payload: &[u8]) -> [u8; 64];
}

impl DispatchIdentity for DeviceIdentity {
    fn device_id(&self) -> &str {
        DeviceIdentity::device_id(self)
    }

    fn owner_user_id(&self) -> &str {
        DeviceIdentity::owner_user_id(self)
    }

    fn tenant_id(&self) -> &str {
        DeviceIdentity::tenant_id(self)
    }

    fn device_identity_id(&self) -> &str {
        DeviceIdentity::device_identity_id(self)
    }

    fn os_user_sid(&self) -> &str {
        DeviceIdentity::os_user_sid(self)
    }

    fn revocation_generation(&self) -> u64 {
        DeviceIdentity::revocation_generation(self)
    }

    fn sign_receipt_bytes(&self, payload: &[u8]) -> [u8; 64] {
        DeviceIdentity::sign_receipt_bytes(self, payload)
    }
}

pub struct GatewayDispatchHandler<E: EffectFencePort> {
    pub status: DriverRuntimeStatus,
    pub context: RealDriverContext,
    pub fence: E,
    control: GatewayControlHandle,
    receipts: HashMap<String, Value>,
    receipt_order: VecDeque<String>,
}

impl<E: EffectFencePort> GatewayDispatchHandler<E> {
    pub fn new(status: DriverRuntimeStatus, context: RealDriverContext, fence: E) -> Self {
        let control = GatewayControlHandle::from_parts(&status, &context);
        Self {
            status,
            context,
            fence,
            control,
            receipts: HashMap::new(),
            receipt_order: VecDeque::new(),
        }
    }

    /// Returns a lock-free control handle that can abort in-flight work even while
    /// `handle_dispatch` is executing.
    pub fn control_handle(&self) -> GatewayControlHandle {
        self.control.clone()
    }

    /// Synchronizes any out-of-band atomic control signals (`Local Stop`, `Revoke`,
    /// `Disconnect`, `Pause`) into `self.status`.
    pub fn sync_live_status(&mut self) {
        if self.control.revoked.load(Ordering::SeqCst) {
            self.status.revoked = true;
            self.status.stopped = true;
            self.status.paused = true;
            self.status.online = false;
        }
        if self.control.stopped.load(Ordering::SeqCst) {
            self.status.stopped = true;
            self.status.paused = true;
        }
        if !self.control.online.load(Ordering::SeqCst) {
            self.status.online = false;
            self.status.paused = true;
        }
        if self.control.paused.load(Ordering::SeqCst) {
            self.status.paused = true;
        }
    }

    pub fn update_connection_generation(&mut self, generation: u64) {
        self.status.active_scope.connection_generation = Epoch(generation);
    }

    /// Marks the runtime online for a newly authenticated WSS session `generation`.
    /// Never resurrects a stopped or revoked device (fail-closed).
    /// When `clear_transient_pause` is true and the device is not stopped/revoked,
    /// restores a fresh `CancelToken` and clears transient disconnect pause.
    pub fn mark_reconnected(&mut self, generation: u64, clear_transient_pause: bool) -> bool {
        self.sync_live_status();
        if self.status.stopped || self.status.revoked || self.status.emergency_stopped {
            return false;
        }
        self.status.active_scope.connection_generation = Epoch(generation);
        self.status.online = true;
        self.control.online.store(true, Ordering::SeqCst);
        if clear_transient_pause && !self.control.is_user_paused() {
            let fresh = CancelToken::new();
            if self.control.try_resume_with_token(fresh.clone()) {
                self.context.cancel_token = fresh;
                self.status.paused = false;
            } else {
                self.sync_live_status();
                return false;
            }
        }
        true
    }

    /// Enforces immediate Local Stop: marks runtime stopped, cancels in-flight native work,
    /// and purges all scoped workspace cache entries.
    pub fn trigger_local_stop(&mut self) {
        self.status.stopped = true;
        self.status.paused = true;
        self.context.trigger_local_stop();
        self.control.trigger_local_stop();
    }

    /// Enforces immediate Revoke: marks runtime revoked, cancels in-flight native work,
    /// and purges all scoped workspace cache entries.
    pub fn trigger_revoke(&mut self) {
        self.status.revoked = true;
        self.status.stopped = true;
        self.status.paused = true;
        self.status.online = false;
        self.context.trigger_local_stop();
        self.control.trigger_revoke();
    }

    /// Enforces immediate Disconnect cleanup: marks runtime offline, cancels in-flight native work,
    /// and purges all scoped workspace cache entries.
    pub fn trigger_disconnect(&mut self) {
        self.status.online = false;
        self.status.paused = true;
        self.context.trigger_disconnect();
        self.control.trigger_disconnect();
    }

    /// Pauses execution and cancels in-flight native work.
    pub fn set_paused(&mut self, paused: bool) {
        if paused {
            self.status.paused = true;
            self.context.trigger_local_stop();
            self.control.set_paused(true);
        } else {
            self.sync_live_status();
            if self.status.online
                && !self.status.stopped
                && !self.status.revoked
                && !self.status.emergency_stopped
            {
                let fresh = CancelToken::new();
                if self.control.try_resume_with_token(fresh.clone()) {
                    self.context.cancel_token = fresh;
                    self.status.paused = false;
                } else {
                    self.sync_live_status();
                }
            }
        }
    }

    /// Updates native workspace configuration on the live runtime context and refreshes
    /// the scoped in-memory cache handle.
    pub fn update_native_exec_config(
        &mut self,
        enabled: bool,
        workspace: Option<TrustedProjectRoot>,
        cache_enabled: bool,
        max_cache_bytes: Option<usize>,
    ) {
        self.context.build_workspace = workspace;
        self.context.config.native_exec.enabled = enabled;
        self.context.config.native_exec.cache_enabled = cache_enabled;
        if let Some(cap) = max_cache_bytes {
            self.context.config.native_exec.max_cache_bytes = cap;
        }
        self.context.rebuild_workspace_cache();
        self.control
            .swap_cache(Arc::clone(&self.context.workspace_cache));
    }

    /// Dynamically computes currently usable capabilities based on live connection,
    /// authorization/control state, permitted workspace, and active execution engine.
    /// Unavailable capabilities are never advertised.
    pub fn advertised_capabilities(&self) -> Vec<&'static str> {
        let mut caps = Vec::new();
        let runtime_ready = self.status.real_drivers_enabled
            && self.status.online
            && !self.status.paused
            && !self.status.stopped
            && !self.status.emergency_stopped
            && !self.status.revoked
            && self.control.is_online_and_active()
            && !self.context.cancel_token.is_cancelled()
            && self.context.config.is_active();
        if runtime_ready
            && self.context.config.native_exec.enabled
            && self.context.build_workspace.is_some()
        {
            caps.push("workspace_read_native");
        }
        caps
    }

    /// Convenience JSON-string entrypoint for callers (such as `src-tauri`) that do not depend
    /// directly on `serde_json`.
    pub fn handle_dispatch_json_str<I: DispatchIdentity>(
        &mut self,
        identity: &I,
        envelope_json: &str,
        now_ms: u64,
    ) -> String {
        match serde_json::from_str::<Value>(envelope_json) {
            Ok(env) => self.handle_dispatch(identity, &env, now_ms).to_string(),
            Err(_) => json!({
                "version": "1.2",
                "kind": "DISPATCH_RESULT",
                "dispatchId": "",
                "toolIntentId": "",
                "status": "REJECTED_PRE_SEND",
                "error": "INVALID_DISPATCH_JSON",
            })
            .to_string(),
        }
    }

    /// Convenience JSON-string entrypoint for `RECEIPT_QUERY`.
    pub fn handle_receipt_query_json_str(&self, tool_intent_id: &str) -> String {
        self.handle_receipt_query(tool_intent_id).to_string()
    }

    fn record_cached_receipt(&mut self, tool_intent_id: &str, receipt_frame: Value) {
        if !self.receipts.contains_key(tool_intent_id) {
            if self.receipt_order.len() >= MAX_CACHED_RECEIPTS {
                if let Some(oldest) = self.receipt_order.pop_front() {
                    self.receipts.remove(&oldest);
                }
            }
            self.receipt_order.push_back(tool_intent_id.to_owned());
        }
        self.receipts
            .insert(tool_intent_id.to_owned(), receipt_frame);
    }

    pub fn handle_receipt_query(&self, tool_intent_id: &str) -> Value {
        if let Some(cached) = self.receipts.get(tool_intent_id) {
            return cached.clone();
        }
        json!({
            "version": "1.2",
            "kind": "RECEIPT_RESULT",
            "toolIntentId": tool_intent_id,
            "sent": false,
        })
    }

    pub fn handle_dispatch<I: DispatchIdentity>(
        &mut self,
        identity: &I,
        envelope: &Value,
        now_ms: u64,
    ) -> Value {
        let dispatch_id = envelope
            .get("dispatchId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        let tool_intent_id = envelope
            .get("toolIntentId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();

        match self.execute_dispatch_inner(identity, envelope, now_ms) {
            Ok((receipt_id, receipt_payload_json, sig_hex, result_json)) => {
                let receipt_query_res = json!({
                    "version": "1.2",
                    "kind": "RECEIPT_RESULT",
                    "toolIntentId": tool_intent_id,
                    "dispatchId": dispatch_id,
                    "sent": true,
                    "status": "COMPLETED",
                    "receipt": receipt_id,
                    "receiptPayload": receipt_payload_json,
                    "receiptSignatureHex": sig_hex,
                });
                self.record_cached_receipt(&tool_intent_id, receipt_query_res);
                json!({
                    "version": "1.2",
                    "kind": "DISPATCH_RESULT",
                    "dispatchId": dispatch_id,
                    "toolIntentId": tool_intent_id,
                    "status": "COMPLETED",
                    "receipt": receipt_id,
                    "receiptPayload": receipt_payload_json,
                    "receiptSignatureHex": sig_hex,
                    "result": result_json,
                })
            }
            Err(GateError::DriverUnknown(msg)) => json!({
                "version": "1.2",
                "kind": "DISPATCH_RESULT",
                "dispatchId": dispatch_id,
                "toolIntentId": tool_intent_id,
                "status": "UNKNOWN",
                "error": msg,
            }),
            Err(GateError::UnknownRequiresReconfirmation(code)) => json!({
                "version": "1.2",
                "kind": "DISPATCH_RESULT",
                "dispatchId": dispatch_id,
                "toolIntentId": tool_intent_id,
                "status": "UNKNOWN",
                "error": code,
            }),
            Err(err) => json!({
                "version": "1.2",
                "kind": "DISPATCH_RESULT",
                "dispatchId": dispatch_id,
                "toolIntentId": tool_intent_id,
                "status": "REJECTED_PRE_SEND",
                "error": err.to_string(),
            }),
        }
    }

    fn execute_dispatch_inner<I: DispatchIdentity>(
        &mut self,
        identity: &I,
        envelope: &Value,
        now_ms: u64,
    ) -> Result<(String, String, String, Value), GateError> {
        self.sync_live_status();
        if envelope.get("schemaVersion").and_then(Value::as_str) != Some("device-action/1") {
            return Err(GateError::Invalid("UNSUPPORTED_SCHEMA_VERSION"));
        }
        let dispatch_id = non_empty_str(envelope, "dispatchId")?;
        let device_id = non_empty_str(envelope, "deviceId")?;
        let tool_intent_id = non_empty_str(envelope, "toolIntentId")?;
        let attempt_id = non_empty_str(envelope, "attemptId")?;
        let op_val = envelope
            .get("operation")
            .ok_or(GateError::Invalid("MISSING_OPERATION"))?;
        let operation: DriverOperation = serde_json::from_value(op_val.clone())
            .map_err(|_| GateError::Invalid("UNKNOWN_OPERATION"))?;
        let args_sha = non_empty_str(envelope, "argsSha256")?;
        let arguments = envelope
            .get("arguments")
            .ok_or(GateError::Invalid("MISSING_ARGUMENTS"))?;

        let grant_env = parse_signed_envelope(envelope.get("grant"))?;
        let permit_env = parse_signed_envelope(envelope.get("startPermit"))?;

        // Verify grant signature & freshness first so untrusted envelopes cannot mutate scope.
        let grant_decoded = grant_env.verify_and_decode(
            self.status.server_verifying_key,
            "CLOUD_GRANT",
            now_ms,
            120_000,
        )?;
        if device_id != identity.device_id()
            || grant_decoded.device_id != identity.device_id()
            || grant_decoded.tenant_id != identity.tenant_id()
            || grant_decoded.user_id != identity.owner_user_id()
        {
            return Err(GateError::ScopeMismatch("DEVICE_IDENTITY_MISMATCH"));
        }
        if grant_decoded.connection_generation != self.status.active_scope.connection_generation {
            return Err(GateError::ScopeMismatch("CONNECTION_GENERATION_MISMATCH"));
        }
        if grant_decoded.revocation_generation.0 < identity.revocation_generation()
            || grant_decoded.revocation_generation != self.status.active_scope.revocation_generation
        {
            return Err(GateError::ScopeMismatch("REVOCATION_GENERATION_MISMATCH"));
        }
        if grant_decoded.device_claim_epoch.0 < self.status.active_scope.device_claim_epoch.0 {
            return Err(GateError::ScopeMismatch("DEVICE_CLAIM_EPOCH_STALE"));
        }

        // Bind per-intent dynamic run/attempt/lease epochs while anchoring immutable device/connection fences.
        let intent_scope = DriverScopeBinding {
            device_id: identity.device_id().to_owned(),
            user_id: identity.owner_user_id().to_owned(),
            tenant_id: identity.tenant_id().to_owned(),
            workspace_id: grant_decoded.workspace_id.clone(),
            device_identity_id: identity.device_identity_id().to_owned(),
            os_user: identity.os_user_sid().to_owned(),
            run_id: grant_decoded.run_id.clone(),
            task_id: self.status.active_scope.task_id.clone(),
            attempt_id: attempt_id.to_owned(),
            device_claim_epoch: grant_decoded.device_claim_epoch,
            lease_epoch: grant_decoded.lease_epoch,
            goal_revision: grant_decoded.goal_revision,
            restore_incarnation: grant_decoded.restore_incarnation,
            connection_generation: self.status.active_scope.connection_generation,
            policy_revision: grant_decoded.policy_revision,
            revocation_generation: self.status.active_scope.revocation_generation,
        };
        let mut live_status = self.status.clone();
        live_status.active_scope = intent_scope.clone();

        let window_binding = if !grant_decoded.window_identity.is_empty()
            || !grant_decoded.window_generation.is_empty()
        {
            Some(WindowBinding {
                window_identity: grant_decoded.window_identity.clone(),
                window_generation: grant_decoded.window_generation.clone(),
            })
        } else {
            None
        };

        let intent = DriverActionIntent::from_wire_arguments(
            tool_intent_id.to_owned(),
            intent_scope,
            window_binding,
            operation,
            arguments,
            args_sha,
        )?;

        let ctx = &self.context;
        let outcome = enforce_and_execute(
            &live_status,
            &mut self.fence,
            &intent,
            &grant_env,
            &permit_env,
            now_ms,
            |admitted| execute_readonly_or_scoped(ctx, admitted),
        )?;

        let result_json = match outcome {
            DriverExecutionOutcome::Completed(val) => val,
            DriverExecutionOutcome::AlreadyCompletedLocal => json!({"replayed": true}),
        };
        let encoded_res = serde_json::to_vec(&result_json)
            .map_err(|_| GateError::Invalid("RESULT_SERIALIZE_FAILED"))?;
        let receipt_id = format!("devrec:{dispatch_id}")
            .chars()
            .take(120)
            .collect::<String>();
        let receipt_payload = DispatchReceiptPayload {
            version: "1.0".to_owned(),
            dispatch_id: dispatch_id.to_owned(),
            tool_intent_id: intent.tool_intent_id.clone(),
            attempt_id: intent.scope.attempt_id.clone(),
            device_id: intent.scope.device_id.clone(),
            tenant_id: intent.scope.tenant_id.clone(),
            owner_user_id: intent.scope.user_id.clone(),
            operation: intent.operation.as_str().to_owned(),
            args_sha256: intent.args_digest.clone(),
            device_claim_epoch: intent.scope.device_claim_epoch.to_string(),
            connection_generation: intent.scope.connection_generation.to_string(),
            status: "COMPLETED".to_owned(),
            receipt: receipt_id.clone(),
            result_sha256: hex_digest(&Sha256::digest(&encoded_res)),
        };
        let payload_json = serde_json::to_string(&receipt_payload)
            .map_err(|_| GateError::Invalid("RECEIPT_SERIALIZE_FAILED"))?;
        let sig = identity.sign_receipt_bytes(payload_json.as_bytes());
        Ok((receipt_id, payload_json, hex_digest(&sig), result_json))
    }
}

fn execute_readonly_or_scoped(
    ctx: &RealDriverContext,
    intent: &DriverActionIntent,
) -> Result<Value, GateError> {
    if !ctx.config.is_active() {
        return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
    }
    match intent.operation {
        DriverOperation::DesktopEnumerateWindows => {
            let windows = crate::win32_driver::enumerate_permitted_windows(
                &ctx.win32_targets,
                &ctx.capture_consent,
            )
            .map_err(|e| GateError::DriverFailed(e.to_string()))?;
            Ok(json!({
                "readOnly": true,
                "windows": windows,
            }))
        }
        DriverOperation::ProjectDiscover => {
            let parsed_args: Value = serde_json::from_slice(&intent.args_bytes)
                .map_err(|_| GateError::Invalid("INVALID_ARGUMENTS_JSON"))?;
            let ws_id = parsed_args
                .get("workspaceId")
                .and_then(Value::as_str)
                .ok_or(GateError::ScopeMismatch("BUILD_WORKSPACE_ID_REQUIRED"))?;
            let root = ctx
                .build_workspace
                .as_ref()
                .ok_or_else(|| GateError::DriverFailed("BUILD_WORKSPACE_UNCONFIGURED".into()))?;
            if root.workspace_id != ws_id {
                return Err(GateError::ScopeMismatch("BUILD_WORKSPACE_ID_MISMATCH"));
            }
            Ok(json!({
                "readOnly": true,
                "workspaceId": root.workspace_id,
                "trustedForBuild": root.trusted_for_build,
            }))
        }
        DriverOperation::AndroidListDevices => {
            let adb = ctx
                .adb_adapter
                .as_ref()
                .ok_or_else(|| GateError::DriverFailed("ADB_BINARY_UNCONFIGURED".into()))?;
            let root = ctx
                .build_workspace
                .as_ref()
                .ok_or_else(|| GateError::DriverFailed("BUILD_WORKSPACE_UNCONFIGURED".into()))?;
            let serials = adb
                .list_permitted_devices(
                    &ctx.adb_consent,
                    &root.root_path,
                    std::time::Duration::from_secs(5),
                )
                .map_err(|e| GateError::DriverFailed(e.to_string()))?;
            Ok(json!({
                "readOnly": true,
                "serials": serials,
            }))
        }
        op if op.is_native_workspace_readonly() => ctx.execute_admitted_native_intent(intent),
        _ => Err(GateError::DriverFailed(
            "OPERATION_REQUIRES_HOST_DRIVER_OPT_IN".into(),
        )),
    }
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;
    use crate::authority_gate::{
        canonical_json_bytes, verify_dispatch_receipt, DriverAuthorityPayload,
        InMemoryJournalFence, SignedDispatchReceipt,
    };
    use aiagent_device_core::identity::{IdentityBinding, IdentityStore};
    use ed25519_dalek::SigningKey;
    use tempfile::tempdir;

    #[test]
    fn handles_readonly_dispatch_signed_receipt_and_rejects_stale_or_tampered() {
        let dir = tempdir().unwrap();
        aiagent_device_core::security::restrict_path_owner_only(dir.path(), true).unwrap();
        let store = IdentityStore::open(dir.path()).unwrap();
        let binding = IdentityBinding::current_user(
            "01940000-0000-7000-8000-0000000000a1",
            "01940000-0000-7000-8000-000000000011",
            "01940000-0000-7000-8000-000000000021",
            "01940000-0000-7000-8000-000000000031",
            "https://127.0.0.1",
            0,
        )
        .unwrap();
        let identity = store.create(binding).unwrap();

        let server_key = SigningKey::from_bytes(&[33u8; 32]);
        let scope = DriverScopeBinding {
            device_id: identity.device_id().to_owned(),
            user_id: identity.owner_user_id().to_owned(),
            tenant_id: identity.tenant_id().to_owned(),
            workspace_id: "01940000-0000-7000-8000-000000000041".to_owned(),
            device_identity_id: identity.device_identity_id().to_owned(),
            os_user: identity.os_user_sid().to_owned(),
            run_id: "run-1".to_owned(),
            task_id: "task-1".to_owned(),
            attempt_id: "att-1".to_owned(),
            device_claim_epoch: Epoch(1),
            lease_epoch: Epoch(1),
            goal_revision: Epoch(1),
            restore_incarnation: Epoch(0),
            connection_generation: Epoch(2),
            policy_revision: Epoch(1),
            revocation_generation: Epoch(0),
        };
        let status = DriverRuntimeStatus {
            real_drivers_enabled: true,
            online: true,
            paused: false,
            stopped: false,
            emergency_stopped: false,
            revoked: false,
            server_verifying_key: server_key.verifying_key().to_bytes(),
            active_scope: scope.clone(),
        };
        let mut ctx = RealDriverContext::default();
        ctx.config.enabled = true;
        ctx.capture_consent.allow_enumerate = true;
        ctx.win32_targets.allow_process("notepad.exe").unwrap();

        let mut handler = GatewayDispatchHandler::new(status, ctx, InMemoryJournalFence::default());

        let args =
            json!({"deviceId": identity.device_id(), "operation": "desktop_enumerate_windows"});
        let args_sha = hex_digest(&Sha256::digest(canonical_json_bytes(&args).unwrap()));
        let grant_pl = DriverAuthorityPayload {
            kind: "CLOUD_GRANT".to_owned(),
            device_id: scope.device_id.clone(),
            user_id: scope.user_id.clone(),
            tenant_id: scope.tenant_id.clone(),
            workspace_id: scope.workspace_id.clone(),
            run_id: scope.run_id.clone(),
            attempt_id: scope.attempt_id.clone(),
            tool_intent_id: "intent-gw-1".to_owned(),
            operation: DriverOperation::DesktopEnumerateWindows,
            window_identity: String::new(),
            window_generation: String::new(),
            args_digest: args_sha.clone(),
            device_claim_epoch: scope.device_claim_epoch,
            lease_epoch: scope.lease_epoch,
            goal_revision: scope.goal_revision,
            restore_incarnation: scope.restore_incarnation,
            connection_generation: Epoch(2),
            policy_revision: scope.policy_revision,
            revocation_generation: Epoch(0),
            issued_at_ms: Epoch(10_000),
            expires_at_ms: Epoch(40_000),
            grant_nonce: "1".repeat(64),
            permit_nonce: None,
        };
        let permit_pl = DriverAuthorityPayload {
            kind: "START_PERMIT".to_owned(),
            expires_at_ms: Epoch(20_000),
            permit_nonce: Some("2".repeat(64)),
            ..grant_pl.clone()
        };
        let grant_env = SignedDriverEnvelope::sign_for_tests(&server_key, &grant_pl).unwrap();
        let permit_env = SignedDriverEnvelope::sign_for_tests(&server_key, &permit_pl).unwrap();

        let mk_env = |conn_args: &Value| {
            json!({
                "schemaVersion": "device-action/1",
                "dispatchId": "disp-gw-1",
                "deviceId": identity.device_id(),
                "toolIntentId": "intent-gw-1",
                "attemptId": "att-1",
                "operation": "desktop_enumerate_windows",
                "argsSha256": args_sha,
                "arguments": conn_args,
                "grant": {
                    "payload": String::from_utf8(grant_env.raw_payload.clone()).unwrap(),
                    "signatureHex": hex_digest(&grant_env.signature),
                },
                "startPermit": {
                    "payload": String::from_utf8(permit_env.raw_payload.clone()).unwrap(),
                    "signatureHex": hex_digest(&permit_env.signature),
                }
            })
        };

        // 1. Tampered arguments rejected pre-send without touching journal
        let tampered_args = json!({"deviceId": identity.device_id(), "operation": "desktop_input"});
        let bad = handler.handle_dispatch(&identity, &mk_env(&tampered_args), 11_000);
        assert_eq!(bad["status"], "REJECTED_PRE_SEND");
        assert_eq!(bad["error"], "ARGS_DIGEST_MISMATCH");

        // 2. Valid read-only dispatch executes and emits verifiable Ed25519 receipt
        let ok = handler.handle_dispatch(&identity, &mk_env(&args), 11_000);
        assert_eq!(ok["status"], "COMPLETED", "res={ok}");
        let verified = verify_dispatch_receipt(
            identity.public_key(),
            &SignedDispatchReceipt {
                receipt_id: ok["receipt"].as_str().unwrap().to_owned(),
                payload_json: ok["receiptPayload"].as_str().unwrap().to_owned(),
                signature_hex: ok["receiptSignatureHex"].as_str().unwrap().to_owned(),
            },
        )
        .unwrap();
        assert_eq!(verified.operation, "desktop_enumerate_windows");
        assert_eq!(verified.args_sha256, args_sha);

        // 3. RECEIPT_QUERY returns cached signed receipt without re-executing
        let queried = handler.handle_receipt_query("intent-gw-1");
        assert_eq!(queried["sent"], true);
        assert_eq!(queried["receipt"], ok["receipt"]);

        // 4. Reconnect advances connection_generation -> old generation grant rejected
        handler.update_connection_generation(3);
        let stale = handler.handle_dispatch(&identity, &mk_env(&args), 11_000);
        assert_eq!(stale["status"], "REJECTED_PRE_SEND");
        assert_eq!(stale["error"], "CONNECTION_GENERATION_MISMATCH");

        // 5. Stop blocks dispatch pre-send
        handler.status.stopped = true;
        let stopped = handler.handle_dispatch(&identity, &mk_env(&args), 11_000);
        assert_eq!(stopped["status"], "REJECTED_PRE_SEND");
    }
}

#[cfg(test)]
mod portable_native_dispatch_tests {
    use super::*;
    use crate::project_adb::TrustedProjectRoot;
    use tempfile::tempdir;

    fn sample_scope(ws_id: &str) -> DriverScopeBinding {
        DriverScopeBinding {
            device_id: "dev-gw-1".into(),
            user_id: "user-gw-1".into(),
            tenant_id: "tenant-gw-1".into(),
            workspace_id: ws_id.into(),
            device_identity_id: "ident-gw-1".into(),
            os_user: "sid-gw-1".into(),
            run_id: "run-gw-1".into(),
            task_id: "task-gw-1".into(),
            attempt_id: "att-gw-1".into(),
            device_claim_epoch: Epoch(1),
            lease_epoch: Epoch(1),
            goal_revision: Epoch(1),
            restore_incarnation: Epoch(0),
            connection_generation: Epoch(1),
            policy_revision: Epoch(1),
            revocation_generation: Epoch(0),
        }
    }

    #[test]
    fn gateway_executes_typed_native_read_and_batch_and_blocks_spoof_or_disabled() {
        let dir = tempdir().unwrap();
        std::fs::write(dir.path().join("doc.txt"), "line1\nline2\n").unwrap();

        let mut ctx = RealDriverContext::default();
        ctx.config.enabled = true;
        ctx.build_workspace =
            Some(TrustedProjectRoot::open_permitted("ws-gw".into(), dir.path(), false).unwrap());

        let args = json!({
            "workspaceId": "ws-gw",
            "nativePayload": {
                "op": "read_file",
                "path": "doc.txt"
            }
        });
        let intent = DriverActionIntent::new(
            "intent-gw-n1".into(),
            sample_scope("ws-gw"),
            None,
            DriverOperation::NativeReadFile,
            serde_json::to_vec(&args).unwrap(),
        );

        // Disabled by default -> fail-closed
        let err = execute_readonly_or_scoped(&ctx, &intent).unwrap_err();
        assert!(matches!(err, GateError::Disabled("NATIVE_EXEC_DISABLED")));

        // Enable native_exec + cache
        ctx.config.native_exec.enabled = true;
        ctx.config.native_exec.cache_enabled = true;
        ctx.rebuild_workspace_cache();

        let ok = execute_readonly_or_scoped(&ctx, &intent).unwrap();
        assert_eq!(ok["readOnly"], true);
        assert_eq!(ok["result"]["content"], "line1\nline2\n");

        // Spoofed operation (grant says NativeFileMetadata, payload says read_file) -> rejected
        let spoof_intent = DriverActionIntent::new(
            "intent-gw-spoof".into(),
            sample_scope("ws-gw"),
            None,
            DriverOperation::NativeFileMetadata,
            serde_json::to_vec(&args).unwrap(),
        );
        let err_spoof = execute_readonly_or_scoped(&ctx, &spoof_intent).unwrap_err();
        assert!(matches!(
            err_spoof,
            GateError::Invalid("NATIVE_OPERATION_MISMATCH")
        ));

        // Batch dispatch
        let batch_args = json!({
            "workspaceId": "ws-gw",
            "nativePayload": {
                "items": [
                    { "id": "i1", "operation": { "op": "count_lines", "path": "doc.txt" } },
                    { "id": "i2", "operation": { "op": "file_metadata", "path": "doc.txt" }, "after": ["i1"] }
                ]
            }
        });
        let batch_intent = DriverActionIntent::new(
            "intent-gw-b1".into(),
            sample_scope("ws-gw"),
            None,
            DriverOperation::NativeBatchReadonly,
            serde_json::to_vec(&batch_args).unwrap(),
        );
        let batch_ok = execute_readonly_or_scoped(&ctx, &batch_intent).unwrap();
        assert_eq!(batch_ok["batch"]["status"], "completed");
        assert_eq!(batch_ok["batch"]["succeeded"], 2);
    }
}
