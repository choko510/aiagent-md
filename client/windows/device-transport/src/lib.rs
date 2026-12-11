//! Server-verified outbound WSS only. A connection conveys no device authority.
#[cfg(all(feature = "test-ca", not(debug_assertions)))]
compile_error!("test-ca must not be enabled in release builds");
use futures_util::{SinkExt, StreamExt};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::WebPkiServerVerifier;
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, Error as RustlsError, OtherError,
    RootCertStore, SignatureScheme,
};
use sha2::{Digest, Sha256};
use std::{
    fmt,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::{net::TcpStream, time::timeout};
use tokio_tungstenite::{
    connect_async_tls_with_config,
    tungstenite::{
        client::IntoClientRequest, http::HeaderValue, protocol::WebSocketConfig, Message,
    },
    Connector, MaybeTlsStream, WebSocketStream,
};
use url::Url;

const MAX_MESSAGE_BYTES: usize = 64 * 1024;
const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const IO_TIMEOUT: Duration = Duration::from_secs(15);
const SUBPROTOCOL: &str = "aiagent-device.v1";
type Stream = WebSocketStream<MaybeTlsStream<TcpStream>>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TransportError {
    InvalidEndpoint,
    InvalidCaPin,
    TlsPinMismatch,
    ConnectFailed,
    Timeout,
    Closed,
    InvalidFrame,
    MessageTooLarge,
    Io,
}

#[derive(Debug)]
struct TlsPinMismatchMarker;

impl fmt::Display for TlsPinMismatchMarker {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("TLS certificate SHA-256 pin mismatch")
    }
}

impl std::error::Error for TlsPinMismatchMarker {}

/// Parses a 64-character hexadecimal SHA-256 certificate or SPKI pin.
pub fn parse_ca_pin_sha256(pin_hex: &str) -> Result<[u8; 32], TransportError> {
    let trimmed = pin_hex.trim();
    if trimmed.len() != 64 || !trimmed.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(TransportError::InvalidCaPin);
    }
    let mut out = [0u8; 32];
    for (i, byte) in out.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&trimmed[i * 2..i * 2 + 2], 16)
            .map_err(|_| TransportError::InvalidCaPin)?;
    }
    Ok(out)
}

/// Validates an explicit `wss://` endpoint URL.
///
/// SECURITY INVARIANT:
/// Never guesses or rewrites an `http://` or `https://` URL into `wss://`; callers must
/// supply an explicit `wss://` endpoint with a valid host and no credentials, query, or fragment.
pub fn validate_explicit_wss_endpoint(input: &str) -> Result<String, TransportError> {
    let url = validate_endpoint(input)?;
    Ok(url.into())
}

/// Derives the canonical `https://host[:port]` origin from an explicit `wss://` endpoint.
pub fn canonical_https_origin(wss_endpoint: &str) -> Result<String, TransportError> {
    let mut https_url = validate_endpoint(wss_endpoint)?;
    https_url
        .set_scheme("https")
        .map_err(|_| TransportError::InvalidEndpoint)?;
    Ok(https_url.origin().ascii_serialization())
}

fn ct_eq_32(a: &[u8; 32], b: &[u8; 32]) -> bool {
    let mut diff = 0u8;
    for i in 0..32 {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

fn sha256_bytes(data: &[u8]) -> [u8; 32] {
    let digest = Sha256::digest(data);
    let mut out = [0u8; 32];
    out.copy_from_slice(&digest);
    out
}

/// Reads a single ASN.1 DER TLV element `(tag, content_slice, total_element_slice, remainder)`.
type DerTlv<'a> = (u8, &'a [u8], &'a [u8], &'a [u8]);

fn der_read_tlv(input: &[u8]) -> Option<DerTlv<'_>> {
    let &tag = input.first()?;
    let &first_len = input.get(1)?;
    let (header_len, content_len) = if first_len & 0x80 == 0 {
        (2usize, first_len as usize)
    } else {
        let num_bytes = (first_len & 0x7f) as usize;
        if num_bytes == 0 || num_bytes > 4 || input.len() < 2 + num_bytes {
            return None;
        }
        let mut len = 0usize;
        for &b in &input[2..2 + num_bytes] {
            len = (len << 8) | (b as usize);
        }
        (2 + num_bytes, len)
    };
    let total_len = header_len.checked_add(content_len)?;
    if input.len() < total_len {
        return None;
    }
    let content = &input[header_len..total_len];
    let full = &input[..total_len];
    let rest = &input[total_len..];
    Some((tag, content, full, rest))
}

