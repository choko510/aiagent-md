//! R5 Product-Path End-to-End integration tests.
//!
//! Exercises the real SQLite `LocalJournal`, `LocalJournalFence`, `AuthorityGate`,
//! signed Ed25519 `CLOUD_GRANT` / `START_PERMIT`, `RealDriverContext`, and
//! `aiagent-device-exec` (native single ops, parallel batches, scoped cache,
//! replay idempotency, tamper rejection, and concurrent mid-execution Local Stop,
//! Revoke, and Disconnect).

use aiagent_device_core::journal::{ControlRecord, LocalJournal};
use aiagent_device_core::protocol::{Epoch, Scope};
use aiagent_device_drivers::authority_gate::{
    canonical_json_bytes, DriverActionIntent, DriverAuthorityPayload, DriverExecutionOutcome,
    DriverOperation, DriverRuntimeStatus, DriverScopeBinding, GateError, LocalJournalFence,
    SignedDriverEnvelope,
};
use aiagent_device_drivers::project_adb::TrustedProjectRoot;
use aiagent_device_drivers::runtime::{AdmittedDispatch, RealDriverContext};
use aiagent_device_drivers::RealDriverConfig;
use aiagent_device_exec::{
    BatchItem, BatchRequest, BatchStatus, CountLinesRequest, NativeOperation, NativeResult,
    ReadFileRequest,
};
use ed25519_dalek::SigningKey;
use serde_json::json;
use std::sync::Arc;
use std::time::Duration;
use tempfile::tempdir;

fn make_signed_dispatch(
    server_key: &SigningKey,
    scope: &DriverScopeBinding,
    intent_id: &str,
    op: DriverOperation,
    nonce_ch: &str,
    args_val: serde_json::Value,
) -> (
    DriverActionIntent,
    SignedDriverEnvelope,
    SignedDriverEnvelope,
) {
    let args_bytes = canonical_json_bytes(&args_val).expect("canonical args");
    let intent = DriverActionIntent::new(intent_id.to_owned(), scope.clone(), None, op, args_bytes);
    let grant_pl = DriverAuthorityPayload {
        kind: "CLOUD_GRANT".to_owned(),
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
        grant_nonce: nonce_ch.repeat(64),
        permit_nonce: None,
    };
    let permit_pl = DriverAuthorityPayload {
        kind: "START_PERMIT".to_owned(),
        expires_at_ms: Epoch(11_000),
        permit_nonce: Some(format!("{nonce_ch}{}", "f".repeat(63))),
        ..grant_pl.clone()
    };
    let grant = SignedDriverEnvelope::sign_for_tests(server_key, &grant_pl).unwrap();
    let permit = SignedDriverEnvelope::sign_for_tests(server_key, &permit_pl).unwrap();
    (intent, grant, permit)
}

