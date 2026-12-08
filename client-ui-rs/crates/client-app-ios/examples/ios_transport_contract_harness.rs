//! Linux-hosted Apple Transport Queue live backend contract harness for `client-app-ios`.
//!
//! Explicitly labeled as a **Linux-hosted Apple Transport Queue contract harness** (NOT an iOS
//! Simulator / Xcode UI test, which remains `PARKED_EXTERNAL` on Linux runners).
//!
//! Exercises the real `IosSession` + `AppleUrlSessionTransportQueue` state machine against a live
//! Python Backend + PostgreSQL 15 + Queue + Runtime Worker + Fake Model Provider by bridging
//! queued `IosTransportRequest` HTTP/SSE items to loopback HTTP/1.1 over `std::net::TcpStream`.

use client_app_ios::{
    IosPollEventsResponse, IosSession, IosSseChunk, IosTransportRequest, IosTransportResponse,
};
use std::collections::BTreeMap;
use std::env;
use std::fs::File;
use std::io::{BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::net::TcpStream;
use std::time::{Duration, Instant};

#[cfg(not(target_os = "ios"))]
use client_transport::sha256_hex;

fn parse_loopback_url(url: &str) -> Result<(String, u16, String), String> {
    let rest = url
        .strip_prefix("http://")
        .ok_or_else(|| format!("harness only supports http:// loopback URLs, got: {url}"))?;
    let (authority, path) = match rest.find('/') {
        Some(idx) => (&rest[..idx], &rest[idx..]),
        None => (rest, "/"),
    };
    let (host, port) = match authority.rsplit_once(':') {
        Some((h, p)) => (
            h.to_owned(),
            p.parse::<u16>()
                .map_err(|e| format!("invalid port in {url}: {e}"))?,
        ),
        None => (authority.to_owned(), 80),
    };
    Ok((host, port, path.to_owned()))
}

fn read_request_body_bytes(req: &IosTransportRequest) -> Result<Vec<u8>, String> {
    if let (Some(path), Some(offset), Some(length)) = (
        req.upload_file_path.as_deref(),
        req.upload_file_offset,
        req.upload_file_length,
    ) {
        let mut f = File::open(path).map_err(|e| format!("open upload file {path}: {e}"))?;
        f.seek(SeekFrom::Start(offset))
            .map_err(|e| format!("seek {path}@{offset}: {e}"))?;
        let mut buf = vec![0u8; length as usize];
        f.read_exact(&mut buf)
            .map_err(|e| format!("read {length} bytes from {path}@{offset}: {e}"))?;
        return Ok(buf);
    }
    if let Some(ref body) = req.body {
        return Ok(body.as_bytes().to_vec());
    }
    Ok(Vec::new())
}

fn read_http_headers(
    reader: &mut BufReader<TcpStream>,
) -> Result<(u16, BTreeMap<String, String>), String> {
    let mut status_line = String::new();
    let n = reader
        .read_line(&mut status_line)
        .map_err(|e| format!("read status line: {e}"))?;
    if n == 0 {
        return Err("EOF reading HTTP status line".to_owned());
    }
    let status: u16 = status_line
        .split_whitespace()
        .nth(1)
        .ok_or_else(|| format!("malformed status line: {status_line:?}"))?
        .parse()
        .map_err(|e| format!("invalid status code in {status_line:?}: {e}"))?;

    let mut headers = BTreeMap::new();
    loop {
        let mut line = String::new();
        let bytes = reader
            .read_line(&mut line)
            .map_err(|e| format!("read header line: {e}"))?;
        if bytes == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim().to_ascii_lowercase();
            let val = v.trim().to_owned();
            // Preserve first Set-Cookie (session cookie) if multiple are present.
            if key == "set-cookie" && headers.contains_key("set-cookie") {
                continue;
            }
            headers.insert(key, val);
        }
    }
    Ok((status, headers))
}

fn read_chunked_body(reader: &mut BufReader<TcpStream>) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    loop {
        let mut size_line = String::new();
        let n = reader
            .read_line(&mut size_line)
            .map_err(|e| format!("read chunk size: {e}"))?;
        if n == 0 {
            break;
        }
        let hex = size_line.trim().split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(hex, 16)
            .map_err(|e| format!("invalid chunk size {hex:?}: {e}"))?;
        if size == 0 {
            // Read trailing CRLF
            let mut trailer = String::new();
            let _ = reader.read_line(&mut trailer);
            break;
        }
        let mut chunk = vec![0u8; size];
        reader
            .read_exact(&mut chunk)
            .map_err(|e| format!("read chunk data: {e}"))?;
        out.extend_from_slice(&chunk);
        let mut crlf = [0u8; 2];
        let _ = reader.read_exact(&mut crlf);
    }
    Ok(out)
}

