//! Unified real-driver runtime coordinating `authority_gate` with Win32,
//! Cua MCP, Chrome Native Messaging, and Project/Build/ADB drivers.
//! Real drivers remain disabled by default (`RealDriverConfig::disabled()`).

use crate::authority_gate::{
    enforce_and_execute, DriverActionIntent, DriverExecutionOutcome, DriverOperation,
    DriverRuntimeStatus, EffectFencePort, GateError, SignedDriverEnvelope,
};
use crate::chrome_driver::{
    build_native_request, ChromeNativePolicy, ChromeTabBinding, ChromeTypedOp,
};
use crate::cua_driver::{validate_cua_target_and_call, CuaPolicy, CuaTargetWindow, CuaTypedCall};
use crate::win32_driver::{
    capture_window_roi, enumerate_permitted_windows, CaptureConsent, CapturedRoi, RoiRect,
    Win32PermittedTargets, WindowInfo,
};
use crate::RealDriverConfig;
use serde_json::Value;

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
    pub chrome_policy: ChromeNativePolicy,
}

impl Default for RealDriverContext {
    fn default() -> Self {
        Self {
            config: RealDriverConfig::disabled(),
            win32_targets: Win32PermittedTargets::default(),
            capture_consent: CaptureConsent::default(),
            cua_policy: CuaPolicy::default(),
            chrome_policy: ChromeNativePolicy::default(),
        }
    }
}

impl RealDriverContext {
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
}
