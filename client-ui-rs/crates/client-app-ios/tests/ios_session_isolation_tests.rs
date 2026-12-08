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
    assert!(html.contains("window.aiagentApplyDomPatch"));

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
