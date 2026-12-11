use std::fmt;

use aiagent_device_ipc::{
    IpcCommand, LifecycleMode, LocalPolicyConfig, NativeExecConfig, ReconcileAction, RedactedString,
};
use serde::{Deserialize, Serialize};

use crate::error::BridgeError;
use crate::lifecycle::AgentLaunchMode;

/// Sealed capability token proving the caller is the trusted native UI shell.
///
/// # Security Invariants
/// - Private `_sealed` field prevents struct-literal construction outside this module.
/// - Intentionally does **not** implement `Deserialize`, `Serialize`, `Default`, `Clone`, or `Copy`.
/// - Cannot be forged or deserialized from JSON, extensions, UI customizations, or LLM outputs.
pub struct TrustedShellToken {
    shell_instance_id: u64,
    _sealed: (),
}

impl TrustedShellToken {
    /// Returns the opaque UI shell instance ID bound to this token.
    pub fn shell_instance_id(&self) -> u64 {
        self.shell_instance_id
    }
}

impl fmt::Debug for TrustedShellToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("TrustedShellToken([SEALED])")
    }
}

/// Authority owned exclusively by the trusted UI shell entrypoint to mint `TrustedShellToken`s.
#[derive(Debug)]
pub struct TrustedShellAuthority {
    shell_instance_id: u64,
}

impl TrustedShellAuthority {
    /// Instantiates the trusted shell authority during native UI shell bootstrap.
    /// Must never be exposed to extensions, customization scripts, or LLM tool handlers.
    pub fn new_for_ui_shell(shell_instance_id: u64) -> Self {
        Self { shell_instance_id }
    }

    /// Mints a sealed, non-cloneable, non-deserializable `TrustedShellToken`.
    pub fn mint_token(&self) -> TrustedShellToken {
        TrustedShellToken {
            shell_instance_id: self.shell_instance_id,
            _sealed: (),
        }
    }
}

/// Privileged commands that strictly require a `&TrustedShellToken` to dispatch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PrivilegedCommand {
    ConfigureConnection {
        gateway_url: String,
        tls_pin_sha256: Option<String>,
        auto_reconnect: bool,
    },
    StartPairing {
        gateway_url: String,
        account_scope: String,
    },
    StartPairingScoped {
        gateway_url: String,
        account_scope: String,
        bootstrap_token: Option<String>,
        tenant_id: Option<String>,
        owner_user_id: Option<String>,
        server_origin: Option<String>,
    },
    CompletePairing {
        pairing_id: String,
        confirmation_code: RedactedString,
    },
    ConnectGateway,
    DisconnectGateway {
        reason: Option<String>,
    },
    ConfigureLocalPolicy(LocalPolicyConfig),
    ConfigureNativeExec(NativeExecConfig),
    Pause {
        reason: Option<String>,
    },
    Resume,
    EmergencyStop {
        reason: String,
    },
    Unpair {
        reason: Option<String>,
    },
    Revoke {
        reason: String,
    },
    ReconcileUnknown {
        op_id: String,
        action: ReconcileAction,
    },
    ConfigureLifecycle {
        mode: AgentLaunchMode,
        autostart_on_login: bool,
    },
    ConfigureLifecycleExtended {
        mode: AgentLaunchMode,
        autostart_on_login: bool,
        persist_in_background_on_ui_close: bool,
        tray_enabled: bool,
    },
    UiClosing {
        ui_instance_id: String,
        keep_in_tray: bool,
    },
    ShutdownService {
        reason: String,
    },
    SwitchAccountScope {
        account_scope: String,
    },
}

