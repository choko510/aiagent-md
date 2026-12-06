//! Local real device drivers (Win32, Cua MCP, Chrome Native Messaging, Build/ADB).
//! Separated cleanly from simulator (`aiagent_device_core::mock`). Real drivers are default-off.

pub mod authority_gate;
pub mod chrome_driver;
pub mod cua_driver;
pub mod gateway_dispatch;
pub mod job_object;
pub mod project_adb;
pub mod runtime;
pub mod win32_driver;

/// Explicit opt-in configuration for real device drivers. Defaults to `enabled: false` (fail-closed).
#[derive(Clone, Debug, PartialEq, Eq, Default)]
pub struct RealDriverConfig {
    pub enabled: bool,
    pub production_attested: bool,
}

impl RealDriverConfig {
    pub fn disabled() -> Self {
        Self::default()
    }

    pub fn is_active(&self) -> bool {
        self.enabled
    }
}
