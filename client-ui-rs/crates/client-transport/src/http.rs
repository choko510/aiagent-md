use crate::auth::{AuthCredentials, ClientConfig, OriginConfig};
use crate::dto::{
    ActivityResponseDto, AuthSessionDto, ChannelDto, ItemsEnvelope, MessageDto, PersonalChatDto,
    SpaceDto, StudioStateDto,
};
use crate::error::{TransportError, redact_secret_text};
use crate::sse::{SseFrame, SseParser};
use serde::de::DeserializeOwned;
use serde_json::Value;
use std::io::{self, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

const MAX_HEADER_BYTES: usize = 32 * 1024;

#[derive(Debug, Clone)]
pub struct HttpResponse {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

/// Pure-Rust read-only HTTP/1.1 + SSE transport for `/v1/auth/session` and `/v1/ui/*`.
/// Exposes ONLY `GET` operations — never executes writes, approvals, DB queries, or local commands.
#[derive(Debug, Clone)]
pub struct ReadOnlyUiClient {
    config: ClientConfig,
}

impl ReadOnlyUiClient {
    pub fn new(config: ClientConfig) -> Self {
        Self { config }
    }

    pub fn from_origin(origin_url: &str, auth: AuthCredentials) -> Result<Self, TransportError> {
        let origin = OriginConfig::parse(origin_url)?;
        Ok(Self::new(ClientConfig::new(origin, auth)))
    }

    pub fn origin(&self) -> &OriginConfig {
        &self.config.origin
    }

    /// `GET /v1/auth/session`
    pub fn get_auth_session(&self) -> Result<AuthSessionDto, TransportError> {
        self.get_json("/v1/auth/session")
    }

    /// `GET /v1/ui/chats`
    pub fn list_chats(&self) -> Result<Vec<PersonalChatDto>, TransportError> {
        let env: ItemsEnvelope<PersonalChatDto> = self.get_json("/v1/ui/chats")?;
        Ok(env.items)
    }

    /// `GET /v1/ui/spaces`
    pub fn list_spaces(&self) -> Result<Vec<SpaceDto>, TransportError> {
        let env: ItemsEnvelope<SpaceDto> = self.get_json("/v1/ui/spaces")?;
        Ok(env.items)
    }

    /// `GET /v1/ui/spaces/{id}/channels`
    pub fn list_space_channels(&self, space_id: &str) -> Result<Vec<ChannelDto>, TransportError> {
        validate_path_id(space_id, "space_id")?;
        let path = format!("/v1/ui/spaces/{space_id}/channels");
        let env: ItemsEnvelope<ChannelDto> = self.get_json(&path)?;
        Ok(env.items)
    }

    /// `GET /v1/ui/channels/{id}/messages`
    pub fn list_channel_messages(
        &self,
        channel_id: &str,
        limit: Option<usize>,
    ) -> Result<Vec<MessageDto>, TransportError> {
        validate_path_id(channel_id, "channel_id")?;
        let path = match limit {
            Some(lim) => format!(
                "/v1/ui/channels/{channel_id}/messages?limit={}",
                lim.clamp(1, 500)
            ),
            None => format!("/v1/ui/channels/{channel_id}/messages"),
        };
        let env: ItemsEnvelope<MessageDto> = self.get_json(&path)?;
        Ok(env.items)
    }

    /// `GET /v1/ui/activity`
    pub fn get_activity(
        &self,
        filter: Option<&str>,
        limit: Option<usize>,
    ) -> Result<ActivityResponseDto, TransportError> {
        let filter_val = match filter {
            Some(f) if matches!(f, "all" | "running" | "watch" | "approval" | "completed") => f,
            Some(other) => {
                return Err(TransportError::InvalidPathSegment(format!(
                    "unsupported activity filter '{other}'"
                )));
            }
            None => "all",
        };
        let lim = limit.unwrap_or(100).clamp(1, 200);
        let path = format!("/v1/ui/activity?filter={filter_val}&limit={lim}");
        self.get_json(&path)
    }

    /// `GET /v1/ui/studio/state`
    pub fn get_studio_state(&self) -> Result<StudioStateDto, TransportError> {
        self.get_json("/v1/ui/studio/state")
    }

    /// Opens a read-only `text/event-stream` SSE GET connection.
    pub fn open_sse_stream(
        &self,
        endpoint_and_query: &str,
        last_event_id: Option<&str>,
    ) -> Result<SseStreamReader, TransportError> {
        validate_endpoint_path(endpoint_and_query)?;
        let mut extra_headers = Vec::new();
        if let Some(id) = last_event_id {
            if id.chars().any(|c| c == '\r' || c == '\n' || c == '\0') {
                return Err(TransportError::Protocol(
                    "Last-Event-ID contains invalid control characters".to_string(),
                ));
            }
            extra_headers.push(("Last-Event-ID", id));
        }

        let mut stream = self.connect_tcp(Some(Duration::from_secs(30)))?;
        let req = self.build_get_request(endpoint_and_query, "text/event-stream", &extra_headers);
        stream
            .write_all(req.as_bytes())
            .map_err(TransportError::io)?;
        stream.flush().map_err(TransportError::io)?;

        let mut buf = Vec::new();
        let (head, leftover) = read_http_headers(&mut stream, &mut buf)?;
        check_http_status(head.status, &leftover)?;

        if let Some(ct) = header_value(&head.headers, "content-type")
            && !ct.to_ascii_lowercase().contains("text/event-stream")
        {
            return Err(TransportError::Protocol(format!(
                "expected text/event-stream content-type, got '{ct}'"
            )));
        }

        let is_chunked = is_chunked_encoding(&head.headers);
        Ok(SseStreamReader::new(stream, leftover, is_chunked))
    }

    pub fn get_json<T: DeserializeOwned>(
        &self,
        endpoint_and_query: &str,
    ) -> Result<T, TransportError> {
        let resp = self.get_raw(endpoint_and_query, "application/json")?;
        serde_json::from_slice::<T>(&resp.body)
            .map_err(|e| TransportError::Parse(redact_secret_text(&e.to_string())))
    }

    pub fn get_raw(
        &self,
        endpoint_and_query: &str,
        accept: &str,
    ) -> Result<HttpResponse, TransportError> {
        validate_endpoint_path(endpoint_and_query)?;
        if accept.chars().any(|c| c == '\r' || c == '\n' || c == '\0') {
            return Err(TransportError::Protocol(
                "Accept header contains invalid control characters".to_string(),
            ));
        }
        let mut stream = self.connect_tcp(Some(self.config.read_timeout))?;
        let req = self.build_get_request(endpoint_and_query, accept, &[]);
        stream
            .write_all(req.as_bytes())
            .map_err(TransportError::io)?;
        stream.flush().map_err(TransportError::io)?;

        let mut buf = Vec::new();
        let (head, leftover) = read_http_headers(&mut stream, &mut buf)?;
        let body = if is_chunked_encoding(&head.headers) {
            read_chunked_body(&mut stream, &leftover, self.config.max_response_bytes)?
        } else if let Some(cl_raw) = header_value(&head.headers, "content-length") {
            let cl: usize = cl_raw.trim().parse().map_err(|_| {
                TransportError::Protocol("invalid Content-Length header".to_string())
            })?;
            if cl > self.config.max_response_bytes {
                return Err(TransportError::ResponseTooLarge {
                    limit_bytes: self.config.max_response_bytes,
                });
            }
            read_exact_len(&mut stream, leftover, cl)?
        } else {
            read_to_eof(&mut stream, leftover, self.config.max_response_bytes)?
        };

        check_http_status(head.status, &body)?;
        Ok(HttpResponse {
            status: head.status,
            headers: head.headers,
            body,
        })
    }

    fn connect_tcp(&self, read_timeout: Option<Duration>) -> Result<TcpStream, TransportError> {
        let addr_str = self.config.origin.socket_addr_string();
        let addrs: Vec<_> = addr_str
            .to_socket_addrs()
            .map_err(TransportError::io)?
            .collect();
        if addrs.is_empty() {
            return Err(TransportError::InvalidOrigin(
                "host did not resolve to any socket address".to_string(),
            ));
        }

        let mut last_err = None;
        for addr in addrs {
            match TcpStream::connect_timeout(&addr, self.config.connect_timeout) {
                Ok(s) => {
                    s.set_read_timeout(read_timeout)
                        .map_err(TransportError::io)?;
                    s.set_write_timeout(Some(self.config.connect_timeout))
                        .map_err(TransportError::io)?;
                    return Ok(s);
                }
                Err(e) => last_err = Some(e),
            }
        }
        Err(TransportError::io(last_err.unwrap_or_else(|| {
            io::Error::new(io::ErrorKind::ConnectionRefused, "connection failed")
        })))
    }

    fn build_get_request(
        &self,
        endpoint_and_query: &str,
        accept: &str,
        extra_headers: &[(&str, &str)],
    ) -> String {
        let full_path = self.config.origin.full_path(endpoint_and_query);
        let mut req = format!(
            "GET {full_path} HTTP/1.1\r\nHost: {}\r\nAccept: {accept}\r\nAccept-Encoding: identity\r\nConnection: close\r\nUser-Agent: aiagent-client-desktop/0.1.0-experimental\r\n",
            self.config.origin.host_header()
        );
        match &self.config.auth {
            AuthCredentials::None => {}
            AuthCredentials::Bearer(tok) => {
                req.push_str("Authorization: Bearer ");
                req.push_str(tok.expose());
                req.push_str("\r\n");
            }
            AuthCredentials::SessionCookie { cookie, csrf_token } => {
                req.push_str("Cookie: ");
                req.push_str(cookie.expose());
                req.push_str("\r\n");
                if let Some(csrf) = csrf_token {
                    req.push_str("X-CSRF-Token: ");
                    req.push_str(csrf.expose());
                    req.push_str("\r\n");
                }
            }
        }
        for (k, v) in extra_headers {
            req.push_str(k);
            req.push_str(": ");
            req.push_str(v);
            req.push_str("\r\n");
        }
        req.push_str("\r\n");
        req
    }
}

/// Incremental SSE stream reader over HTTP/1.1 (supporting raw and chunked transfer encoding).
pub struct SseStreamReader {
    stream: TcpStream,
    raw_buf: Vec<u8>,
    raw_pos: usize,
    is_chunked: bool,
    chunk_remaining: usize,
    need_chunk_crlf: bool,
    eof_reached: bool,
    parser: SseParser,
    pending_frames: std::collections::VecDeque<SseFrame>,
}

impl SseStreamReader {
    fn new(stream: TcpStream, leftover: Vec<u8>, is_chunked: bool) -> Self {
        Self {
            stream,
            raw_buf: leftover,
            raw_pos: 0,
            is_chunked,
            chunk_remaining: 0,
            need_chunk_crlf: false,
            eof_reached: false,
            parser: SseParser::default(),
            pending_frames: std::collections::VecDeque::new(),
        }
    }

    pub fn next_frame(&mut self) -> Result<Option<SseFrame>, TransportError> {
        loop {
            if let Some(frame) = self.pending_frames.pop_front() {
                return Ok(Some(frame));
            }
            if self.eof_reached {
                return self.parser.finish();
            }

            let bytes = self.read_next_decoded_bytes()?;
            if bytes.is_empty() {
                self.eof_reached = true;
                return self.parser.finish();
            }
            let parsed = self.parser.push_bytes(&bytes)?;
            self.pending_frames.extend(parsed);
        }
    }

    fn read_next_decoded_bytes(&mut self) -> Result<Vec<u8>, TransportError> {
        if !self.is_chunked {
            if self.raw_pos < self.raw_buf.len() {
                let slice = self.raw_buf[self.raw_pos..].to_vec();
                self.raw_buf.clear();
                self.raw_pos = 0;
                return Ok(slice);
            }
            let mut tmp = [0u8; 4096];
            let n = self.stream.read(&mut tmp).map_err(TransportError::io)?;
            return Ok(tmp[..n].to_vec());
        }

        loop {
            if self.chunk_remaining > 0 {
                self.ensure_buffered(1)?;
                if self.raw_pos >= self.raw_buf.len() {
                    return Err(TransportError::Protocol(
                        "unexpected EOF inside HTTP chunk".to_string(),
                    ));
                }
                let avail = self.raw_buf.len() - self.raw_pos;
                let take = avail.min(self.chunk_remaining);
                let out = self.raw_buf[self.raw_pos..self.raw_pos + take].to_vec();
                self.raw_pos += take;
                self.chunk_remaining -= take;
                if self.chunk_remaining == 0 {
                    self.need_chunk_crlf = true;
                }
                self.compact_buf();
                return Ok(out);
            }

            if self.need_chunk_crlf {
                let line = self.read_crlf_line()?;
                if !line.is_empty() {
                    return Err(TransportError::Protocol(
                        "malformed chunk terminator".to_string(),
                    ));
                }
                self.need_chunk_crlf = false;
            }

            let Some(size_line) = self.read_optional_crlf_line()? else {
                return Ok(Vec::new());
            };
            let hex_part = size_line.split(';').next().unwrap_or("").trim();
            let size = usize::from_str_radix(hex_part, 16).map_err(|_| {
                TransportError::Protocol("invalid HTTP chunk size header".to_string())
            })?;
            if size == 0 {
                // Consume trailing CRLF/trailers cleanly if buffered
                return Ok(Vec::new());
            }
            self.chunk_remaining = size;
        }
    }

    fn ensure_buffered(&mut self, min_bytes: usize) -> Result<(), TransportError> {
        while self.raw_buf.len() - self.raw_pos < min_bytes {
            let mut tmp = [0u8; 4096];
            let n = self.stream.read(&mut tmp).map_err(TransportError::io)?;
            if n == 0 {
                break;
            }
            self.raw_buf.extend_from_slice(&tmp[..n]);
        }
        Ok(())
    }

    fn compact_buf(&mut self) {
        if self.raw_pos > 0 {
            self.raw_buf.drain(..self.raw_pos);
            self.raw_pos = 0;
        }
    }

    fn read_crlf_line(&mut self) -> Result<String, TransportError> {
        self.read_optional_crlf_line()?.ok_or_else(|| {
            TransportError::Protocol("unexpected EOF reading chunked header".to_string())
        })
    }

    fn read_optional_crlf_line(&mut self) -> Result<Option<String>, TransportError> {
        loop {
            if let Some(rel) = self.raw_buf[self.raw_pos..]
                .iter()
                .position(|&b| b == b'\n')
            {
                let end = self.raw_pos + rel;
                let mut line_bytes = &self.raw_buf[self.raw_pos..end];
                if line_bytes.ends_with(b"\r") {
                    line_bytes = &line_bytes[..line_bytes.len() - 1];
                }
                let s = std::str::from_utf8(line_bytes)
                    .map_err(|_| TransportError::Protocol("non-UTF8 chunk line".to_string()))?
                    .to_string();
                self.raw_pos = end + 1;
                self.compact_buf();
                return Ok(Some(s));
            }
            if self.raw_buf.len() - self.raw_pos > MAX_HEADER_BYTES {
                return Err(TransportError::Protocol(
                    "HTTP chunk header line exceeded limit".to_string(),
                ));
            }
            let mut tmp = [0u8; 1024];
            let n = self.stream.read(&mut tmp).map_err(TransportError::io)?;
            if n == 0 {
                return Ok(None);
            }
            self.raw_buf.extend_from_slice(&tmp[..n]);
        }
    }
}

struct ParsedHeaders {
    status: u16,
    headers: Vec<(String, String)>,
}

fn read_http_headers(
    stream: &mut TcpStream,
    buf: &mut Vec<u8>,
) -> Result<(ParsedHeaders, Vec<u8>), TransportError> {
    let mut tmp = [0u8; 4096];
    let (hdr_end, sep_len) = loop {
        if let Some((pos, len)) = find_header_end(buf) {
            break (pos, len);
        }
        if buf.len() >= MAX_HEADER_BYTES {
            return Err(TransportError::Protocol(
                "HTTP response headers exceeded 32 KiB limit".to_string(),
            ));
        }
        let n = stream.read(&mut tmp).map_err(TransportError::io)?;
        if n == 0 {
            return Err(TransportError::Protocol(
                "connection closed before HTTP headers completed".to_string(),
            ));
        }
        buf.extend_from_slice(&tmp[..n]);
    };

    let head_str = std::str::from_utf8(&buf[..hdr_end])
        .map_err(|_| TransportError::Protocol("HTTP headers are not valid UTF-8".to_string()))?;
    let mut lines = head_str.split('\n').map(|l| l.trim_end_matches('\r'));
    let status_line = lines
        .next()
        .ok_or_else(|| TransportError::Protocol("missing HTTP status line".to_string()))?;
    let status = parse_status_line(status_line)?;

    let mut headers = Vec::new();
    for line in lines {
        if line.is_empty() {
            continue;
        }
        if let Some((name, val)) = line.split_once(':') {
            headers.push((name.trim().to_ascii_lowercase(), val.trim().to_string()));
        }
    }

    let leftover = buf[hdr_end + sep_len..].to_vec();
    Ok((ParsedHeaders { status, headers }, leftover))
}

fn find_header_end(buf: &[u8]) -> Option<(usize, usize)> {
    if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
        return Some((pos, 4));
    }
    if let Some(pos) = buf.windows(2).position(|w| w == b"\n\n") {
        return Some((pos, 2));
    }
    None
}

fn parse_status_line(line: &str) -> Result<u16, TransportError> {
    let mut parts = line.split_whitespace();
    let proto = parts.next().unwrap_or("");
    if !proto.starts_with("HTTP/1.") {
        return Err(TransportError::Protocol(format!(
            "unsupported HTTP protocol '{proto}'"
        )));
    }
    let code_str = parts
        .next()
        .ok_or_else(|| TransportError::Protocol("missing HTTP status code".to_string()))?;
    code_str
        .parse::<u16>()
        .map_err(|_| TransportError::Protocol(format!("invalid HTTP status '{code_str}'")))
}

fn header_value<'a>(headers: &'a [(String, String)], key: &str) -> Option<&'a str> {
    headers
        .iter()
        .rev()
        .find(|(k, _)| k.eq_ignore_ascii_case(key))
        .map(|(_, v)| v.as_str())
}