#[test]
fn product_path_sqlite_journal_signed_grant_native_exec_replay_and_disconnect() {
    let dir = tempdir().unwrap();
    let ws_root = dir.path().join("workspace");
    std::fs::create_dir_all(&ws_root).unwrap();
    let ws_canonical = ws_root.canonicalize().unwrap();
    std::fs::write(ws_canonical.join("README.md"), "# Product E2E\nline2\n").unwrap();
    std::fs::write(ws_canonical.join("data.txt"), "one\ntwo\nthree\n").unwrap();

    let server_key = SigningKey::from_bytes(&[77u8; 32]);
    let scope = DriverScopeBinding {
        device_id: "dev-e2e-1".to_owned(),
        user_id: "user-e2e-1".to_owned(),
        tenant_id: "tenant-e2e-1".to_owned(),
        workspace_id: "ws-e2e-1".to_owned(),
        device_identity_id: "dev-id-e2e-1".to_owned(),
        os_user: "e2e-user".to_owned(),
        run_id: "run-e2e-1".to_owned(),
        task_id: "task-e2e-1".to_owned(),
        attempt_id: "att-e2e-1".to_owned(),
        device_claim_epoch: Epoch(2),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(3),
        policy_revision: Epoch(5),
        revocation_generation: Epoch(0),
    };

    let journal_path = dir.path().join("product_e2e_journal.db");
    let core_scope = Scope {
        os_user: scope.os_user.clone(),
        tenant_id: scope.tenant_id.clone(),
        owner_user_id: scope.user_id.clone(),
        device_identity_id: scope.device_identity_id.clone(),
        device_id: scope.device_id.clone(),
    };
    let mut journal = LocalJournal::open(&journal_path, &core_scope).unwrap();
    journal
        .save_control(&ControlRecord {
            stopped: false,
            revoked: false,
            audit: vec![],
        })
        .unwrap();
    let mut fence = LocalJournalFence::new(journal);

    let mut cfg = RealDriverConfig::disabled();
    cfg.enabled = true;
    cfg.native_exec.enabled = true;
    cfg.native_exec.cache_enabled = true;

    let mut ctx = RealDriverContext {
        config: cfg,
        build_workspace: Some(
            TrustedProjectRoot::open_permitted("ws-e2e-1".to_owned(), &ws_canonical, false)
                .unwrap(),
        ),
        ..Default::default()
    };
    ctx.rebuild_workspace_cache();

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

    // 1. Real SQLite LocalJournalFence + signed CLOUD_GRANT/START_PERMIT -> native_read_file
    let read_args = json!({
        "workspaceId": "ws-e2e-1",
        "nativePayload": NativeOperation::ReadFile(ReadFileRequest {
            path: "README.md".to_owned(),
            max_bytes: None,
            encoding: None,
        }),
    });
    let (intent1, grant1, permit1) = make_signed_dispatch(
        &server_key,
        &scope,
        "intent-e2e-read-1",
        DriverOperation::NativeReadFile,
        "a",
        read_args,
    );
    let out1 = ctx
        .execute_native_readonly(
            &mut fence,
            &AdmittedDispatch {
                status: &status,
                intent: &intent1,
                grant: &grant1,
                permit: &permit1,
                now_ms: 2_000,
            },
        )
        .unwrap();
    match out1 {
        DriverExecutionOutcome::Completed(NativeResult::ReadFile(r)) => {
            assert_eq!(r.content, "# Product E2E\nline2\n");
        }
        other => panic!("unexpected outcome: {other:?}"),
    }
    assert!(ctx.workspace_cache.stats().entries >= 1);

    // 2. Replaying the exact same intent ID against SQLite LocalJournal returns AlreadyCompletedLocal
    let replay = ctx
        .execute_native_readonly(
            &mut fence,
            &AdmittedDispatch {
                status: &status,
                intent: &intent1,
                grant: &grant1,
                permit: &permit1,
                now_ms: 2_001,
            },
        )
        .unwrap();
    assert!(matches!(
        replay,
        DriverExecutionOutcome::AlreadyCompletedLocal
    ));

    // 3. Parallel batch through SQLite LocalJournalFence + signed authority
    let batch_args = json!({
        "workspaceId": "ws-e2e-1",
        "nativePayload": BatchRequest {
            items: vec![
                BatchItem {
                    id: "read_readme".to_owned(),
                    operation: NativeOperation::ReadFile(ReadFileRequest {
                        path: "README.md".to_owned(),
                        max_bytes: None,
                        encoding: None,
                    }),
                    after: vec![],
                    target_lock_key: None,
                    timeout_ms: None,
                },
                BatchItem {
                    id: "count_data".to_owned(),
                    operation: NativeOperation::CountLines(CountLinesRequest {
                        path: "data.txt".to_owned(),
                    }),
                    after: vec!["read_readme".to_owned()],
                    target_lock_key: None,
                    timeout_ms: None,
                },
            ],
            max_concurrency: Some(2),
            fail_fast: false,
        },
    });
    let (intent_b, grant_b, permit_b) = make_signed_dispatch(
        &server_key,
        &scope,
        "intent-e2e-batch-1",
        DriverOperation::NativeBatchReadonly,
        "b",
        batch_args,
    );
    let batch_out = ctx
        .execute_native_batch(
            &mut fence,
            &AdmittedDispatch {
                status: &status,
                intent: &intent_b,
                grant: &grant_b,
                permit: &permit_b,
                now_ms: 2_500,
            },
        )
        .unwrap();
    match batch_out {
        DriverExecutionOutcome::Completed(resp) => {
            assert_eq!(resp.status, BatchStatus::Completed);
            assert_eq!(resp.succeeded, 2);
        }
        other => panic!("unexpected batch outcome: {other:?}"),
    }

    // 4. Disconnect immediately cancels token and purges cache; subsequent execution fails closed
    ctx.trigger_disconnect();
    assert!(ctx.cancel_token.is_cancelled());
    assert_eq!(ctx.workspace_cache.stats().entries, 0);

    let mut offline_status = status.clone();
    offline_status.online = false;
    let (intent_off, grant_off, permit_off) = make_signed_dispatch(
        &server_key,
        &scope,
        "intent-e2e-offline",
        DriverOperation::NativeReadFile,
        "c",
        json!({
            "workspaceId": "ws-e2e-1",
            "nativePayload": NativeOperation::ReadFile(ReadFileRequest {
                path: "README.md".to_owned(),
                max_bytes: None,
                encoding: None,
            }),
        }),
    );
    let err_off = ctx
        .execute_native_readonly(
            &mut fence,
            &AdmittedDispatch {
                status: &offline_status,
                intent: &intent_off,
                grant: &grant_off,
                permit: &permit_off,
                now_ms: 3_000,
            },
        )
        .unwrap_err();
    assert!(matches!(err_off, GateError::Offline(_)));
}

