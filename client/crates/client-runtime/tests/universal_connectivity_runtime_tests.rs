//! R5 & R7 integration tests for `client-runtime`:
//! - Multi-server profile registry (`SaveServerProfile`, `ListServerProfiles`,
//!   `SwitchServerProfile`, `DeleteServerProfile`) with stream teardown & credential isolation
//! - Condvar-backed SSE reconnect (no 25ms busy polling)
//! - `RuntimeEvent::SseReconnectExhausted` emission on backoff exhaustion
//! - `NotifyNetworkChanged` / `NotifyForegroundResume` immediate Condvar wakeup & backoff reset

#[cfg(feature = "allow-loopback-http")]
use client_runtime::{ArtifactPolicy, ObservePolicy, RuntimeWorker};
use client_runtime::{
    RuntimeCommand, RuntimeCredentials, RuntimeEvent, RuntimeExecutor, RuntimeScope,
    RuntimeScopeEnvelope, ServerProfile,
};
#[cfg(feature = "allow-loopback-http")]
use client_transport::SseReconnectPolicy;
use client_transport::{
    MemorySecretStore, SECRET_KEY_BEARER_TOKEN, SecretStore, scoped_secret_key,
};
#[cfg(feature = "allow-loopback-http")]
use std::io::{Read, Write};
#[cfg(feature = "allow-loopback-http")]
use std::net::TcpListener;
use std::sync::Arc;
#[cfg(feature = "allow-loopback-http")]
use std::sync::atomic::{AtomicUsize, Ordering};
#[cfg(feature = "allow-loopback-http")]
use std::thread;
#[cfg(feature = "allow-loopback-http")]
use std::time::{Duration, Instant};

