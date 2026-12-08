use client_app_desktop::studio_panel;

use client_theme::{ProtectedShellInvariants, builtin_dark};
use client_transport::{
    AuthCredentials, ProductClient, ProductClientConfig, ProductOrigin, StudioGenerateRequest,
    StudioGenerateResponse, StudioLifecycleRequest, StudioPreviewRequest, StudioPreviewResponse,
    StudioReleaseActionResponse, StudioReleaseDto, StudioRollbackRequest, StudioStateDto,
    TransportError,
};
use egui::RawInput;
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::json;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::{
    Arc,
    atomic::{AtomicBool, AtomicUsize, Ordering},
};
use std::thread;
use std::time::Duration;
use studio_panel::{
    DEFAULT_MAX_REPAIR_ATTEMPTS, IrGenerationPhase, StudioCommand, StudioGatewayClient,
    StudioPanelError, StudioPanelState, StudioPanelTelemetry, TEMPLATE_FALLBACK_LABEL,
    execute_studio_command, generation_provenance_label, is_template_fallback,
    resolve_release_sha256, verify_release_digest,
};

fn spawn_studio_mock_server<F>(handler: F) -> (String, impl FnOnce())
where
    F: Fn(&str, &str, &str) -> (u16, Vec<u8>) + Send + Sync + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    listener.set_nonblocking(true).unwrap();

    let stop = Arc::new(AtomicBool::new(false));
    let stop_clone = Arc::clone(&stop);
    let handler = Arc::new(handler);

    let handle = thread::spawn(move || {
        while !stop_clone.load(Ordering::SeqCst) {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                    let mut reader = BufReader::new(stream.try_clone().unwrap());

                    let mut request_line = String::new();
                    if reader.read_line(&mut request_line).is_err() || request_line.is_empty() {
                        continue;
                    }
                    let mut parts = request_line.split_whitespace();
                    let method = parts.next().unwrap_or("GET").to_string();
                    let path = parts.next().unwrap_or("/").to_string();

                    let mut content_length: usize = 0;
                    loop {
                        let mut hdr = String::new();
                        if reader.read_line(&mut hdr).is_err() {
                            break;
                        }
                        if hdr == "\r\n" || hdr == "\n" || hdr.is_empty() {
                            break;
                        }
                        let lower = hdr.to_ascii_lowercase();
                        if let Some(val) = lower.strip_prefix("content-length:")
                            && let Ok(n) = val.trim().parse::<usize>()
                        {
                            content_length = n;
                        }
                    }

                    let mut body_buf = vec![0u8; content_length];
                    if content_length > 0 {
                        let _ = reader.read_exact(&mut body_buf);
                    }
                    let body = String::from_utf8_lossy(&body_buf).to_string();

                    let (status, resp_body) = handler(&method, &path, &body);
                    let status_text = match status {
                        200 => "OK",
                        400 => "Bad Request",
                        401 => "Unauthorized",
                        403 => "Forbidden",
                        _ => "Internal Server Error",
                    };
                    let resp = format!(
                        "HTTP/1.1 {status} {status_text}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                        resp_body.len()
                    );
                    let _ = stream.write_all(resp.as_bytes());
                    let _ = stream.write_all(&resp_body);
                    let _ = stream.flush();
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(5));
                }
                Err(_) => break,
            }
        }
    });

    let addr = format!("127.0.0.1:{port}");
    let shutdown = move || {
        stop.store(true, Ordering::SeqCst);
        let _ = handle.join();
    };
    (addr, shutdown)
}

struct LoopbackStudioHttpClient {
    addr: String,
}

