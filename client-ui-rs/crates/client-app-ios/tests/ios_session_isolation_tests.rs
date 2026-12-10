//! Comprehensive R8-A regression test suite for `client-app-ios`:
//! - A-01: Session Instance Identity & Transport Adapter Isolation (>= 14 scenarios)
//! - A-02: FFI Handle ABA & Lifetime Safety (monotonic non-reused u64 handle registry)
//! - A-03: 25 MiB Chunked Attachment Upload (file-slice streaming without >4 MiB Base64 JSON blowup)
//! - A-04: Separate `Effect::CreatePersonalChatAndPostMessage` vs `Effect::PostMessage`
//! - A-06: Exhaustive Effect handling (zero silent drops)
//! - A-07: Incremental `MobileDomPatch` (preserving `#v8-composer` & `#v8-input`)
//! - A-08: Swift `URLSession` security, retain-cycle, redirect-block & Keychain cleanup audit

use client_app_ios::{
    IosPollEventsResponse, IosPollTransportRequestsResponse, IosSession, IosSseChunk,
    IosTransportRequest, IosTransportResponse, MAX_ATTACHMENT_BYTES, MobileDomPatch,
    MobileDomPatchRegion, SessionInstanceId, TransportIdentityEnvelope, TransportInstanceId,
    aiagent_ios_create_session, aiagent_ios_destroy_session, aiagent_ios_dispatch_json,
    aiagent_ios_free_string, aiagent_ios_poll_dom_patch_json, aiagent_ios_render_shell_html,
    aiagent_ios_render_shell_js,
    aiagent_ios_reset_dom_patch_tracker,
};
use std::collections::{BTreeMap, HashSet};
use std::ffi::{CStr, CString};

unsafe fn take_c_string(ptr: *mut std::ffi::c_char) -> String {
    assert!(!ptr.is_null(), "expected non-null C string");
    let s = unsafe { CStr::from_ptr(ptr) }
        .to_string_lossy()
        .into_owned();
    unsafe { aiagent_ios_free_string(ptr) };
    s
}

fn verify_session_ok(session: &mut IosSession, user: &str) {
    let disp = session.dispatch_json(r#"{"type":"login_with_token","token":"tok-valid"}"#);
    assert!(disp.ok);
    let polled = session.poll_transport_requests();
    assert_eq!(polled.requests.len(), 1);
    let req = &polled.requests[0];
    let sub = session.submit_transport_response(IosTransportResponse {
        request_id: req.request_id.clone(),
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity.clone()),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(format!(
            r#"{{"authenticated":true,"authMode":"bearer","userId":"{user}","workspaceId":"ws-1","csrfToken":"csrf-1","revocationEpoch":1}}"#
        )),
        error: None,
    });
    assert!(sub.ok && !sub.ignored_stale);
    let evts = session.poll_events();
    assert!(evts.events.iter().any(|e| e.kind == "session_verified"));
}

// ============================================================================
// A-01: Session Instance Identity & Transport Adapter Isolation (14+ tests)
// ============================================================================

#[test]
fn a01_01_origin_a_to_b_to_a_rejects_delayed_response_from_first_a() {
    let mut a1 = IosSession::new("https://a.example.com").unwrap();
    let _ = a1.dispatch_json(r#"{"type":"login_with_token","token":"tok-a1"}"#);
    let req_a1 = a1.poll_transport_requests().requests.remove(0);

    let _b = IosSession::new("https://b.example.com").unwrap();
    let mut a2 = IosSession::new("https://a.example.com").unwrap();
    let _ = a2.dispatch_json(r#"{"type":"login_with_token","token":"tok-a2"}"#);
    let _req_a2 = a2.poll_transport_requests().requests.remove(0);

    // Same canonical_origin ("https://a.example.com"), same request_id ("ios-req-1"), same generation (1),
    // yet different SessionInstanceId & TransportInstanceId -> MUST be discarded!
    let res = a2.submit_transport_response(IosTransportResponse {
        request_id: req_a1.request_id,
        generation: req_a1.generation,
        session_epoch: Some(req_a1.session_epoch),
        identity: Some(req_a1.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"leaked-a1"}"#.to_owned()),
        error: None,
    });
    assert!(res.ignored_stale);
    assert_eq!(res.event_count, 0);
    let evts = a2.poll_events();
    assert_eq!(evts.event_count, 0);
}

#[test]
fn a01_02_origin_a_to_b_to_a_rejects_delayed_sse_chunk_from_first_a() {
    let mut a1 = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut a1, "user-a1");
    let _ = a1.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#);
    let sse_a1 = a1
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.is_sse)
        .unwrap();

    let _b = IosSession::new("https://b.example.com").unwrap();
    let mut a2 = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut a2, "user-a2");
    let _ = a2.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#);
    let _sse_a2 = a2
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.is_sse)
        .unwrap();

    let sub = a2.submit_sse_chunk(IosSseChunk {
        request_id: sse_a1.request_id,
        generation: sse_a1.generation,
        session_epoch: Some(sse_a1.session_epoch),
        identity: Some(sse_a1.identity),
        chunk: Some(
            "id: 1\nevent: message.final\ndata: {\"message\":{\"id\":\"m-leak\",\"channelId\":\"ch-1\",\"role\":\"assistant\",\"content\":\"LEAKED\"}}\n\n"
                .to_owned(),
        ),
        event_id: None,
        event_type: None,
        data: None,
        status: Some(200),
        connected: true,
        disconnected: false,
        error: None,
    });
    assert!(sub.ignored_stale);
    assert_eq!(sub.event_count, 0);
    let evts = a2.poll_events();
    assert_eq!(evts.state.message_count, 0);
}