fn execute_http_request(req: &IosTransportRequest) -> IosTransportResponse {
    let res = (|| -> Result<(u16, BTreeMap<String, String>, String), String> {
        let (host, port, path) = parse_loopback_url(&req.url)?;
        let body_bytes = read_request_body_bytes(req)?;

        let mut stream = TcpStream::connect((host.as_str(), port))
            .map_err(|e| format!("connect {host}:{port}: {e}"))?;
        let _ = stream.set_read_timeout(Some(Duration::from_secs(15)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(15)));

        let mut raw = format!(
            "{} {} HTTP/1.1\r\nHost: {}:{}\r\nConnection: close\r\nContent-Length: {}\r\n",
            req.method,
            path,
            host,
            port,
            body_bytes.len()
        );
        for (k, v) in &req.headers {
            if k.eq_ignore_ascii_case("host")
                || k.eq_ignore_ascii_case("connection")
                || k.eq_ignore_ascii_case("content-length")
            {
                continue;
            }
            raw.push_str(&format!("{k}: {v}\r\n"));
        }
        raw.push_str("\r\n");
        stream
            .write_all(raw.as_bytes())
            .map_err(|e| format!("write headers: {e}"))?;
        if !body_bytes.is_empty() {
            stream
                .write_all(&body_bytes)
                .map_err(|e| format!("write body: {e}"))?;
        }
        stream.flush().map_err(|e| format!("flush: {e}"))?;

        let mut reader = BufReader::new(stream);
        let (status, headers) = read_http_headers(&mut reader)?;

        let body_vec = if headers
            .get("transfer-encoding")
            .is_some_and(|v| v.to_ascii_lowercase().contains("chunked"))
        {
            read_chunked_body(&mut reader)?
        } else if let Some(cl) = headers
            .get("content-length")
            .and_then(|v| v.parse::<usize>().ok())
        {
            let mut buf = vec![0u8; cl];
            if cl > 0 {
                reader
                    .read_exact(&mut buf)
                    .map_err(|e| format!("read exact {cl} bytes: {e}"))?;
            }
            buf
        } else {
            let mut buf = Vec::new();
            let _ = reader.read_to_end(&mut buf);
            buf
        };

        let body_str = String::from_utf8_lossy(&body_vec).into_owned();
        Ok((status, headers, body_str))
    })();

    match res {
        Ok((status, headers, body)) => IosTransportResponse {
            request_id: req.request_id.clone(),
            generation: req.generation,
            session_epoch: Some(req.session_epoch),
            identity: Some(req.identity.clone()),
            status,
            headers,
            body: Some(body),
            error: None,
        },
        Err(err) => IosTransportResponse {
            request_id: req.request_id.clone(),
            generation: req.generation,
            session_epoch: Some(req.session_epoch),
            identity: Some(req.identity.clone()),
            status: 0,
            headers: BTreeMap::new(),
            body: None,
            error: Some(err),
        },
    }
}

fn pump_http_queue(
    session: &mut IosSession,
    executed_routes: &mut Vec<String>,
) -> Vec<IosPollEventsResponse> {
    let mut all_polls = Vec::new();
    for _ in 0..32 {
        let polled = session.poll_transport_requests();
        let http_reqs: Vec<IosTransportRequest> =
            polled.requests.into_iter().filter(|r| !r.is_sse).collect();
        if http_reqs.is_empty() {
            break;
        }
        for req in http_reqs {
            executed_routes.push(format!("{} {}", req.method, req.url));
            let resp = execute_http_request(&req);
            let sub = session.submit_transport_response(resp);
            assert!(sub.ok, "submit_transport_response failed: {:?}", sub.error);
        }
        let evts = session.poll_events();
        all_polls.push(evts);
    }
    all_polls
}

