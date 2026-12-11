use std::fmt;

use serde::{Deserialize, Deserializer, Serialize, Serializer};
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use zeroize::Zeroize;

use crate::error::IpcError;

/// Length in bytes of a handshake CSPRNG nonce.
pub const NONCE_BYTES: usize = 32;

/// Domain separation label for scoped main pipe name derivation.
const PIPE_SCOPE_DOMAIN: &[u8] = b"aiagent-device-ipc-v1-pipe-scope|";

/// Domain separation label for dedicated Emergency Stop pipe name derivation.
const ESTOP_PIPE_SCOPE_DOMAIN: &[u8] = b"aiagent-device-estop-v1-pipe-scope|";

/// Domain separation label for handshake challenge binding.
const HANDSHAKE_DIGEST_DOMAIN: &[u8] = b"aiagent-device-ipc-v1-handshake|";

/// A 32-byte cryptographic nonce that is zeroized on drop and always redacted in logs/Debug.
#[derive(Clone)]
pub struct SecretNonce([u8; NONCE_BYTES]);

impl Drop for SecretNonce {
    fn drop(&mut self) {
        self.0.zeroize();
    }
}

impl SecretNonce {
    /// Generates a fresh 32-byte nonce using the OS CSPRNG. Fails closed on RNG error.
    pub fn generate() -> Result<Self, IpcError> {
        Self::generate_with(|buf| getrandom::getrandom(buf).map_err(|e| e.to_string()))
    }

    /// Generates a fresh 32-byte nonce using a caller-supplied RNG closure (for deterministic fail-closed testing).
    pub fn generate_with<F>(rng: F) -> Result<Self, IpcError>
    where
        F: FnOnce(&mut [u8]) -> Result<(), String>,
    {
        let mut bytes = [0u8; NONCE_BYTES];
        rng(&mut bytes).map_err(IpcError::RngFailure)?;
        if bytes.iter().all(|&b| b == 0) {
            return Err(IpcError::RngFailure(
                "CSPRNG returned all-zero nonce".to_string(),
            ));
        }
        Ok(Self(bytes))
    }

    /// Constructs a nonce from raw bytes (rejects all-zero bytes).
    pub fn from_bytes(bytes: [u8; NONCE_BYTES]) -> Result<Self, IpcError> {
        if bytes.iter().all(|&b| b == 0) {
            return Err(IpcError::HandshakeFailed(
                "nonce must not be all-zero".to_string(),
            ));
        }
        Ok(Self(bytes))
    }

    /// Exposes the raw nonce bytes for cryptographic digest computation.
    pub fn as_bytes(&self) -> &[u8; NONCE_BYTES] {
        &self.0
    }

    /// Constant-time equality comparison.
    pub fn ct_eq(&self, other: &Self) -> bool {
        bool::from(self.0.ct_eq(&other.0))
    }
}

impl PartialEq for SecretNonce {
    fn eq(&self, other: &Self) -> bool {
        self.ct_eq(other)
    }
}

impl Eq for SecretNonce {}

impl fmt::Debug for SecretNonce {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("SecretNonce([REDACTED])")
    }
}

impl fmt::Display for SecretNonce {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[REDACTED]")
    }
}

impl Serialize for SecretNonce {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        let hex_str = encode_hex(&self.0);
        serializer.serialize_str(&hex_str)
    }
}

impl<'de> Deserialize<'de> for SecretNonce {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let hex_str = String::deserialize(deserializer)?;
        let raw = decode_hex_32(&hex_str).map_err(serde::de::Error::custom)?;
        Self::from_bytes(raw).map_err(serde::de::Error::custom)
    }
}

/// A sensitive string value (pairing code, challenge digest, token) that is zeroized on drop
/// and never printed in `Debug` or `Display`.
#[derive(Clone)]
pub struct RedactedString(String);

impl Drop for RedactedString {
    fn drop(&mut self) {
        self.0.zeroize();
    }
}

impl RedactedString {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn ct_eq(&self, other: &Self) -> bool {
        let a = self.0.as_bytes();
        let b = other.0.as_bytes();
        if a.len() != b.len() {
            return false;
        }
        bool::from(a.ct_eq(b))
    }
}

impl PartialEq for RedactedString {
    fn eq(&self, other: &Self) -> bool {
        self.ct_eq(other)
    }
}

impl Eq for RedactedString {}

impl fmt::Debug for RedactedString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("RedactedString([REDACTED])")
    }
}

impl fmt::Display for RedactedString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[REDACTED]")
    }
}

impl Serialize for RedactedString {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: Serializer,
    {
        serializer.serialize_str(&self.0)
    }
}

impl<'de> Deserialize<'de> for RedactedString {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let value = String::deserialize(deserializer)?;
        Ok(Self(value))
    }
}

/// Generates a random 128-bit hex identifier using the OS CSPRNG. Fails closed on RNG error.
pub fn generate_random_id(prefix: &str) -> Result<String, IpcError> {
    generate_random_id_with(prefix, |buf| {
        getrandom::getrandom(buf).map_err(|e| e.to_string())
    })
}

