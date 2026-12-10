use std::collections::BTreeMap;
use std::fmt;
use std::io;
use std::sync::RwLock;

/// Error returned by a [`ThemeStorage`] backend.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThemeStorageError {
    pub message: String,
}

impl ThemeStorageError {
    pub fn new(message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
        }
    }
}

impl fmt::Display for ThemeStorageError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for ThemeStorageError {}

impl From<io::Error> for ThemeStorageError {
    fn from(err: io::Error) -> Self {
        Self {
            message: err.to_string(),
        }
    }
}

impl From<ThemeStorageError> for io::Error {
    fn from(err: ThemeStorageError) -> Self {
        io::Error::other(err.message)
    }
}

/// Platform-agnostic key-value persistence layer for Safe-Start theme state
/// (`lkg.json`, `startup_attempt.json`, `quarantine.json`).
///
/// Desktop uses [`FsThemeStorage`]; Web/WASM and Mobile can provide
/// [`MemoryThemeStorage`] or custom bridges backed by `localStorage`, IndexedDB,
/// Android AppDir/Keystore, or iOS Keychain/AppGroup storage.
pub trait ThemeStorage: fmt::Debug + Send + Sync {
    /// Reads the raw bytes stored under `key`, or `Ok(None)` if not present.
    fn read(&self, key: &str) -> Result<Option<Vec<u8>>, ThemeStorageError>;

    /// Atomically writes `bytes` under `key`.
    fn write_atomic(&self, key: &str, bytes: &[u8]) -> Result<(), ThemeStorageError>;

    /// Removes `key` if present. Removing a missing key must succeed.
    fn remove(&self, key: &str) -> Result<(), ThemeStorageError>;
}

/// Pure in-memory [`ThemeStorage`] implementation.
///
/// Available on all targets including `wasm32-unknown-unknown`, Android, iOS, and tests.
#[derive(Debug, Default)]
pub struct MemoryThemeStorage {
    entries: RwLock<BTreeMap<String, Vec<u8>>>,
}

impl MemoryThemeStorage {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn insert_raw(&self, key: impl Into<String>, bytes: Vec<u8>) {
        if let Ok(mut guard) = self.entries.write() {
            guard.insert(key.into(), bytes);
        }
    }

    pub fn get_string(&self, key: &str) -> Option<String> {
        let guard = self.entries.read().ok()?;
        let bytes = guard.get(key)?;
        String::from_utf8(bytes.clone()).ok()
    }

    pub fn keys(&self) -> Vec<String> {
        self.entries
            .read()
            .map(|g| g.keys().cloned().collect())
            .unwrap_or_default()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.read().map(|g| g.is_empty()).unwrap_or(true)
    }
}

impl ThemeStorage for MemoryThemeStorage {
    fn read(&self, key: &str) -> Result<Option<Vec<u8>>, ThemeStorageError> {
        let guard = self
            .entries
            .read()
            .map_err(|_| ThemeStorageError::new("memory theme storage lock poisoned"))?;
        Ok(guard.get(key).cloned())
    }

    fn write_atomic(&self, key: &str, bytes: &[u8]) -> Result<(), ThemeStorageError> {
        let mut guard = self
            .entries
            .write()
            .map_err(|_| ThemeStorageError::new("memory theme storage lock poisoned"))?;
        guard.insert(key.to_string(), bytes.to_vec());
        Ok(())
    }

    fn remove(&self, key: &str) -> Result<(), ThemeStorageError> {
        let mut guard = self
            .entries
            .write()
            .map_err(|_| ThemeStorageError::new("memory theme storage lock poisoned"))?;
        guard.remove(key);
        Ok(())
    }
}

/// Filesystem-backed [`ThemeStorage`] using temp-file + `sync_all` + atomic rename.
#[cfg(not(target_arch = "wasm32"))]
#[derive(Debug, Clone)]
pub struct FsThemeStorage {
    state_dir: std::path::PathBuf,
}

#[cfg(not(target_arch = "wasm32"))]
impl FsThemeStorage {
    pub fn new(state_dir: impl Into<std::path::PathBuf>) -> Self {
        Self {
            state_dir: state_dir.into(),
        }
    }

    pub fn state_dir(&self) -> &std::path::Path {
        &self.state_dir
    }

    fn validate_key(key: &str) -> Result<&str, ThemeStorageError> {
        if key.is_empty() || key.contains('/') || key.contains('\\') || key.contains("..") {
            return Err(ThemeStorageError::new(format!(
                "invalid theme storage key: {key}"
            )));
        }
        Ok(key)
    }

    fn key_path(&self, key: &str) -> Result<std::path::PathBuf, ThemeStorageError> {
        Ok(self.state_dir.join(Self::validate_key(key)?))
    }
}

#[cfg(not(target_arch = "wasm32"))]
impl ThemeStorage for FsThemeStorage {
    fn read(&self, key: &str) -> Result<Option<Vec<u8>>, ThemeStorageError> {
        let path = self.key_path(key)?;
        match std::fs::read(&path) {
            Ok(bytes) => Ok(Some(bytes)),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(err) => Err(ThemeStorageError::from(err)),
        }
    }

    fn write_atomic(&self, key: &str, bytes: &[u8]) -> Result<(), ThemeStorageError> {
        use std::io::Write;
        let target = self.key_path(key)?;
        std::fs::create_dir_all(&self.state_dir)?;
        let file_name = target
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("state");
        let tmp = self
            .state_dir
            .join(format!(".{file_name}.tmp.{}", std::process::id()));
        {
            let mut f = std::fs::OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .open(&tmp)?;
            f.write_all(bytes)?;
            f.sync_all()?;
        }
        std::fs::rename(&tmp, &target)?;
        Ok(())
    }

    fn remove(&self, key: &str) -> Result<(), ThemeStorageError> {
        let path = self.key_path(key)?;
        match std::fs::remove_file(&path) {
            Ok(()) => Ok(()),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(err) => Err(ThemeStorageError::from(err)),
        }
    }
}
