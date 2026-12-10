use aiagent_device_ipc::LifecycleMode;
use serde::{Deserialize, Serialize};

use crate::error::BridgeError;

/// Default-off launch mode for the local device agent.
///
/// `UiOnly` is the safe default and guarantees the UI shell never spawns or connects to local IPC.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AgentLaunchMode {
    /// UI shell runs standalone; local device agent is never spawned and IPC is never connected.
    #[default]
    UiOnly,
    /// UI shell runs alongside a local device service connected via dedicated Named Pipe IPC.
    Unified,
    /// Local device service runs headless without a required UI shell.
    Headless,
}

impl AgentLaunchMode {
    /// Returns `true` only when the local device service is allowed to be spawned.
    pub fn should_spawn_local_agent(self) -> bool {
        !matches!(self, Self::UiOnly)
    }

    /// Returns `true` only when the bridge is allowed to open a local IPC connection.
    pub fn should_connect_ipc(self) -> bool {
        !matches!(self, Self::UiOnly)
    }

    /// Enforces the default-off `UiOnly` invariant before any IPC connection attempt.
    pub fn ensure_ipc_allowed(self) -> Result<(), BridgeError> {
        if self.should_connect_ipc() {
            Ok(())
        } else {
            Err(BridgeError::UiOnlyMode)
        }
    }
}

impl From<AgentLaunchMode> for LifecycleMode {
    fn from(mode: AgentLaunchMode) -> Self {
        match mode {
            AgentLaunchMode::UiOnly => LifecycleMode::UiOnly,
            AgentLaunchMode::Unified => LifecycleMode::Unified,
            AgentLaunchMode::Headless => LifecycleMode::Headless,
        }
    }
}

impl From<LifecycleMode> for AgentLaunchMode {
    fn from(mode: LifecycleMode) -> Self {
        match mode {
            LifecycleMode::UiOnly => AgentLaunchMode::UiOnly,
            LifecycleMode::Unified => AgentLaunchMode::Unified,
            LifecycleMode::Headless => AgentLaunchMode::Headless,
        }
    }
}