/// Extracts the raw DER-encoded SubjectPublicKeyInfo (SPKI) TLV from an X.509 DER certificate.
pub fn extract_spki_der(cert_der: &[u8]) -> Option<&[u8]> {
    // Certificate ::= SEQUENCE { tbsCertificate, signatureAlgorithm, signatureValue }
    let (cert_tag, cert_body, _, _) = der_read_tlv(cert_der)?;
    if cert_tag != 0x30 {
        return None;
    }
    // TBSCertificate ::= SEQUENCE {
    //   [0] version OPTIONAL,
    //   serialNumber,
    //   signature,
    //   issuer,
    //   validity,
    //   subject,
    //   subjectPublicKeyInfo, ...
    // }
    let (tbs_tag, mut cursor, _, _) = der_read_tlv(cert_body)?;
    if tbs_tag != 0x30 {
        return None;
    }
    // Optional explicit [0] version tag (0xA0)
    if let Some((0xA0, _, _, rest)) = der_read_tlv(cursor) {
        cursor = rest;
    }
    // Skip serialNumber, signature, issuer, validity, subject (5 fields)
    for _ in 0..5 {
        let (_, _, _, rest) = der_read_tlv(cursor)?;
        cursor = rest;
    }
    // Next TLV is SubjectPublicKeyInfo (SEQUENCE, tag 0x30)
    let (spki_tag, _, spki_full, _) = der_read_tlv(cursor)?;
    if spki_tag != 0x30 {
        return None;
    }
    Some(spki_full)
}

/// Computes the SHA-256 digest of a DER certificate's SubjectPublicKeyInfo (SPKI).
pub fn spki_sha256(cert_der: &[u8]) -> Option<[u8; 32]> {
    extract_spki_der(cert_der).map(sha256_bytes)
}

/// Computes the SHA-256 digest of a raw DER certificate.
pub fn cert_der_sha256(cert_der: &[u8]) -> [u8; 32] {
    sha256_bytes(cert_der)
}

/// WebPKI verifier wrapper that ALWAYS runs full WebPKI chain & hostname verification first,
/// then enforces an optional SHA-256 certificate DER or SPKI pin against the verified chain.
#[derive(Debug)]
struct PinnedWebPkiVerifier {
    inner: Arc<WebPkiServerVerifier>,
    expected_pin_sha256: [u8; 32],
    pin_mismatch_detected: Arc<AtomicBool>,
}

impl PinnedWebPkiVerifier {
    fn cert_matches_pin(&self, cert: &CertificateDer<'_>) -> bool {
        let der_hash = sha256_bytes(cert.as_ref());
        if ct_eq_32(&der_hash, &self.expected_pin_sha256) {
            return true;
        }
        if let Some(spki_hash) = spki_sha256(cert.as_ref()) {
            if ct_eq_32(&spki_hash, &self.expected_pin_sha256) {
                return true;
            }
        }
        false
    }
}

impl ServerCertVerifier for PinnedWebPkiVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, RustlsError> {
        // 1. Always enforce full WebPKI chain + expiry + hostname verification first.
        let verified = self.inner.verify_server_cert(
            end_entity,
            intermediates,
            server_name,
            ocsp_response,
            now,
        )?;