#[test]
fn a01_03_twelve_consecutive_origin_switches_never_contaminate_active_session() {
    let origins = [
        "https://alpha.example.com",
        "https://beta.example.com",
        "https://gamma.example.com",
    ];
    let mut stale_requests: Vec<IosTransportRequest> = Vec::new();
    let mut seen_session_ids = HashSet::new();
    let mut seen_transport_ids = HashSet::new();

    for i in 0..12usize {
        let origin = origins[i % origins.len()];
        let mut session = IosSession::new(origin).unwrap();
        let env = session.identity_envelope();
        assert!(seen_session_ids.insert(env.session_instance_id));
        assert!(seen_transport_ids.insert(env.transport_instance_id));

        let _ = session.dispatch_json(r#"{"type":"login_with_token","token":"tok"}"#);
        let req = session.poll_transport_requests().requests.remove(0);

        // Inject EVERY previously accumulated stale request into the current session.
        for stale in &stale_requests {
            let sub = session.submit_transport_response(IosTransportResponse {
                request_id: stale.request_id.clone(),
                generation: stale.generation,
                session_epoch: Some(stale.session_epoch),
                identity: Some(stale.identity.clone()),
                status: 200,
                headers: BTreeMap::new(),
                body: Some(r#"{"authenticated":true,"userId":"stale-user"}"#.to_owned()),
                error: None,
            });
            assert!(
                sub.ignored_stale,
                "stale request from earlier switch {i} must be rejected"
            );
        }
        assert_eq!(session.poll_events().event_count, 0);
        stale_requests.push(req);
    }
    assert_eq!(seen_session_ids.len(), 12);
    assert_eq!(seen_transport_ids.len(), 12);
}

#[test]
fn a01_04_same_request_id_collision_across_sessions_rejected() {
    let mut s1 = IosSession::new("https://same.example.com").unwrap();
    let mut s2 = IosSession::new("https://same.example.com").unwrap();
    let _ = s1.dispatch_json(r#"{"type":"login_with_token","token":"t1"}"#);
    let _ = s2.dispatch_json(r#"{"type":"login_with_token","token":"t2"}"#);
    let r1 = s1.poll_transport_requests().requests.remove(0);
    let r2 = s2.poll_transport_requests().requests.remove(0);
    assert_eq!(r1.request_id, r2.request_id); // both "ios-req-1"
    assert_eq!(r1.generation, r2.generation); // both 1

    let sub = s2.submit_transport_response(IosTransportResponse {
        request_id: r1.request_id,
        generation: r1.generation,
        session_epoch: Some(r1.session_epoch),
        identity: Some(r1.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"s1-user"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
}

#[test]
fn a01_05_transport_instance_mismatch_rejected_even_with_same_session_and_origin() {
    let mut s = IosSession::new("https://same.example.com").unwrap();
    let _ = s.dispatch_json(r#"{"type":"login_with_token","token":"t1"}"#);
    let req = s.poll_transport_requests().requests.remove(0);
    let mut forged = req.identity.clone();
    forged.transport_instance_id = TransportInstanceId::next();

    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(forged),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"forged"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
}

#[test]
fn a01_06_origin_mismatch_rejected_even_with_same_ids_and_generation() {
    let mut s = IosSession::new("https://prod.example.com").unwrap();
    let _ = s.dispatch_json(r#"{"type":"login_with_token","token":"t1"}"#);
    let req = s.poll_transport_requests().requests.remove(0);
    let mut forged = req.identity.clone();
    forged.canonical_origin = "https://evil.example.com".to_owned();

    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(forged),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"evil"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
}

#[test]
fn a01_07_generation_mismatch_rejected_after_background_cancel() {
    let mut s = IosSession::new("https://prod.example.com").unwrap();
    let _ = s.dispatch_json(r#"{"type":"login_with_token","token":"t1"}"#);
    let req = s.poll_transport_requests().requests.remove(0);
    let _ = s.on_background();

    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"post-bg"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
}

#[test]
fn a01_08_mid_auth_switch_from_a_to_b_never_authenticates_b() {
    let mut a = IosSession::new("https://a.example.com").unwrap();
    let _ = a.dispatch_json(r#"{"type":"login_with_token","token":"tok-a"}"#);
    let req_a = a.poll_transport_requests().requests.remove(0);

    // User switches to B mid-auth before A responds.
    let mut b = IosSession::new("https://b.example.com").unwrap();
    let _ = b.dispatch_json(r#"{"type":"login_with_token","token":"tok-b"}"#);
    let _req_b = b.poll_transport_requests().requests.remove(0);

    // Delayed 200 OK from A arrives while B is active.
    let sub = b.submit_transport_response(IosTransportResponse {
        request_id: req_a.request_id,
        generation: req_a.generation,
        session_epoch: Some(req_a.session_epoch),
        identity: Some(req_a.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"user-a"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
    let evts = b.poll_events();
    assert_eq!(evts.event_count, 0);
    assert_ne!(
        evts.state.auth_status,
        client_core::AuthStatus::Authenticated
    );
}

#[test]
fn a01_09_mid_auth_switch_a_b_a_never_authenticates_second_a() {
    let mut a1 = IosSession::new("https://a.example.com").unwrap();
    let _ = a1.dispatch_json(r#"{"type":"login_with_token","token":"tok-a1"}"#);
    let req_a1 = a1.poll_transport_requests().requests.remove(0);

    let _b = IosSession::new("https://b.example.com").unwrap();
    let mut a2 = IosSession::new("https://a.example.com").unwrap();
    let _ = a2.dispatch_json(r#"{"type":"login_with_token","token":"tok-a2"}"#);
    let _req_a2 = a2.poll_transport_requests().requests.remove(0);

    let sub = a2.submit_transport_response(IosTransportResponse {
        request_id: req_a1.request_id,
        generation: req_a1.generation,
        session_epoch: Some(req_a1.session_epoch),
        identity: Some(req_a1.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"user-a1"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
    assert_ne!(
        a2.snapshot().auth_status,
        client_core::AuthStatus::Authenticated
    );
}

#[test]
fn a01_10_delayed_workspace_models_and_spaces_from_old_session_discarded() {
    let mut old = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut old, "user-old");
    let _ = old.dispatch_json(r#"{"type":"load_workspace"}"#);
    let old_reqs = old.poll_transport_requests().requests;

    let mut fresh = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut fresh, "user-fresh");
    let _ = fresh.dispatch_json(r#"{"type":"load_workspace"}"#);
    let _fresh_reqs = fresh.poll_transport_requests().requests;

    for r in old_reqs {
        let body = if r.url.ends_with("/v1/models") {
            r#"{"models":[{"model":"stale-model"}]}"#
        } else if r.url.ends_with("/v1/ui/spaces") {
            r#"{"items":[{"id":"stale-sp","name":"Stale"}]}"#
        } else {
            r#"{"items":[]}"#
        };
        let sub = fresh.submit_transport_response(IosTransportResponse {
            request_id: r.request_id,
            generation: r.generation,
            session_epoch: Some(r.session_epoch),
            identity: Some(r.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(body.to_owned()),
            error: None,
        });
        assert!(sub.ignored_stale);
    }
    let evts = fresh.poll_events();
    assert_eq!(evts.state.spaces_count, 0);
    assert!(evts.state.available_models.is_empty());
}

#[test]
fn a01_11_delayed_401_from_old_session_never_revokes_active_session() {
    let mut old = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut old, "user-old");
    let _ = old.dispatch_json(r#"{"type":"load_workspace"}"#);
    let old_req = old.poll_transport_requests().requests.remove(0);

    let mut active = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut active, "user-active");
    let _ = active.dispatch_json(r#"{"type":"load_workspace"}"#);
    let _active_reqs = active.poll_transport_requests().requests;

    let sub = active.submit_transport_response(IosTransportResponse {
        request_id: old_req.request_id,
        generation: old_req.generation,
        session_epoch: Some(old_req.session_epoch),
        identity: Some(old_req.identity),
        status: 401,
        headers: BTreeMap::new(),
        body: Some(r#"{"detail":"expired"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
    let evts = active.poll_events();
    assert_eq!(
        evts.state.auth_status,
        client_core::AuthStatus::Authenticated
    );
    assert!(!evts.state.reauth_required);
}

#[test]
fn a01_12_logout_advances_generation_and_discards_pre_logout_responses_and_sse() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut s, "user-1");
    let _ = s.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#);
    let reqs = s.poll_transport_requests().requests;
    let fetch_req = reqs.iter().find(|r| !r.is_sse).unwrap().clone();
    let sse_req = reqs.iter().find(|r| r.is_sse).unwrap().clone();

    let _ = s.dispatch_json(r#"{"type":"logout_and_purge","reason":"user_logout"}"#);
    let _logout_reqs = s.poll_transport_requests();

    let sub_http = s.submit_transport_response(IosTransportResponse {
        request_id: fetch_req.request_id,
        generation: fetch_req.generation,
        session_epoch: Some(fetch_req.session_epoch),
        identity: Some(fetch_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"items":[]}"#.to_owned()),
        error: None,
    });
    assert!(sub_http.ignored_stale);

    let sub_sse = s.submit_sse_chunk(IosSseChunk {
        request_id: sse_req.request_id,
        generation: sse_req.generation,
        session_epoch: Some(sse_req.session_epoch),
        identity: Some(sse_req.identity),
        chunk: Some("event: heartbeat\ndata: {}\n\n".to_owned()),
        event_id: None,
        event_type: None,
        data: None,
        status: Some(200),
        connected: true,
        disconnected: false,
        error: None,
    });
    assert!(sub_sse.ignored_stale);
}

#[test]
fn a01_13_sse_identity_rejects_forged_session_instance_id() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut s, "user-1");
    let _ = s.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#);
    let sse_req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.is_sse)
        .unwrap();

    let mut forged = sse_req.identity.clone();
    forged.session_instance_id = SessionInstanceId::next();
    let sub = s.submit_sse_chunk(IosSseChunk {
        request_id: sse_req.request_id,
        generation: sse_req.generation,
        session_epoch: Some(sse_req.session_epoch),
        identity: Some(forged),
        chunk: Some("event: heartbeat\ndata: {}\n\n".to_owned()),
        event_id: None,
        event_type: None,
        data: None,
        status: Some(200),
        connected: true,
        disconnected: false,
        error: None,
    });
    assert!(sub.ignored_stale);
}

#[test]
fn a01_14_poll_response_and_all_requests_carry_matching_identity_envelope() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    verify_session_ok(&mut s, "user-1");
    let expected: TransportIdentityEnvelope = s.identity_envelope();
    let _ = s.dispatch_json(r#"{"type":"load_workspace"}"#);
    let polled: IosPollTransportRequestsResponse = s.poll_transport_requests();
    assert_eq!(polled.identity, expected);
    assert_eq!(polled.requests.len(), 5);
    for req in &polled.requests {
        assert_eq!(req.identity, expected);
    }
    // Verify canonical /v1/models route (A-05)
    assert!(
        polled
            .requests
            .iter()
            .any(|r| r.url.ends_with("/v1/models"))
    );
    assert!(
        !polled
            .requests
            .iter()
            .any(|r| r.url.contains("/v1/ui/models"))
    );
}

// ============================================================================
// A-02: FFI Handle ABA & Lifetime Safety
// ============================================================================

#[test]
fn a02_ffi_handles_are_monotonic_never_reused_and_aba_proof() {
    let url = CString::new("https://aba.example.com").unwrap();
    let h1 = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!h1.is_null());
    unsafe { aiagent_ios_destroy_session(h1) };

    let mut seen_addrs = HashSet::new();
    seen_addrs.insert(h1.addr());

    let mut live_handles = Vec::new();
    for _ in 0..128 {
        let h = unsafe { aiagent_ios_create_session(url.as_ptr()) };
        assert!(!h.is_null());
        assert!(
            seen_addrs.insert(h.addr()),
            "FFI handle ID was reused across create/destroy cycles (ABA violation)"
        );
        live_handles.push(h);
    }

    // Calling FFI with destroyed h1 MUST fail closed and NEVER touch any newly allocated handle.
    let get_state = CString::new(r#"{"type":"get_state"}"#).unwrap();
    let stale_resp = unsafe { take_c_string(aiagent_ios_dispatch_json(h1, get_state.as_ptr())) };
    assert!(stale_resp.contains(r#""ok":false"#));
    assert!(unsafe { aiagent_ios_render_shell_html(h1) }.is_null());

    // Live handles still work cleanly.
    let live_resp = unsafe {
        take_c_string(aiagent_ios_dispatch_json(
            live_handles[0],
            get_state.as_ptr(),
        ))
    };
    assert!(live_resp.contains(r#""ok":true"#));

    for h in live_handles {
        unsafe { aiagent_ios_destroy_session(h) };
        // Idempotent second destroy.
        unsafe { aiagent_ios_destroy_session(h) };
    }
}

// ============================================================================
// A-03: 25 MiB Chunked Attachment Upload (No >4 MiB Base64 JSON Blowup)
// ============================================================================

#[test]
fn a03_chunked_25mib_attachment_upload_streams_file_slices_without_base64_blowup() {
    let mut s = IosSession::new("https://upload.example.com").unwrap();
    verify_session_ok(&mut s, "user-up");

    // 25 MiB file in 25 x 1 MiB chunks
    let total_bytes = MAX_ATTACHMENT_BYTES;
    let chunk_size: usize = 1024 * 1024;
    let fake_hash = "a".repeat(64);
    let chunk_hashes: Vec<String> = (0..25).map(|_| fake_hash.clone()).collect();
    let action = serde_json::json!({
        "type": "start_chunked_attachment_upload",
        "local_id": "att-25mib",
        "filename": "large-video.bin",
        "mime_type": "application/octet-stream",
        "byte_length": total_bytes,
        "sha256": fake_hash,
        "file_path": "/tmp/staged-25mib.bin",
        "chunk_size": chunk_size,
        "chunk_sha256s": chunk_hashes,
    })
    .to_string();
    // Action JSON itself is tiny (< 4 KB), well below 4 MiB FFI cap!
    assert!(action.len() < 4096);

    let disp = s.dispatch_json(&action);
    assert!(disp.ok, "expected ok, got {:?}", disp.error);

    // Step 1: POST /v1/multimodal/uploads
    let init_req = s.poll_transport_requests().requests.remove(0);
    assert_eq!(init_req.method, "POST");
    assert!(init_req.url.ends_with("/v1/multimodal/uploads"));
    assert!(
        init_req
            .body
            .as_deref()
            .unwrap()
            .contains("declaredMediaType")
    );
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: init_req.request_id,
        generation: init_req.generation,
        session_epoch: Some(init_req.session_epoch),
        identity: Some(init_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"uploadId":"up-25m","maxChunkBytes":1048576}"#.to_owned()),
        error: None,
    });

    // Step 2: 25 sequential PUT /v1/multimodal/uploads/up-25m/chunks/{0..24} with file slices
    for i in 0..25usize {
        let req = s.poll_transport_requests().requests.remove(0);
        assert_eq!(req.method, "PUT");
        assert!(
            req.url
                .ends_with(&format!("/v1/multimodal/uploads/up-25m/chunks/{i}"))
        );
        assert!(
            req.body_base64.is_none(),
            "must NOT use Base64 JSON for chunked file upload"
        );
        assert_eq!(
            req.upload_file_path.as_deref(),
            Some("/tmp/staged-25mib.bin")
        );
        assert_eq!(
            req.upload_file_offset,
            Some((i as u64) * (chunk_size as u64))
        );
        assert_eq!(req.upload_file_length, Some(chunk_size as u64));

        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: req.request_id,
            generation: req.generation,
            session_epoch: Some(req.session_epoch),
            identity: Some(req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(format!(
                r#"{{"uploadId":"up-25m","index":{i},"receivedBytes":{chunk_size}}}"#
            )),
            error: None,
        });
    }

    // Step 3: POST /v1/multimodal/uploads/up-25m/complete
    let comp_req = s.poll_transport_requests().requests.remove(0);
    assert_eq!(comp_req.method, "POST");
    assert!(
        comp_req
            .url
            .ends_with("/v1/multimodal/uploads/up-25m/complete")
    );
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: comp_req.request_id,
        generation: comp_req.generation,
        session_epoch: Some(comp_req.session_epoch),
        identity: Some(comp_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"artifactId":"art-25m"}"#.to_owned()),
        error: None,
    });

    let evts: IosPollEventsResponse = s.poll_events();
    assert!(evts.events.iter().any(|e| e.kind == "attachment_uploaded"));
    assert_eq!(evts.state.uploaded_artifacts_count, 1);

    // >25 MiB rejected fail-closed.
    let too_big = serde_json::json!({
        "type": "start_chunked_attachment_upload",
        "local_id": "att-26mib",
        "filename": "too-big.bin",
        "mime_type": "application/octet-stream",
        "byte_length": MAX_ATTACHMENT_BYTES + 1,
        "sha256": fake_hash,
        "file_path": "/tmp/too-big.bin",
        "chunk_size": chunk_size,
        "chunk_sha256s": vec![fake_hash; 26],
    })
    .to_string();
    assert!(!s.dispatch_json(&too_big).ok);
}

// ============================================================================
// A-04: Separate Effect::CreatePersonalChatAndPostMessage vs Effect::PostMessage
// ============================================================================

#[test]
fn a04_home_submit_creates_personal_chat_before_posting_message() {
    let mut s = IosSession::new("https://chat.example.com").unwrap();
    verify_session_ok(&mut s, "user-chat");

    // On Home (no active channel), SubmitDraft emits Effect::CreatePersonalChatAndPostMessage
    let _ = s.dispatch_json(r#"{"type":"open_home"}"#);
    let disp = s.dispatch_json(
        r#"{"type":"submit_draft","logical_op_id":"op-personal-1","now_ms":1000,"text":"Hello personal chat"}"#,
    );
    assert!(disp.ok);

    // Step 1 MUST be POST /v1/ui/chats (NOT POST /v1/ui/channels/...)
    let req1 = s.poll_transport_requests().requests.remove(0);
    assert_eq!(req1.method, "POST");
    assert!(req1.url.ends_with("/v1/ui/chats"));

    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req1.request_id,
        generation: req1.generation,
        session_epoch: Some(req1.session_epoch),
        identity: Some(req1.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(
            r#"{"chat":{"id":"chat-99","defaultChannelId":"ch-personal-99","title":"Hello personal chat","pinned":false,"archived":false}}"#
                .to_owned(),
        ),
        error: None,
    });

    // Step 2 MUST be POST /v1/ui/channels/ch-personal-99/messages
    let req2 = s.poll_transport_requests().requests.remove(0);
    assert_eq!(req2.method, "POST");
    assert!(
        req2.url
            .ends_with("/v1/ui/channels/ch-personal-99/messages")
    );

    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req2.request_id,
        generation: req2.generation,
        session_epoch: Some(req2.session_epoch),
        identity: Some(req2.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(
            r#"{"message":{"id":"msg-99","channelId":"ch-personal-99","role":"user","content":"Hello personal chat"}}"#
                .to_owned(),
        ),
        error: None,
    });

    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "personal_chat_created")
    );
    assert!(evts.events.iter().any(|e| e.kind == "message_sent"));
    assert_eq!(
        evts.state.active_channel_id.as_deref(),
        Some("ch-personal-99")
    );
    assert_eq!(evts.state.message_count, 1);
}

// ============================================================================
// A-07: Incremental Mobile DOM Patch (Never Touches #v8-composer / #v8-input)
// ============================================================================

#[test]
fn a07_incremental_dom_patch_emits_minimal_diffs_and_preserves_composer_and_ime() {
    let url = CString::new("https://dom.example.com").unwrap();
    let handle = unsafe { aiagent_ios_create_session(url.as_ptr()) };
    assert!(!handle.is_null());

    // Initial render initializes tracker baseline.
    let html = unsafe { take_c_string(aiagent_ios_render_shell_html(handle)) };
    assert!(html.contains(r#"id="v8-composer""#));
    assert!(html.contains(r#"id="v8-input""#));
    let js = unsafe { take_c_string(aiagent_ios_render_shell_js()) };
    assert!(js.contains("window.aiagentApplyDomPatch"));

    // No state change -> empty patch.
    let p0: MobileDomPatch =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_dom_patch_json(handle)) })
            .unwrap();
    assert!(p0.is_empty());

    // Toggle channel drawer -> only attrs change, zero region innerHTML replacements.
    let toggle = CString::new(r#"{"type":"toggle_channel_drawer"}"#).unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, toggle.as_ptr())) };
    let p1: MobileDomPatch =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_dom_patch_json(handle)) })
            .unwrap();
    assert!(p1.attrs_changed);
    assert!(p1.attrs.drawer_open);
    assert!(p1.changed_regions.is_empty());

    // Typing in composer draft MUST NOT emit any DOM patch (composer owns its own IME state!).
    let draft = CString::new(r#"{"type":"update_draft","text":"日本語入力中"}"#).unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, draft.as_ptr())) };
    let p2: MobileDomPatch =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_dom_patch_json(handle)) })
            .unwrap();
    assert!(p2.is_empty());

    // Theme change patches ONLY ThemeLabel + ThemeTokens + attrs.
    let theme = CString::new(r#"{"type":"set_theme","preset":"oled"}"#).unwrap();
    let _ = unsafe { take_c_string(aiagent_ios_dispatch_json(handle, theme.as_ptr())) };
    let p3: MobileDomPatch =
        serde_json::from_str(&unsafe { take_c_string(aiagent_ios_poll_dom_patch_json(handle)) })
            .unwrap();
    assert!(p3.touches_region(MobileDomPatchRegion::ThemeLabel));
    assert!(p3.touches_region(MobileDomPatchRegion::ThemeTokens));
    assert!(!p3.touches_region(MobileDomPatchRegion::MessageList));
    for item in &p3.changed_regions {
        assert_ne!(item.element_id, "v8-composer");
        assert_ne!(item.element_id, "v8-input");
    }

    unsafe {
        aiagent_ios_reset_dom_patch_tracker(handle);
        aiagent_ios_destroy_session(handle);
    }
}

// ============================================================================
// A-08: Swift URLSession Security, Retain-Cycle & Keychain Cleanup Audit
// ============================================================================

#[test]
fn a08_swift_host_security_and_retain_cycle_invariants() {
    let adapter = include_str!("../../../ios/AiAgentSpaces/IosTransportAdapter.swift");
    let bridge = include_str!("../../../ios/AiAgentSpaces/RustBridge.swift");
    let webview = include_str!("../../../ios/AiAgentSpaces/SpacesWebView.swift");
    let app = include_str!("../../../ios/AiAgentSpaces/AiAgentSpacesApp.swift");

    // 1. WeakURLSessionDelegateProxy breaks URLSession -> delegate retain cycle
    assert!(adapter.contains("WeakURLSessionDelegateProxy"));
    assert!(adapter.contains("weak var owner: IosTransportAdapter?"));
    // 2. Explicit invalidateAndCancel() on logout/origin-switch/deinit
    assert!(adapter.contains("invalidateAndCancel()"));
    assert!(bridge.contains(r#"invalidate(reason: "origin_switch")"#));
    assert!(bridge.contains(r#"invalidate(reason: "logout")"#));
    assert!(bridge.contains(r#"invalidate(reason: "bridge_deinit")"#));
    // 3. Strict redirect blocking fail-closed
    assert!(adapter.contains("willPerformHTTPRedirection"));
    assert!(adapter.contains("completionHandler(nil)"));
    // 4. Query-string credential rejection
    assert!(adapter.contains("containsForbiddenQueryToken"));
    // 5. Keychain cleanup on 401/403 and logout
    assert!(bridge.contains("onUnauthorizedPurgeKeychain"));
    assert!(app.contains("onUnauthorizedPurgeKeychain"));
    // 6. WKWebView uses incremental DOM patch & breaks WKUserContentController retain cycle
    assert!(webview.contains("window.aiagentApplyDomPatch"));
    assert!(webview.contains("removeScriptMessageHandler"));
    assert!(webview.contains("startChunkedAttachmentUpload"));
}

// ============================================================================
// R8-Final F1-01: iOS Attachment Preparation Session & Scope Isolation (11 Scenarios)
// ============================================================================

fn make_staged_temp_file(tag: &str, payload: &[u8]) -> (std::path::PathBuf, String) {
    let dir = std::env::temp_dir().join("aiagent-ios-f1-tests");
    let _ = std::fs::create_dir_all(&dir);
    let path = dir.join(format!(
        "op-{tag}-{}-{}.staged",
        std::process::id(),
        client_app_ios::next_attachment_operation_id()
    ));
    std::fs::write(&path, payload).expect("write staged temp file");
    let mut hasher = client_app_ios::StreamingSha256::new();
    hasher.update(payload);
    (path, hasher.finalize_hex())
}

fn build_chunked_upload_action(
    local_id: &str,
    file_path: &std::path::Path,
    payload_len: u64,
    sha256: &str,
    snapshot: &client_app_ios::AttachmentOperationSnapshot,
) -> String {
    serde_json::json!({
        "type": "start_chunked_attachment_upload",
        "local_id": local_id,
        "filename": "report.pdf",
        "mime_type": "application/pdf",
        "byte_length": payload_len,
        "sha256": sha256,
        "file_path": file_path.to_string_lossy(),
        "chunk_size": 1024 * 1024,
        "chunk_sha256s": [sha256],
        "operation_snapshot": snapshot,
    })
    .to_string()
}

fn authenticate_session_with_principal(
    s: &mut IosSession,
    token: &str,
    user_id: &str,
    workspace_id: &str,
) {
    let d = s.dispatch_json(
        &serde_json::json!({ "type": "login_with_token", "token": token }).to_string(),
    );
    assert!(d.ok);
    let polled = s.poll_transport_requests();
    let req = polled
        .requests
        .into_iter()
        .find(|r| r.url.ends_with("/v1/auth/session"))
        .unwrap();
    let body = serde_json::json!({
        "authenticated": true,
        "userId": user_id,
        "tenantId": format!("tenant-{user_id}"),
        "workspaceId": workspace_id,
        "csrfToken": format!("csrf-{user_id}"),
    })
    .to_string();
    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(body),
        error: None,
    });
    assert!(sub.ok && !sub.ignored_stale);
    let evts = s.poll_events();
    assert!(evts.events.iter().any(|e| e.kind == "session_verified"));
}

#[test]
fn f1_01_01_logout_during_file_pick_rejects_snapshot_and_cleans_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let snap = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s01", b"logout-during-pick");

    // Logout occurs while user is in file picker.
    let _ = s.dispatch_json(r#"{"type":"logout_and_purge","reason":"user_logout"}"#);
    let action = build_chunked_upload_action("att-s01", &path, 18, &sha, &snap);
    let resp = s.dispatch_json(&action);
    assert!(
        !resp.ok,
        "upload after logout during file pick must fail closed"
    );
    assert!(
        !path.exists(),
        "staged temp file must be cleaned up on rejection"
    );
    assert_eq!(s.app.chat.attachments.len(), 0);
}

#[test]
fn f1_01_02_logout_during_hash_rejects_dispatch_and_cleans_staged_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let snap = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s02", b"logout-during-hash-bytes");

    // Logout happens during background SHA-256 hashing, then user logs back in on same session.
    let _ = s.dispatch_json(r#"{"type":"logout_and_purge","reason":"user_logout"}"#);
    let _ = s.poll_transport_requests();
    authenticate_session_with_principal(&mut s, "tok-a2", "user-a", "ws-a");

    // Stale pre-logout snapshot arrives with old session_epoch / draft_identity.
    let action = build_chunked_upload_action("att-s02", &path, 24, &sha, &snap);
    let resp = s.dispatch_json(&action);
    assert!(
        !resp.ok,
        "stale pre-logout snapshot must fail closed even after re-login"
    );
    assert!(!path.exists(), "staged temp file must be cleaned up");
    assert_eq!(s.app.chat.attachments.len(), 0);
}

#[test]
fn f1_01_03_origin_a_to_b_during_hash_rejects_upload_on_b_and_cleans_file() {
    let mut sa = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut sa, "tok-a", "user-a", "ws-a");
    let snap_a = sa.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s03", b"origin-a-to-b-payload");

    let mut sb = IosSession::new("https://b.example.com").unwrap();
    authenticate_session_with_principal(&mut sb, "tok-b", "user-b", "ws-b");

    let action = build_chunked_upload_action("att-s03", &path, 21, &sha, &snap_a);
    let resp = sb.dispatch_json(&action);
    assert!(!resp.ok, "Origin A snapshot must never upload to Origin B");
    assert!(!path.exists(), "staged temp file must be cleaned up");
    assert!(sb.poll_transport_requests().requests.is_empty());
}

#[test]
fn f1_01_04_origin_a_to_b_to_a_rejects_stale_a_attachment_snapshot() {
    let mut sa1 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut sa1, "tok-a1", "user-a", "ws-a");
    let snap_a1 = sa1.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s04", b"origin-a-b-a-payload");

    let _sb = IosSession::new("https://b.example.com").unwrap();
    let mut sa2 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut sa2, "tok-a2", "user-a", "ws-a");

    let action = build_chunked_upload_action("att-s04", &path, 20, &sha, &snap_a1);
    let resp = sa2.dispatch_json(&action);
    assert!(
        !resp.ok,
        "A->B->A must reject first A's attachment snapshot via sessionInstanceId"
    );
    assert!(!path.exists(), "staged temp file must be cleaned up");
    assert!(sa2.poll_transport_requests().requests.is_empty());
}

#[test]
fn f1_01_05_principal_switch_rejects_attachment_snapshot_and_cleans_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-alice", "alice", "ws-alice");
    let snap_alice = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s05", b"alice-secret-doc");

    // Principal switches to Bob on the same origin.
    authenticate_session_with_principal(&mut s, "tok-bob", "bob", "ws-bob");
    let action = build_chunked_upload_action("att-s05", &path, 16, &sha, &snap_alice);
    let resp = s.dispatch_json(&action);
    assert!(
        !resp.ok,
        "Alice's attachment snapshot must be rejected under Bob's principal"
    );
    assert!(!path.exists(), "staged temp file must be cleaned up");
    assert_eq!(s.app.chat.attachments.len(), 0);
}

#[test]
fn f1_01_06_chat_channel_switch_rejects_attachment_snapshot_and_in_flight_upload() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let _ = s.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-1"}"#);
    let snap_ch1 = s.capture_attachment_operation_snapshot().unwrap();
    let (path1, sha1) = make_staged_temp_file("s06a", b"channel-1-file");

    // Case A: channel switches before dispatch.
    let _ = s.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-2"}"#);
    let resp = s.dispatch_json(&build_chunked_upload_action(
        "att-s06a", &path1, 14, &sha1, &snap_ch1,
    ));
    assert!(
        !resp.ok,
        "ch-1 snapshot must be rejected after switching to ch-2"
    );
    assert!(!path1.exists());

    // Case B: upload starts in ch-2, then user switches to ch-3 mid-upload before init response arrives.
    let snap_ch2 = s.capture_attachment_operation_snapshot().unwrap();
    let (path2, sha2) = make_staged_temp_file("s06b", b"channel-2-file");
    let start_resp = s.dispatch_json(&build_chunked_upload_action(
        "att-s06b", &path2, 14, &sha2, &snap_ch2,
    ));
    assert!(start_resp.ok);
    let polled = s.poll_transport_requests();
    let init_req = polled
        .requests
        .into_iter()
        .find(|r| r.url.ends_with("/v1/multimodal/uploads"))
        .unwrap();

    // Switch channel mid-upload -> purges mismatched attachment op & deletes staged file.
    let _ = s.dispatch_json(r#"{"type":"select_channel","space_id":"sp-1","channel_id":"ch-3"}"#);
    assert!(
        !path2.exists(),
        "mid-upload channel switch must delete staged file"
    );
    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: init_req.request_id,
        generation: init_req.generation,
        session_epoch: Some(init_req.session_epoch),
        identity: Some(init_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"uploadId":"up-stale"}"#.to_owned()),
        error: None,
    });
    assert!(
        sub.ignored_stale,
        "init response after channel switch must be ignored as stale"
    );
    assert!(
        !s.poll_transport_requests()
            .requests
            .iter()
            .any(|r| r.url.contains("/multimodal/uploads")),
        "no chunk upload request may be enqueued after channel switch"
    );
}

#[test]
fn f1_01_07_background_transition_fences_attachment_and_cleans_staged_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let snap = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s07", b"background-fenced");

    let _ = s.on_background();
    let resp = s.dispatch_json(&build_chunked_upload_action(
        "att-s07", &path, 17, &sha, &snap,
    ));
    assert!(
        !resp.ok,
        "background transition must fence attachment upload"
    );
    assert!(
        !path.exists(),
        "staged temp file must be deleted on background fence rejection"
    );
}

#[test]
fn f1_01_08_session_recreation_rejects_old_attachment_snapshot() {
    let mut s1 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s1, "tok-a", "user-a", "ws-a");
    let snap1 = s1.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s08", b"recreated-session");
    drop(s1);

    let mut s2 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s2, "tok-a", "user-a", "ws-a");
    let resp = s2.dispatch_json(&build_chunked_upload_action(
        "att-s08", &path, 17, &sha, &snap1,
    ));
    assert!(
        !resp.ok,
        "recreated session must reject previous session's snapshot"
    );
    assert!(!path.exists());
}

#[test]
fn f1_01_09_auth_revocation_before_upload_start_rejects_and_cleans_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let snap = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s09", b"revoked-before-start");

    // Trigger 401 revocation via load_workspace response.
    let _ = s.dispatch_json(r#"{"type":"load_workspace"}"#);
    let req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .next()
        .unwrap();
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity),
        status: 401,
        headers: BTreeMap::new(),
        body: Some(r#"{"error":"UNAUTHORIZED"}"#.to_owned()),
        error: None,
    });
    let _ = s.poll_events();

    let resp = s.dispatch_json(&build_chunked_upload_action(
        "att-s09", &path, 20, &sha, &snap,
    ));
    assert!(!resp.ok, "auth revocation before upload start must reject");
    assert!(!path.exists());
}

#[test]
fn f1_01_10_auth_revocation_mid_upload_aborts_and_cleans_staged_file() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");
    let snap = s.capture_attachment_operation_snapshot().unwrap();
    let (path, sha) = make_staged_temp_file("s10", b"revoked-mid-upload");

    let start = s.dispatch_json(&build_chunked_upload_action(
        "att-s10", &path, 18, &sha, &snap,
    ));
    assert!(start.ok);
    let init_req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.url.ends_with("/v1/multimodal/uploads"))
        .unwrap();
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: init_req.request_id,
        generation: init_req.generation,
        session_epoch: Some(init_req.session_epoch),
        identity: Some(init_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"uploadId":"up-mid-revoke"}"#.to_owned()),
        error: None,
    });
    let chunk_req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.url.contains("/chunks/0"))
        .unwrap();

    // Server returns 401 mid-upload on chunk 0.
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: chunk_req.request_id,
        generation: chunk_req.generation,
        session_epoch: Some(chunk_req.session_epoch),
        identity: Some(chunk_req.identity),
        status: 401,
        headers: BTreeMap::new(),
        body: Some(r#"{"error":"SESSION_REVOKED"}"#.to_owned()),
        error: None,
    });
    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "session_verification_failed")
    );
    assert!(s.snapshot().reauth_required);
    assert!(
        !path.exists(),
        "mid-upload 401 revocation must delete staged file"
    );
    assert!(s.poll_transport_requests().requests.is_empty());
}