impl LoopbackStudioHttpClient {
    fn request_json<T: DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<&[u8]>,
    ) -> Result<T, TransportError> {
        let mut stream = TcpStream::connect(&self.addr)
            .map_err(TransportError::io)?;
        let payload = body.unwrap_or(&[]);
        let req = format!(
            "{method} {path} HTTP/1.1\r\nHost: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            self.addr,
            payload.len()
        );
        stream
            .write_all(req.as_bytes())
            .map_err(TransportError::io)?;
        if !payload.is_empty() {
            stream
                .write_all(payload)
                .map_err(TransportError::io)?;
        }
        stream
            .flush()
            .map_err(TransportError::io)?;

        let mut raw = String::new();
        stream
            .read_to_string(&mut raw)
            .map_err(TransportError::io)?;
        let (_, json_body) = raw
            .split_once("\r\n\r\n")
            .ok_or_else(|| TransportError::io(std::io::Error::other("missing HTTP body")))?;
        serde_json::from_str(json_body)
            .map_err(|e| TransportError::io(std::io::Error::other(e)))
    }

    fn post_json<B: Serialize, T: DeserializeOwned>(
        &self,
        path: &str,
        body: &B,
    ) -> Result<T, TransportError> {
        let bytes =
            serde_json::to_vec(body).map_err(|e| TransportError::io(std::io::Error::other(e)))?;
        self.request_json("POST", path, Some(&bytes))
    }
}

impl StudioGatewayClient for LoopbackStudioHttpClient {
    fn get_studio_state(&self) -> Result<StudioStateDto, TransportError> {
        self.request_json("GET", "/v1/ui/studio/state", None)
    }

    fn studio_generate(
        &self,
        req: &StudioGenerateRequest,
    ) -> Result<StudioGenerateResponse, TransportError> {
        self.post_json("/v1/ui/studio/generate", req)
    }

    fn studio_preview(
        &self,
        req: &StudioPreviewRequest,
    ) -> Result<StudioPreviewResponse, TransportError> {
        self.post_json("/v1/ui/studio/space-proposal", req)
    }

    fn studio_approve(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        self.post_json(&format!("/v1/ui/studio/releases/{release_id}/approve"), req)
    }

    fn studio_install(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        self.post_json(&format!("/v1/ui/studio/releases/{release_id}/install"), req)
    }

    fn studio_activate(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        self.post_json(&format!("/v1/ui/studio/releases/{release_id}/activate"), req)
    }

    fn studio_revoke(
        &self,
        release_id: &str,
        req: &StudioLifecycleRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        self.post_json(&format!("/v1/ui/studio/releases/{release_id}/revoke"), req)
    }

    fn studio_rollback(
        &self,
        req: &StudioRollbackRequest,
    ) -> Result<StudioReleaseActionResponse, TransportError> {
        self.post_json("/v1/ui/studio/rollback", req)
    }
}

fn run_studio_headless_frame(
    ctx: &egui::Context,
    panel: &mut StudioPanelState,
) -> (egui::FullOutput, StudioPanelTelemetry) {
    let input = RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(1280.0, 820.0),
        )),
        ..Default::default()
    };
    let theme = builtin_dark();
    let invariants = ProtectedShellInvariants::builtin_default();
    let mut telemetry = StudioPanelTelemetry::default();
    let full = ctx.run_ui(input, |ui| {
        telemetry = panel.render(ui, &theme, &invariants);
    });
    (full, telemetry)
}

