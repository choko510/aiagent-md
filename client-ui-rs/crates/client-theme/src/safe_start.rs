use crate::builtins::builtin_dark;
use crate::sha256::sha256_hex;
use crate::snapshot::{ThemeSnapshot, parse_and_validate_theme};
#[cfg(not(target_arch = "wasm32"))]
use crate::storage::FsThemeStorage;
use crate::storage::{MemoryThemeStorage, ThemeStorage};
use client_ui_model::RejectCode;
use serde::{Deserialize, Serialize};
#[cfg(not(target_arch = "wasm32"))]
use std::path::{Path, PathBuf};
use std::sync::Arc;

pub const LKG_STORAGE_KEY: &str = "lkg.json";
pub const ATTEMPT_STORAGE_KEY: &str = "startup_attempt.json";
pub const QUARANTINE_STORAGE_KEY: &str = "quarantine.json";

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LkgPointer {
    pub theme_id: String,
    pub manifest_sha256: String,
    pub manifest_json: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct StartupAttemptMarker {
    pub theme_id: String,
    pub manifest_sha256: String,
    pub attempt_count: u32,
    pub pending: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum QuarantineReason {
    CrashOnPreviousStartup,
    MalformedTheme(RejectCode),
    CorruptedLkgPointer,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct QuarantineRecord {
    pub theme_id: Option<String>,
    pub manifest_sha256: String,
    pub reason: QuarantineReason,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SafeStartSource {
    Requested,
    LastKnownGood,
    BuiltinSafeStart,
}

#[derive(Debug, Clone)]
pub struct SafeStartOutcome {
    pub snapshot: ThemeSnapshot,
    pub source: SafeStartSource,
    pub recovered_from_crash: bool,
    pub quarantined_themes: Vec<QuarantineRecord>,
    pub warnings: Vec<String>,
}

/// Manages atomic Last-Known-Good (LKG) pointers, startup crash-detection markers,
/// and quarantine recovery back to validated LKG or built-in Safe-Start themes.
///
/// Backed by any [`ThemeStorage`] implementation (`FsThemeStorage` on Desktop,
/// `MemoryThemeStorage` or custom Web/Mobile storage adapters on WASM/Mobile).
#[derive(Debug, Clone)]
pub struct SafeStartController {
    storage: Arc<dyn ThemeStorage>,
    #[cfg(not(target_arch = "wasm32"))]
    state_dir: PathBuf,
}

impl SafeStartController {
    /// Creates a filesystem-backed controller (backward-compatible Desktop constructor).
    #[cfg(not(target_arch = "wasm32"))]
    pub fn new(state_dir: impl Into<PathBuf>) -> Self {
        let dir = state_dir.into();
        let storage: Arc<dyn ThemeStorage> = Arc::new(FsThemeStorage::new(dir.clone()));
        Self {
            storage,
            state_dir: dir,
        }
    }

    /// Creates a controller backed by an arbitrary [`ThemeStorage`] implementation.
    ///
    /// Works identically across Desktop, WASM, Android, and iOS targets.
    pub fn with_storage(storage: Arc<dyn ThemeStorage>) -> Self {
        Self {
            storage,
            #[cfg(not(target_arch = "wasm32"))]
            state_dir: PathBuf::new(),
        }
    }

    /// Creates a controller backed by a fresh [`MemoryThemeStorage`].
    pub fn in_memory() -> Self {
        Self::with_storage(Arc::new(MemoryThemeStorage::new()))
    }

    pub fn storage(&self) -> &Arc<dyn ThemeStorage> {
        &self.storage
    }

    #[cfg(not(target_arch = "wasm32"))]
    pub fn state_dir(&self) -> &Path {
        &self.state_dir
    }

    fn read_utf8(&self, key: &str) -> Option<String> {
        let bytes = self.storage.read(key).ok()??;
        String::from_utf8(bytes).ok()
    }

    pub fn read_lkg(&self) -> Option<LkgPointer> {
        let raw = self.read_utf8(LKG_STORAGE_KEY)?;
        serde_json::from_str::<LkgPointer>(&raw).ok()
    }

    pub fn read_attempt_marker(&self) -> Option<StartupAttemptMarker> {
        let raw = self.read_utf8(ATTEMPT_STORAGE_KEY)?;
        serde_json::from_str::<StartupAttemptMarker>(&raw).ok()
    }

    pub fn read_quarantine(&self) -> Vec<QuarantineRecord> {
        let Some(raw) = self.read_utf8(QUARANTINE_STORAGE_KEY) else {
            return Vec::new();
        };
        serde_json::from_str::<Vec<QuarantineRecord>>(&raw).unwrap_or_default()
    }

    fn write_quarantine(&self, records: &[QuarantineRecord]) -> std::io::Result<()> {
        let json = serde_json::to_vec_pretty(records).unwrap_or_else(|_| b"[]".to_vec());
        self.storage
            .write_atomic(QUARANTINE_STORAGE_KEY, &json)
            .map_err(std::io::Error::from)
    }

    fn add_quarantine(
        &self,
        records: &mut Vec<QuarantineRecord>,
        theme_id: Option<String>,
        manifest_sha256: String,
        reason: QuarantineReason,
    ) {
        let exists = records
            .iter()
            .any(|r| r.manifest_sha256 == manifest_sha256 && r.reason == reason);
        if !exists {
            records.push(QuarantineRecord {
                theme_id,
                manifest_sha256,
                reason,
            });
        }
    }

    pub fn clear_quarantine(&self) -> std::io::Result<()> {
        self.storage
            .remove(QUARANTINE_STORAGE_KEY)
            .map_err(std::io::Error::from)
    }

    fn is_quarantined(&self, records: &[QuarantineRecord], sha256: &str) -> bool {
        records.iter().any(|r| r.manifest_sha256 == sha256)
    }

    fn write_attempt_marker(&self, theme_id: &str, sha256: &str) -> std::io::Result<()> {
        let marker = StartupAttemptMarker {
            theme_id: theme_id.to_string(),
            manifest_sha256: sha256.to_string(),
            attempt_count: 1,
            pending: true,
        };
        let json = serde_json::to_vec_pretty(&marker).unwrap_or_default();
        self.storage
            .write_atomic(ATTEMPT_STORAGE_KEY, &json)
            .map_err(std::io::Error::from)
    }

    pub fn begin_startup(&self, requested_theme_json: Option<&str>) -> SafeStartOutcome {
        let mut quarantine = self.read_quarantine();
        let mut warnings = Vec::new();
        let mut recovered_from_crash = false;

        // 1. Detect unfinished previous startup attempt marker -> crash recovery & quarantine
        if let Some(raw_marker) = self.read_utf8(ATTEMPT_STORAGE_KEY) {
            match serde_json::from_str::<StartupAttemptMarker>(&raw_marker) {
                Ok(marker) if marker.pending => {
                    recovered_from_crash = true;
                    warnings.push(format!(
                        "previous startup crashed while loading theme '{}' ({})",
                        marker.theme_id, marker.manifest_sha256
                    ));
                    self.add_quarantine(
                        &mut quarantine,
                        Some(marker.theme_id),
                        marker.manifest_sha256,
                        QuarantineReason::CrashOnPreviousStartup,
                    );
                }
                Err(_) => {
                    recovered_from_crash = true;
                    warnings.push("corrupted startup attempt marker detected".to_string());
                }
                Ok(_) => {}
            }
            let _ = self.storage.remove(ATTEMPT_STORAGE_KEY);
        }

        // 2. Try requested theme if present and not quarantined
        if let Some(raw_req) = requested_theme_json {
            let req_sha = sha256_hex(raw_req.as_bytes());
            if self.is_quarantined(&quarantine, &req_sha) {
                warnings.push(format!(
                    "requested theme ({req_sha}) is quarantined; falling back"
                ));
            } else {
                match parse_and_validate_theme(raw_req) {
                    Ok(snap) => {
                        let _ = self.write_attempt_marker(&snap.id, &snap.manifest_sha256);
                        let _ = self.write_quarantine(&quarantine);
                        return SafeStartOutcome {
                            snapshot: snap,
                            source: SafeStartSource::Requested,
                            recovered_from_crash,
                            quarantined_themes: quarantine,
                            warnings,
                        };
                    }
                    Err(err) => {
                        let maybe_id = serde_json::from_str::<serde_json::Value>(raw_req)
                            .ok()
                            .and_then(|v| {
                                v.get("id")
                                    .and_then(|i| i.as_str())
                                    .map(ToString::to_string)
                            });
                        warnings.push(format!(
                            "requested theme rejected ({:?}: {}); quarantined",
                            err.code, err.message
                        ));
                        self.add_quarantine(
                            &mut quarantine,
                            maybe_id,
                            req_sha,
                            QuarantineReason::MalformedTheme(err.code),
                        );
                    }
                }
            }
        }

        // 3. Fallback to validated atomic LKG pointer
        if let Some(raw_lkg) = self.read_utf8(LKG_STORAGE_KEY) {
            match serde_json::from_str::<LkgPointer>(&raw_lkg) {
                Ok(lkg) => {
                    let actual_sha = sha256_hex(lkg.manifest_json.as_bytes());
                    if actual_sha != lkg.manifest_sha256 {
                        warnings.push("LKG pointer checksum mismatch; quarantining".to_string());
                        self.add_quarantine(
                            &mut quarantine,
                            Some(lkg.theme_id),
                            lkg.manifest_sha256,
                            QuarantineReason::CorruptedLkgPointer,
                        );
                    } else if self.is_quarantined(&quarantine, &lkg.manifest_sha256) {
                        warnings.push(
                            "LKG theme is quarantined; using built-in safe-start".to_string(),
                        );
                    } else {
                        match parse_and_validate_theme(&lkg.manifest_json) {
                            Ok(snap) => {
                                let _ = self.write_attempt_marker(&snap.id, &snap.manifest_sha256);
                                let _ = self.write_quarantine(&quarantine);
                                return SafeStartOutcome {
                                    snapshot: snap,
                                    source: SafeStartSource::LastKnownGood,
                                    recovered_from_crash,
                                    quarantined_themes: quarantine,
                                    warnings,
                                };
                            }
                            Err(err) => {
                                warnings.push(format!(
                                    "LKG theme validation failed ({:?}); quarantined",
                                    err.code
                                ));
                                self.add_quarantine(
                                    &mut quarantine,
                                    Some(lkg.theme_id),
                                    lkg.manifest_sha256,
                                    QuarantineReason::MalformedTheme(err.code),
                                );
                            }
                        }
                    }
                }
                Err(_) => {
                    warnings
                        .push("corrupted LKG pointer JSON; using built-in safe-start".to_string());
                    self.add_quarantine(
                        &mut quarantine,
                        None,
                        sha256_hex(raw_lkg.as_bytes()),
                        QuarantineReason::CorruptedLkgPointer,
                    );
                }
            }
        }

        // 4. Final guarantee: Built-in Safe-Start (builtin.dark)
        let _ = self.write_quarantine(&quarantine);
        let safe = builtin_dark();
        let _ = self.write_attempt_marker(&safe.id, &safe.manifest_sha256);
        SafeStartOutcome {
            snapshot: safe,
            source: SafeStartSource::BuiltinSafeStart,
            recovered_from_crash,
            quarantined_themes: quarantine,
            warnings,
        }
    }

    pub fn mark_startup_succeeded(&self, snapshot: &ThemeSnapshot) -> std::io::Result<()> {
        self.storage
            .remove(ATTEMPT_STORAGE_KEY)
            .map_err(std::io::Error::from)?;
        let lkg = LkgPointer {
            theme_id: snapshot.id.clone(),
            manifest_sha256: snapshot.manifest_sha256.clone(),
            manifest_json: snapshot.manifest_json.clone(),
        };
        let bytes = serde_json::to_vec_pretty(&lkg).unwrap_or_default();
        self.storage
            .write_atomic(LKG_STORAGE_KEY, &bytes)
            .map_err(std::io::Error::from)
    }
}