        // 2. Enforce SHA-256 DER or SPKI pin against the presented verified chain.
        let matched = self.cert_matches_pin(end_entity)
            || intermediates.iter().any(|c| self.cert_matches_pin(c));
        if !matched {
            self.pin_mismatch_detected.store(true, Ordering::SeqCst);
            return Err(RustlsError::InvalidCertificate(CertificateError::Other(
                OtherError(Arc::new(TlsPinMismatchMarker)),
            )));
        }
        Ok(verified)
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, RustlsError> {
        self.inner.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, RustlsError> {
        self.inner.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.inner.supported_verify_schemes()
    }
}

/// Errors and timeouts close the socket; a fresh connection must reauthenticate.
/// This type is not an authenticated device session and cannot authorize actions.
pub struct ServerVerifiedSocket {
    stream: Option<Stream>,
    https_origin: String,
}

impl ServerVerifiedSocket {
    /// Production accepts public WebPKI roots only; there is no insecure verifier.
    pub async fn connect(endpoint: &str) -> Result<Self, TransportError> {
        Self::connect_with_pin(endpoint, None).await
    }

    /// Production connection trusting both bundled `webpki-roots` and OS native root CAs,
    /// with optional SHA-256 DER/SPKI certificate pin enforcement.
    pub async fn connect_with_pin(
        endpoint: &str,
        ca_pin_sha256: Option<&str>,
    ) -> Result<Self, TransportError> {
        let roots = load_native_and_webpki_roots();
        Self::connect_with_roots_and_pin(endpoint, roots, ca_pin_sha256).await
    }

    /// Explicit development-test CA; unavailable in release builds.
    #[cfg(feature = "test-ca")]
    pub async fn connect_with_test_ca(
        endpoint: &str,
        roots: RootCertStore,
    ) -> Result<Self, TransportError> {
        Self::connect_with_roots_and_pin(endpoint, roots, None).await
    }

    /// Explicit development-test CA with optional SHA-256 DER/SPKI pin enforcement;
    /// unavailable in release builds.
    #[cfg(feature = "test-ca")]
    pub async fn connect_with_test_ca_and_pin(
        endpoint: &str,
        roots: RootCertStore,
        ca_pin_sha256: Option<&str>,
    ) -> Result<Self, TransportError> {
        Self::connect_with_roots_and_pin(endpoint, roots, ca_pin_sha256).await
    }

    async fn connect_with_roots_and_pin(
        endpoint: &str,
        roots: RootCertStore,
        ca_pin_sha256: Option<&str>,
    ) -> Result<Self, TransportError> {
        let url = validate_endpoint(endpoint)?;
        let parsed_pin = match ca_pin_sha256 {
            Some(raw) if !raw.trim().is_empty() => Some(parse_ca_pin_sha256(raw)?),
            _ => None,
        };
        let mut https_url = url.clone();
        https_url
            .set_scheme("https")
            .map_err(|_| TransportError::InvalidEndpoint)?;
        let https_origin = https_url.origin().ascii_serialization();
        #[allow(deprecated)]
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let pin_mismatch_detected = Arc::new(AtomicBool::new(false));
        let config = if let Some(expected_pin_sha256) = parsed_pin {
            let webpki =
                WebPkiServerVerifier::builder_with_provider(Arc::new(roots), Arc::clone(&provider))
                    .build()
                    .map_err(|_| TransportError::ConnectFailed)?;
            let verifier = Arc::new(PinnedWebPkiVerifier {
                inner: webpki,
                expected_pin_sha256,
                pin_mismatch_detected: Arc::clone(&pin_mismatch_detected),
            });
            ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()
                .map_err(|_| TransportError::ConnectFailed)?
                .dangerous()
                .with_custom_certificate_verifier(verifier)
                .with_no_client_auth()
        } else {
            ClientConfig::builder_with_provider(provider)
                .with_safe_default_protocol_versions()
                .map_err(|_| TransportError::ConnectFailed)?
                .with_root_certificates(roots)
                .with_no_client_auth()
        };
        let ws_config = WebSocketConfig::default()
            .max_message_size(Some(MAX_MESSAGE_BYTES))
            .max_frame_size(Some(MAX_MESSAGE_BYTES));
        let mut request = url
            .as_str()
            .into_client_request()
            .map_err(|_| TransportError::InvalidEndpoint)?;
        request.headers_mut().insert(
            "Sec-WebSocket-Protocol",
            HeaderValue::from_static(SUBPROTOCOL),
        );
        // SECURITY: Native device WSS clients MUST NOT send a browser Origin header so
        // Device Gateway anti-CSWSH checks (`origins=[None]`) accept native clients while
        // rejecting browser-originated cross-site WebSocket upgrades.
        let result = timeout(
            CONNECT_TIMEOUT,
            connect_async_tls_with_config(
                request,
                Some(ws_config),
                false,
                Some(Connector::Rustls(Arc::new(config))),
            ),
        )
        .await
        .map_err(|_| TransportError::Timeout)?
        .map_err(|_| {
            if pin_mismatch_detected.load(Ordering::SeqCst) {
                TransportError::TlsPinMismatch
            } else {
                TransportError::ConnectFailed
            }
        })?;
        if result
            .1
            .headers()
            .get("Sec-WebSocket-Protocol")
            .and_then(|value| value.to_str().ok())
            .map(str::trim)
            != Some(SUBPROTOCOL)
        {
            return Err(TransportError::ConnectFailed);
        }
        Ok(Self {
            stream: Some(result.0),
            https_origin,
        })
    }

