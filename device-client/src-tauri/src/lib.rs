//! Thin legacy Tauri desktop adapter delegating all device authority, policy,
//! pairing, WSS supervision, and SQLite journal ownership to `aiagent-device-service`.

use aiagent_device_core::{CloudPairingConfig, Epoch, Fence, LocalAdapters};
use aiagent_device_drivers::authority_gate::DriverScopeBinding;
use aiagent_device_drivers::gateway_dispatch::{DispatchIdentity, GatewayControlHandle};
use aiagent_device_drivers::wss_runtime::{IdentityProvider, WssEndpointConfig};
use aiagent_device_service::{
    default_journal_path, DeviceService, DeviceSnapshot, LocalPolicyInput, NativeExecConfigInput,
    PairingChallengeDto, PairingStartRequest, SessionBootstrapDto,
};
use std::path::Path;
use std::sync::Arc;
use tauri::Manager;

pub use aiagent_device_service::{PersistedEnrollment, SharedGatewayHandler};

/// Managed desktop application state wrapping `aiagent_device_service::DeviceService`.
pub struct AppState {
    service: DeviceService,
}

impl AppState {
    fn open_default() -> Self {
        let service = match default_journal_path() {
            Ok(path) => DeviceService::open_fail_closed_fallback(&path),
            Err(_) => DeviceService::open_fail_closed_fallback(Path::new("")),
        };
        Self { service }
    }

    pub fn open_in(journal_path: &Path) -> Self {
        Self {
            service: DeviceService::open_fail_closed_fallback(journal_path),
        }
    }

    pub fn service(&self) -> &DeviceService {
        &self.service
    }

    pub fn attach_gateway_runtime(
        &self,
        server_endpoint: String,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
    ) -> Result<SharedGatewayHandler, String> {
        self.service
            .attach_gateway_runtime(
                server_endpoint,
                server_verifying_key,
                active_scope,
                real_drivers_enabled,
            )
            .map_err(|e| e.code)
    }

    pub fn start_wss_connection_with_provider<P: IdentityProvider + 'static>(
        &self,
        endpoint: WssEndpointConfig,
        server_verifying_key: [u8; 32],
        active_scope: DriverScopeBinding,
        real_drivers_enabled: bool,
        identity_provider: Arc<P>,
    ) -> Result<u64, String> {
        self.service
            .start_wss_connection_with_provider(
                endpoint,
                server_verifying_key,
                active_scope,
                real_drivers_enabled,
                identity_provider,
            )
            .map_err(|e| e.code)
    }

    pub fn connect_enrolled_dpapi(&self, enr: &PersistedEnrollment) -> Result<u64, String> {
        self.service
            .connect_enrolled_dpapi(enr)
            .map_err(|e| e.code)
    }

    pub fn try_autostart_enrolled_wss(&self) {
        self.service.try_autostart_enrolled_wss();
    }

    pub fn shutdown_wss_runtime(&self) {
        self.service.shutdown_wss_runtime();
    }

    pub fn dispatch_gateway_envelope<I: DispatchIdentity>(
        &self,
        identity: &I,
        envelope_json: &str,
        now_ms: u64,
    ) -> Result<String, String> {
        self.service
            .dispatch_gateway_envelope(identity, envelope_json, now_ms)
            .map_err(|e| e.code)
    }

    pub fn query_gateway_receipt(&self, tool_intent_id: &str) -> Result<String, String> {
        self.service
            .query_gateway_receipt(tool_intent_id)
            .map_err(|e| e.code)
    }

    pub fn live_control_handle(&self) -> Option<GatewayControlHandle> {
        self.service.live_control_handle()
    }
}

#[tauri::command]
fn init_ui_session(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
) -> Result<SessionBootstrapDto, String> {
    state
        .service
        .claim_ipc_session(window.label())
        .map_err(|e| e.code)
}

#[tauri::command]
fn snapshot(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.snapshot().map_err(|e| e.code)
}

#[tauri::command]
fn pause_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.pause_local().map_err(|e| e.code)
}

#[tauri::command]
fn resume_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.resume_local().map_err(|e| e.code)
}

#[tauri::command]
fn stop_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.stop_local().map_err(|e| e.code)
}

#[tauri::command]
fn revoke_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.revoke_local().map_err(|e| e.code)
}

#[tauri::command]
fn confirm_unknown_intent(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    intent_id: String,
    confirmed_applied: bool,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .confirm_unknown_intent(&intent_id, confirmed_applied)
        .map_err(|e| e.code)
}

#[tauri::command]
fn recover_legacy_stop(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    _confirmation: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    Err("OWNER_AUTHENTICATED_RECOVERY_UNAVAILABLE".into())
}

#[tauri::command]
fn pair_cloud(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
    client_cert_present: bool,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    let cfg = CloudPairingConfig {
        endpoint,
        ca_pin_sha256,
        client_cert_present,
        tls_handshake_verified: false,
    };
    let fence = Fence {
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        restore_incarnation: Epoch(1),
        connection_generation: Epoch(1),
        goal_revision: Epoch(1),
        policy_revision: Epoch(1),
    };
    state
        .service
        .with_core(|c| {
            c.pair_cloud(cfg, fence, LocalAdapters::default())?;
            Ok::<_, aiagent_device_service::ServiceError>(c.snapshot())
        })
        .map_err(|e| e.code)?
        .map_err(|e| e.code)
}

