//! Unified real-driver runtime coordinating `authority_gate` with Win32,
//! Cua MCP, Chrome Native Messaging, and Project/Build/ADB drivers.
//! Real drivers remain disabled by default (`RealDriverConfig::disabled()`).

use crate::authority_gate::{
    enforce_and_execute, sign_dispatch_receipt, DriverActionIntent, DriverExecutionOutcome,
    DriverOperation, DriverRuntimeStatus, EffectFencePort, GateError, SignedDispatchReceipt,
    SignedDriverEnvelope,
};
use crate::chrome_driver::{
    build_native_request, ChromeNativeHost, ChromeNativePolicy, ChromeTabBinding, ChromeTypedOp,
};
use crate::cua_driver::{
    validate_cua_target_and_call, CuaMcpSession, CuaPolicy, CuaTargetWindow, CuaTypedCall,
    DEFAULT_CUA_DEADLINE,
};
use crate::project_adb::{
    AdbAdapter, AdbConsent, ApkInstallRequest, BuildOutput, BuildRecipeKind, BuildToolchainPins,
    PinnedBinary, TrustedProjectRoot,
};
use crate::win32_driver::{
    capture_window_roi, enumerate_permitted_windows, CaptureConsent, CapturedRoi, RoiRect,
    Win32PermittedTargets, WindowInfo,
};
use crate::RealDriverConfig;
use aiagent_device_exec::{
    execute_batch_blocking, execute_native_operation, BatchRequest, BatchResponse, CacheScopeKey,
    CancelToken, FileContentProvider, NativeOperation, NativeResult, ScopedWorkspaceCache,
    WorkspacePathFence,
};
use ed25519_dalek::SigningKey;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub enum DriverAvailability {
    Available,
    Unavailable { reason: String },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DriverStatusReport {
    pub win32: DriverAvailability,
    pub cua: DriverAvailability,
    pub chrome: DriverAvailability,
    pub build: DriverAvailability,
    pub adb: DriverAvailability,
    pub native_exec: DriverAvailability,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SignedDispatchResult {
    pub outcome_status: String,
    pub result_json: Value,
    pub signed_receipt: SignedDispatchReceipt,
}

pub struct AdmittedDispatch<'a> {
    pub status: &'a DriverRuntimeStatus,
    pub intent: &'a DriverActionIntent,
    pub grant: &'a SignedDriverEnvelope,
    pub permit: &'a SignedDriverEnvelope,
    pub now_ms: u64,
}

pub struct RealDriverContext {
    pub config: RealDriverConfig,
    pub win32_targets: Win32PermittedTargets,
    pub capture_consent: CaptureConsent,
    pub cua_policy: CuaPolicy,
    pub cua_binary: Option<PinnedBinary>,
    pub chrome_policy: ChromeNativePolicy,
    pub chrome_binary: Option<PinnedBinary>,
    pub build_workspace: Option<TrustedProjectRoot>,
    pub build_pins: BuildToolchainPins,
    pub adb_adapter: Option<AdbAdapter>,
    pub adb_consent: AdbConsent,
    pub workspace_cache: Arc<ScopedWorkspaceCache>,
    pub cancel_token: CancelToken,
}

impl Default for RealDriverContext {
    fn default() -> Self {
        let config = RealDriverConfig::disabled();
        let cache = ScopedWorkspaceCache::new(
            config.native_exec.cache_enabled,
            config.native_exec.max_cache_bytes,
        );
        Self {
            config,
            win32_targets: Win32PermittedTargets::default(),
            capture_consent: CaptureConsent::default(),
            cua_policy: CuaPolicy::default(),
            cua_binary: None,
            chrome_policy: ChromeNativePolicy::default(),
            chrome_binary: None,
            build_workspace: None,
            build_pins: BuildToolchainPins::default(),
            adb_adapter: None,
            adb_consent: AdbConsent::default(),
            workspace_cache: cache,
            cancel_token: CancelToken::new(),
        }
    }
}

impl RealDriverContext {
    pub fn availability_report(&self) -> DriverStatusReport {
        if !self.config.is_active() {
            let disabled = || DriverAvailability::Unavailable {
                reason: "REAL_DRIVERS_DISABLED".to_owned(),
            };
            return DriverStatusReport {
                win32: disabled(),
                cua: disabled(),
                chrome: disabled(),
                build: disabled(),
                adb: disabled(),
                native_exec: disabled(),
            };
        }
        let win32 = if cfg!(windows) {
            DriverAvailability::Available
        } else {
            DriverAvailability::Unavailable {
                reason: "WIN32_DRIVER_UNSUPPORTED_PLATFORM".to_owned(),
            }
        };
        let cua = match &self.cua_binary {
            Some(pin) => match pin.verify() {
                Ok(_) => DriverAvailability::Available,
                Err(e) => DriverAvailability::Unavailable {
                    reason: e.to_string(),
                },
            },
            None => DriverAvailability::Unavailable {
                reason: "CUA_BINARY_UNCONFIGURED".to_owned(),
            },
        };
        let chrome = match &self.chrome_binary {
            Some(pin) => match pin.verify() {
                Ok(_) => DriverAvailability::Available,
                Err(e) => DriverAvailability::Unavailable {
                    reason: e.to_string(),
                },
            },
            None => DriverAvailability::Unavailable {
                reason: "CHROME_HOST_UNCONFIGURED".to_owned(),
            },
        };
        let build = match &self.build_workspace {
            Some(ws) if ws.trusted_for_build => DriverAvailability::Available,
            Some(_) => DriverAvailability::Unavailable {
                reason: "WORKSPACE_NOT_TRUSTED_FOR_BUILD".to_owned(),
            },
            None => DriverAvailability::Unavailable {
                reason: "BUILD_WORKSPACE_UNCONFIGURED".to_owned(),
            },
        };
        let adb = match &self.adb_adapter {
            Some(adb) => match adb.adb_pin.verify() {
                Ok(_) => DriverAvailability::Available,
                Err(e) => DriverAvailability::Unavailable {
                    reason: e.to_string(),
                },
            },
            None => DriverAvailability::Unavailable {
                reason: "ADB_BINARY_UNCONFIGURED".to_owned(),
            },
        };
        let native_exec = if !self.config.native_exec.enabled {
            DriverAvailability::Unavailable {
                reason: "NATIVE_EXEC_DISABLED".to_owned(),
            }
        } else if self.build_workspace.is_none() {
            DriverAvailability::Unavailable {
                reason: "WORKSPACE_UNCONFIGURED".to_owned(),
            }
        } else {
            DriverAvailability::Available
        };
        DriverStatusReport {
            win32,
            cua,
            chrome,
            build,
            adb,
            native_exec,
        }
    }

    /// Immediately cancels in-flight native operations/batches and purges all cached workspace entries.
    /// Must be invoked on Local Stop, Emergency Stop, or Revoke.
    pub fn trigger_local_stop(&self) {
        self.cancel_token.cancel();
        self.workspace_cache.invalidate_all();
    }

    /// Purges all cached workspace entries owned by `(tenant_id, owner_user_id)`.
    pub fn invalidate_owner_cache(&self, tenant_id: &str, owner_user_id: &str) {
        self.workspace_cache
            .invalidate_owner(tenant_id, owner_user_id);
    }

    /// Resets the cancellation token after a stop has been explicitly cleared.
    pub fn reset_cancel_token(&mut self) {
        self.cancel_token = CancelToken::new();
    }

    /// Rebuilds the scoped workspace cache using the current `self.config.native_exec` cache settings.
    pub fn rebuild_workspace_cache(&mut self) {
        self.workspace_cache = ScopedWorkspaceCache::new(
            self.config.native_exec.cache_enabled,
            self.config.native_exec.max_cache_bytes,
        );
    }

    /// Executes a single typed read-only native workspace operation through `AuthorityGate`.
    pub fn execute_native_readonly<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        workspace_id: &str,
        operation: &NativeOperation,
    ) -> Result<DriverExecutionOutcome<NativeResult>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if !self.config.native_exec.enabled {
            return Err(GateError::Disabled("NATIVE_EXEC_DISABLED"));
        }
        verify_native_op_matches(dispatch.intent.operation, operation)?;
        let ws = self
            .build_workspace
            .as_ref()
            .ok_or_else(|| GateError::DriverFailed("WORKSPACE_UNCONFIGURED".to_owned()))?;
        if ws.workspace_id != workspace_id || dispatch.intent.scope.workspace_id != workspace_id {
            return Err(GateError::ScopeMismatch("WORKSPACE_ID_MISMATCH"));
        }
        let path_fence = WorkspacePathFence::new(&ws.root_path)
            .map_err(|e| GateError::DriverFailed(e.to_string()))?;
        let scope_key = CacheScopeKey {
            device_id: dispatch.intent.scope.device_id.clone(),
            owner_user_id: dispatch.intent.scope.user_id.clone(),
            tenant_id: dispatch.intent.scope.tenant_id.clone(),
            workspace_id: ws.workspace_id.clone(),
            workspace_root_identity: path_fence.root().to_string_lossy().into_owned(),
            policy_generation: dispatch.intent.scope.policy_revision.0,
        };
        let provider = self
            .workspace_cache
            .provider_for(scope_key, path_fence.clone());
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                execute_native_operation(
                    &self.config.native_exec,
                    &path_fence,
                    &provider,
                    operation,
                    Some(&self.cancel_token),
                )
                .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    /// Executes a bounded parallel batch of typed read-only native operations through `AuthorityGate`.
    pub fn execute_native_batch<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        workspace_id: &str,
        request: &BatchRequest,
    ) -> Result<DriverExecutionOutcome<BatchResponse>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if !self.config.native_exec.enabled {
            return Err(GateError::Disabled("NATIVE_EXEC_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::NativeBatchReadonly {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        let ws = self
            .build_workspace
            .as_ref()
            .ok_or_else(|| GateError::DriverFailed("WORKSPACE_UNCONFIGURED".to_owned()))?;
        if ws.workspace_id != workspace_id || dispatch.intent.scope.workspace_id != workspace_id {
            return Err(GateError::ScopeMismatch("WORKSPACE_ID_MISMATCH"));
        }
        let path_fence = Arc::new(
            WorkspacePathFence::new(&ws.root_path)
                .map_err(|e| GateError::DriverFailed(e.to_string()))?,
        );
        let scope_key = CacheScopeKey {
            device_id: dispatch.intent.scope.device_id.clone(),
            owner_user_id: dispatch.intent.scope.user_id.clone(),
            tenant_id: dispatch.intent.scope.tenant_id.clone(),
            workspace_id: ws.workspace_id.clone(),
            workspace_root_identity: path_fence.root().to_string_lossy().into_owned(),
            policy_generation: dispatch.intent.scope.policy_revision.0,
        };
        let provider: Arc<dyn FileContentProvider> = Arc::new(
            self.workspace_cache
                .provider_for(scope_key, (*path_fence).clone()),
        );
        let stopped_or_revoked = dispatch.status.stopped
            || dispatch.status.emergency_stopped
            || dispatch.status.revoked
            || dispatch.status.paused;
        let cancel_clone = self.cancel_token.clone();
        let auth = Arc::new(move |_item: &aiagent_device_exec::BatchItem| {
            if stopped_or_revoked || cancel_clone.is_cancelled() {
                return Err("LOCAL_STOP_OR_REVOKED".to_owned());
            }
            Ok(())
        });
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                execute_batch_blocking(
                    Arc::new(self.config.native_exec.clone()),
                    Arc::clone(&path_fence),
                    Arc::clone(&provider),
                    request.clone(),
                    Some(self.cancel_token.clone()),
                    Arc::clone(&auth),
                )
                .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn enumerate_windows<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
    ) -> Result<DriverExecutionOutcome<Vec<WindowInfo>>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::DesktopEnumerateWindows {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                enumerate_permitted_windows(&self.win32_targets, &self.capture_consent)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn capture_roi<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        roi: RoiRect,
    ) -> Result<DriverExecutionOutcome<CapturedRoi>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::DesktopCaptureRoi {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        let target_gen = dispatch
            .intent
            .window_binding
            .as_ref()
            .map(|w| w.window_generation.clone())
            .ok_or(GateError::WindowMismatch("WINDOW_BINDING_REQUIRED"))?;
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                capture_window_roi(&target_gen, roi, &self.win32_targets, &self.capture_consent)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn validate_cua_action<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        target: &CuaTargetWindow,
        call: &CuaTypedCall,
    ) -> Result<DriverExecutionOutcome<()>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                validate_cua_target_and_call(&self.cua_policy, target, call)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn run_cua_action<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        target: &CuaTargetWindow,
        call: &CuaTypedCall,
    ) -> Result<DriverExecutionOutcome<Value>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        let pin = self.cua_binary.as_ref().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: CUA_BINARY_UNCONFIGURED".into())
        })?;
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                validate_cua_target_and_call(&self.cua_policy, target, call)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))?;
                let mut session = CuaMcpSession::spawn_pinned(pin, &["mcp"], DEFAULT_CUA_DEADLINE)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))?;
                session
                    .execute_typed(&self.cua_policy, target, call)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn prepare_chrome_action<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        binding: &ChromeTabBinding,
        op: &ChromeTypedOp,
    ) -> Result<DriverExecutionOutcome<Value>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                build_native_request(&self.chrome_policy, binding, op)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn run_chrome_action<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        binding: &ChromeTabBinding,
        op: &ChromeTypedOp,
        timeout: Duration,
    ) -> Result<DriverExecutionOutcome<Value>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        let pin = self.chrome_binary.clone().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: CHROME_HOST_UNCONFIGURED".into())
        })?;
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                let host = ChromeNativeHost::new(pin);
                host.invoke_typed(&self.chrome_policy, binding, op, timeout)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn run_build_recipe<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        workspace_id: &str,
        recipe: BuildRecipeKind,
        timeout: Duration,
    ) -> Result<DriverExecutionOutcome<BuildOutput>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::BuildRecipe {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        let root = self.build_workspace.as_ref().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: BUILD_WORKSPACE_UNCONFIGURED".into())
        })?;
        if root.workspace_id != workspace_id {
            return Err(GateError::ScopeMismatch("BUILD_WORKSPACE_ID_MISMATCH"));
        }
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                crate::project_adb::run_fixed_build_recipe(root, &self.build_pins, recipe, timeout)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn run_adb_list<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        cwd: &Path,
        timeout: Duration,
    ) -> Result<DriverExecutionOutcome<Vec<String>>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::AndroidList {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        let adb = self.adb_adapter.as_ref().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: ADB_BINARY_UNCONFIGURED".into())
        })?;
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                adb.list_permitted_devices(&self.adb_consent, cwd, timeout)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn run_adb_install<E: EffectFencePort>(
        &self,
        fence: &mut E,
        dispatch: &AdmittedDispatch<'_>,
        req: &ApkInstallRequest<'_>,
    ) -> Result<DriverExecutionOutcome<BuildOutput>, GateError> {
        if !self.config.is_active() || !dispatch.status.real_drivers_enabled {
            return Err(GateError::Disabled("REAL_DRIVERS_DISABLED"));
        }
        if dispatch.intent.operation != DriverOperation::AndroidInstall {
            return Err(GateError::Invalid("OPERATION_MISMATCH"));
        }
        let root = self.build_workspace.as_ref().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: BUILD_WORKSPACE_UNCONFIGURED".into())
        })?;
        let adb = self.adb_adapter.as_ref().ok_or_else(|| {
            GateError::DriverFailed("DRIVER_UNAVAILABLE: ADB_BINARY_UNCONFIGURED".into())
        })?;
        enforce_and_execute(
            dispatch.status,
            fence,
            dispatch.intent,
            dispatch.grant,
            dispatch.permit,
            dispatch.now_ms,
            |_| {
                adb.install_verified_apk(&self.adb_consent, root, req)
                    .map_err(|e| GateError::DriverFailed(e.to_string()))
            },
        )
    }

    pub fn sign_outcome(
        signing_key: &SigningKey,
        dispatch_id: &str,
        intent: &DriverActionIntent,
        outcome: &DriverExecutionOutcome<Value>,
        receipt_id: &str,
    ) -> Result<SignedDispatchResult, GateError> {
        let (status_str, result_json) = match outcome {
            DriverExecutionOutcome::Completed(val) => ("COMPLETED", val.clone()),
            DriverExecutionOutcome::AlreadyCompletedLocal => {
                ("COMPLETED", json!({"replayed": true}))
            }
        };
        let encoded = serde_json::to_vec(&result_json)
            .map_err(|_| GateError::Invalid("RESULT_SERIALIZE_FAILED"))?;
        let signed_receipt = sign_dispatch_receipt(
            signing_key,
            dispatch_id,
            intent,
            status_str,
            receipt_id,
            &encoded,
        )?;
        Ok(SignedDispatchResult {
            outcome_status: status_str.to_owned(),
            result_json,
            signed_receipt,
        })
    }
}