    /// True only while this server-verified socket is present and its origin
    /// matches the identity's canonical HTTPS origin. This is not a heartbeat.
    pub fn matches_https_origin(&self, expected: &str) -> bool {
        self.stream.is_some() && self.https_origin == expected
    }

    pub async fn send_text(&mut self, text: &str) -> Result<(), TransportError> {
        if text.len() > MAX_MESSAGE_BYTES {
            return Err(TransportError::MessageTooLarge);
        }
        // Taking ownership makes cancellation drop the socket rather than leave
        // a possibly partial send usable by a later operation.
        let mut stream = self.stream.take().ok_or(TransportError::Closed)?;
        match timeout(IO_TIMEOUT, stream.send(Message::Text(text.into()))).await {
            Ok(Ok(())) => {
                self.stream = Some(stream);
                Ok(())
            }
            Ok(Err(_)) => Err(TransportError::Io),
            Err(_) => Err(TransportError::Timeout),
        }
    }

    pub async fn receive_text(&mut self) -> Result<String, TransportError> {
        let mut stream = self.stream.take().ok_or(TransportError::Closed)?;
        let next = timeout(IO_TIMEOUT, async {
            loop {
                match stream.next().await {
                    Some(Ok(Message::Text(text))) => return Ok(text.to_string()),
                    Some(Ok(Message::Ping(_) | Message::Pong(_))) => continue,
                    Some(Ok(Message::Close(_))) | None => return Err(TransportError::Closed),
                    Some(Ok(_)) => return Err(TransportError::InvalidFrame),
                    Some(Err(_)) => return Err(TransportError::Io),
                }
            }
        })
        .await;
        match next {
            Ok(Ok(text)) => {
                self.stream = Some(stream);
                Ok(text)
            }
            Ok(Err(error)) => Err(error),
            Err(_) => Err(TransportError::Timeout),
        }
    }

