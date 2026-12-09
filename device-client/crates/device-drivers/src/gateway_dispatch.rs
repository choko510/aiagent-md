//! Authenticated WSS `DISPATCH` / `RECEIPT_QUERY` handler binding server
//! `CLOUD_GRANT` + `START_PERMIT` envelopes to `authority_gate` and DPAPI receipt signing.

use crate::authority_gate::{
    enforce_and_execute, DispatchReceiptPayload, DriverActionIntent, DriverExecutionOutcome,
    DriverOperation, DriverRuntimeStatus, DriverScopeBinding, EffectFencePort, GateError,
    SignedDriverEnvelope, WindowBinding,
};
use crate::runtime::{verify_native_op_matches, RealDriverContext};
use aiagent_device_core::identity::DeviceIdentity;
use aiagent_device_core::protocol::{hex_digest, Epoch};
use aiagent_device_exec::{
    execute_batch_blocking, execute_native_operation, BatchRequest, CacheScopeKey,
    FileContentProvider, NativeOperation, WorkspacePathFence,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::sync::Arc;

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

pub struct GatewayDispatchHandler<E: EffectFencePort> {
    pub status: DriverRuntimeStatus,
    pub context: RealDriverContext,
    pub fence: E,
    receipts: HashMap<String, Value>,
    receipt_order: VecDeque<String>,
}

impl<E: EffectFencePort> GatewayDispatchHandler<E> {
    pub fn new(status: DriverRuntimeStatus, context: RealDriverContext, fence: E) -> Self {
        Self {
            status,
            context,
            fence,
            receipts: HashMap::new(),
            receipt_order: VecDeque::new(),
        }
    }

    pub fn update_connection_generation(&mut self, generation: u64) {
        self.status.active_scope.connection_generation = Epoch(generation);
    }

    /// Enforces immediate Local Stop: marks runtime stopped, cancels in-flight native work,
    /// and purges all scoped workspace cache entries.
    pub fn trigger_local_stop(&mut self) {
        self.status.stopped = true;
        self.context.trigger_local_stop();
    }

    /// Enforces immediate Revoke: marks runtime revoked, cancels in-flight native work,
    /// and purges all scoped workspace cache entries.
    pub fn trigger_revoke(&mut self) {
        self.status.revoked = true;
        self.context.trigger_local_stop();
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

    pub fn handle_dispatch(
        &mut self,
        identity: &DeviceIdentity,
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

    fn execute_dispatch_inner(
        &mut self,
        identity: &DeviceIdentity,
        envelope: &Value,
        now_ms: u64,
    ) -> Result<(String, String, String, Value), GateError> {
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
            |admitted| execute_readonly_or_scoped(ctx, admitted, arguments),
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
    arguments: &Value,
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
            let ws_id = arguments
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
        op if op.is_native_workspace_readonly() => {
            if !ctx.config.native_exec.enabled {
                return Err(GateError::Disabled("NATIVE_EXEC_DISABLED"));
            }
            let ws_id = arguments
                .get("workspaceId")
                .and_then(Value::as_str)
                .ok_or(GateError::ScopeMismatch("WORKSPACE_ID_REQUIRED"))?;
            let root = ctx
                .build_workspace
                .as_ref()
                .ok_or_else(|| GateError::DriverFailed("WORKSPACE_UNCONFIGURED".into()))?;
            if root.workspace_id != ws_id || intent.scope.workspace_id != ws_id {
                return Err(GateError::ScopeMismatch("WORKSPACE_ID_MISMATCH"));
            }
            let payload = arguments
                .get("nativePayload")
                .ok_or(GateError::Invalid("MISSING_NATIVE_PAYLOAD"))?;
            let path_fence = Arc::new(
                WorkspacePathFence::new(&root.root_path)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))?,
            );
            let scope_key = CacheScopeKey {
                device_id: intent.scope.device_id.clone(),
                owner_user_id: intent.scope.user_id.clone(),
                tenant_id: intent.scope.tenant_id.clone(),
                workspace_id: root.workspace_id.clone(),
                workspace_root_identity: path_fence.root().to_string_lossy().into_owned(),
                policy_generation: intent.scope.policy_revision.0,
            };
            let provider = ctx
                .workspace_cache
                .provider_for(scope_key, (*path_fence).clone());

            if op == DriverOperation::NativeBatchReadonly {
                let batch_req: BatchRequest = serde_json::from_value(payload.clone())
                    .map_err(|_| GateError::Invalid("INVALID_NATIVE_BATCH_PAYLOAD"))?;
                let cancel_clone = ctx.cancel_token.clone();
                let auth = Arc::new(move |_item: &aiagent_device_exec::BatchItem| {
                    if cancel_clone.is_cancelled() {
                        return Err("LOCAL_STOP_OR_CANCELLED".to_owned());
                    }
                    Ok(())
                });
                let provider_arc: Arc<dyn FileContentProvider> = Arc::new(provider);
                let resp = execute_batch_blocking(
                    Arc::new(ctx.config.native_exec.clone()),
                    path_fence,
                    provider_arc,
                    batch_req,
                    Some(ctx.cancel_token.clone()),
                    auth,
                )
                .map_err(|e| GateError::DriverFailed(e.to_string()))?;
                let val = serde_json::to_value(&resp)
                    .map_err(|_| GateError::Invalid("RESULT_SERIALIZE_FAILED"))?;
                Ok(json!({
                    "readOnly": true,
                    "workspaceId": root.workspace_id,
                    "batch": val,
                }))
            } else {
                let native_op: NativeOperation = serde_json::from_value(payload.clone())
                    .map_err(|_| GateError::Invalid("INVALID_NATIVE_OPERATION_PAYLOAD"))?;
                verify_native_op_matches(op, &native_op)?;
                let res = execute_native_operation(
                    &ctx.config.native_exec,
                    &path_fence,
                    &provider,
                    &native_op,
                    Some(&ctx.cancel_token),
                )
                .map_err(|e| GateError::DriverFailed(e.to_string()))?;
                let val = serde_json::to_value(&res)
                    .map_err(|_| GateError::Invalid("RESULT_SERIALIZE_FAILED"))?;
                Ok(json!({
                    "readOnly": true,
                    "workspaceId": root.workspace_id,
                    "result": val,
                }))
            }
        }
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
    #[cfg(windows)]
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
        let err = execute_readonly_or_scoped(&ctx, &intent, &args).unwrap_err();
        assert!(matches!(err, GateError::Disabled("NATIVE_EXEC_DISABLED")));

        // Enable native_exec + cache
        ctx.config.native_exec.enabled = true;
        ctx.config.native_exec.cache_enabled = true;
        ctx.rebuild_workspace_cache();

        let ok = execute_readonly_or_scoped(&ctx, &intent, &args).unwrap();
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
        let err_spoof = execute_readonly_or_scoped(&ctx, &spoof_intent, &args).unwrap_err();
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
        let batch_ok = execute_readonly_or_scoped(&ctx, &batch_intent, &batch_args).unwrap();
        assert_eq!(batch_ok["batch"]["status"], "completed");
        assert_eq!(batch_ok["batch"]["succeeded"], 2);
    }
}