#[tauri::command]
fn perform_local_action(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .with_core(|c| {
            c.perform_pending_local_action()?;
            Ok::<_, aiagent_device_service::ServiceError>(c.snapshot())
        })
        .map_err(|e| e.code)?
        .map_err(|e| e.code)
}

#[tauri::command]
fn configure_connection(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    endpoint: String,
    ca_pin_sha256: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .configure_connection(endpoint, ca_pin_sha256)
        .map_err(|e| e.code)
}

#[tauri::command]
fn configure_local_policy(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    allowed_desktop_apps: Vec<String>,
    allowed_browser_origins: Vec<String>,
    allow_mock_build: bool,
    allow_mock_android: bool,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .configure_local_policy(LocalPolicyInput {
            allowed_desktop_apps,
            allowed_browser_origins,
            allow_mock_build,
            allow_mock_android,
        })
        .map_err(|e| e.code)
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
fn configure_native_exec(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    enabled: bool,
    workspace_id: Option<String>,
    workspace_root: Option<String>,
    cache_enabled: bool,
    max_cache_bytes: Option<usize>,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .configure_native_exec(NativeExecConfigInput {
            enabled,
            workspace_id,
            workspace_root,
            cache_enabled,
            max_cache_bytes,
        })
        .map_err(|e| e.code)
}

#[tauri::command]
fn disconnect_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.disconnect_local().map_err(|e| e.code)
}

#[tauri::command]
fn unpair_local(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.unpair_local().map_err(|e| e.code)
}

#[tauri::command]
#[allow(clippy::too_many_arguments)]
async fn start_device_pairing(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
    pair_url: String,
    connect_url: String,
    tenant_id: String,
    owner_user_id: String,
    device_identity_id: String,
    device_id: String,
    workspace_id: String,
    task_id: String,
    server_verifying_key_hex: String,
    pairing_id_hex: String,
    nonce_hex: String,
    issued_ms: u64,
    expires_ms: u64,
    token_hex: String,
    real_drivers_enabled: bool,
) -> Result<PairingChallengeDto, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .start_device_pairing(PairingStartRequest {
            pair_url,
            connect_url,
            tenant_id,
            owner_user_id,
            device_identity_id,
            device_id,
            workspace_id,
            task_id,
            server_verifying_key_hex,
            pairing_id_hex,
            nonce_hex,
            issued_ms,
            expires_ms,
            token_hex,
            real_drivers_enabled,
        })
        .await
        .map_err(|e| e.code)
}

#[tauri::command]
async fn complete_device_pairing(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state
        .service
        .complete_device_pairing()
        .await
        .map_err(|e| e.code)
}

#[tauri::command]
fn connect_gateway(
    window: tauri::WebviewWindow,
    state: tauri::State<'_, AppState>,
    ipc_token: String,
) -> Result<DeviceSnapshot, String> {
    state
        .service
        .authorize_ipc(window.label(), &ipc_token)
        .map_err(|e| e.code)?;
    state.service.connect_gateway().map_err(|e| e.code)
}

pub fn run() {
    let app = tauri::Builder::default()
        .manage(AppState::open_default())
        .setup(|app| {
            app.state::<AppState>().try_autostart_enrolled_wss();
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            init_ui_session,
            snapshot,
            pause_local,
            resume_local,
            stop_local,
            revoke_local,
            confirm_unknown_intent,
            recover_legacy_stop,
            configure_connection,
            configure_local_policy,
            configure_native_exec,
            disconnect_local,
            unpair_local,
            pair_cloud,
            perform_local_action,
            start_device_pairing,
            complete_device_pairing,
            connect_gateway
        ])
        .build(tauri::generate_context!())
        .expect("failed to build desktop UI");

    app.run(|app_handle, event| {
        if matches!(
            event,
            tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit
        ) {
            app_handle.state::<AppState>().shutdown_wss_runtime();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct TempDir(PathBuf);
    impl TempDir {
        fn new() -> Self {
            static COUNTER: AtomicU64 = AtomicU64::new(0);
            let id = COUNTER.fetch_add(1, Ordering::Relaxed);
            let dir = std::env::temp_dir().join(format!(
                "aiagent-device-tauri-adapter-test-{}-{id}",
                std::process::id()
            ));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
        fn path(&self) -> &Path {
            &self.0
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn ui_config_and_html_start_hardened_and_fail_closed() {
        let conf = include_str!("../tauri.conf.json");
        assert!(conf.contains("\"withGlobalTauri\": false"));
        let html = include_str!("../../app/ui/index.html");
        assert!(html.contains("<button id=\"stop\" class=\"danger\" disabled>"));
        assert!(html.contains("<button id=\"revoke\" class=\"secondary\" disabled>"));
        let js = include_str!("../../app/ui/app.js");
        assert!(js.contains("__TAURI_INTERNALS__"));
    }

    #[test]
    fn legacy_tauri_adapter_delegates_to_device_service() {
        let dir = TempDir::new();
        let app = AppState::open_in(&dir.path().join("journal.db"));
        let boot = app.service().claim_ipc_session("main").unwrap();
        assert_eq!(boot.ipc_token.len(), 64);
        assert_eq!(boot.snapshot.connection, "UNPAIRED_OFFLINE");
        assert!(boot.snapshot.persisted);
        let snap = app
            .service()
            .configure_connection("wss://gateway.example/ws".into(), "b".repeat(64))
            .unwrap();
        assert_eq!(snap.server_endpoint, "wss://gateway.example/ws");
        assert_eq!(snap.ca_pin_sha256.as_deref(), Some("b".repeat(64).as_str()));
    }
}