    /// Waits up to `wait` for the next text frame without dropping the socket on
    /// an idle timeout (`Ok(None)`) or `tokio::select!` cancellation. Protocol
    /// errors and close frames still drop the socket (fail-closed).
    pub async fn receive_text_with_timeout(
        &mut self,
        wait: Duration,
    ) -> Result<Option<String>, TransportError> {
        let stream = self.stream.as_mut().ok_or(TransportError::Closed)?;
        let next = timeout(wait, async {
            loop {
                match stream.next().await {
                    Some(Ok(Message::Text(text))) => return Ok(text.to_string()),
                    Some(Ok(Message::Ping(_) | Message::Pong(_))) => continue,
                    Some(Ok(Message::Close(_))) | None => return Err(TransportError::Closed),
                    Some(Ok(_)) => return Err(TransportError::InvalidFrame),
                    Some(Err(_)) => return Err(TransportError::Io),
                }
            }
        })
        .await;
        match next {
            Ok(Ok(text)) => Ok(Some(text)),
            Ok(Err(error)) => {
                self.stream = None;
                Err(error)
            }
            Err(_) => Ok(None),
        }
    }

    pub async fn close(&mut self) {
        if let Some(mut stream) = self.stream.take() {
            let _ = timeout(IO_TIMEOUT, stream.close(None)).await;
        }
    }
}


fn decode_base64_pem_body(body: &str) -> Option<Vec<u8>> {
    fn val(b: u8) -> Option<u8> {
        match b {
            b'A'..=b'Z' => Some(b - b'A'),
            b'a'..=b'z' => Some(b - b'a' + 26),
            b'0'..=b'9' => Some(b - b'0' + 52),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    }
    let cleaned: Vec<u8> = body
        .bytes()
        .filter(|b| !b.is_ascii_whitespace())
        .collect();
    if cleaned.is_empty() || cleaned.len() % 4 != 0 {
        return None;
    }
    let mut out = Vec::with_capacity((cleaned.len() / 4) * 3);
    for chunk in cleaned.chunks_exact(4) {
        let a = val(chunk[0])?;
        let b = val(chunk[1])?;
        out.push((a << 2) | (b >> 4));
        if chunk[2] != b'=' {
            let c = val(chunk[2])?;
            out.push((b << 4) | (c >> 2));
            if chunk[3] != b'=' {
                let d = val(chunk[3])?;
                out.push((c << 6) | d);
            }
        } else if chunk[3] != b'=' {
            return None;
        }
    }
    Some(out)
}

/// Extracts X.509 DER certificates from a PEM-encoded bundle.
pub fn load_pem_certificates(pem_bytes: &[u8]) -> Vec<CertificateDer<'static>> {
    const BEGIN: &str = "-----BEGIN CERTIFICATE-----";
    const END: &str = "-----END CERTIFICATE-----";
    let text = String::from_utf8_lossy(pem_bytes);
    let mut certs = Vec::new();
    let mut rest = text.as_ref();
    while let Some(start_idx) = rest.find(BEGIN) {
        let after_begin = &rest[start_idx + BEGIN.len()..];
        let Some(end_idx) = after_begin.find(END) else {
            break;
        };
        let body = &after_begin[..end_idx];
        if let Some(der) = decode_base64_pem_body(body) {
            certs.push(CertificateDer::from(der));
        }
        rest = &after_begin[end_idx + END.len()..];
    }
    certs
}

/// Loads OS native root CA certificates without ever weakening TLS verification.
pub fn load_os_native_root_certs() -> Vec<CertificateDer<'static>> {
    #[cfg(target_os = "windows")]
    {
        use windows_sys::Win32::Security::Cryptography::{
            CertCloseStore, CertEnumCertificatesInStore, CertOpenSystemStoreW, CERT_CONTEXT,
        };
        let mut certs = Vec::new();
        let store_name: Vec<u16> = "ROOT\0".encode_utf16().collect();
        unsafe {
            let store = CertOpenSystemStoreW(0, store_name.as_ptr());
            if !store.is_null() {
                let mut prev: *const CERT_CONTEXT = std::ptr::null();
                loop {
                    let ctx = CertEnumCertificatesInStore(store, prev);
                    if ctx.is_null() {
                        break;
                    }
                    let encoded = std::slice::from_raw_parts(
                        (*ctx).pbCertEncoded,
                        (*ctx).cbCertEncoded as usize,
                    );
                    if !encoded.is_empty() {
                        certs.push(CertificateDer::from(encoded.to_vec()));
                    }
                    prev = ctx;
                }
                let _ = CertCloseStore(store, 0);
            }
        }
        certs
    }
    #[cfg(unix)]
    {
        let mut candidate_paths: Vec<std::path::PathBuf> = Vec::new();
        if let Ok(env_path) = std::env::var("SSL_CERT_FILE") {
            let trimmed = env_path.trim();
            if !trimmed.is_empty() {
                candidate_paths.push(std::path::PathBuf::from(trimmed));
            }
        }
        for path in [
            "/etc/ssl/certs/ca-certificates.crt",
            "/etc/pki/tls/certs/ca-bundle.crt",
            "/etc/ssl/cert.pem",
            "/etc/ssl/ca-bundle.pem",
        ] {
            candidate_paths.push(std::path::PathBuf::from(path));
        }
        for path in candidate_paths {
            if let Ok(bytes) = std::fs::read(&path) {
                let parsed = load_pem_certificates(&bytes);
                if !parsed.is_empty() {
                    return parsed;
                }
            }
        }
        Vec::new()
    }
    #[cfg(not(any(target_os = "windows", unix)))]
    {
        Vec::new()
    }
}