impl PrivilegedCommand {
    pub fn into_ipc_command(self) -> IpcCommand {
        match self {
            Self::ConfigureConnection {
                gateway_url,
                tls_pin_sha256,
                auto_reconnect,
            } => IpcCommand::ConfigureConnection {
                gateway_url,
                tls_pin_sha256,
                auto_reconnect,
            },
            Self::StartPairing {
                gateway_url,
                account_scope,
            } => IpcCommand::StartPairing {
                gateway_url,
                account_scope,
                bootstrap_token: None,
                tenant_id: None,
                owner_user_id: None,
                server_origin: None,
            },
            Self::StartPairingScoped {
                gateway_url,
                account_scope,
                bootstrap_token,
                tenant_id,
                owner_user_id,
                server_origin,
            } => IpcCommand::StartPairing {
                gateway_url,
                account_scope,
                bootstrap_token,
                tenant_id,
                owner_user_id,
                server_origin,
            },
            Self::CompletePairing {
                pairing_id,
                confirmation_code,
            } => IpcCommand::CompletePairing {
                pairing_id,
                confirmation_code,
            },
            Self::ConnectGateway => IpcCommand::ConnectGateway,
            Self::DisconnectGateway { reason } => IpcCommand::DisconnectGateway { reason },
            Self::ConfigureLocalPolicy(cfg) => IpcCommand::ConfigureLocalPolicy(cfg),
            Self::ConfigureNativeExec(cfg) => IpcCommand::ConfigureNativeExec(cfg),
            Self::Pause { reason } => IpcCommand::Pause { reason },
            Self::Resume => IpcCommand::Resume,
            Self::EmergencyStop { reason } => IpcCommand::EmergencyStop { reason },
            Self::Unpair { reason } => IpcCommand::Unpair { reason },
            Self::Revoke { reason } => IpcCommand::Revoke { reason },
            Self::ReconcileUnknown { op_id, action } => {
                IpcCommand::ReconcileUnknown { op_id, action }
            }
            Self::ConfigureLifecycle {
                mode,
                autostart_on_login,
            } => IpcCommand::ConfigureLifecycle {
                mode: LifecycleMode::from(mode),
                autostart_on_login,
                persist_in_background_on_ui_close: false,
                tray_enabled: false,
            },
            Self::ConfigureLifecycleExtended {
                mode,
                autostart_on_login,
                persist_in_background_on_ui_close,
                tray_enabled,
            } => IpcCommand::ConfigureLifecycle {
                mode: LifecycleMode::from(mode),
                autostart_on_login,
                persist_in_background_on_ui_close,
                tray_enabled,
            },
            Self::UiClosing {
                ui_instance_id,
                keep_in_tray,
            } => IpcCommand::UiClosing {
                ui_instance_id,
                keep_in_tray,
            },
            Self::ShutdownService { reason } => IpcCommand::ShutdownService { reason },
            Self::SwitchAccountScope { account_scope } => {
                IpcCommand::SwitchAccountScope { account_scope }
            }
        }
    }
}

/// Read-only query surface permitted for untrusted/extension/customization callers.
/// Cannot represent any privileged command or forge a `TrustedShellToken`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "query", rename_all = "snake_case", deny_unknown_fields)]
pub enum UntrustedReadOnlyQuery {
    GetCachedSnapshot,
    GetLaunchMode,
}

/// Parses an untrusted JSON message (e.g., from an extension, customization, or LLM output).
/// Always rejects any privileged command or forged token field with `BridgeError::UntrustedCallerAttempt`.
pub fn parse_untrusted_query(json_payload: &str) -> Result<UntrustedReadOnlyQuery, BridgeError> {
    let raw: serde_json::Value =
        serde_json::from_str(json_payload).map_err(|err| BridgeError::UntrustedCallerAttempt {
            action: format!("rejected malformed untrusted payload: {err}"),
        })?;
    let Some(obj) = raw.as_object() else {
        return Err(BridgeError::UntrustedCallerAttempt {
            action: "untrusted payload must be a JSON object".to_string(),
        });
    };
    if obj.len() != 1 || !obj.contains_key("query") {
        return Err(BridgeError::UntrustedCallerAttempt {
            action: "untrusted payload contains forbidden or extra fields".to_string(),
        });
    }
    serde_json::from_value::<UntrustedReadOnlyQuery>(raw).map_err(|err| {
        BridgeError::UntrustedCallerAttempt {
            action: format!("rejected untrusted payload: {err}"),
        }
    })
}