#[test]
fn f1_01_11_stale_attachment_callback_arriving_on_new_session_discarded() {
    let mut s1 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s1, "tok-1", "user-1", "ws-1");
    let snap1 = s1.capture_attachment_operation_snapshot().unwrap();
    let (path1, sha1) = make_staged_temp_file("s11", b"stale-callback-file");
    assert!(
        s1.dispatch_json(&build_chunked_upload_action(
            "att-s11", &path1, 19, &sha1, &snap1
        ))
        .ok
    );
    let init_req_1 = s1
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.url.ends_with("/v1/multimodal/uploads"))
        .unwrap();

    // New session s2 is created on same origin.
    let mut s2 = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s2, "tok-2", "user-2", "ws-2");

    // Stale HTTP response from s1 arrives on s2 -> discarded cleanly.
    let sub = s2.submit_transport_response(IosTransportResponse {
        request_id: init_req_1.request_id,
        generation: init_req_1.generation,
        session_epoch: Some(init_req_1.session_epoch),
        identity: Some(init_req_1.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"uploadId":"up-from-s1"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ignored_stale);
    assert_eq!(s2.app.chat.attachments.len(), 0);
    assert!(s2.poll_transport_requests().requests.is_empty());
    drop(s1);
    assert!(!path1.exists(), "dropping s1 must clean up its staged file");
}

// ============================================================================
// R8-Final F1-02: Temporary Attachment File TOCTOU & Deterministic Cleanup
// ============================================================================

#[test]
fn f1_02_01_toctou_size_hash_and_symlink_verification_in_64kib_chunks() {
    let payload = vec![0x5Au8; 150 * 1024]; // 150 KiB (> 2 x 64 KiB stream buffers)
    let (path, sha) = make_staged_temp_file("toctou", &payload);

    // Valid slice passes.
    let verified = client_app_ios::verify_staged_attachment_slice(
        &path.to_string_lossy(),
        0,
        payload.len() as u64,
        payload.len() as u64,
        &sha,
    )
    .expect("valid staged file slice must pass TOCTOU check");
    assert_eq!(verified.len(), payload.len());

    // Tampered hash fails closed.
    let bad_hash = client_app_ios::verify_staged_attachment_slice(
        &path.to_string_lossy(),
        0,
        payload.len() as u64,
        payload.len() as u64,
        &"0".repeat(64),
    );
    assert!(bad_hash.is_err());

    // Tampered size fails closed.
    let bad_size = client_app_ios::verify_staged_attachment_slice(
        &path.to_string_lossy(),
        0,
        payload.len() as u64,
        (payload.len() + 1) as u64,
        &sha,
    );
    assert!(bad_size.is_err());

    // Symlink fails closed.
    #[cfg(unix)]
    {
        let link_path = path.with_extension("symlink");
        let _ = std::fs::remove_file(&link_path);
        std::os::unix::fs::symlink(&path, &link_path).expect("create symlink");
        let sym_res = client_app_ios::verify_staged_attachment_slice(
            &link_path.to_string_lossy(),
            0,
            payload.len() as u64,
            payload.len() as u64,
            &sha,
        );
        assert!(
            sym_res.is_err(),
            "symlinks must be rejected by TOCTOU verifier"
        );
        let _ = std::fs::remove_file(&link_path);
    }

    assert!(client_app_ios::cleanup_staged_attachment_file(
        &path.to_string_lossy()
    ));
    assert!(!path.exists());
}

#[test]
fn f1_02_02_deterministic_cleanup_across_all_upload_lifecycle_paths() {
    // Path 1: Normal completion deletes staged file.
    {
        let mut s = IosSession::new("https://a.example.com").unwrap();
        authenticate_session_with_principal(&mut s, "tok", "u1", "ws1");
        let snap = s.capture_attachment_operation_snapshot().unwrap();
        let (path, sha) = make_staged_temp_file("cleanup-ok", b"hello-complete");
        assert!(
            s.dispatch_json(&build_chunked_upload_action(
                "att-ok", &path, 14, &sha, &snap
            ))
            .ok
        );
        let init_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: init_req.request_id,
            generation: init_req.generation,
            session_epoch: Some(init_req.session_epoch),
            identity: Some(init_req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(r#"{"uploadId":"up-ok"}"#.to_owned()),
            error: None,
        });
        let chunk_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: chunk_req.request_id,
            generation: chunk_req.generation,
            session_epoch: Some(chunk_req.session_epoch),
            identity: Some(chunk_req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(r#"{}"#.to_owned()),
            error: None,
        });
        let complete_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: complete_req.request_id,
            generation: complete_req.generation,
            session_epoch: Some(complete_req.session_epoch),
            identity: Some(complete_req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(r#"{"artifactId":"art-ok"}"#.to_owned()),
            error: None,
        });
        assert!(!path.exists(), "normal completion must delete staged file");
    }

    // Path 2: Upload init JSON error deletes staged file.
    {
        let mut s = IosSession::new("https://a.example.com").unwrap();
        authenticate_session_with_principal(&mut s, "tok", "u1", "ws1");
        let snap = s.capture_attachment_operation_snapshot().unwrap();
        let (path, sha) = make_staged_temp_file("cleanup-init-json", b"init-json-err");
        assert!(
            s.dispatch_json(&build_chunked_upload_action(
                "att-ij", &path, 13, &sha, &snap
            ))
            .ok
        );
        let init_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: init_req.request_id,
            generation: init_req.generation,
            session_epoch: Some(init_req.session_epoch),
            identity: Some(init_req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some("not-json".to_owned()),
            error: None,
        });
        assert!(
            !path.exists(),
            "init JSON parse error must delete staged file"
        );
    }

    // Path 3: Upload init HTTP 400 error deletes staged file.
    {
        let mut s = IosSession::new("https://a.example.com").unwrap();
        authenticate_session_with_principal(&mut s, "tok", "u1", "ws1");
        let snap = s.capture_attachment_operation_snapshot().unwrap();
        let (path, sha) = make_staged_temp_file("cleanup-init-400", b"init-http-err");
        assert!(
            s.dispatch_json(&build_chunked_upload_action(
                "att-i4", &path, 13, &sha, &snap
            ))
            .ok
        );
        let init_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: init_req.request_id,
            generation: init_req.generation,
            session_epoch: Some(init_req.session_epoch),
            identity: Some(init_req.identity),
            status: 400,
            headers: BTreeMap::new(),
            body: Some(r#"{"error":"BAD_REQUEST"}"#.to_owned()),
            error: None,
        });
        assert!(
            !path.exists(),
            "init HTTP 400 error must delete staged file"
        );
    }

    // Path 4: Chunk upload transport error deletes staged file.
    {
        let mut s = IosSession::new("https://a.example.com").unwrap();
        authenticate_session_with_principal(&mut s, "tok", "u1", "ws1");
        let snap = s.capture_attachment_operation_snapshot().unwrap();
        let (path, sha) = make_staged_temp_file("cleanup-chunk-err", b"chunk-err");
        assert!(
            s.dispatch_json(&build_chunked_upload_action(
                "att-ce", &path, 9, &sha, &snap
            ))
            .ok
        );
        let init_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: init_req.request_id,
            generation: init_req.generation,
            session_epoch: Some(init_req.session_epoch),
            identity: Some(init_req.identity),
            status: 200,
            headers: BTreeMap::new(),
            body: Some(r#"{"uploadId":"up-ce"}"#.to_owned()),
            error: None,
        });
        let chunk_req = s
            .poll_transport_requests()
            .requests
            .into_iter()
            .next()
            .unwrap();
        let _ = s.submit_transport_response(IosTransportResponse {
            request_id: chunk_req.request_id,
            generation: chunk_req.generation,
            session_epoch: Some(chunk_req.session_epoch),
            identity: Some(chunk_req.identity),
            status: 0,
            headers: BTreeMap::new(),
            body: None,
            error: Some("network_reset".to_owned()),
        });
        assert!(!path.exists(), "chunk upload error must delete staged file");
    }

    // Path 5: Explicit cancellation deletes staged file.
    {
        let mut s = IosSession::new("https://a.example.com").unwrap();
        authenticate_session_with_principal(&mut s, "tok", "u1", "ws1");
        let snap = s.capture_attachment_operation_snapshot().unwrap();
        let (path, sha) = make_staged_temp_file("cleanup-cancel", b"cancel-me");
        assert!(
            s.dispatch_json(&build_chunked_upload_action(
                "att-cancel",
                &path,
                9,
                &sha,
                &snap
            ))
            .ok
        );
        let _ = s.dispatch_json(
            &serde_json::json!({
                "type": "cancel_attachment_upload",
                "local_id": "att-cancel",
                "attachment_operation_id": snap.attachment_operation_id,
            })
            .to_string(),
        );
        assert!(
            !path.exists(),
            "explicit cancellation must delete staged file"
        );
    }
}

