use crate::builtins::builtin_dark;
use crate::sha256::sha256_hex;
use crate::snapshot::{ThemeSnapshot, parse_and_validate_theme};
use client_ui_model::RejectCode;
use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

const LKG_FILE: &str = "lkg.json";
const ATTEMPT_FILE: &str = "startup_attempt.json";
const QUARANTINE_FILE: &str = "quarantine.json";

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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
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
#[derive(Debug, Clone)]
pub struct SafeStartController {
    state_dir: PathBuf,
}

impl SafeStartController {
    pub fn new(state_dir: impl Into<PathBuf>) -> Self {
        Self {
            state_dir: state_dir.into(),
        }
    }

    pub fn state_dir(&self) -> &Path {
        &self.state_dir
    }

    fn lkg_path(&self) -> PathBuf {
        self.state_dir.join(LKG_FILE)
    }

    fn attempt_path(&self) -> PathBuf {
        self.state_dir.join(ATTEMPT_FILE)
    }

    fn quarantine_path(&self) -> PathBuf {
        self.state_dir.join(QUARANTINE_FILE)
    }

    fn atomic_write(&self, target: &Path, bytes: &[u8]) -> std::io::Result<()> {
        fs::create_dir_all(&self.state_dir)?;
        let file_name = target
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("state");
        let tmp = self.state_dir.join(format!(".{file_name}.tmp.{}", std::process::id()));
        {
            let mut f = OpenOptions::new()
                .create(true)
                .write(true)
                .truncate(true)
                .open(&tmp)?;
            f.write_all(bytes)?;
            f.sync_all()?;
        }
        fs::rename(&tmp, target)?;
        Ok(())
    }

    pub fn read_lkg(&self) -> Option<LkgPointer> {
        let raw = fs::read_to_string(self.lkg_path()).ok()?;
        serde_json::from_str::<LkgPointer>(&raw).ok()
    }

    pub fn read_attempt_marker(&self) -> Option<StartupAttemptMarker> {
        let raw = fs::read_to_string(self.attempt_path()).ok()?;
        serde_json::from_str::<StartupAttemptMarker>(&raw).ok()
    }

    pub fn read_quarantine(&self) -> Vec<QuarantineRecord> {
        let Ok(raw) = fs::read_to_string(self.quarantine_path()) else {
            return Vec::new();
        };
        serde_json::from_str::<Vec<QuarantineRecord>>(&raw).unwrap_or_default()
    }

    fn write_quarantine(&self, records: &[QuarantineRecord]) -> std::io::Result<()> {
        let json = serde_json::to_vec_pretty(records).unwrap_or_else(|_| b"[]".to_vec());
        self.atomic_write(&self.quarantine_path(), &json)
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
        if self.quarantine_path().exists() {
            fs::remove_file(self.quarantine_path())?;
        }
        Ok(())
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
        self.atomic_write(&self.attempt_path(), &json)
    }

    pub fn begin_startup(&self, requested_theme_json: Option<&str>) -> SafeStartOutcome {
        let mut quarantine = self.read_quarantine();
        let mut warnings = Vec::new();
        let mut recovered_from_crash = false;

        // 1. Detect unfinished previous startup attempt marker -> crash recovery & quarantine
        if let Ok(raw_marker) = fs::read_to_string(self.attempt_path()) {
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
            let _ = fs::remove_file(self.attempt_path());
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
                            .and_then(|v| v.get("id").and_then(|i| i.as_str()).map(ToString::to_string));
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
        if let Ok(raw_lkg) = fs::read_to_string(self.lkg_path()) {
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
                        warnings.push("LKG theme is quarantined; using built-in safe-start".to_string());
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
                    warnings.push("corrupted LKG pointer JSON; using built-in safe-start".to_string());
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
        if self.attempt_path().exists() {
            fs::remove_file(self.attempt_path())?;
        }
        let lkg = LkgPointer {
            theme_id: snapshot.id.clone(),
            manifest_sha256: snapshot.manifest_sha256.clone(),
            manifest_json: snapshot.manifest_json.clone(),
        };
        let bytes = serde_json::to_vec_pretty(&lkg).unwrap_or_default();
        self.atomic_write(&self.lkg_path(), &bytes)?;
        Ok(())
    }
}