#[test]
fn studio_unapproved_preview_never_persists_proposed_spaces_or_channels() {
    let (addr, shutdown) = spawn_studio_mock_server(|method, path, _body| {
        match (method, path) {
            ("POST", "/v1/ui/studio/space-proposal") => (
                200,
                serde_json::to_vec(&json!({
                    "readOnly": true,
                    "mutated": false,
                    "modelUsed": "gemini-2.5-pro",
                    "proposal": {
                        "spaces": ["ai-proposed-ops", "ai-proposed-research"],
                        "channels": ["#incidents", "#papers"]
                    }
                }))
                .unwrap(),
            ),
            ("POST", "/v1/ui/studio/releases/rel-space-1/approve") => (
                200,
                serde_json::to_vec(&json!({
                    "status": "approved",
                    "release": {
                        "id": "rel-space-1",
                        "packageKind": "client_theme",
                        "extensionId": "ext.space.1",
                        "version": "1.0.0",
                        "title": "Ops Theme",
                        "status": "approved",
                        "artifactSha256": "abc123"
                    }
                }))
                .unwrap(),
            ),
            _ => (404, b"{}".to_vec()),
        }
    });

    let client = LoopbackStudioHttpClient { addr };
    let mut panel = StudioPanelState::default();

    let preview_outcome = execute_studio_command(
        &client,
        &StudioCommand::Preview(StudioPreviewRequest {
            prompt: "Propose ops workspace".to_string(),
            space_id: None,
            model: None,
        }),
    )
    .unwrap();
    panel.apply_outcome(preview_outcome);

    // Unapproved preview MUST NOT persist spaces or channels
    assert!(panel.persisted_spaces.is_empty());
    assert!(panel.persisted_channels.is_empty());
    assert!(!panel.proposal_approved);
    assert!(!panel.proposal_persisted);
    assert!(!panel.can_persist_proposal());
    assert_eq!(
        panel.persist_approved_proposal(),
        Err(StudioPanelError::ApprovalRequired)
    );
    assert!(panel.persisted_spaces.is_empty());

    // Explicit approval unlocks persistence
    let approve_outcome = execute_studio_command(
        &client,
        &StudioCommand::Approve {
            release_id: "rel-space-1".to_string(),
            expected_artifact_sha256: Some("abc123".to_string()),
        },
    )
    .unwrap();
    panel.apply_outcome(approve_outcome);
    panel.approve_preview_proposal();

    assert!(panel.can_persist_proposal());
    panel.persist_approved_proposal().unwrap();
    assert!(panel.proposal_persisted);
    assert_eq!(
        panel.persisted_spaces,
        vec!["ai-proposed-ops", "ai-proposed-research"]
    );
    assert_eq!(panel.persisted_channels, vec!["#incidents", "#papers"]);

    // Verify manual approve_preview_proposal helper on fresh state
    panel.proposal_approved = false;
    panel.approve_preview_proposal();
    assert!(panel.proposal_approved);

    shutdown();
}