/// Generates a random 128-bit hex identifier using a caller-supplied RNG closure.
pub fn generate_random_id_with<F>(prefix: &str, rng: F) -> Result<String, IpcError>
where
    F: FnOnce(&mut [u8]) -> Result<(), String>,
{
    let mut buf = [0u8; 16];
    rng(&mut buf).map_err(IpcError::RngFailure)?;
    if buf.iter().all(|&b| b == 0) {
        return Err(IpcError::RngFailure(
            "CSPRNG returned all-zero identifier".to_string(),
        ));
    }
    Ok(format!("{prefix}-{}", encode_hex(&buf)))
}

/// Computes the deterministic challenge digest binding client nonce, server nonce, session ID,
/// and protocol version.
pub fn compute_handshake_digest(
    protocol_version: u32,
    session_id: &str,
    client_nonce: &SecretNonce,
    server_nonce: &SecretNonce,
) -> RedactedString {
    let mut hasher = Sha256::new();
    hasher.update(HANDSHAKE_DIGEST_DOMAIN);
    hasher.update(protocol_version.to_le_bytes());
    hasher.update(session_id.as_bytes());
    hasher.update(b"|");
    hasher.update(client_nonce.as_bytes());
    hasher.update(server_nonce.as_bytes());
    let digest = hasher.finalize();
    RedactedString::new(encode_hex(&digest))
}

/// Derives the deterministic Windows Named Pipe path scoped to the OS user SID and interactive
/// Windows session ID:
///
/// `\\.\pipe\aiagent-device-v1-<scope_hash>`
///
/// Rejects empty SIDs and Session 0 (non-interactive Windows Services session).
pub fn derive_scoped_pipe_name(
    user_sid: &str,
    interactive_session_id: u32,
) -> Result<String, IpcError> {
    let trimmed = user_sid.trim();
    if trimmed.is_empty() {
        return Err(IpcError::InvalidScope(
            "OS user SID must not be empty".to_string(),
        ));
    }
    if interactive_session_id == 0 {
        return Err(IpcError::UnauthorizedPeer {
            reason: "Session 0 is non-interactive and disallowed for device IPC".to_string(),
        });
    }
    let mut hasher = Sha256::new();
    hasher.update(PIPE_SCOPE_DOMAIN);
    hasher.update(trimmed.as_bytes());
    hasher.update(b"|");
    hasher.update(interactive_session_id.to_le_bytes());
    let digest = hasher.finalize();
    // 16 bytes = 32 lowercase hex characters (128-bit collision-resistant scope suffix)
    let scope_hash = encode_hex(&digest[..16]);
    Ok(format!(r"\\.\pipe\aiagent-device-v1-{scope_hash}"))
}

/// Derives the deterministic dedicated Emergency Stop Named Pipe path scoped to the OS user SID
/// and interactive Windows session ID:
///
/// `\\.\pipe\aiagent-device-estop-v1-<scope_hash>`
///
/// Rejects empty SIDs and Session 0.
pub fn derive_estop_pipe_name(
    user_sid: &str,
    interactive_session_id: u32,
) -> Result<String, IpcError> {
    let trimmed = user_sid.trim();
    if trimmed.is_empty() {
        return Err(IpcError::InvalidScope(
            "OS user SID must not be empty".to_string(),
        ));
    }
    if interactive_session_id == 0 {
        return Err(IpcError::UnauthorizedPeer {
            reason: "Session 0 is non-interactive and disallowed for Emergency Stop IPC"
                .to_string(),
        });
    }
    let mut hasher = Sha256::new();
    hasher.update(ESTOP_PIPE_SCOPE_DOMAIN);
    hasher.update(trimmed.as_bytes());
    hasher.update(b"|");
    hasher.update(interactive_session_id.to_le_bytes());
    let digest = hasher.finalize();
    let scope_hash = encode_hex(&digest[..16]);
    Ok(format!(r"\\.\pipe\aiagent-device-estop-v1-{scope_hash}"))
}

/// Derives the deterministic dedicated Emergency Stop Named Pipe path from an OS user SID string
/// (`\\.\pipe\aiagent-device-estop-v1-<sid_hash>`).
pub fn estop_pipe_name_for_sid(sid: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(ESTOP_PIPE_SCOPE_DOMAIN);
    hasher.update(sid.trim().as_bytes());
    let digest = hasher.finalize();
    let sid_hash = encode_hex(&digest[..16]);
    format!(r"\\.\pipe\aiagent-device-estop-v1-{sid_hash}")
}

pub(crate) fn encode_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

fn decode_hex_32(input: &str) -> Result<[u8; NONCE_BYTES], String> {
    if input.len() != NONCE_BYTES * 2 {
        return Err(format!(
            "expected {} hex chars, got {}",
            NONCE_BYTES * 2,
            input.len()
        ));
    }
    let bytes = input.as_bytes();
    let mut out = [0u8; NONCE_BYTES];
    for (i, slot) in out.iter_mut().enumerate() {
        let hi = hex_nibble(bytes[i * 2])?;
        let lo = hex_nibble(bytes[i * 2 + 1])?;
        *slot = (hi << 4) | lo;
    }
    Ok(out)
}

fn hex_nibble(byte: u8) -> Result<u8, String> {
    match byte {
        b'0'..=b'9' => Ok(byte - b'0'),
        b'a'..=b'f' => Ok(byte - b'a' + 10),
        b'A'..=b'F' => Ok(byte - b'A' + 10),
        _ => Err(format!("invalid hex character: 0x{byte:02x}")),
    }
}