fn is_chunked_encoding(headers: &[(String, String)]) -> bool {
    headers.iter().any(|(k, v)| {
        k.eq_ignore_ascii_case("transfer-encoding") && v.to_ascii_lowercase().contains("chunked")
    })
}

fn read_exact_len(
    stream: &mut TcpStream,
    mut buf: Vec<u8>,
    expected_len: usize,
) -> Result<Vec<u8>, TransportError> {
    while buf.len() < expected_len {
        let mut tmp = [0u8; 8192];
        let remaining = expected_len - buf.len();
        let to_read = remaining.min(tmp.len());
        let n = stream
            .read(&mut tmp[..to_read])
            .map_err(TransportError::io)?;
        if n == 0 {
            return Err(TransportError::Protocol(
                "unexpected EOF before Content-Length satisfied".to_string(),
            ));
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    buf.truncate(expected_len);
    Ok(buf)
}

fn read_to_eof(
    stream: &mut TcpStream,
    mut buf: Vec<u8>,
    max_bytes: usize,
) -> Result<Vec<u8>, TransportError> {
    if buf.len() > max_bytes {
        return Err(TransportError::ResponseTooLarge {
            limit_bytes: max_bytes,
        });
    }
    let mut tmp = [0u8; 8192];
    loop {
        let n = stream.read(&mut tmp).map_err(TransportError::io)?;
        if n == 0 {
            break;
        }
        if n > max_bytes.saturating_sub(buf.len()) {
            return Err(TransportError::ResponseTooLarge {
                limit_bytes: max_bytes,
            });
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    Ok(buf)
}

fn read_chunked_body(
    stream: &mut TcpStream,
    leftover: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>, TransportError> {
    let mut raw = leftover.to_vec();
    let mut pos = 0usize;
    let mut out = Vec::new();

    loop {
        let line = loop {
            if let Some(rel) = raw[pos..].iter().position(|&b| b == b'\n') {
                let end = pos + rel;
                let line_bytes = raw[pos..end].strip_suffix(b"\r").unwrap_or(&raw[pos..end]);
                let s = std::str::from_utf8(line_bytes)
                    .map_err(|_| TransportError::Protocol("non-UTF8 chunk size".to_string()))?
                    .to_string();
                pos = end + 1;
                break s;
            }
            if raw.len() - pos > MAX_HEADER_BYTES {
                return Err(TransportError::Protocol(
                    "chunk header exceeded limit".to_string(),
                ));
            }
            let mut tmp = [0u8; 4096];
            let n = stream.read(&mut tmp).map_err(TransportError::io)?;
            if n == 0 {
                return Err(TransportError::Protocol(
                    "unexpected EOF reading chunked response".to_string(),
                ));
            }
            raw.extend_from_slice(&tmp[..n]);
        };

        let hex_len = line.split(';').next().unwrap_or("").trim();
        let chunk_len = usize::from_str_radix(hex_len, 16)
            .map_err(|_| TransportError::Protocol("invalid chunk length".to_string()))?;
        if chunk_len == 0 {
            break;
        }
        if chunk_len > max_bytes.saturating_sub(out.len()) {
            return Err(TransportError::ResponseTooLarge {
                limit_bytes: max_bytes,
            });
        }

        let needed = chunk_len
            .checked_add(2)
            .ok_or_else(|| TransportError::Protocol("HTTP chunk length overflow".to_string()))?;
        while raw.len() - pos < needed {
            let mut tmp = [0u8; 8192];
            let n = stream.read(&mut tmp).map_err(TransportError::io)?;
            if n == 0 {
                return Err(TransportError::Protocol(
                    "unexpected EOF inside HTTP chunk".to_string(),
                ));
            }
            raw.extend_from_slice(&tmp[..n]);
        }

        out.extend_from_slice(&raw[pos..pos + chunk_len]);
        pos += chunk_len;
        if raw[pos..].starts_with(b"\r\n") {
            pos += 2;
        } else if raw[pos..].starts_with(b"\n") {
            pos += 1;
        } else {
            return Err(TransportError::Protocol(
                "missing CRLF after HTTP chunk".to_string(),
            ));
        }

        if pos > 4096 {
            raw.drain(..pos);
            pos = 0;
        }
    }

    Ok(out)
}

fn check_http_status(status: u16, body: &[u8]) -> Result<(), TransportError> {
    if (200..300).contains(&status) {
        return Ok(());
    }
    let mut code: Option<String> = None;
    let mut msg = String::new();
    if let Ok(val) = serde_json::from_slice::<Value>(body) {
        if let Some(det) = val.get("detail") {
            if let Some(c) = det.get("error").and_then(Value::as_str) {
                code = Some(c.to_string());
            } else if let Some(s) = det.as_str() {
                msg = s.to_string();
            }
        }
        if msg.is_empty()
            && let Some(m) = val.get("message").and_then(Value::as_str)
        {
            msg = m.to_string();
        }
    }
    if msg.is_empty() {
        let raw_txt = String::from_utf8_lossy(body);
        msg = raw_txt.chars().take(256).collect();
    }
    Err(TransportError::HttpStatus {
        status,
        code,
        message: redact_secret_text(&msg),
    })
}

fn validate_path_id(id: &str, label: &str) -> Result<(), TransportError> {
    if id.is_empty()
        || id.len() > 128
        || !id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return Err(TransportError::InvalidPathSegment(format!(
            "invalid {label}"
        )));
    }
    Ok(())
}

fn validate_endpoint_path(path: &str) -> Result<(), TransportError> {
    if !path.starts_with('/')
        || path.contains("..")
        || path.contains('\\')
        || path.contains('#')
        || path.contains('\r')
        || path.contains('\n')
        || path.contains('\0')
        || path.chars().any(char::is_whitespace)
    {
        return Err(TransportError::InvalidPathSegment(
            "endpoint path must start with '/' and contain no traversal or whitespace".to_string(),
        ));
    }
    let path_only = path.split('?').next().unwrap_or(path);
    let allowed = path_only.starts_with("/v1/ui/")
        || path_only == "/v1/auth/session"
        || path_only.starts_with("/v1/tasks/");
    if !allowed {
        return Err(TransportError::InvalidPathSegment(
            "endpoint path must target /v1/ui/, /v1/auth/session, or /v1/tasks/".to_string(),
        ));
    }
    Ok(())
}
