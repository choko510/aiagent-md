//! Debug-only cross-platform runner exercising the production `GatewayWssRuntime`,
//! `WssPairingClient`, `DeviceSession`, `GatewayDispatchHandler`, `RealDriverContext`,
//! `LocalJournalFence`, and `aiagent-device-exec` against the real Python `DeviceGatewayServer`.
//!
//! On Windows, uses real DPAPI `DpapiIdentityProvider` (`IdentityStore`).
//! On non-Windows (debug + `integration-fixture` only), uses `FixtureIdentityProvider`.

use aiagent_device_core::journal::LocalJournal;
use aiagent_device_core::pairing_session::PairingBootstrap;
use aiagent_device_core::{ControlRecord, Epoch};
use aiagent_device_drivers::authority_gate::{
    DriverRuntimeStatus, DriverScopeBinding, LocalJournalFence,
};
use aiagent_device_drivers::gateway_dispatch::GatewayDispatchHandler;
use aiagent_device_drivers::project_adb::TrustedProjectRoot;
use aiagent_device_drivers::runtime::RealDriverContext;
#[cfg(not(windows))]
use aiagent_device_drivers::wss_runtime::IdentityProvider;
use aiagent_device_drivers::wss_runtime::{
    next_connection_epoch, GatewayWssRuntime, WssEndpointConfig, WssPairingClient, WssRuntimeEvent,
};
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::Duration;

fn field<'a>(v: &'a Value, k: &str) -> Result<&'a str, &'static str> {
    v.get(k).and_then(Value::as_str).ok_or("INVALID_CONFIG")
}

fn hex_bytes<const N: usize>(s: &str) -> Result<[u8; N], &'static str> {
    if s.len() != N * 2 || !s.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("INVALID_HEX");
    }
    let mut out = [0u8; N];
    for (i, b) in out.iter_mut().enumerate() {
        *b = u8::from_str_radix(&s[i * 2..i * 2 + 2], 16).map_err(|_| "INVALID_HEX")?;
    }
    Ok(out)
}