pub(crate) fn verify_native_op_matches(
    driver_op: DriverOperation,
    native_op: &NativeOperation,
) -> Result<(), GateError> {
    let ok = matches!(
        (driver_op, native_op),
        (
            DriverOperation::NativeReadFile,
            NativeOperation::ReadFile(_)
        ) | (
            DriverOperation::NativeReadFileRange,
            NativeOperation::ReadFileRange(_)
        ) | (
            DriverOperation::NativeSearchText,
            NativeOperation::SearchText(_)
        ) | (
            DriverOperation::NativeFindFiles,
            NativeOperation::FindFiles(_)
        ) | (
            DriverOperation::NativeListDirectory,
            NativeOperation::ListDirectory(_)
        ) | (
            DriverOperation::NativeFileMetadata,
            NativeOperation::FileMetadata(_)
        ) | (
            DriverOperation::NativeCountLines,
            NativeOperation::CountLines(_)
        ) | (
            DriverOperation::NativeDiskUsage,
            NativeOperation::DiskUsage(_)
        ) | (
            DriverOperation::NativeSortLines,
            NativeOperation::SortLines(_)
        ) | (
            DriverOperation::NativeUniqueLines,
            NativeOperation::UniqueLines(_)
        ) | (
            DriverOperation::NativeCompareFiles,
            NativeOperation::CompareFiles(_)
        )
    );
    if ok {
        Ok(())
    } else {
        Err(GateError::Invalid("NATIVE_OPERATION_MISMATCH"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::authority_gate::{
        verify_dispatch_receipt, DriverAuthorityPayload, DriverScopeBinding, InMemoryJournalFence,
    };
    use aiagent_device_core::protocol::Epoch;
    use tempfile::tempdir;

    #[test]
    fn reports_per_driver_unavailable_and_binds_signed_receipts() {
        let mut ctx = RealDriverContext::default();
        let disabled_report = ctx.availability_report();
        assert!(matches!(
            disabled_report.win32,
            DriverAvailability::Unavailable { .. }
        ));
        assert!(matches!(
            disabled_report.cua,
            DriverAvailability::Unavailable { .. }
        ));
        assert!(matches!(
            disabled_report.adb,
            DriverAvailability::Unavailable { .. }
        ));

        ctx.config.enabled = true;
        let enabled_report = ctx.availability_report();
        if cfg!(windows) {
            assert_eq!(enabled_report.win32, DriverAvailability::Available);
        }
        assert_eq!(
            enabled_report.cua,
            DriverAvailability::Unavailable {
                reason: "CUA_BINARY_UNCONFIGURED".to_owned()
            }
        );
        assert_eq!(
            enabled_report.chrome,
            DriverAvailability::Unavailable {
                reason: "CHROME_HOST_UNCONFIGURED".to_owned()
            }
        );
        assert_eq!(
            enabled_report.build,
            DriverAvailability::Unavailable {
                reason: "BUILD_WORKSPACE_UNCONFIGURED".to_owned()
            }
        );
        assert_eq!(
            enabled_report.adb,
            DriverAvailability::Unavailable {
                reason: "ADB_BINARY_UNCONFIGURED".to_owned()
            }
        );

        let dir = tempdir().unwrap();
        let untrusted =
            TrustedProjectRoot::open_permitted("ws-1".into(), dir.path(), false).unwrap();
        ctx.build_workspace = Some(untrusted);
        assert_eq!(
            ctx.availability_report().build,
            DriverAvailability::Unavailable {
                reason: "WORKSPACE_NOT_TRUSTED_FOR_BUILD".to_owned()
            }
        );

        let server_key = SigningKey::from_bytes(&[11u8; 32]);
        let device_key = SigningKey::from_bytes(&[22u8; 32]);
        let scope = DriverScopeBinding {
            device_id: "dev-1".into(),
            user_id: "user-1".into(),
            tenant_id: "tenant-1".into(),
            workspace_id: "ws-1".into(),
            device_identity_id: "ident-1".into(),
            os_user: "sid-1".into(),
            run_id: "run-1".into(),
            task_id: "task-1".into(),
            attempt_id: "att-1".into(),
            device_claim_epoch: Epoch(1),
            lease_epoch: Epoch(1),
            goal_revision: Epoch(1),
            restore_incarnation: Epoch(0),
            connection_generation: Epoch(1),
            policy_revision: Epoch(1),
            revocation_generation: Epoch(0),
        };
        let intent = DriverActionIntent::new(
            "intent-rt-1".into(),
            scope.clone(),
            None,
            DriverOperation::BuildRecipe,
            br#"{"workspaceId":"ws-1","recipe":"cargo_check"}"#.to_vec(),
        );
        let grant_payload = DriverAuthorityPayload {
            kind: "CLOUD_GRANT".into(),
            device_id: scope.device_id.clone(),
            user_id: scope.user_id.clone(),
            tenant_id: scope.tenant_id.clone(),
            workspace_id: scope.workspace_id.clone(),
            run_id: scope.run_id.clone(),
            attempt_id: scope.attempt_id.clone(),
            tool_intent_id: intent.tool_intent_id.clone(),
            operation: DriverOperation::BuildRecipe,
            window_identity: String::new(),
            window_generation: String::new(),
            args_digest: intent.args_digest.clone(),
            device_claim_epoch: scope.device_claim_epoch,
            lease_epoch: scope.lease_epoch,
            goal_revision: scope.goal_revision,
            restore_incarnation: scope.restore_incarnation,
            connection_generation: scope.connection_generation,
            policy_revision: scope.policy_revision,
            revocation_generation: scope.revocation_generation,
            issued_at_ms: Epoch(1_000),
            expires_at_ms: Epoch(61_000),
            grant_nonce: "a".repeat(64),
            permit_nonce: None,
        };
        let permit_payload = DriverAuthorityPayload {
            kind: "START_PERMIT".into(),
            expires_at_ms: Epoch(11_000),
            permit_nonce: Some("b".repeat(64)),
            ..grant_payload.clone()
        };
        let status = DriverRuntimeStatus {
            real_drivers_enabled: true,
            online: true,
            paused: false,
            stopped: false,
            emergency_stopped: false,
            revoked: false,
            server_verifying_key: server_key.verifying_key().to_bytes(),
            active_scope: scope,
        };
        let dispatch = AdmittedDispatch {
            status: &status,
            intent: &intent,
            grant: &SignedDriverEnvelope::sign_for_tests(&server_key, &grant_payload).unwrap(),
            permit: &SignedDriverEnvelope::sign_for_tests(&server_key, &permit_payload).unwrap(),
            now_ms: 2_000,
        };
        let mut fence = InMemoryJournalFence::default();
        // Mismatched workspace fails closed before touching build pins.
        let ws_err = ctx
            .run_build_recipe(
                &mut fence,
                &dispatch,
                "ws-other",
                BuildRecipeKind::CargoCheck,
                Duration::from_secs(1),
            )
            .unwrap_err();
        assert!(matches!(ws_err, GateError::ScopeMismatch(_)));

        let signed = RealDriverContext::sign_outcome(
            &device_key,
            "disp-rt-1",
            &intent,
            &DriverExecutionOutcome::Completed(json!({"windows": []})),
            "devrec-rt-1",
        )
        .unwrap();
        let verified = verify_dispatch_receipt(
            device_key.verifying_key().to_bytes(),
            &signed.signed_receipt,
        )
        .unwrap();
        assert_eq!(verified.dispatch_id, "disp-rt-1");
        assert_eq!(verified.tool_intent_id, "intent-rt-1");
    }

    #[test]
    fn native_exec_default_off_admitted_execution_local_stop_and_op_spoof_rejection() {
        use aiagent_device_exec::{BatchItem, BatchStatus, ReadFileRequest};

        let dir = tempdir().unwrap();
        std::fs::write(dir.path().join("hello.txt"), "alpha\nbeta\n").unwrap();

        let mut ctx = RealDriverContext::default();
        ctx.config.enabled = true;
        ctx.build_workspace = Some(
            TrustedProjectRoot::open_permitted("ws-native".into(), dir.path(), false).unwrap(),
        );

        // Default-OFF: native_exec is unavailable even when real drivers are enabled
        assert_eq!(
            ctx.availability_report().native_exec,
            DriverAvailability::Unavailable {
                reason: "NATIVE_EXEC_DISABLED".to_owned()
            }
        );

        let server_key = SigningKey::from_bytes(&[44u8; 32]);
        let scope = DriverScopeBinding {
            device_id: "dev-n1".into(),
            user_id: "user-n1".into(),
            tenant_id: "tenant-n1".into(),
            workspace_id: "ws-native".into(),
            device_identity_id: "ident-n1".into(),
            os_user: "sid-n1".into(),
            run_id: "run-n1".into(),
            task_id: "task-n1".into(),
            attempt_id: "att-n1".into(),
            device_claim_epoch: Epoch(1),
            lease_epoch: Epoch(1),
            goal_revision: Epoch(1),
            restore_incarnation: Epoch(0),
            connection_generation: Epoch(1),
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

        let mk_dispatch = |intent_id: &str, op: DriverOperation, nonce: &str| {
            let intent = DriverActionIntent::new(
                intent_id.into(),
                scope.clone(),
                None,
                op,
                br#"{"workspaceId":"ws-native"}"#.to_vec(),
            );
            let grant_pl = DriverAuthorityPayload {
                kind: "CLOUD_GRANT".into(),
                device_id: scope.device_id.clone(),
                user_id: scope.user_id.clone(),
                tenant_id: scope.tenant_id.clone(),
                workspace_id: scope.workspace_id.clone(),
                run_id: scope.run_id.clone(),
                attempt_id: scope.attempt_id.clone(),
                tool_intent_id: intent.tool_intent_id.clone(),
                operation: op,
                window_identity: String::new(),
                window_generation: String::new(),
                args_digest: intent.args_digest.clone(),
                device_claim_epoch: scope.device_claim_epoch,
                lease_epoch: scope.lease_epoch,
                goal_revision: scope.goal_revision,
                restore_incarnation: scope.restore_incarnation,
                connection_generation: scope.connection_generation,
                policy_revision: scope.policy_revision,
                revocation_generation: scope.revocation_generation,
                issued_at_ms: Epoch(1_000),
                expires_at_ms: Epoch(61_000),
                grant_nonce: nonce.repeat(64),
                permit_nonce: None,
            };
            let permit_pl = DriverAuthorityPayload {
                kind: "START_PERMIT".into(),
                expires_at_ms: Epoch(11_000),
                permit_nonce: Some(format!("{}{}", nonce, "e".repeat(63))),
                ..grant_pl.clone()
            };
            let grant = SignedDriverEnvelope::sign_for_tests(&server_key, &grant_pl).unwrap();
            let permit = SignedDriverEnvelope::sign_for_tests(&server_key, &permit_pl).unwrap();
            (intent, grant, permit)
        };

        let read_op = NativeOperation::ReadFile(ReadFileRequest {
            path: "hello.txt".into(),
            max_bytes: None,
            encoding: None,
        });

        let mut fence = InMemoryJournalFence::default();
        let (intent0, grant0, permit0) =
            mk_dispatch("intent-n0", DriverOperation::NativeReadFile, "1");
        let err_disabled = ctx
            .execute_native_readonly(
                &mut fence,
                &AdmittedDispatch {
                    status: &status,
                    intent: &intent0,
                    grant: &grant0,
                    permit: &permit0,
                    now_ms: 2_000,
                },
                "ws-native",
                &read_op,
            )
            .unwrap_err();
        assert!(matches!(
            err_disabled,
            GateError::Disabled("NATIVE_EXEC_DISABLED")
        ));

        // Enable native_exec + cache
        ctx.config.native_exec.enabled = true;
        ctx.config.native_exec.cache_enabled = true;
        ctx.rebuild_workspace_cache();
        assert_eq!(
            ctx.availability_report().native_exec,
            DriverAvailability::Available
        );

        // Operation mismatch (grant for FileMetadata, payload for ReadFile) -> rejected!
        let (intent_spoof, grant_spoof, permit_spoof) =
            mk_dispatch("intent-spoof", DriverOperation::NativeFileMetadata, "2");
        let err_spoof = ctx
            .execute_native_readonly(
                &mut fence,
                &AdmittedDispatch {
                    status: &status,
                    intent: &intent_spoof,
                    grant: &grant_spoof,
                    permit: &permit_spoof,
                    now_ms: 2_000,
                },
                "ws-native",
                &read_op,
            )
            .unwrap_err();
        assert!(matches!(
            err_spoof,
            GateError::Invalid("NATIVE_OPERATION_MISMATCH")
        ));

        // Valid admitted ReadFile executes and populates scoped cache
        let (intent1, grant1, permit1) =
            mk_dispatch("intent-n1", DriverOperation::NativeReadFile, "3");
        let out = ctx
            .execute_native_readonly(
                &mut fence,
                &AdmittedDispatch {
                    status: &status,
                    intent: &intent1,
                    grant: &grant1,
                    permit: &permit1,
                    now_ms: 2_000,
                },
                "ws-native",
                &read_op,
            )
            .unwrap();
        match out {
            DriverExecutionOutcome::Completed(NativeResult::ReadFile(r)) => {
                assert_eq!(r.content, "alpha\nbeta\n");
            }
            other => panic!("unexpected outcome: {other:?}"),
        }
        assert!(ctx.workspace_cache.stats().entries >= 1);

        // Batch execution through AuthorityGate
        let batch_req = BatchRequest {
            items: vec![BatchItem {
                id: "b1".into(),
                operation: read_op.clone(),
                after: vec![],
                timeout_ms: None,
                target_lock_key: None,
            }],
            max_concurrency: Some(2),
            fail_fast: false,
        };
        let (intent_b, grant_b, permit_b) =
            mk_dispatch("intent-nb1", DriverOperation::NativeBatchReadonly, "4");
        let batch_out = ctx
            .execute_native_batch(
                &mut fence,
                &AdmittedDispatch {
                    status: &status,
                    intent: &intent_b,
                    grant: &grant_b,
                    permit: &permit_b,
                    now_ms: 2_000,
                },
                "ws-native",
                &batch_req,
            )
            .unwrap();
        match batch_out {
            DriverExecutionOutcome::Completed(resp) => {
                assert_eq!(resp.status, BatchStatus::Completed);
                assert_eq!(resp.succeeded, 1);
            }
            other => panic!("unexpected batch outcome: {other:?}"),
        }

        // Local Stop cancels token AND invalidates cache immediately
        ctx.trigger_local_stop();
        assert!(ctx.cancel_token.is_cancelled());
        assert_eq!(ctx.workspace_cache.stats().entries, 0);

        let (intent2, grant2, permit2) =
            mk_dispatch("intent-n2", DriverOperation::NativeReadFile, "5");
        let stopped_err = ctx
            .execute_native_readonly(
                &mut fence,
                &AdmittedDispatch {
                    status: &status,
                    intent: &intent2,
                    grant: &grant2,
                    permit: &permit2,
                    now_ms: 2_000,
                },
                "ws-native",
                &read_op,
            )
            .unwrap_err();
        assert!(matches!(stopped_err, GateError::DriverFailed(_)));
    }
}
