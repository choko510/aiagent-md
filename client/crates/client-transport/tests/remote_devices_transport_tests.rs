use client_transport::{
    AuthCredentials, DeviceCapabilitiesDto, DeviceConsentUpdateRequestDto, DeviceDetailResponseDto,
    DevicePairApproveRequestDto, DevicePairAttachRequestDto, DevicePairStartRequestDto,
    DevicePairStartResponseDto, DevicesListResponseDto, ProductClient, ProductClientConfig,
    ProductOrigin, ROUTE_DEVICES, ROUTE_DEVICES_CAPABILITIES, ROUTE_DEVICES_PAIR_APPROVE,
    ROUTE_DEVICES_PAIR_ATTACH, ROUTE_DEVICES_PAIR_START, RemoteDeviceTaskSubmitRequestDto,
    TransportError, route_device_consents, route_device_control, route_device_detail,
    route_device_dispatches,
};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::Arc;
use std::thread;
use std::time::Duration;

fn spawn_test_server<F>(max_requests: usize, handler: F) -> (String, thread::JoinHandle<()>)
where
    F: Fn(&str, &str, &[(String, String)], &str) -> (u16, Vec<(String, String)>, Vec<u8>)
        + Send
        + Sync
        + 'static,
{
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let addr = listener.local_addr().expect("local addr");
    let handler = Arc::new(handler);
    let handle = thread::spawn(move || {
        for _ in 0..max_requests {
            let (mut stream, _) = match listener.accept() {
                Ok(conn) => conn,
                Err(_) => break,
            };
            let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
            let mut reader = BufReader::new(stream.try_clone().expect("clone"));
            let mut request_line = String::new();
            if reader.read_line(&mut request_line).unwrap_or(0) == 0 {
                continue;
            }
            let mut parts = request_line.split_whitespace();
            let method = parts.next().unwrap_or("GET").to_string();
            let path = parts.next().unwrap_or("/").to_string();
            let mut headers = Vec::new();
            let mut content_length: usize = 0;
            loop {
                let mut line = String::new();
                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                    break;
                }
                let trimmed = line.trim_end_matches(['\r', '\n']);
                if trimmed.is_empty() {
                    break;
                }
                if let Some((k, v)) = trimmed.split_once(':') {
                    let key = k.trim().to_string();
                    let val = v.trim().to_string();
                    if key.eq_ignore_ascii_case("content-length") {
                        content_length = val.parse().unwrap_or(0);
                    }
                    headers.push((key, val));
                }
            }
            let mut body_buf = vec![0u8; content_length];
            if content_length > 0 {
                let _ = reader.read_exact(&mut body_buf);
            }
            let body_str = String::from_utf8_lossy(&body_buf).to_string();
            let (status, resp_headers, resp_body) = handler(&method, &path, &headers, &body_str);
            let mut raw = format!(
                "HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n",
                resp_body.len()
            );
            for (k, v) in resp_headers {
                raw.push_str(&format!("{k}: {v}\r\n"));
            }
            raw.push_str("\r\n");
            let _ = stream.write_all(raw.as_bytes());
            let _ = stream.write_all(&resp_body);
            let _ = stream.flush();
        }
    });
    (format!("http://127.0.0.1:{}", addr.port()), handle)
}

#[test]
fn route_builders_validate_segments_and_allowed_control_actions() {
    assert_eq!(ROUTE_DEVICES, "/v1/devices");
    assert_eq!(ROUTE_DEVICES_CAPABILITIES, "/v1/devices/capabilities");
    assert_eq!(ROUTE_DEVICES_PAIR_START, "/v1/devices/pair/start");
    assert_eq!(ROUTE_DEVICES_PAIR_ATTACH, "/v1/devices/pair/attach");
    assert_eq!(ROUTE_DEVICES_PAIR_APPROVE, "/v1/devices/pair/approve");

    let dev_id = "01950000-0000-7000-8000-000000000001";
    assert_eq!(
        route_device_detail(dev_id).unwrap(),
        format!("/v1/devices/{dev_id}")
    );
    assert_eq!(
        route_device_consents(dev_id).unwrap(),
        format!("/v1/devices/{dev_id}/consents")
    );
    assert_eq!(
        route_device_dispatches(dev_id).unwrap(),
        format!("/v1/devices/{dev_id}/dispatches")
    );
    assert_eq!(
        route_device_control(dev_id, "pause").unwrap(),
        format!("/v1/devices/{dev_id}/pause")
    );
    assert_eq!(
        route_device_control(dev_id, "emergency-stop").unwrap(),
        format!("/v1/devices/{dev_id}/emergency-stop")
    );
    assert!(route_device_control(dev_id, "exec-shell").is_err());
    assert!(route_device_detail("../admin").is_err());
}