// ============================================================================
// R8-Final F1-03: Swift Session Management & Attachment Staging Re-Audit Invariants
// ============================================================================

#[test]
fn f1_03_swift_session_management_and_attachment_staging_invariants() {
    let bridge = include_str!("../../../ios/AiAgentSpaces/RustBridge.swift");
    let adapter = include_str!("../../../ios/AiAgentSpaces/IosTransportAdapter.swift");
    let staging = include_str!("../../../ios/AiAgentSpaces/AttachmentStagingStore.swift");

    // F1-01 & F1-02: Snapshot capture, dedicated staging subdir, 64 KiB streaming, orphan sweep, termination cleanup.
    assert!(bridge.contains("aiagent_ios_capture_attachment_snapshot_json"));
    assert!(bridge.contains("AttachmentStagingStore"));
    assert!(bridge.contains("sweepOrphansOnLaunch()"));
    assert!(bridge.contains("willTerminateNotification"));
    assert!(staging.contains("aiagent-attachment-staging"));
    assert!(staging.contains("64 * 1024"));
    assert!(staging.contains("readVerifiedChunkSlice"));
    assert!(staging.contains(".typeRegular"));
    assert!(staging.contains("isExcludedFromBackup"));

    // F1-03: Monotonic bridgeSessionEpoch + sessionInstanceId / transportInstanceId checks on MainActor callbacks.
    assert!(bridge.contains("bridgeSessionEpoch"));
    assert!(bridge.contains("activeSessionInstanceId"));
    assert!(bridge.contains("activeTransportInstanceId"));
    assert!(bridge.contains("failPendingAuthCompletion"));
    assert!(adapter.contains("rejected_origin_identity_mismatch"));
    assert!(adapter.contains("cancelBeforeOnStateQueue"));

    // F1-05: Swift Task Control dispatch methods.
    assert!(bridge.contains("func cancelTask("));
    assert!(bridge.contains("func reconcileTaskStatus("));
}