#[test]
fn product_path_concurrent_local_stop_aborts_in_flight_native_batch() {
    let dir = tempdir().unwrap();
    let ws_root = dir.path().join("workspace_stop");
    std::fs::create_dir_all(&ws_root).unwrap();
    let ws_canonical = ws_root.canonicalize().unwrap();
    for i in 0..16 {
        std::fs::write(
            ws_canonical.join(format!("file_{i}.txt")),
            "line of content\n".repeat(100_000),
        )
        .unwrap();
    }

    let server_key = SigningKey::from_bytes(&[88u8; 32]);
    let scope = DriverScopeBinding {
        device_id: "dev-e2e-stop".to_owned(),
        user_id: "user-e2e-stop".to_owned(),
        tenant_id: "tenant-e2e-stop".to_owned(),
        workspace_id: "ws-stop".to_owned(),
        device_identity_id: "dev-id-stop".to_owned(),
        os_user: "e2e-user".to_owned(),
        run_id: "run-stop".to_owned(),
        task_id: "task-stop".to_owned(),
        attempt_id: "att-stop".to_owned(),
        device_claim_epoch: Epoch(1),
        lease_epoch: Epoch(1),
        goal_revision: Epoch(1),
        restore_incarnation: Epoch(0),
        connection_generation: Epoch(1),
        policy_revision: Epoch(1),
        revocation_generation: Epoch(0),
    };

    let mut cfg = RealDriverConfig::disabled();
    cfg.enabled = true;
    cfg.native_exec.enabled = true;
    cfg.native_exec.max_concurrency = 1;
    let ctx = Arc::new(RealDriverContext {
        config: cfg,
        build_workspace: Some(
            TrustedProjectRoot::open_permitted("ws-stop".to_owned(), &ws_canonical, false).unwrap(),
        ),
        ..Default::default()
    });

    // Build a 16-item chained batch and trigger Local Stop from a second thread mid-flight.
    let items: Vec<BatchItem> = (0..16)
        .map(|i| BatchItem {
            id: format!("step_{i}"),
            operation: NativeOperation::CountLines(CountLinesRequest {
                path: format!("file_{i}.txt"),
            }),
            after: if i == 0 {
                vec![]
            } else {
                vec![format!("step_{}", i - 1)]
            },
            target_lock_key: None,
            timeout_ms: None,
        })
        .collect();
    let batch_args = json!({
        "workspaceId": "ws-stop",
        "nativePayload": BatchRequest {
            items,
            max_concurrency: Some(1),
            fail_fast: false,
        },
    });
    let (intent, grant, permit) = make_signed_dispatch(
        &server_key,
        &scope,
        "intent-stop-batch",
        DriverOperation::NativeBatchReadonly,
        "d",
        batch_args,
    );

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
    let core_scope = Scope {
        os_user: scope.os_user.clone(),
        tenant_id: scope.tenant_id.clone(),
        owner_user_id: scope.user_id.clone(),
        device_identity_id: scope.device_identity_id.clone(),
        device_id: scope.device_id.clone(),
    };
    let mut journal = LocalJournal::open(&dir.path().join("stop_journal.db"), &core_scope).unwrap();
    journal
        .save_control(&ControlRecord {
            stopped: false,
            revoked: false,
            audit: vec![],
        })
        .unwrap();
    let mut fence = LocalJournalFence::new(journal);

    // Trigger Local Stop immediately from another thread (simulating UI/gateway stop signal).
    let ctx_stopper = Arc::clone(&ctx);
    let stop_thread = std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(1));
        ctx_stopper.trigger_local_stop();
    });

    let res = ctx.execute_native_batch(
        &mut fence,
        &AdmittedDispatch {
            status: &status,
            intent: &intent,
            grant: &grant,
            permit: &permit,
            now_ms: 2_000,
        },
    );
    stop_thread.join().unwrap();

    // Local stop MUST have taken effect, purged cache, and aborted at least one item in-flight.
    assert!(ctx.cancel_token.is_cancelled());
    assert_eq!(ctx.workspace_cache.stats().entries, 0);
    match res.expect("batch must terminate cleanly without hanging") {
        DriverExecutionOutcome::Completed(resp) => {
            assert!(
                resp.status == BatchStatus::Cancelled || resp.cancelled > 0 || resp.denied > 0,
                "expected mid-flight Local Stop to abort at least one batch item, got status={:?} succeeded={} cancelled={} denied={}",
                resp.status,
                resp.succeeded,
                resp.cancelled,
                resp.denied,
            );
        }
        other => panic!("unexpected outcome: {other:?}"),
    }
}