#[test]
fn studio_rollback_requires_confirm_reauth_and_dialog_enforces_it() {
    let rollback_calls = Arc::new(AtomicUsize::new(0));
    let rollback_calls_srv = Arc::clone(&rollback_calls);

    let (addr, shutdown) = spawn_studio_mock_server(move |method, path, body| {
        if method == "POST" && path == "/v1/ui/studio/rollback" {
            rollback_calls_srv.fetch_add(1, Ordering::SeqCst);
            let parsed: serde_json::Value = serde_json::from_str(body).unwrap();
            assert_eq!(parsed["confirmReauth"], json!(true));
            assert_eq!(parsed["targetReleaseId"], json!("rel-lkg-1"));
            return (
                200,
                serde_json::to_vec(&json!({
                    "status": "rolled_back",
                    "revocationEpoch": 4,
                    "release": {
                        "id": "rel-lkg-1",
                        "packageKind": "client_theme",
                        "extensionId": "ext.lkg",
                        "version": "1.0.0",
                        "title": "LKG Theme",
                        "status": "active",
                        "isLkg": true,
                        "artifactSha256": "deadbeef"
                    }
                }))
                .unwrap(),
            );
        }
        (404, b"{}".to_vec())
    });

    let client = LoopbackStudioHttpClient { addr };

    // Fail-closed on ProductClient as well as LoopbackStudioHttpClient:
    // confirm_reauth=false MUST NOT hit the server
    let prod_origin = ProductOrigin::parse("https://studio.example.invalid").unwrap();
    let prod_client = ProductClient::new(ProductClientConfig::new(
        prod_origin,
        AuthCredentials::bearer("test-studio-token").unwrap(),
    ))
    .unwrap();
    assert_eq!(
        execute_studio_command(
            &prod_client,
            &StudioCommand::Rollback {
                confirm_reauth: false,
                target_release_id: Some("rel-lkg-1".to_string()),
            },
        ),
        Err(StudioPanelError::ReauthRequired)
    );

    let denied = execute_studio_command(
        &client,
        &StudioCommand::Rollback {
            confirm_reauth: false,
            target_release_id: Some("rel-lkg-1".to_string()),
        },
    );
    assert_eq!(denied, Err(StudioPanelError::ReauthRequired));
    assert_eq!(rollback_calls.load(Ordering::SeqCst), 0);

    // Headless dialog rendering: confirm_reauth unchecked must not emit Rollback command
    let ctx = egui::Context::default();
    let mut panel = StudioPanelState {
        rollback_dialog_open: true,
        rollback_confirm_reauth_checked: false,
        rollback_target_release_id: "rel-lkg-1".to_string(),
        ..Default::default()
    };
    let (full, tel) = run_studio_headless_frame(&ctx, &mut panel);
    assert!(tel.rollback_dialog_open);
    assert!(
        !tel.emitted_commands
            .iter()
            .any(|c| matches!(c, StudioCommand::Rollback { .. }))
    );
    full.drop_without_applying_deltas();

    // Confirmed reauth succeeds and closes dialog
    let ok = execute_studio_command(
        &client,
        &StudioCommand::Rollback {
            confirm_reauth: true,
            target_release_id: Some("rel-lkg-1".to_string()),
        },
    )
    .unwrap();
    panel.apply_outcome(ok);
    assert_eq!(rollback_calls.load(Ordering::SeqCst), 1);
    assert!(!panel.rollback_dialog_open);
    assert_eq!(panel.studio_state.revocation_epoch, 4);

    shutdown();
}

#[test]
fn studio_template_fallback_does_not_spoof_llm_and_shows_explicit_label() {
    let fallback_resp = StudioGenerateResponse {
        release: None,
        generation_mode: Some("template".to_string()),
        ai_generated: false,
        model_used: Some("spoofed-gpt-model".to_string()),
        provider: Some("local".to_string()),
        fallback_reason: Some("LLM provider disabled".to_string()),
        usage: None,
    };
    assert!(is_template_fallback(&fallback_resp));
    let label = generation_provenance_label(&fallback_resp);
    assert!(label.contains(TEMPLATE_FALLBACK_LABEL));
    assert!(!label.contains("LLM 生成"));
    assert!(!label.contains("spoofed-gpt-model"));

    let llm_resp = StudioGenerateResponse {
        release: None,
        generation_mode: Some("llm".to_string()),
        ai_generated: true,
        model_used: Some("gemini-2.5-pro".to_string()),
        provider: Some("google".to_string()),
        fallback_reason: None,
        usage: None,
    };
    assert!(!is_template_fallback(&llm_resp));
    assert_eq!(generation_provenance_label(&llm_resp), "LLM 生成 (gemini-2.5-pro)");
}