#[cfg(feature = "allow-loopback-http")]
fn read_http_head(stream: &mut std::net::TcpStream) -> String {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 512];
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => break,
            Ok(n) => {
                buf.extend_from_slice(&chunk[..n]);
                if buf.windows(4).any(|w| w == b"\r\n\r\n") {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    String::from_utf8_lossy(&buf).into_owned()
}

#[test]
fn multi_server_profile_switch_tears_down_streams_and_isolates_credentials() {
    let store = Arc::new(MemorySecretStore::new());
    let mut exec = RuntimeExecutor::new().with_secret_store(store.clone());

    let env1 = RuntimeScopeEnvelope::new(1, 0).with_scope(RuntimeScope {
        account_id: Some("acct-a".to_string()),
        ..RuntimeScope::default()
    });
    exec.set_active_envelope(env1.clone());

    let p_a = ServerProfile::new("prof-a", "Alpha", "https://alpha.example.com").unwrap();
    let p_b = ServerProfile::new("prof-b", "Beta", "https://beta.example.com").unwrap();

    let mut events = Vec::new();
    exec.execute_command(
        RuntimeCommand::SaveServerProfile {
            envelope: env1.clone(),
            profile: p_a.clone(),
        },
        &mut |ev| events.push(ev),
    );
    exec.execute_command(
        RuntimeCommand::SaveServerProfile {
            envelope: env1.clone(),
            profile: p_b.clone(),
        },
        &mut |ev| events.push(ev),
    );

    // Switch to Profile A with token A
    let gen_before = exec.cancellation_generation();
    exec.execute_command(
        RuntimeCommand::SwitchServerProfile {
            envelope: env1.clone(),
            profile_id: "prof-a".to_string(),
            credentials: RuntimeCredentials::bearer("aiag_alpha_secret"),
        },
        &mut |ev| events.push(ev),
    );
    assert!(exec.cancellation_generation() > gen_before);
    assert_eq!(exec.active_profile_id(), Some("prof-a"));

    // Switch to Profile B with token B (must tear down previous streams and preserve Profile A's stored secret)
    let env2 = RuntimeScopeEnvelope::new(2, 0).with_scope(RuntimeScope {
        account_id: Some("acct-b".to_string()),
        ..RuntimeScope::default()
    });
    let gen_before_b = exec.cancellation_generation();
    exec.execute_command(
        RuntimeCommand::SwitchServerProfile {
            envelope: env2.clone(),
            profile_id: "prof-b".to_string(),
            credentials: RuntimeCredentials::bearer("aiag_beta_secret"),
        },
        &mut |ev| events.push(ev),
    );
    assert!(exec.cancellation_generation() > gen_before_b);
    assert_eq!(exec.active_profile_id(), Some("prof-b"));

    let key_a = scoped_secret_key("prof-a", SECRET_KEY_BEARER_TOKEN).unwrap();
    let key_b = scoped_secret_key("prof-b", SECRET_KEY_BEARER_TOKEN).unwrap();
    assert_eq!(
        store.get(&key_a).unwrap().unwrap().expose(),
        "aiag_alpha_secret"
    );
    assert_eq!(
        store.get(&key_b).unwrap().unwrap().expose(),
        "aiag_beta_secret"
    );

    // Switch back to Profile A without passing credentials -> restores Profile A's credentials from SecretStore!
    let env3 = RuntimeScopeEnvelope::new(3, 0).with_scope(RuntimeScope {
        account_id: Some("acct-a".to_string()),
        ..RuntimeScope::default()
    });
    exec.execute_command(
        RuntimeCommand::SwitchServerProfile {
            envelope: env3.clone(),
            profile_id: "prof-a".to_string(),
            credentials: RuntimeCredentials::none(),
        },
        &mut |ev| events.push(ev),
    );
    assert!(exec.client().unwrap().has_credentials());
    assert_eq!(exec.active_profile_id(), Some("prof-a"));

    // Delete Profile B -> only Profile B's credentials are removed
    exec.execute_command(
        RuntimeCommand::DeleteServerProfile {
            envelope: env3.clone(),
            profile_id: "prof-b".to_string(),
        },
        &mut |ev| events.push(ev),
    );
    assert!(store.get(&key_b).unwrap().is_none());
    assert_eq!(
        store.get(&key_a).unwrap().unwrap().expose(),
        "aiag_alpha_secret"
    );

    // ListServerProfiles returns only Profile A
    events.clear();
    exec.execute_command(
        RuntimeCommand::ListServerProfiles {
            envelope: env3.clone(),
        },
        &mut |ev| events.push(ev),
    );
    assert!(matches!(
        events.as_slice(),
        [RuntimeEvent::ServerProfilesListed { profiles, active_profile_id, .. }]
            if profiles.len() == 1
                && profiles[0].profile_id == "prof-a"
                && active_profile_id.as_deref() == Some("prof-a")
    ));
}

#[cfg(feature = "allow-loopback-http")]
#[test]
fn sse_worker_emits_reconnect_exhausted_when_attempts_run_out() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let server_url = format!("http://127.0.0.1:{}", addr.port());
    let hits = Arc::new(AtomicUsize::new(0));
    let hits_srv = Arc::clone(&hits);

    let srv = thread::spawn(move || {
        // Respond 503 for 3 attempts (initial + 2 retries)
        for _ in 0..3 {
            let (mut stream, _) = listener.accept().unwrap();
            let _ = read_http_head(&mut stream);
            hits_srv.fetch_add(1, Ordering::SeqCst);
            let resp = "HTTP/1.1 503 Service Unavailable\r\nContent-Length: 11\r\nConnection: close\r\n\r\nunavailable";
            let _ = stream.write_all(resp.as_bytes());
        }
    });

    let policy = SseReconnectPolicy {
        base_delay_ms: 10,
        max_delay_ms: 20,
        max_attempts: 2,
        heartbeat_timeout_ms: 5_000,
        jitter_ratio_pct: 0,
    };
    let worker = RuntimeWorker::spawn_with_options(
        ArtifactPolicy::default(),
        ObservePolicy::default(),
        policy,
        None,
        None,
    );

    let env = RuntimeScopeEnvelope::new(1, 0);
    let profile = ServerProfile::new("local-exhaust", "Local", &server_url).unwrap();
    worker.send(RuntimeCommand::UpdateActiveEnvelope {
        envelope: env.clone(),
    });
    worker.send(RuntimeCommand::SaveServerProfile {
        envelope: env.clone(),
        profile,
    });
    worker.send(RuntimeCommand::SwitchServerProfile {
        envelope: env.clone(),
        profile_id: "local-exhaust".to_string(),
        credentials: RuntimeCredentials::none(),
    });
    worker.send(RuntimeCommand::OpenChannelSse {
        envelope: env.clone(),
        channel_id: "chan-exhaust".to_string(),
        thread_id: None,
        last_event_id: None,
    });

    let deadline = Instant::now() + Duration::from_secs(5);
    let mut saw_exhausted = false;
    while Instant::now() < deadline {
        for ev in worker.try_recv_events() {
            if let RuntimeEvent::SseReconnectExhausted {
                channel_id,
                attempts,
                ..
            } = ev
            {
                assert_eq!(channel_id, "chan-exhaust");
                assert_eq!(attempts, 2);
                saw_exhausted = true;
            }
        }
        if saw_exhausted {
            break;
        }
        thread::sleep(Duration::from_millis(15));
    }

    assert!(saw_exhausted, "expected SseReconnectExhausted event");
    assert_eq!(hits.load(Ordering::SeqCst), 3);
    drop(worker);
    srv.join().unwrap();
}