fn emit(v: Value) {
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{v}");
    let _ = out.flush();
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut line = String::new();
    io::stdin().read_line(&mut line)?;
    let cfg: Value = serde_json::from_str(&line)?;

    let root = Path::new(field(&cfg, "root")?);
    let workspace_root = Path::new(field(&cfg, "workspaceRoot")?);
    let tenant = field(&cfg, "tenant")?.to_owned();
    let owner = field(&cfg, "owner")?.to_owned();
    let identity_id = field(&cfg, "identity")?.to_owned();
    let device_id = field(&cfg, "device")?.to_owned();
    let origin = field(&cfg, "origin")?.to_owned();
    let workspace_id = field(&cfg, "workspace")?.to_owned();
    let task_id = field(&cfg, "task")?.to_owned();
    let server_pub = hex_bytes::<32>(field(&cfg, "serverVerifyingKeyHex")?)?;
    let cert_der = std::fs::read(field(&cfg, "certDer")?)?;

    let mut endpoint = WssEndpointConfig::production(field(&cfg, "url")?.to_owned())?
        .with_pair_url(field(&cfg, "pairUrl")?.to_owned())?;
    endpoint.heartbeat_interval = Duration::from_millis(500);
    endpoint.initial_backoff = Duration::from_millis(150);
    endpoint.max_backoff = Duration::from_secs(2);
    endpoint.test_ca_der = Some(cert_der);

    #[cfg(windows)]
    let (provider, initial_identity) = {
        aiagent_device_core::security::restrict_path_owner_only(root, true)?;
        let prov = Arc::new(aiagent_device_drivers::wss_runtime::DpapiIdentityProvider {
            store_root: root.to_path_buf(),
            tenant_id: tenant.clone(),
            owner_user_id: owner.clone(),
            device_identity_id: identity_id.clone(),
            device_id: device_id.clone(),
            server_origin: origin.clone(),
            revocation_generation: 0,
        });
        let id = prov.create_identity()?;
        (prov, id)
    };

    #[cfg(not(windows))]
    let (provider, initial_identity) = {
        let seed = cfg
            .get("signingSeedHex")
            .and_then(Value::as_str)
            .map(hex_bytes::<32>)
            .transpose()?
            .unwrap_or([0x42; 32]);
        let prov = Arc::new(
            aiagent_device_drivers::wss_runtime::FixtureIdentityProvider {
                os_user_sid: "linux-e2e-user".to_owned(),
                tenant_id: tenant.clone(),
                owner_user_id: owner.clone(),
                device_identity_id: identity_id.clone(),
                device_id: device_id.clone(),
                server_origin: origin.clone(),
                revocation_generation: 0,
                signing_seed: seed,
            },
        );
        let id = prov.load_identity()?;
        (prov, id)
    };

    let bootstrap = PairingBootstrap::new(
        hex_bytes(field(&cfg, "pairingIdHex")?)?,
        hex_bytes(field(&cfg, "nonceHex")?)?,
        field(&cfg, "issuedMs")?.parse()?,
        field(&cfg, "expiresMs")?.parse()?,
        hex_bytes(field(&cfg, "tokenHex")?)?,
    )
    .map_err(|e| format!("INVALID_BOOTSTRAP:{e:?}"))?;

    let pairing_session =
        WssPairingClient::start_pairing(&endpoint, initial_identity, bootstrap).await?;
    emit(json!({"kind": "CODE", "code": pairing_session.verification_code()}));

    line.clear();
    io::stdin().read_line(&mut line)?;
    if line.trim() != "CONTINUE" {
        return Err("PAIRING_ABORTED".into());
    }
    let enrolled = WssPairingClient::complete_pairing(pairing_session).await?;

    let scope = DriverScopeBinding {
        device_id: enrolled.device_id().to_owned(),
        user_id: enrolled.owner_user_id().to_owned(),
        tenant_id: enrolled.tenant_id().to_owned(),
        workspace_id: workspace_id.clone(),
        device_identity_id: enrolled.device_identity_id().to_owned(),
        os_user: enrolled.os_user_sid().to_owned(),
        run_id: "pending".to_owned(),
        task_id,
        attempt_id: "pending".to_owned(),
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
        revocation_generation: Epoch(0),
    };
    let core_scope = scope.to_core_scope();
    let mut journal = LocalJournal::open(&root.join("journal.db"), &core_scope)
        .map_err(|e| format!("JOURNAL_OPEN_FAILED:{e}"))?;
    journal
        .save_control(&ControlRecord {
            stopped: false,
            revoked: false,
            audit: Vec::new(),
        })
        .map_err(|e| format!("JOURNAL_CONTROL_INIT_FAILED:{e}"))?;

    let native_enabled = cfg
        .get("nativeExecEnabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let cache_enabled = cfg
        .get("cacheEnabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);

    let mut drv_ctx = RealDriverContext::default();
    drv_ctx.config.enabled = true;
    drv_ctx.config.native_exec.enabled = native_enabled;
    drv_ctx.config.native_exec.cache_enabled = cache_enabled;
    drv_ctx.build_workspace = Some(TrustedProjectRoot::open_permitted(
        workspace_id,
        workspace_root,
        false,
    )?);
    drv_ctx.rebuild_workspace_cache();

    let handler = GatewayDispatchHandler::new(
        DriverRuntimeStatus {
            real_drivers_enabled: true,
            online: true,
            paused: false,
            stopped: false,
            emergency_stopped: false,
            revoked: false,
            server_verifying_key: server_pub,
            active_scope: scope,
        },
        drv_ctx,
        LocalJournalFence::new(journal),
    );
    if let Some(delay_ms) = cfg.get("testDispatchDelayMs").and_then(Value::as_u64) {
        handler.set_test_exec_delay_ms(delay_ms);
    }
    let control = handler.control_handle();
    let shared_handler = Arc::new(Mutex::new(handler));

    let (stopped_tx, mut stopped_rx) = tokio::sync::oneshot::channel::<String>();
    let stopped_tx = Arc::new(Mutex::new(Some(stopped_tx)));
    let stopped_tx_obs = Arc::clone(&stopped_tx);

    let epoch = next_connection_epoch();
    let wss = GatewayWssRuntime::spawn(
        &tokio::runtime::Handle::current(),
        epoch,
        endpoint,
        provider,
        Arc::clone(&shared_handler),
        control.clone(),
        1,
        move |event| match event {
            WssRuntimeEvent::Connected { generation, .. } => {
                emit(json!({"kind": "CONNECTED", "generation": generation}));
            }
            WssRuntimeEvent::Disconnected { reason, .. } => {
                emit(json!({"kind": "DISCONNECTED", "reason": reason}));
            }
            WssRuntimeEvent::Reconnecting {
                attempt,
                backoff_ms,
                ..
            } => {
                emit(json!({"kind": "RECONNECTING", "attempt": attempt, "backoffMs": backoff_ms}));
            }
            WssRuntimeEvent::CapabilityAcked { revision, .. } => {
                emit(json!({"kind": "CAPABILITY_ACKED", "revision": revision}));
            }
            WssRuntimeEvent::DispatchStarted {
                dispatch_id,
                tool_intent_id,
                ..
            } => {
                emit(json!({
                    "kind": "DISPATCH_STARTED",
                    "dispatchId": dispatch_id,
                    "toolIntentId": tool_intent_id,
                }));
            }
            WssRuntimeEvent::DispatchProcessed { status, .. } => {
                emit(json!({"kind": "DISPATCH_PROCESSED", "status": status}));
            }
            WssRuntimeEvent::RemoteControl { action, .. } => {
                emit(json!({"kind": "REMOTE_CONTROL", "action": action}));
            }
            WssRuntimeEvent::Stopped { reason, .. } => {
                emit(json!({"kind": "STOPPED", "reason": reason}));
                if let Ok(mut slot) = stopped_tx_obs.lock() {
                    if let Some(tx) = slot.take() {
                        let _ = tx.send(reason);
                    }
                }
            }
        },
    );

    // Optional stdin control channel so tests can trigger local Stop / Pause / Capability push / Shutdown.
    let (stdin_tx, mut stdin_rx) = tokio::sync::mpsc::unbounded_channel::<String>();
    std::thread::spawn(move || {
        let stdin = io::stdin();
        for l in stdin.lock().lines() {
            match l {
                Ok(cmd) => {
                    let trimmed = cmd.trim().to_string();
                    if !trimmed.is_empty() && stdin_tx.send(trimmed).is_err() {
                        break;
                    }
                }
                Err(_) => break,
            }
        }
    });

    let mut cap_rev = 10u64;
    loop {
        tokio::select! {
            _ = &mut stopped_rx => {
                break;
            }
            maybe_cmd = stdin_rx.recv() => {
                match maybe_cmd.as_deref() {
                    Some("LOCAL_PAUSE") => {
                        control.set_paused(true);
                        let caps = if let Ok(mut h) = shared_handler.lock() {
                            h.set_paused(true);
                            h.advertised_capabilities()
                        } else {
                            Vec::new()
                        };
                        cap_rev += 1;
                        wss.push_capabilities(cap_rev, caps);
                    }
                    Some("LOCAL_RESUME") => {
                        let caps = if let Ok(mut h) = shared_handler.lock() {
                            h.set_paused(false);
                            h.advertised_capabilities()
                        } else {
                            Vec::new()
                        };
                        cap_rev += 1;
                        wss.push_capabilities(cap_rev, caps);
                    }
                    Some("LOCAL_STOP") => {
                        control.trigger_local_stop();
                        wss.send_control_and_close("STOP");
                    }
                    Some("CLEAR_TEST_DELAY") => {
                        if let Ok(h) = shared_handler.lock() {
                            h.set_test_exec_delay_ms(0);
                        }
                    }
                    Some("LOCAL_REVOKE") => {
                        control.trigger_revoke();
                        wss.send_control_and_close("REVOKE");
                    }
                    Some("SHUTDOWN") | None => {
                        wss.shutdown().await;
                        return Ok(());
                    }
                    _ => {}
                }
            }
        }
    }

    wss.shutdown().await;
    Ok(())
}