#[test]
fn studio_bounded_ir_repair_budget_and_sha256_digest_verification() {
    let mut panel = StudioPanelState::default();
    panel.ir_progress.begin_generation();
    for attempt in 1..=DEFAULT_MAX_REPAIR_ATTEMPTS {
        assert_eq!(
            panel.ir_progress.record_repair_attempt("schema validation failed"),
            Ok(attempt)
        );
    }
    let fourth = panel.ir_progress.record_repair_attempt("still invalid");
    assert_eq!(
        fourth,
        Err(StudioPanelError::RepairBudgetExhausted {
            max_attempts: DEFAULT_MAX_REPAIR_ATTEMPTS
        })
    );
    assert_eq!(panel.ir_progress.phase, IrGenerationPhase::BudgetExhausted);

    panel.ir_progress.mark_failed("gateway timeout");
    assert_eq!(
        panel.ir_progress.phase,
        IrGenerationPhase::Failed("gateway timeout".to_string())
    );

    let release = StudioReleaseDto {
        id: "rel-sha-1".to_string(),
        draft_id: Some("draft-1".to_string()),
        package_kind: "client_theme".to_string(),
        extension_id: "ext.theme.1".to_string(),
        version: "1.0.0".to_string(),
        title: "Midnight".to_string(),
        status: "draft".to_string(),
        artifact: json!({"id": "midnight", "schemaVersion": 1}),
        artifact_sha256: None,
        requested_capabilities: Vec::new(),
        approved_capabilities: Vec::new(),
        is_lkg: false,
        crash_count: 0,
        quarantine_reason: None,
        revocation_epoch: 0,
    };
    let computed = resolve_release_sha256(&release);
    assert_eq!(computed.len(), 64);
    assert!(verify_release_digest(&release, &computed).is_ok());
    assert!(matches!(
        verify_release_digest(&release, "0000bad"),
        Err(StudioPanelError::DigestMismatch { .. })
    ));
}