// ============================================================================
// R8-Final F1-05: iOS Task Control Real Backend Wiring & Reconciliation
// ============================================================================

#[test]
fn f1_05_01_task_control_unauthorized_unverified_rejected_fail_closed() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    let resp = s.dispatch_json(r#"{"type":"cancel_task","task_id":"task-unauth"}"#);
    assert!(
        !resp.ok,
        "unverified session must reject cancel_task fail-closed"
    );
    assert!(s.poll_transport_requests().requests.is_empty());
    assert!(s.task_controls.is_empty());
}

#[test]
fn f1_05_02_task_control_double_tap_idempotent_and_no_local_success() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");

    let d1 = s.dispatch_json(r#"{"type":"emergency_stop_task","task_id":"task-42"}"#);
    assert!(d1.ok);
    assert_eq!(d1.effect_count, 1);
    // Must be Cancelling (in-flight), NEVER Cancelled before backend confirms!
    assert_eq!(
        s.task_controls["task-42"].status,
        client_app_ios::IosTaskControlStatus::Cancelling
    );

    // Double-tap while in-flight is idempotent and enqueues 0 extra HTTP requests.
    let d2 = s.dispatch_json(r#"{"type":"cancel_task","task_id":"task-42"}"#);
    assert!(d2.ok);
    assert_eq!(d2.effect_count, 0);

    let polled = s.poll_transport_requests();
    assert_eq!(polled.requests.len(), 1);
    let req = &polled.requests[0];
    assert_eq!(req.method, "POST");
    assert!(req.url.ends_with("/v1/tasks/task-42/cancel"));

    let sub = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id.clone(),
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity.clone()),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"taskId":"task-42","state":"CANCELLED"}"#.to_owned()),
        error: None,
    });
    assert!(sub.ok);
    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "task_control_confirmed")
    );
    assert_eq!(
        s.task_controls["task-42"].status,
        client_app_ios::IosTaskControlStatus::Cancelled
    );

    // Tap again after Confirmed Cancelled is still idempotent.
    let d3 = s.dispatch_json(r#"{"type":"stop_task","task_id":"task-42"}"#);
    assert!(d3.ok && d3.effect_count == 0);
    assert!(s.poll_transport_requests().requests.is_empty());
}

