//! Debug-only cross-process WSS dispatch integration fixture.
//! Connects with Windows DPAPI identity + test CA, handles pairing, signed heartbeat,
//! read-only dispatch (`desktop_enumerate_windows`) with Ed25519 receipt signing,
//! reconnect generation fencing, and `RECEIPT_QUERY` reconciliation.

#[cfg(not(windows))]
fn main() {
    panic!("Windows DPAPI fixture required");
}

#[cfg(windows)]
#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    use aiagent_device_core::{
        identity::{IdentityBinding, IdentityStore},
        journal::LocalJournal,
        pairing_session::{PairingBootstrap, PairingSession},
        session::{DeviceSession, InboundSessionMessage},
        Epoch,
    };
    use aiagent_device_drivers::authority_gate::{
        DriverRuntimeStatus, DriverScopeBinding, LocalJournalFence,
    };
    use aiagent_device_drivers::gateway_dispatch::GatewayDispatchHandler;
    use aiagent_device_drivers::runtime::RealDriverContext;
    use aiagent_device_transport::ServerVerifiedSocket;
    use rustls::{pki_types::CertificateDer, RootCertStore};
    use serde_json::{json, Value};
    use std::{
        io::{self, BufRead, Write},
        path::Path,
        time::{SystemTime, UNIX_EPOCH},
    };

    fn field<'a>(v: &'a Value, k: &str) -> Result<&'a str, &'static str> {
        v.get(k).and_then(Value::as_str).ok_or("INVALID_FIXTURE")
    }

    fn hex_bytes<const N: usize>(s: &str) -> Result<[u8; N], &'static str> {
        if s.len() != N * 2 || !s.bytes().all(|b| b.is_ascii_hexdigit()) {
            return Err("INVALID_HEX");
        }
        let mut result = [0u8; N];
        for (i, b) in result.iter_mut().enumerate() {
            *b = u8::from_str_radix(&s[i * 2..i * 2 + 2], 16).map_err(|_| "INVALID_HEX")?;
        }
        Ok(result)
    }

    fn now_ms() -> u64 {
        u64::try_from(
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("clock")
                .as_millis(),
        )
        .unwrap_or(0)
    }

    let stdin = io::stdin();
    let mut input = stdin.lock();
    let mut line = String::new();
    input.read_line(&mut line)?;
    let cfg: Value = serde_json::from_str(&line)?;

    let root = Path::new(field(&cfg, "root")?);
    aiagent_device_core::security::restrict_path_owner_only(root, true)?;
    let binding = IdentityBinding::current_user(
        field(&cfg, "tenant")?,
        field(&cfg, "owner")?,
        field(&cfg, "identity")?,
        field(&cfg, "device")?,
        field(&cfg, "origin")?,
        0,
    )?;
    let store = IdentityStore::open(root)?;
    let identity = store.create(binding)?;
    let server_pub = hex_bytes::<32>(field(&cfg, "serverVerifyingKeyHex")?)?;

    let mut roots = RootCertStore::empty();
    roots.add(CertificateDer::from(std::fs::read(field(
        &cfg, "certDer",
    )?)?))?;
    let pair_socket =
        ServerVerifiedSocket::connect_with_test_ca(field(&cfg, "pairUrl")?, roots.clone())
            .await
            .map_err(|_| "TLS_PAIR_FAILED")?;
    let bootstrap = PairingBootstrap::new(
        hex_bytes(field(&cfg, "pairingIdHex")?)?,
        hex_bytes(field(&cfg, "nonceHex")?)?,
        field(&cfg, "issuedMs")?.parse()?,
        field(&cfg, "expiresMs")?.parse()?,
        hex_bytes(field(&cfg, "tokenHex")?)?,
    )
    .map_err(|_| "INVALID_BOOTSTRAP")?;
    let pair = PairingSession::attach(pair_socket, identity, bootstrap)
        .await
        .map_err(|_| "PAIR_ATTACH_FAILED")?;
    println!(
        "{}",
        json!({"kind": "CODE", "code": pair.verification_code()})
    );
    io::stdout().flush()?;

    line.clear();
    input.read_line(&mut line)?;
    if line.trim() != "CONTINUE" {
        return Err("FIXTURE_STOPPED".into());
    }
    let identity = pair.finish().await.map_err(|_| "PAIR_FINISH_FAILED")?;

    let scope = DriverScopeBinding {
        device_id: identity.device_id().to_owned(),
        user_id: identity.owner_user_id().to_owned(),
        tenant_id: identity.tenant_id().to_owned(),
        workspace_id: field(&cfg, "workspace")?.to_owned(),
        device_identity_id: identity.device_identity_id().to_owned(),
        os_user: identity.os_user_sid().to_owned(),
        run_id: "pending".to_owned(),
        task_id: field(&cfg, "task")?.to_owned(),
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
    let mut journal = LocalJournal::open(&root.join("dispatch-journal.db"), &core_scope)
        .map_err(|e| format!("JOURNAL_OPEN_FAILED:{e}"))?;
    journal
        .save_control(&aiagent_device_core::ControlRecord {
            stopped: false,
            revoked: false,
            audit: Vec::new(),
        })
        .map_err(|e| format!("JOURNAL_CONTROL_INIT_FAILED:{e}"))?;
    let mut drv_ctx = RealDriverContext::default();
    drv_ctx.config.enabled = true;
    drv_ctx.capture_consent.allow_enumerate = true;
    drv_ctx.win32_targets.allow_process("notepad.exe")?;

    let mut handler = GatewayDispatchHandler::new(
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

    let ws_url = field(&cfg, "url")?.to_owned();
    let conn1 = ServerVerifiedSocket::connect_with_test_ca(&ws_url, roots.clone())
        .await
        .map_err(|_| "TLS_CONN1_FAILED")?;
    let mut session = DeviceSession::connect(conn1, identity)
        .await
        .map_err(|_| "CONNECT1_FAILED")?;
    session.heartbeat().await.map_err(|_| "HEARTBEAT1_FAILED")?;
    handler.update_connection_generation(session.generation());
    println!(
        "{}",
        json!({"kind": "CONNECTED", "generation": session.generation()})
    );
    io::stdout().flush()?;

    // Serve incoming DISPATCH / RECEIPT_QUERY frames on connection 1 with non-blocking periodic heartbeats.
    let mut reconnect_requested = false;
    let mut heartbeat_pending = false;
    loop {
        match tokio::time::timeout(
            std::time::Duration::from_millis(200),
            session.receive_inbound(),
        )
        .await
        {
            Ok(Ok(InboundSessionMessage::Dispatch(env))) => {
                let res = handler.handle_dispatch(session.identity(), &env, now_ms());
                session
                    .send_dispatch_result(&res)
                    .await
                    .map_err(|_| "SEND_DISPATCH_RES_FAILED")?;
                println!(
                    "{}",
                    json!({"kind": "HANDLED_DISPATCH", "status": res["status"]})
                );
                io::stdout().flush()?;
            }
            Ok(Ok(InboundSessionMessage::ReceiptQuery { tool_intent_id })) => {
                let res = handler.handle_receipt_query(&tool_intent_id);
                session
                    .send_receipt_result(&res)
                    .await
                    .map_err(|_| "SEND_RECEIPT_RES_FAILED")?;
            }
            Ok(Ok(InboundSessionMessage::HeartbeatAck { .. })) => {
                heartbeat_pending = false;
            }
            Ok(Err(_)) => break,
            Err(_) => {
                if !heartbeat_pending {
                    if session.send_heartbeat().await.is_err() {
                        break;
                    }
                    heartbeat_pending = true;
                }
            }
        }
        if let Some(limit) = cfg.get("closeAfterDispatches").and_then(Value::as_u64) {
            if limit > 0
                && handler
                    .handle_receipt_query(field(&cfg, "watchIntentId").unwrap_or(""))
                    .get("sent")
                    .and_then(Value::as_bool)
                    == Some(true)
            {
                reconnect_requested =
                    cfg.get("reconnectAfterFirst").and_then(Value::as_bool) == Some(true);
                break;
            }
        }
    }

    if reconnect_requested {
        let binding2 = IdentityBinding::current_user(
            field(&cfg, "tenant")?,
            field(&cfg, "owner")?,
            field(&cfg, "identity")?,
            field(&cfg, "device")?,
            field(&cfg, "origin")?,
            0,
        )?;
        let reloaded = store.load(binding2)?;
        session.close().await;

        let conn2 = ServerVerifiedSocket::connect_with_test_ca(&ws_url, roots)
            .await
            .map_err(|_| "TLS_CONN2_FAILED")?;
        let mut session2 = DeviceSession::connect(conn2, reloaded)
            .await
            .map_err(|_| "CONNECT2_FAILED")?;
        session2
            .heartbeat()
            .await
            .map_err(|_| "HEARTBEAT2_FAILED")?;
        handler.update_connection_generation(session2.generation());
        println!(
            "{}",
            json!({"kind": "RECONNECTED", "generation": session2.generation()})
        );
        io::stdout().flush()?;

        let mut hb2_pending = false;
        for _ in 0..40 {
            match tokio::time::timeout(
                std::time::Duration::from_millis(200),
                session2.receive_inbound(),
            )
            .await
            {
                Ok(Ok(InboundSessionMessage::Dispatch(env))) => {
                    let res = handler.handle_dispatch(session2.identity(), &env, now_ms());
                    session2
                        .send_dispatch_result(&res)
                        .await
                        .map_err(|_| "SEND_DISPATCH2_FAILED")?;
                    println!(
                        "{}",
                        json!({"kind": "HANDLED_DISPATCH_2", "status": res["status"]})
                    );
                    io::stdout().flush()?;
                }
                Ok(Ok(InboundSessionMessage::ReceiptQuery { tool_intent_id })) => {
                    let res = handler.handle_receipt_query(&tool_intent_id);
                    session2
                        .send_receipt_result(&res)
                        .await
                        .map_err(|_| "SEND_RECEIPT2_FAILED")?;
                    println!(
                        "{}",
                        json!({"kind": "HANDLED_RECEIPT_QUERY", "sent": res["sent"]})
                    );
                    io::stdout().flush()?;
                }
                Ok(Ok(InboundSessionMessage::HeartbeatAck { .. })) => {
                    hb2_pending = false;
                }
                Ok(Err(_)) => break,
                Err(_) => {
                    if !hb2_pending {
                        if session2.send_heartbeat().await.is_err() {
                            break;
                        }
                        hb2_pending = true;
                    }
                }
            }
        }
        session2.close().await;
    } else {
        session.close().await;
    }
    Ok(())
}