/// Builds a production `RootCertStore` combining `webpki-roots` and OS native root CAs.
pub fn load_native_and_webpki_roots() -> RootCertStore {
    let mut roots = RootCertStore::from_iter(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    for cert in load_os_native_root_certs() {
        let _ = roots.add(cert);
    }
    roots
}

fn validate_endpoint(input: &str) -> Result<Url, TransportError> {
    if input.len() > 2048 || input.chars().any(char::is_whitespace) {
        return Err(TransportError::InvalidEndpoint);
    }
    let url = Url::parse(input).map_err(|_| TransportError::InvalidEndpoint)?;
    if url.scheme() != "wss"
        || url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(TransportError::InvalidEndpoint);
    }
    Ok(url)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rustls::{pki_types::PrivatePkcs8KeyDer, ServerConfig};
    use tokio::net::TcpListener;
    use tokio_rustls::TlsAcceptor;
    use tokio_tungstenite::{
        accept_hdr_async,
        tungstenite::handshake::server::{Request, Response},
    };

    fn hex_encode(bytes: &[u8]) -> String {
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }

    #[allow(clippy::result_large_err)] // tungstenite's required server callback error type
    async fn server(mode: u8) -> (u16, rustls::pki_types::CertificateDer<'static>) {
        let rcgen::CertifiedKey { cert, key_pair } =
            rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
        let cert = cert.der().clone();
        let key = PrivatePkcs8KeyDer::from(key_pair.serialize_der());
        #[allow(deprecated)]
        let config =
            ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_safe_default_protocol_versions()
                .unwrap()
                .with_no_client_auth()
                .with_single_cert(vec![cert.clone()], key.into())
                .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move {
            let Ok((stream, _)) = listener.accept().await else {
                return;
            };
            let Ok(tls) = TlsAcceptor::from(Arc::new(config)).accept(stream).await else {
                return;
            };
            let Ok(mut ws) = accept_hdr_async(tls, |request: &Request, mut response: Response| {
                if mode == 4 {
                    // Verify reverse-proxy / Cloudflare Tunnel WSS Upgrade headers.
                    let has_upgrade = request
                        .headers()
                        .get("upgrade")
                        .and_then(|v| v.to_str().ok())
                        .is_some_and(|v| v.eq_ignore_ascii_case("websocket"));
                    // Native device WSS clients MUST NOT send a browser Origin header so
                    // Device Gateway anti-CSWSH checks (`origins=[None]`) pass.
                    let no_browser_origin = request.headers().get("origin").is_none();
                    let has_host = request.headers().get("host").is_some();
                    let has_subprotocol = request
                        .headers()
                        .get("sec-websocket-protocol")
                        .and_then(|v| v.to_str().ok())
                        == Some(SUBPROTOCOL);
                    if !(has_upgrade && no_browser_origin && has_host && has_subprotocol) {
                        return Err(tokio_tungstenite::tungstenite::http::Response::builder()
                            .status(400)
                            .body(Some("missing reverse-proxy upgrade headers".into()))
                            .unwrap());
                    }
                }
                if mode != 3 {
                    response.headers_mut().insert(
                        "Sec-WebSocket-Protocol",
                        HeaderValue::from_static(SUBPROTOCOL),
                    );
                }
                Ok(response)
            })
            .await
            else {
                return;
            };
            if mode == 1 {
                let _ = ws.send(Message::Binary(vec![1, 2].into())).await;
            } else if mode == 2 {
                let _ = ws
                    .send(Message::Text("x".repeat(MAX_MESSAGE_BYTES + 1).into()))
                    .await;
            } else if let Some(Ok(message)) = ws.next().await {
                let _ = ws.send(message).await;
            }
        });
        (port, cert)
    }

    fn roots(cert: rustls::pki_types::CertificateDer<'static>) -> RootCertStore {
        let mut roots = RootCertStore::empty();
        roots.add(cert).unwrap();
        roots
    }

    #[test]
    fn endpoint_rejects_plaintext_and_credentials() {
        for endpoint in [
            "ws://example.com",
            "http://example.com",
            "https://example.com",
            "wss://u:p@example.com/ws",
            "wss://example.com/ws?token=secret",
            "wss://example.com/ws#fragment",
            "wss://bad host/ws",
        ] {
            assert_eq!(
                validate_endpoint(endpoint),
                Err(TransportError::InvalidEndpoint)
            );
            assert_eq!(
                validate_explicit_wss_endpoint(endpoint),
                Err(TransportError::InvalidEndpoint)
            );
        }
        assert!(validate_explicit_wss_endpoint("wss://example.com/device").is_ok());
        assert_eq!(
            canonical_https_origin("wss://example.com:8443/device").unwrap(),
            "https://example.com:8443"
        );
    }

    #[tokio::test]
    async fn real_tls_wss_exchange_and_message_limit() {
        let (port, cert) = server(0).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        assert!(socket.matches_https_origin(&format!("https://localhost:{port}")));
        assert!(!socket.matches_https_origin(&format!("https://127.0.0.1:{port}")));
        assert!(!socket.matches_https_origin("https://localhost"));
        assert_eq!(
            socket.send_text(&"x".repeat(MAX_MESSAGE_BYTES + 1)).await,
            Err(TransportError::MessageTooLarge)
        );
        socket.send_text("fixture").await.unwrap();
        assert_eq!(socket.receive_text().await.unwrap(), "fixture");
        socket.close().await;
        assert!(!socket.matches_https_origin(&format!("https://localhost:{port}")));
        assert_eq!(socket.send_text("late").await, Err(TransportError::Closed));
    }

    #[tokio::test]
    async fn tls_ca_pin_accepts_matching_der_and_spki_and_rejects_mismatch() {
        // Matching DER SHA-256 pin succeeds
        let (port, cert) = server(0).await;
        let der_pin = hex_encode(&cert_der_sha256(cert.as_ref()));
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert.clone()),
            Some(&der_pin),
        )
        .await
        .unwrap();
        socket.send_text("der-pinned").await.unwrap();
        assert_eq!(socket.receive_text().await.unwrap(), "der-pinned");
        socket.close().await;

        // Matching SPKI SHA-256 pin succeeds
        let (port2, cert2) = server(0).await;
        let spki_pin = hex_encode(&spki_sha256(cert2.as_ref()).expect("valid SPKI DER"));
        let mut socket2 = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port2}/device"),
            roots(cert2),
            Some(&spki_pin),
        )
        .await
        .unwrap();
        socket2.send_text("spki-pinned").await.unwrap();
        assert_eq!(socket2.receive_text().await.unwrap(), "spki-pinned");
        socket2.close().await;

        // Mismatched SHA-256 pin fails closed even with trusted root CA
        let (port3, cert3) = server(0).await;
        let wrong_pin = "ab".repeat(32);
        let err = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port3}/device"),
            roots(cert3.clone()),
            Some(&wrong_pin),
        )
        .await
        .err()
        .expect("mismatched pin must fail");
        assert_eq!(err, TransportError::TlsPinMismatch);

        // Malformed pin hex fails closed before connecting
        let err_bad = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port3}/device"),
            roots(cert3),
            Some("not-valid-hex"),
        )
        .await
        .err()
        .expect("invalid pin must fail");
        assert_eq!(err_bad, TransportError::InvalidCaPin);
    }

    #[tokio::test]
    async fn reverse_proxy_and_cloudflare_tunnel_upgrade_headers_are_sent() {
        let (port, cert) = server(4).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/v1/device/connect"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        socket.send_text("proxy-ok").await.unwrap();
        assert_eq!(socket.receive_text().await.unwrap(), "proxy-ok");
        socket.close().await;
    }

    #[tokio::test]
    async fn certificate_and_hostname_are_verified() {
        let (port, _) = server(0).await;
        let (other_port, other_cert) = server(0).await;
        assert!(ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(other_cert.clone()),
            None,
        )
        .await
        .is_err());
        assert!(ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://127.0.0.1:{other_port}/device"),
            roots(other_cert),
            None,
        )
        .await
        .is_err());
        let (port, _) = server(0).await;
        assert!(
            ServerVerifiedSocket::connect(&format!("wss://localhost:{port}/device"))
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn missing_protocol_negotiation_is_rejected() {
        let (port, cert) = server(3).await;
        assert!(ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .is_err());
    }

    #[tokio::test]
    async fn unexpected_binary_frame_invalidates_connection() {
        let (port, cert) = server(1).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        assert_eq!(
            socket.receive_text().await,
            Err(TransportError::InvalidFrame)
        );
        assert_eq!(socket.send_text("late").await, Err(TransportError::Closed));
    }

    #[tokio::test]
    async fn cancelling_pending_io_drops_connection() {
        let (port, cert) = server(0).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        assert!(timeout(Duration::from_millis(50), socket.receive_text())
            .await
            .is_err());
        assert_eq!(socket.send_text("late").await, Err(TransportError::Closed));
    }
    #[tokio::test]
    async fn oversized_inbound_message_invalidates_connection() {
        let (port, cert) = server(2).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        assert!(socket.receive_text().await.is_err());
        assert_eq!(socket.send_text("late").await, Err(TransportError::Closed));
    }

    #[tokio::test]
    async fn idle_receive_timeout_keeps_socket_open_for_resident_loop() {
        let (port, cert) = server(0).await;
        let mut socket = ServerVerifiedSocket::connect_with_roots_and_pin(
            &format!("wss://localhost:{port}/device"),
            roots(cert),
            None,
        )
        .await
        .unwrap();
        assert_eq!(
            socket
                .receive_text_with_timeout(Duration::from_millis(30))
                .await,
            Ok(None)
        );
        socket.send_text("after-idle").await.unwrap();
        assert_eq!(
            socket
                .receive_text_with_timeout(Duration::from_secs(2))
                .await
                .unwrap()
                .as_deref(),
            Some("after-idle")
        );
        socket.close().await;
    }

    #[test]
    fn native_and_webpki_root_store_loads_webpki_and_parses_pem_bundle() {
        let roots = load_native_and_webpki_roots();
        assert!(roots.len() >= webpki_roots::TLS_SERVER_ROOTS.len());

        let rcgen::CertifiedKey { cert, .. } =
            rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
        let pem_str = cert.pem();
        let parsed = load_pem_certificates(pem_str.as_bytes());
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed[0].as_ref(), cert.der().as_ref());
        assert_eq!(
            spki_sha256(parsed[0].as_ref()),
            spki_sha256(cert.der().as_ref())
        );
    }
}