#[test]
fn f1_05_03_task_control_backend_403_404_rejection_never_shows_success() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");

    // 403 rejection
    assert!(
        s.dispatch_json(r#"{"type":"cancel_task","task_id":"task-forbidden"}"#)
            .ok
    );
    let req403 = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .next()
        .unwrap();
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req403.request_id,
        generation: req403.generation,
        session_epoch: Some(req403.session_epoch),
        identity: Some(req403.identity),
        status: 403,
        headers: BTreeMap::new(),
        body: Some(r#"{"error":"FORBIDDEN"}"#.to_owned()),
        error: None,
    });
    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "task_control_rejected")
    );
    assert!(matches!(
        s.task_controls["task-forbidden"].status,
        client_app_ios::IosTaskControlStatus::Rejected { status: 403, .. }
    ));

    // 404 rejection (another user's task)
    assert!(
        s.dispatch_json(r#"{"type":"cancel_task","task_id":"task-other-user"}"#)
            .ok
    );
    let req404 = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .next()
        .unwrap();
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req404.request_id,
        generation: req404.generation,
        session_epoch: Some(req404.session_epoch),
        identity: Some(req404.identity),
        status: 404,
        headers: BTreeMap::new(),
        body: Some(r#"{"error":"NOT_FOUND"}"#.to_owned()),
        error: None,
    });
    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "task_control_rejected")
    );
    assert!(matches!(
        s.task_controls["task-other-user"].status,
        client_app_ios::IosTaskControlStatus::Rejected { status: 404, .. }
    ));
}