#[cfg(feature = "allow-loopback-http")]
#[test]
fn notify_network_changed_wakes_condvar_backoff_immediately() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let server_url = format!("http://127.0.0.1:{}", addr.port());

    let srv = thread::spawn(move || {
        // Attempt 1: return 503 so worker enters a long 15s Condvar backoff sleep.
        let (mut s1, _) = listener.accept().unwrap();
        let _ = read_http_head(&mut s1);
        let _ = s1.write_all(
            b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 4\r\nConnection: close\r\n\r\ndown",
        );
        drop(s1);

        // Attempt 2: after NotifyNetworkChanged wakes the Condvar immediately, serve SSE event.
        let (mut s2, _) = listener.accept().unwrap();
        let _ = read_http_head(&mut s2);
        let sse = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\nid: evt-recovered\nevent: run.state\ndata: {\"runId\":\"r-rec\",\"state\":\"running\"}\n\n";
        let _ = s2.write_all(sse.as_bytes());
    });

    let policy = SseReconnectPolicy {
        base_delay_ms: 15_000,
        max_delay_ms: 30_000,
        max_attempts: 4,
        heartbeat_timeout_ms: 5_000,
        jitter_ratio_pct: 0,
    };
    let worker = RuntimeWorker::spawn_with_options(
        ArtifactPolicy::default(),
        ObservePolicy::default(),
        policy,
        None,
        None,
    );

    let env = RuntimeScopeEnvelope::new(1, 0);
    let profile = ServerProfile::new("local-wake", "Local", &server_url).unwrap();
    worker.send(RuntimeCommand::UpdateActiveEnvelope {
        envelope: env.clone(),
    });
    worker.send(RuntimeCommand::SaveServerProfile {
        envelope: env.clone(),
        profile,
    });
    worker.send(RuntimeCommand::SwitchServerProfile {
        envelope: env.clone(),
        profile_id: "local-wake".to_string(),
        credentials: RuntimeCredentials::none(),
    });
    worker.send(RuntimeCommand::OpenChannelSse {
        envelope: env.clone(),
        channel_id: "chan-wake".to_string(),
        thread_id: None,
        last_event_id: None,
    });

    // Wait until the 503 status arrives (worker is now blocked inside 15s Condvar wait).
    let deadline_503 = Instant::now() + Duration::from_secs(3);
    let mut saw_503 = false;
    while Instant::now() < deadline_503 {
        for ev in worker.try_recv_events() {
            if matches!(
                ev,
                RuntimeEvent::SseStatus {
                    status_code: 503,
                    ..
                }
            ) {
                saw_503 = true;
            }
        }
        if saw_503 {
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    assert!(saw_503, "expected initial 503 status");

    // Fire NotifyNetworkChanged and assert reconnect happens in < 2s (NOT 15s!).
    let wake_start = Instant::now();
    worker.send(RuntimeCommand::NotifyNetworkChanged {
        envelope: env.clone(),
    });

    let deadline_ev = Instant::now() + Duration::from_secs(2);
    let mut saw_sse_event = false;
    while Instant::now() < deadline_ev {
        for ev in worker.try_recv_events() {
            if matches!(ev, RuntimeEvent::SseEvent { .. }) {
                saw_sse_event = true;
            }
        }
        if saw_sse_event {
            break;
        }
        thread::sleep(Duration::from_millis(10));
    }
    assert!(
        saw_sse_event,
        "expected immediate SSE recovery after NotifyNetworkChanged (elapsed: {:?})",
        wake_start.elapsed()
    );
    assert!(
        wake_start.elapsed() < Duration::from_secs(2),
        "Condvar wakeup took too long: {:?}",
        wake_start.elapsed()
    );

    worker.send(RuntimeCommand::CloseChannelSse);
    drop(worker);
    srv.join().unwrap();
}