#[test]
fn studio_full_gateway_rpc_lifecycle_and_headless_egui_rendering() {
    let (addr, shutdown) = spawn_studio_mock_server(|method, path, _body| {
        match (method, path) {
            ("GET", "/v1/ui/studio/state") => (
                200,
                serde_json::to_vec(&json!({
                    "schemaVersion": "1",
                    "revocationEpoch": 2,
                    "activeThemeRelease": {
                        "id": "rel-active-2",
                        "packageKind": "client_theme",
                        "extensionId": "ext.theme.active",
                        "version": "1.2.0",
                        "title": "Active Theme",
                        "status": "active",
                        "isLkg": false,
                        "artifactSha256": "aaaa1111"
                    },
                    "lkgThemeRelease": {
                        "id": "rel-lkg-1",
                        "packageKind": "client_theme",
                        "extensionId": "ext.theme.lkg",
                        "version": "1.0.0",
                        "title": "LKG Theme",
                        "status": "active",
                        "isLkg": true,
                        "artifactSha256": "bbbb2222"
                    },
                    "quarantineEvents": [
                        {
                            "releaseId": "rel-bad-9",
                            "extensionId": "ext.widget.bad",
                            "packageKind": "ui_widget",
                            "crashCount": 3,
                            "reason": "render panic"
                        }
                    ],
                    "policy": {
                        "wasmEnabled": false,
                        "tier2DisabledReason": "Windows preview Tier 2 parked"
                    }
                }))
                .unwrap(),
            ),
            ("POST", "/v1/ui/studio/generate") => (
                200,
                serde_json::to_vec(&json!({
                    "generationMode": "template",
                    "aiGenerated": false,
                    "fallbackReason": "no LLM key configured",
                    "release": {
                        "id": "rel-gen-3",
                        "packageKind": "client_theme",
                        "extensionId": "ext.theme.gen",
                        "version": "1.3.0",
                        "title": "Generated Template Theme",
                        "status": "draft",
                        "artifactSha256": "cccc3333"
                    }
                }))
                .unwrap(),
            ),
            ("POST", "/v1/ui/studio/space-proposal") => (
                200,
                serde_json::to_vec(&json!({
                    "readOnly": true,
                    "mutated": false,
                    "proposal": {
                        "spaces": ["studio-sandbox"],
                        "channels": ["#general"]
                    }
                }))
                .unwrap(),
            ),
            ("POST", "/v1/ui/studio/releases/rel-gen-3/approve") => (
                200,
                serde_json::to_vec(&json!({"status": "approved"})).unwrap(),
            ),
            ("POST", "/v1/ui/studio/releases/rel-gen-3/install") => (
                200,
                serde_json::to_vec(&json!({"status": "installed"})).unwrap(),
            ),
            ("POST", "/v1/ui/studio/releases/rel-gen-3/activate") => (
                200,
                serde_json::to_vec(&json!({
                    "status": "active",
                    "release": {
                        "id": "rel-gen-3",
                        "packageKind": "client_theme",
                        "extensionId": "ext.theme.gen",
                        "version": "1.3.0",
                        "title": "Generated Template Theme",
                        "status": "active",
                        "artifactSha256": "cccc3333"
                    }
                }))
                .unwrap(),
            ),
            ("POST", "/v1/ui/studio/releases/rel-gen-3/revoke") => (
                200,
                serde_json::to_vec(&json!({"status": "revoked", "revocationEpoch": 3})).unwrap(),
            ),
            _ => (404, b"{}".to_vec()),
        }
    });

    let client = LoopbackStudioHttpClient { addr };
    let mut panel = StudioPanelState::default();

    for cmd in [
        StudioCommand::RefreshState,
        StudioCommand::Generate(StudioGenerateRequest {
            package_kind: "client_theme".to_string(),
            prompt: "Clean dark theme".to_string(),
            generation_mode: Some("auto".to_string()),
            model: None,
            requested_capabilities: Vec::new(),
        }),
        StudioCommand::Preview(StudioPreviewRequest {
            prompt: "Sandbox space".to_string(),
            space_id: None,
            model: None,
        }),
        StudioCommand::Approve {
            release_id: "rel-gen-3".to_string(),
            expected_artifact_sha256: Some("cccc3333".to_string()),
        },
        StudioCommand::Install {
            release_id: "rel-gen-3".to_string(),
            expected_artifact_sha256: Some("cccc3333".to_string()),
        },
        StudioCommand::Activate {
            release_id: "rel-gen-3".to_string(),
            expected_artifact_sha256: Some("cccc3333".to_string()),
        },
        StudioCommand::Revoke {
            release_id: "rel-gen-3".to_string(),
            expected_artifact_sha256: Some("cccc3333".to_string()),
        },
    ] {
        let outcome = execute_studio_command(&client, &cmd).unwrap();
        panel.apply_outcome(outcome);
    }

    assert_eq!(panel.studio_state.revocation_epoch, 3);
    assert!(panel.persisted_spaces.is_empty());

    let ctx = egui::Context::default();
    let (full, tel) = run_studio_headless_frame(&ctx, &mut panel);
    assert!(!full.shapes.is_empty());
    assert_eq!(tel.rendered_digest_text.as_deref(), Some("cccc3333"));
    assert!(
        tel.rendered_provenance_label
            .as_deref()
            .is_some_and(|s| s.contains(TEMPLATE_FALLBACK_LABEL))
    );
    assert!(tel.rendered_preview_read_only_badge);
    assert!(tel.rendered_lkg_badge);
    assert_eq!(tel.quarantine_count, 1);
    assert!(tel.approve_button_rect.is_some());
    assert!(tel.rollback_button_rect.is_some());
    full.drop_without_applying_deltas();

    shutdown();
}

#[test]
fn windows_packaging_script_contains_sbom_licenses_checksums_and_parked_signing() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let script_path = manifest_dir.join("../../scripts/package-windows.ps1");
    let script = std::fs::read_to_string(&script_path)
        .expect("package-windows.ps1 must exist at client-ui-rs/scripts/package-windows.ps1");

    for required in [
        "CycloneDX",
        "Cargo.lock",
        "sbom.cdx.json",
        "THIRD_PARTY_LICENSES.txt",
        "SHA256SUMS.txt",
        "SIGNING_STATUS",
        "PARKED_EXTERNAL",
        "rev-parse",
        "-portable.exe",
        "-portable.zip",
    ] {
        assert!(
            script.contains(required),
            "package-windows.ps1 missing required packaging artifact/field: {required}"
        );
    }
}