#[test]
fn pairing_dtos_redact_pairing_token_hex_in_debug() {
    let secret = "deadbeef".repeat(8);
    let start_resp = DevicePairStartResponseDto {
        pairing_id: "p1".to_owned(),
        identity_id: "i1".to_owned(),
        device_id: "d1".to_owned(),
        pairing_token_hex: secret.clone(),
        expires_at: "2026-12-10T09:10:00+00:00".to_owned(),
    };
    assert!(!format!("{start_resp:?}").contains(&secret));
    assert!(format!("{start_resp:?}").contains("<REDACTED>"));

    let attach_req = DevicePairAttachRequestDto {
        pairing_id: "p1".to_owned(),
        pairing_token_hex: secret.clone(),
        public_key_hex: "aa".repeat(32),
        binding_digest_hex: "bb".repeat(32),
    };
    assert!(!format!("{attach_req:?}").contains(&secret));
    assert!(format!("{attach_req:?}").contains("<REDACTED>"));
}

#[test]
fn non_loopback_plaintext_http_origin_is_rejected_fail_closed() {
    let err = ProductOrigin::parse("http://remote-windows-gateway.example.com").unwrap_err();
    assert!(matches!(err, TransportError::InvalidOrigin(_)));
}

#[test]
fn dto_schemas_match_exact_python_device_routes_json() {
    let caps_json = r#"{
        "state": "READY_DEV",
        "enabled": true,
        "reason": "ok",
        "realDriversFlagEnabled": true,
        "managementAvailable": true,
        "profile": "development",
        "realDriversDefaultOff": true,
        "realDriversWired": true,
        "mode": "live_relay",
        "productionReady": false
    }"#;
    let caps: DeviceCapabilitiesDto = serde_json::from_str(caps_json).expect("parse capabilities");
    assert!(caps.enabled && caps.management_available && !caps.production_ready);

    let list_json = r#"{"devices":[{
        "deviceId": "01950000-0000-7000-8000-000000000001",
        "identityId": "01950000-0000-7000-8000-000000000002",
        "displayName": "Win11-Box",
        "origin": "https://win11.local",
        "deviceClaimEpoch": 4,
        "connectionGeneration": 2,
        "revocationGeneration": 1,
        "online": true,
        "paused": false,
        "emergencyStopped": false,
        "revoked": false,
        "lastSeenAt": "2026-12-10T09:00:00+00:00",
        "updatedAt": "2026-12-10T09:01:00+00:00"
    }]}"#;
    let list: DevicesListResponseDto = serde_json::from_str(list_json).expect("parse devices");
    assert_eq!(list.devices.len(), 1);
    assert_eq!(list.devices[0].display_name, "Win11-Box");

    let detail_json = r#"{
        "device": {
            "deviceId": "01950000-0000-7000-8000-000000000001",
            "identityId": "01950000-0000-7000-8000-000000000002",
            "displayName": "Win11-Box",
            "origin": "https://win11.local",
            "deviceClaimEpoch": 4,
            "connectionGeneration": 2,
            "revocationGeneration": 1,
            "online": true,
            "paused": false,
            "emergencyStopped": false,
            "revoked": false,
            "lastSeenAt": null,
            "updatedAt": null
        },
        "consents": [{
            "capabilityKind": "desktop_ocr",
            "granted": true,
            "targetScope": {"app": "Code.exe"},
            "consentVersion": 2,
            "expiresAt": "2026-12-10T10:00:00+00:00",
            "revokedAt": null,
            "updatedAt": "2026-12-10T09:00:00+00:00"
        }],
        "dispatches": [{
            "dispatchId": "disp-1",
            "toolIntentId": "ti-1",
            "operation": "desktop_ocr",
            "status": "UNKNOWN",
            "windowIdentity": "hwnd:42",
            "windowGeneration": 7,
            "receiptRef": null,
            "expiresAt": null,
            "createdAt": "2026-12-10T09:00:00+00:00",
            "updatedAt": "2026-12-10T09:01:00+00:00"
        }],
        "unknownCount": 1
    }"#;
    let detail: DeviceDetailResponseDto = serde_json::from_str(detail_json).expect("parse detail");
    assert_eq!(detail.unknown_count, 1);
    assert_eq!(detail.consents[0].capability_kind, "desktop_ocr");
    assert_eq!(detail.dispatches[0].status, "UNKNOWN");
}

