use std::collections::BTreeMap;
use std::fmt;
use std::sync::atomic::{Ordering, compiler_fence};

/// Constant redaction placeholder emitted by `SecretString` formatting.
pub const REDACTED_PLACEHOLDER: &str = "<REDACTED>";

/// Secret-bearing string wrapper that always formats as `<REDACTED>` and
/// zeroizes its underlying buffer on drop.
#[derive(Clone, PartialEq, Eq)]
pub struct SecretString {
    inner: String,
}

impl SecretString {
    #[must_use]
    pub fn new(value: impl Into<String>) -> Self {
        Self {
            inner: value.into(),
        }
    }

    #[must_use]
    pub fn expose(&self) -> &str {
        &self.inner
    }

    #[must_use]
    pub fn len(&self) -> usize {
        self.inner.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }
}

impl From<String> for SecretString {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

impl From<&str> for SecretString {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl fmt::Debug for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(REDACTED_PLACEHOLDER)
    }
}

impl fmt::Display for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(REDACTED_PLACEHOLDER)
    }
}

impl Drop for SecretString {
    fn drop(&mut self) {
        zeroize_bytes(unsafe { self.inner.as_bytes_mut() });
        self.inner.clear();
    }
}

/// Overwrites every byte in `buf` with zero using volatile writes so the
/// compiler cannot optimize away the wipe.
pub fn zeroize_bytes(buf: &mut [u8]) {
    for byte in buf.iter_mut() {
        // SAFETY: `byte` is a valid, aligned mutable reference to a u8 element.
        unsafe {
            std::ptr::write_volatile(byte, 0);
        }
    }
    compiler_fence(Ordering::SeqCst);
}

/// Replaces any known secret values in `text` with `<REDACTED>`.
#[must_use]
pub fn redact_secret_text(text: &str, secrets: &[&SecretString]) -> String {
    let mut sanitized = text.to_owned();
    for secret in secrets {
        let raw = secret.expose();
        if !raw.is_empty() {
            sanitized = sanitized.replace(raw, REDACTED_PLACEHOLDER);
        }
    }
    sanitized
}

/// Platform-agnostic error returned by storage and secret port implementations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PortError {
    NotFound,
    PermissionDenied,
    StorageFull,
    Unavailable(String),
    Serialization(String),
}

impl fmt::Display for PortError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotFound => f.write_str("item not found"),
            Self::PermissionDenied => f.write_str("permission denied"),
            Self::StorageFull => f.write_str("storage capacity exceeded"),
            Self::Unavailable(msg) => write!(f, "port unavailable: {msg}"),
            Self::Serialization(msg) => write!(f, "serialization error: {msg}"),
        }
    }
}

impl std::error::Error for PortError {}

/// Monotonic / wall-clock millisecond provider injected by the host platform.
pub trait ClockPort {
    fn now_ms(&self) -> u64;
}

/// Non-secret key-value storage port (IndexedDB / localStorage / AppDir / Preferences).
/// Never store authentication tokens or secrets here; use [`SecretStorePort`].
pub trait KeyValueStoragePort {
    fn get(&self, key: &str) -> Result<Option<String>, PortError>;
    fn set(&mut self, key: &str, value: &str) -> Result<(), PortError>;
    fn delete(&mut self, key: &str) -> Result<(), PortError>;
    fn purge_prefix(&mut self, prefix: &str) -> Result<(), PortError>;
}

/// OS-backed secure secret storage port (Credential Manager / Keystore / Keychain / Web memory).
pub trait SecretStorePort {
    fn get_secret(&self, key: &str) -> Result<Option<SecretString>, PortError>;
    fn set_secret(&mut self, key: &str, secret: SecretString) -> Result<(), PortError>;
    fn delete_secret(&mut self, key: &str) -> Result<(), PortError>;
    fn purge_all_secrets(&mut self) -> Result<(), PortError>;
}

/// Deterministic clock implementation for unit tests and replay harnesses.
#[derive(Debug, Clone, Default)]
pub struct FixedClock {
    now_ms: u64,
}

impl FixedClock {
    #[must_use]
    pub const fn new(now_ms: u64) -> Self {
        Self { now_ms }
    }

    pub fn advance(&mut self, delta_ms: u64) {
        self.now_ms = self.now_ms.saturating_add(delta_ms);
    }

    pub fn set(&mut self, now_ms: u64) {
        self.now_ms = now_ms;
    }
}

impl ClockPort for FixedClock {
    fn now_ms(&self) -> u64 {
        self.now_ms
    }
}

/// Pure in-memory [`KeyValueStoragePort`] for tests and ephemeral hosts.
#[derive(Debug, Clone, Default)]
pub struct MemoryKvStore {
    entries: BTreeMap<String, String>,
}

impl MemoryKvStore {
    #[must_use]
    pub fn len(&self) -> usize {
        self.entries.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

impl KeyValueStoragePort for MemoryKvStore {
    fn get(&self, key: &str) -> Result<Option<String>, PortError> {
        Ok(self.entries.get(key).cloned())
    }

    fn set(&mut self, key: &str, value: &str) -> Result<(), PortError> {
        self.entries.insert(key.to_owned(), value.to_owned());
        Ok(())
    }

    fn delete(&mut self, key: &str) -> Result<(), PortError> {
        self.entries.remove(key);
        Ok(())
    }

    fn purge_prefix(&mut self, prefix: &str) -> Result<(), PortError> {
        self.entries.retain(|k, _| !k.starts_with(prefix));
        Ok(())
    }
}

/// Pure in-memory [`SecretStorePort`] for tests and Web ephemeral sessions.
#[derive(Debug, Default)]
pub struct MemorySecretStore {
    secrets: BTreeMap<String, SecretString>,
}

impl MemorySecretStore {
    #[must_use]
    pub fn len(&self) -> usize {
        self.secrets.len()
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.secrets.is_empty()
    }
}

impl SecretStorePort for MemorySecretStore {
    fn get_secret(&self, key: &str) -> Result<Option<SecretString>, PortError> {
        Ok(self.secrets.get(key).cloned())
    }

    fn set_secret(&mut self, key: &str, secret: SecretString) -> Result<(), PortError> {
        self.secrets.insert(key.to_owned(), secret);
        Ok(())
    }

    fn delete_secret(&mut self, key: &str) -> Result<(), PortError> {
        self.secrets.remove(key);
        Ok(())
    }

    fn purge_all_secrets(&mut self) -> Result<(), PortError> {
        self.secrets.clear();
        Ok(())
    }
}