#[test]
fn f1_05_04_task_control_outcome_unknown_and_reconnect_reconciliation() {
    let mut s = IosSession::new("https://a.example.com").unwrap();
    authenticate_session_with_principal(&mut s, "tok-a", "user-a", "ws-a");

    assert!(
        s.dispatch_json(r#"{"type":"cancel_task","task_id":"task-uncertain"}"#)
            .ok
    );
    let req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .next()
        .unwrap();
    // Transport timeout -> OutcomeUnknown (NEVER Cancelled!)
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: req.request_id,
        generation: req.generation,
        session_epoch: Some(req.session_epoch),
        identity: Some(req.identity),
        status: 0,
        headers: BTreeMap::new(),
        body: None,
        error: Some("NSURLErrorDomain(-1001)".to_owned()),
    });
    let evts = s.poll_events();
    assert!(
        evts.events
            .iter()
            .any(|e| e.kind == "task_control_outcome_unknown")
    );
    assert!(matches!(
        s.task_controls["task-uncertain"].status,
        client_app_ios::IosTaskControlStatus::OutcomeUnknown { .. }
    ));

    // Reconnect (verify_session_with_server -> 200 OK) automatically enqueues GET /v1/tasks/task-uncertain.
    let _ = s.verify_session_with_server(Some("tok-a".to_owned()), None, None);
    let verify_req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .next()
        .unwrap();
    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: verify_req.request_id,
        generation: verify_req.generation,
        session_epoch: Some(verify_req.session_epoch),
        identity: Some(verify_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"authenticated":true,"userId":"user-a","tenantId":"tenant-user-a","workspaceId":"ws-a"}"#.to_owned()),
        error: None,
    });
    let _ = s.poll_events();

    let reconcile_req = s
        .poll_transport_requests()
        .requests
        .into_iter()
        .find(|r| r.method == "GET" && r.url.ends_with("/v1/tasks/task-uncertain"))
        .expect("reconnect must automatically enqueue GET /v1/tasks/{task_id} reconciliation");

    let _ = s.submit_transport_response(IosTransportResponse {
        request_id: reconcile_req.request_id,
        generation: reconcile_req.generation,
        session_epoch: Some(reconcile_req.session_epoch),
        identity: Some(reconcile_req.identity),
        status: 200,
        headers: BTreeMap::new(),
        body: Some(r#"{"schemaVersion":"1.0","id":"task-uncertain","state":"CANCELLED","run":{"state":"CANCELLED"}}"#.to_owned()),
        error: None,
    });
    let rec_evts = s.poll_events();
    assert!(
        rec_evts
            .events
            .iter()
            .any(|e| e.kind == "task_control_reconciled")
    );
    assert_eq!(
        s.task_controls["task-uncertain"].status,
        client_app_ios::IosTaskControlStatus::Cancelled
    );
}