#[test]
fn product_client_executes_remote_device_rest_lifecycle_over_http() {
    let dev_id = "01950000-0000-7000-8000-000000000001";
    let (base_url, handle) = spawn_test_server(7, move |method, path, headers, body| {
        // Every request must carry Authorization header.
        let has_auth = headers
            .iter()
            .any(|(k, v)| k.eq_ignore_ascii_case("authorization") && v == "Bearer aiag_test_tok");
        assert!(has_auth, "missing bearer auth header on {method} {path}");

        match (method, path) {
            ("GET", "/v1/devices") => (
                200,
                vec![],
                format!(
                    r#"{{"devices":[{{"deviceId":"{dev_id}","identityId":"id-1","displayName":"WinPC","origin":"https://win.local","deviceClaimEpoch":1,"connectionGeneration":1,"revocationGeneration":0,"online":true,"paused":false,"emergencyStopped":false,"revoked":false,"lastSeenAt":null,"updatedAt":null}}]}}"#
                )
                .into_bytes(),
            ),
            ("POST", "/v1/devices/pair/start") => {
                assert!(body.contains("\"displayName\":\"WinPC\""));
                assert!(!body.contains("deviceId"));
                (
                    200,
                    vec![],
                    format!(
                        r#"{{"pairingId":"pair-1","identityId":"id-1","deviceId":"{dev_id}","pairingTokenHex":"{}","expiresAt":"2026-12-10T09:10:00+00:00"}}"#,
                        "ab".repeat(32)
                    )
                    .into_bytes(),
                )
            }
            ("POST", "/v1/devices/pair/approve") => {
                assert!(body.contains("\"verificationCode\":\"123456\""));
                (
                    200,
                    vec![],
                    format!(
                        r#"{{"pairingId":"pair-1","state":"CONSUMED","device":{{"deviceId":"{dev_id}","identityId":"id-1","displayName":"WinPC","origin":"https://win.local","deviceClaimEpoch":2,"connectionGeneration":1,"revocationGeneration":0,"online":false,"paused":false,"emergencyStopped":false,"revoked":false,"lastSeenAt":null,"updatedAt":null}}}}"#
                    )
                    .into_bytes(),
                )
            }
            ("POST", p) if p == format!("/v1/devices/{dev_id}/pause") => (
                200,
                vec![],
                format!(
                    r#"{{"device":{{"deviceId":"{dev_id}","identityId":"id-1","displayName":"WinPC","origin":"https://win.local","deviceClaimEpoch":3,"connectionGeneration":1,"revocationGeneration":0,"online":true,"paused":true,"emergencyStopped":false,"revoked":false,"lastSeenAt":null,"updatedAt":null}}}}"#
                )
                .into_bytes(),
            ),
            ("POST", p) if p == format!("/v1/devices/{dev_id}/emergency-stop") => (
                200,
                vec![],
                format!(
                    r#"{{"device":{{"deviceId":"{dev_id}","identityId":"id-1","displayName":"WinPC","origin":"https://win.local","deviceClaimEpoch":4,"connectionGeneration":1,"revocationGeneration":1,"online":false,"paused":true,"emergencyStopped":true,"revoked":false,"lastSeenAt":null,"updatedAt":null}}}}"#
                )
                .into_bytes(),
            ),
            ("POST", p) if p == format!("/v1/devices/{dev_id}/consents") => {
                assert!(body.contains("\"capabilityKind\":\"desktop_ocr\""));
                (
                    200,
                    vec![],
                    r#"{"consent":{"capabilityKind":"desktop_ocr","granted":true,"targetScope":{},"consentVersion":1,"expiresAt":null,"revokedAt":null,"updatedAt":null}}"#
                        .as_bytes()
                        .to_vec(),
                )
            }
            ("POST", "/v1/tasks") => {
                let has_idem = headers
                    .iter()
                    .any(|(k, v)| k.eq_ignore_ascii_case("idempotency-key") && v == "idem-task-1");
                assert!(has_idem, "missing idempotency-key on POST /v1/tasks");
                (
                    201,
                    vec![],
                    r#"{"taskId":"task-99","runId":"run-99"}"#.as_bytes().to_vec(),
                )
            }
            _ => (404, vec![], br#"{"error":"NOT_FOUND"}"#.to_vec()),
        }
    });

    let origin = ProductOrigin::parse_allowing_loopback_http(&base_url).expect("loopback origin");
    let cfg = ProductClientConfig::new(
        origin,
        AuthCredentials::bearer("aiag_test_tok").expect("bearer"),
    );
    let client = ProductClient::new(cfg).expect("build client");

    let list = client.list_devices().expect("list_devices");
    assert_eq!(list.devices.len(), 1);

    let pair = client
        .start_device_pairing(
            &DevicePairStartRequestDto {
                device_id: None,
                display_name: "WinPC".to_owned(),
                origin: "https://win.local".to_owned(),
            },
            Some("idem-pair-1"),
        )
        .expect("start_device_pairing");
    assert_eq!(pair.pairing_id, "pair-1");

    let approved = client
        .approve_device_pairing(
            &DevicePairApproveRequestDto {
                pairing_id: "pair-1".to_owned(),
                verification_code: "123456".to_owned(),
            },
            Some("idem-approve-1"),
        )
        .expect("approve_device_pairing");
    assert_eq!(approved.state, "CONSUMED");

    let paused = client
        .pause_device(dev_id, Some("idem-pause-1"))
        .expect("pause_device");
    assert!(paused.device.paused);

    let stopped = client
        .emergency_stop_device(dev_id, Some("idem-stop-1"))
        .expect("emergency_stop_device");
    assert!(stopped.device.emergency_stopped);

    let consent = client
        .update_device_consent(
            dev_id,
            &DeviceConsentUpdateRequestDto {
                capability_kind: "desktop_ocr".to_owned(),
                granted: true,
                target_scope: serde_json::json!({}),
                ttl_seconds: Some(3600),
            },
            Some("idem-consent-1"),
        )
        .expect("update_device_consent");
    assert!(consent.consent.granted);

    let task = client
        .submit_remote_device_task(
            &RemoteDeviceTaskSubmitRequestDto {
                schema_version: "1.0".to_owned(),
                goal: "Inspect remote build window".to_owned(),
                profile: Some("default".to_owned()),
                model: None,
                deadline_at: None,
            },
            "idem-task-1",
        )
        .expect("submit_remote_device_task");
    assert_eq!(task.task_id, "task-99");
    assert_eq!(task.run_id.as_deref(), Some("run-99"));

    handle.join().expect("server thread joined");
}

#[test]
fn window_generation_accepts_string_and_integer() {
    let from_str: client_transport::DeviceDispatchDto = serde_json::from_str(
        r#"{"dispatchId":"d1","toolIntentId":"ti1","operation":"click","status":"COMPLETED","windowGeneration":"gen-42"}"#,
    )
    .expect("string windowGeneration must deserialize");
    assert_eq!(from_str.window_generation.as_deref(), Some("gen-42"));

    let from_int: client_transport::DeviceDispatchDto = serde_json::from_str(
        r#"{"dispatchId":"d2","toolIntentId":"ti2","operation":"click","status":"COMPLETED","windowGeneration":7}"#,
    )
    .expect("integer windowGeneration must deserialize");
    assert_eq!(from_int.window_generation.as_deref(), Some("7"));
}