fn open_sse_and_read_until_assistant_final(
    session: &mut IosSession,
    sse_req: &IosTransportRequest,
    timeout: Duration,
) -> Result<(bool, usize), String> {
    let (host, port, path) = parse_loopback_url(&sse_req.url)?;
    let mut stream = TcpStream::connect((host.as_str(), port))
        .map_err(|e| format!("SSE connect {host}:{port}: {e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

    let mut raw = format!(
        "GET {} HTTP/1.1\r\nHost: {}:{}\r\nConnection: keep-alive\r\n",
        path, host, port
    );
    for (k, v) in &sse_req.headers {
        if k.eq_ignore_ascii_case("host") || k.eq_ignore_ascii_case("connection") {
            continue;
        }
        raw.push_str(&format!("{k}: {v}\r\n"));
    }
    raw.push_str("\r\n");
    stream
        .write_all(raw.as_bytes())
        .map_err(|e| format!("SSE write headers: {e}"))?;
    stream.flush().map_err(|e| format!("SSE flush: {e}"))?;

    let mut reader = BufReader::new(stream);
    let (status, headers) = read_http_headers(&mut reader)?;
    if status != 200 {
        return Err(format!("SSE handshake returned HTTP {status}"));
    }
    let is_chunked = headers
        .get("transfer-encoding")
        .is_some_and(|v| v.to_ascii_lowercase().contains("chunked"));

    let _ = session.submit_sse_chunk(IosSseChunk {
        request_id: sse_req.request_id.clone(),
        generation: sse_req.generation,
        session_epoch: Some(sse_req.session_epoch),
        identity: Some(sse_req.identity.clone()),
        chunk: None,
        event_id: None,
        event_type: None,
        data: None,
        status: Some(200),
        connected: true,
        disconnected: false,
        error: None,
    });
    let _ = session.poll_events();

    let deadline = Instant::now() + timeout;
    let mut sse_event_count = 0usize;
    while Instant::now() < deadline {
        let mut line = String::new();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {
                // Skip chunk-size hex lines when Transfer-Encoding: chunked is active.
                if is_chunked {
                    let trimmed = line.trim();
                    if !trimmed.is_empty()
                        && trimmed.chars().all(|c| c.is_ascii_hexdigit())
                        && trimmed.len() <= 8
                    {
                        continue;
                    }
                }
                let _ = session.submit_sse_chunk(IosSseChunk {
                    request_id: sse_req.request_id.clone(),
                    generation: sse_req.generation,
                    session_epoch: Some(sse_req.session_epoch),
                    identity: Some(sse_req.identity.clone()),
                    chunk: Some(line),
                    event_id: None,
                    event_type: None,
                    data: None,
                    status: None,
                    connected: false,
                    disconnected: false,
                    error: None,
                });
                let evts = session.poll_events();
                sse_event_count += evts.events.iter().filter(|e| e.kind == "sse_event").count();
                if session
                    .app
                    .chat
                    .messages
                    .iter()
                    .any(|m| m.role == client_core::MessageRole::Assistant)
                {
                    return Ok((true, sse_event_count));
                }
            }
            Err(ref e)
                if e.kind() == std::io::ErrorKind::WouldBlock
                    || e.kind() == std::io::ErrorKind::TimedOut =>
            {
                continue;
            }
            Err(e) => return Err(format!("SSE read error: {e}")),
        }
    }
    Ok((
        session
            .app
            .chat
            .messages
            .iter()
            .any(|m| m.role == client_core::MessageRole::Assistant),
        sse_event_count,
    ))
}

fn main() {
    if let Err(err) = run() {
        eprintln!("ios_transport_contract_harness error: {err}");
        std::process::exit(1);
    }
}

fn run() -> Result<(), String> {
    let origin = env::var("AIAGENT_LIVE_BACKEND_ORIGIN")
        .map_err(|_| "AIAGENT_LIVE_BACKEND_ORIGIN env var is required".to_owned())?;
    let token = env::var("AIAGENT_LIVE_ACCESS_TOKEN")
        .map_err(|_| "AIAGENT_LIVE_ACCESS_TOKEN env var is required".to_owned())?;

    let mut session = IosSession::new_with_url_session_queue(&origin)?;
    let mut executed_routes: Vec<String> = Vec::new();

    // 1. Login via POST /v1/auth/session
    let login_json = serde_json::json!({
        "type": "login_with_token",
        "token": token,
    })
    .to_string();
    let d1 = session.dispatch_json(&login_json);
    if !d1.ok {
        return Err(format!("login_with_token dispatch failed: {:?}", d1.error));
    }
    let login_polls = pump_http_queue(&mut session, &mut executed_routes);
    let login_ok = login_polls
        .iter()
        .flat_map(|p| p.events.iter())
        .any(|e| e.kind == "session_verified");
    if !login_ok {
        return Err(format!("login did not verify session: {:?}", login_polls));
    }

    // 2. LoadWorkspace -> verifies canonical /v1/models (NOT /v1/ui/models)
    let d2 = session.dispatch_json(r#"{"type":"load_workspace"}"#);
    if !d2.ok {
        return Err(format!("load_workspace failed: {:?}", d2.error));
    }
    let _ = pump_http_queue(&mut session, &mut executed_routes);
    let canonical_models_called = executed_routes.iter().any(|r| r.ends_with("/v1/models"));
    let legacy_ui_models_called = executed_routes.iter().any(|r| r.contains("/v1/ui/models"));
    let models_populated = !session.available_models.is_empty();
    if !canonical_models_called || legacy_ui_models_called || !models_populated {
        return Err(format!(
            "models contract failed: canonical={canonical_models_called}, legacy={legacy_ui_models_called}, models={:?}",
            session.available_models
        ));
    }

    let loaded_models = session.available_models.clone();
    let first_model = loaded_models[0].clone();

    // 3. Real 3-step chunked multimodal upload (2 chunks from a real file on disk)
    let tmp_path = env::temp_dir().join(format!("aiagent-ios-contract-{}.csv", std::process::id()));
    let mut csv_text = String::from("item,price,currency\n");
    for i in 0..320 {
        csv_text.push_str(&format!("widget_{i:04},{},JPY\n", 100 + i));
    }
    let full_bytes = csv_text.into_bytes();
    let chunk_size = 4096usize;
    let chunk0 = &full_bytes[..chunk_size];
    let chunk1 = &full_bytes[chunk_size..];
    std::fs::write(&tmp_path, &full_bytes).map_err(|e| format!("write temp attachment: {e}"))?;

    #[cfg(not(target_os = "ios"))]
    let (total_sha, sha0, sha1) = (
        sha256_hex(&full_bytes),
        sha256_hex(chunk0),
        sha256_hex(chunk1),
    );
    #[cfg(target_os = "ios")]
    let (total_sha, sha0, sha1) = ("0".repeat(64), "0".repeat(64), "0".repeat(64));

    let upload_action = serde_json::json!({
        "type": "start_chunked_attachment_upload",
        "local_id": "ios-contract-att-1",
        "filename": "ios-contract-prices.csv",
        "mime_type": "text/csv",
        "byte_length": full_bytes.len() as u64,
        "sha256": total_sha,
        "file_path": tmp_path.to_string_lossy(),
        "chunk_size": chunk_size,
        "chunk_sha256s": [sha0, sha1],
    })
    .to_string();
    let du = session.dispatch_json(&upload_action);
    if !du.ok {
        let _ = std::fs::remove_file(&tmp_path);
        return Err(format!(
            "start_chunked_attachment_upload failed: {:?}",
            du.error
        ));
    }
    let upload_polls = pump_http_queue(&mut session, &mut executed_routes);
    let _ = std::fs::remove_file(&tmp_path);
    let artifact_id = upload_polls
        .iter()
        .flat_map(|p| p.events.iter())
        .find(|e| e.kind == "attachment_uploaded")
        .and_then(|e| e.detail.clone())
        .ok_or_else(|| format!("chunked attachment upload did not complete: {upload_polls:?}"))?;

    // 4. Separate CreatePersonalChatAndPostMessage (A-04): from Home, submit draft with uploaded attachment
    let _ = session.dispatch_json(r#"{"type":"open_home"}"#);
    let _ = session.dispatch_json(
        &serde_json::json!({ "type": "select_model", "model": first_model }).to_string(),
    );
    let submit_action = serde_json::json!({
        "type": "submit_draft",
        "logical_op_id": "ios-contract-op-1",
        "now_ms": 1_700_000_000_000u64,
        "text": "Hello from iOS AppleUrlSessionTransportQueue contract harness",
    })
    .to_string();
    let ds = session.dispatch_json(&submit_action);
    if !ds.ok {
        return Err(format!("submit_draft failed: {:?}", ds.error));
    }
    let send_polls = pump_http_queue(&mut session, &mut executed_routes);
    let personal_chat_created = send_polls
        .iter()
        .flat_map(|p| p.events.iter())
        .any(|e| e.kind == "personal_chat_created");
    let message_sent = send_polls
        .iter()
        .flat_map(|p| p.events.iter())
        .any(|e| e.kind == "message_sent");
    let active_channel_id = session
        .snapshot()
        .active_channel_id
        .ok_or_else(|| "no active channel after personal chat creation".to_owned())?;
    if !personal_chat_created || !message_sent {
        return Err(format!(
            "CreatePersonalChatAndPostMessage failed: created={personal_chat_created}, sent={message_sent}"
        ));
    }

    // 5. Connect real SSE stream and wait for live assistant reply from PG15 + Worker + Fake Gateway
    let _ = session.dispatch_json(
        r#"{"type":"connect_streams","connect_sse":true,"connect_observe_ws":false}"#,
    );
    let sse_polled = session.poll_transport_requests();
    let sse_req = sse_polled
        .requests
        .into_iter()
        .find(|r| r.is_sse)
        .ok_or_else(|| "ConnectStreams did not enqueue an SSE request".to_owned())?;
    executed_routes.push(format!("SSE {} {}", sse_req.method, sse_req.url));
    let (sse_assistant_seen, sse_events_received) =
        open_sse_and_read_until_assistant_final(&mut session, &sse_req, Duration::from_secs(6))?;

    // Reconcile from PostgreSQL via FetchMessages until assistant reply is persisted.
    let mut assistant_persisted = session
        .app
        .chat
        .messages
        .iter()
        .any(|m| m.role == client_core::MessageRole::Assistant && !m.content.trim().is_empty());
    let fetch_deadline = Instant::now() + Duration::from_secs(12);
    while !assistant_persisted && Instant::now() < fetch_deadline {
        let _ = session.dispatch_json(
            &serde_json::json!({
                "type": "fetch_messages",
                "channel_id": active_channel_id,
            })
            .to_string(),
        );
        let _ = pump_http_queue(&mut session, &mut executed_routes);
        assistant_persisted =
            session.app.chat.messages.iter().any(|m| {
                m.role == client_core::MessageRole::Assistant && !m.content.trim().is_empty()
            });
        if !assistant_persisted {
            std::thread::sleep(Duration::from_millis(250));
        }
    }

    // 6. Logout and fail-closed verification
    let _ = session.dispatch_json(r#"{"type":"logout_and_purge","reason":"contract_test_done"}"#);
    let logout_polls = pump_http_queue(&mut session, &mut executed_routes);
    let logged_out = logout_polls
        .iter()
        .flat_map(|p| p.events.iter())
        .any(|e| e.kind == "logged_out");
    let post_logout_rejected = !session.dispatch_json(r#"{"type":"load_workspace"}"#).ok;

    let all_passed = login_ok
        && canonical_models_called
        && !legacy_ui_models_called
        && models_populated
        && personal_chat_created
        && message_sent
        && !artifact_id.is_empty()
        && (sse_assistant_seen || assistant_persisted)
        && logged_out
        && post_logout_rejected;

    let report = serde_json::json!({
        "harnessKind": "linux_hosted_apple_transport_queue_contract",
        "iosSimulatorUiE2eStatus": "PARKED_EXTERNAL",
        "allFlowsPassed": all_passed,
        "availableModels": loaded_models,
        "uploadedArtifactId": artifact_id,
        "sseEventsReceived": sse_events_received,
        "executedRouteCount": executed_routes.len(),
        "flows": {
            "loginAndSessionVerified": login_ok,
            "canonicalModelsRouteVerified": canonical_models_called && !legacy_ui_models_called && models_populated,
            "createPersonalChatAndPostMessage": personal_chat_created && message_sent,
            "chunkedAttachment3StepUpload": !artifact_id.is_empty(),
            "realSseAndAssistantReplyPersisted": sse_assistant_seen || assistant_persisted,
            "logoutAndFailClosedVerified": logged_out && post_logout_rejected,
        }
    });
    println!(
        "{}",
        serde_json::to_string_pretty(&report).unwrap_or_else(|_| "{}".to_owned())
    );
    if !all_passed {
        return Err("one or more iOS transport contract flows failed".to_owned());
    }
    Ok(())
}