#[test]
fn r10_0_02_security_purge_and_revoke_effects_never_drop_past_64_and_require_ack() {
    use client_app_ios::{IosSecurityEffectsAck, IosSession};

    let mut session =
        IosSession::new_with_url_session_queue("https://spaces.example.com").expect("session");

    // Enqueue 100 distinct KV purge prefixes and 100 object URLs (> old 64 cap), plus duplicates
    for i in 0..100usize {
        session.enqueue_kv_purge_prefix(&format!("tenant-a:prefix-{i:03}"));
        session.enqueue_kv_purge_prefix(&format!("tenant-a:prefix-{i:03}")); // duplicate
        session.enqueue_revoked_object_urls(&[
            format!("blob:https://spaces.example.com/{i:03}"),
            format!("blob:https://spaces.example.com/{i:03}"),
        ]);
    }
    session.pending_secret_store_purge = true;

    // Poll returns all 100 items non-destructively (simulating host failure / retry)
    let poll1 = session.poll_events();
    assert!(poll1.pending_security_effects.purge_secret_store);
    assert!(!poll1.pending_security_effects.purge_all_kv);
    assert_eq!(poll1.pending_security_effects.purge_kv_prefixes.len(), 100);
    assert_eq!(poll1.pending_security_effects.revoke_object_urls.len(), 100);

    // Without ACK, a second poll (e.g. after background/resume) still delivers all 100 items
    let _ = session.on_background();
    let _ = session.on_resume();
    let poll2 = session.poll_events();
    assert_eq!(poll2.pending_security_effects.purge_kv_prefixes.len(), 100);
    assert_eq!(poll2.pending_security_effects.revoke_object_urls.len(), 100);

    // Missing generation fails closed (never clears purge_secret_store)
    let ignored = session.ack_security_effects(&IosSecurityEffectsAck {
        purged_secret_store: true,
        ..Default::default()
    });
    assert!(ignored.purge_secret_store);

    // Partial ACK with matching generation clears only acknowledged entries
    let remaining = session.ack_security_effects(&IosSecurityEffectsAck {
        session_instance_id: poll2.pending_security_effects.session_instance_id.clone(),
        generation: Some(poll2.pending_security_effects.generation),
        purged_secret_store: true,
        purged_all_kv: false,
        purged_kv_prefixes: (0..40).map(|i| format!("tenant-a:prefix-{i:03}")).collect(),
        revoked_object_urls: (0..50)
            .map(|i| format!("blob:https://spaces.example.com/{i:03}"))
            .collect(),
        ..Default::default()
    });
    assert!(!remaining.purge_secret_store);
    assert_eq!(remaining.purge_kv_prefixes.len(), 60);
    assert_eq!(remaining.revoke_object_urls.len(), 50);

    // Pushing past 256 unacknowledged KV prefixes escalates fail-closed to purge_all_kv
    for i in 100..360usize {
        session.enqueue_kv_purge_prefix(&format!("tenant-b:prefix-{i:03}"));
    }
    let escalated = session.pending_security_effects();
    assert!(escalated.purge_all_kv);
    assert!(escalated.purge_kv_prefixes.is_empty());

    // Full ACK clears escalated purge_all_kv
    let cleared = session.ack_security_effects(&IosSecurityEffectsAck {
        session_instance_id: escalated.session_instance_id.clone(),
        generation: Some(escalated.generation),
        purged_secret_store: false,
        purged_all_kv: true,
        purged_kv_prefixes: Vec::new(),
        revoked_object_urls: escalated.revoke_object_urls,
        ..Default::default()
    });
    assert!(!cleared.purge_all_kv);
    assert!(cleared.purge_kv_prefixes.is_empty());
    assert!(cleared.revoke_object_urls.is_empty());
}
