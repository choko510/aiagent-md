//! R7 Versioned, Idempotent, Fail-Closed Data Migration (`DataMigrator`).
//!
//! Reads legacy `device-client` data directories (`journal.db`, `enrollment.json`,
//! `device-identities-v1/<digest>.key`, and `service-state.json`) **in-place**:
//! - Protected by an exclusive migration lock (`.migration.lock`).
//! - Writes an atomic, versioned marker (`migration-state.json`).
//! - Idempotent on re-run (`MigrationOutcome::AlreadyMigratedIdempotent`).
//! - Fail-closed on any corruption (corrupt JSON, corrupt SQLite journal, unsupported schema
//!   version, symlink/0-byte identity key) or scope mismatch (explicit re-pair required;
//!   NEVER silently overwrites or deletes existing identity keys!).
//! - Rollback-safe monotonic preservation of `Stopped`, `Revoked`, unresolved `UNKNOWN`
//!   operations, and consumed permits/effects.

use crate::dto::{ScopeBindingKey, ServiceError};
use crate::service::default_local_scope;
use crate::store::{
    enrollment_file_path, is_unconnected_endpoint, load_service_state, save_service_state,
    validate_ca_pin_sha256, validate_wss_endpoint, PersistedEnrollment,
};
use aiagent_device_core::journal::EffectState;
use aiagent_device_core::protocol::hex_digest;
use aiagent_device_core::security::restrict_path_owner_only;
use aiagent_device_core::{ControlRecord, LocalJournal};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

/// Current on-disk migration schema version.
pub const CURRENT_DATA_SCHEMA_VERSION: u32 = 1;
/// Versioned migration state marker filename stored in the data directory.
pub const MIGRATION_STATE_FILENAME: &str = "migration-state.json";
/// Exclusive migration lockfile preventing concurrent migration races.
pub const MIGRATION_LOCK_FILENAME: &str = ".migration.lock";
const IDENTITY_STORE_DIR_NAME: &str = "device-identities-v1";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MigrationStatus {
    Completed,
    FailedClosed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MigrationOutcome {
    /// Fresh directory with no legacy files; initialized versioned marker.
    FreshNoLegacyData,
    /// Legacy `device-client` data detected, verified in-place, and migrated monotonically.
    MigratedFromLegacy,
    /// Already migrated at `CURRENT_DATA_SCHEMA_VERSION`; verified idempotently.
    AlreadyMigratedIdempotent,
}

/// Persisted versioned migration marker (`migration-state.json`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MigrationState {
    pub schema_version: u32,
    pub status: MigrationStatus,
    pub migrated_at_epoch_ms: u64,
    #[serde(default)]
    pub legacy_enrollment_sha256: Option<String>,
    #[serde(default)]
    pub identity_key_files: Vec<String>,
    #[serde(default)]
    pub preserved_stopped: bool,
    #[serde(default)]
    pub preserved_revoked: bool,
    #[serde(default)]
    pub preserved_unknown_count: usize,
    #[serde(default)]
    pub preserved_effect_count: usize,
    #[serde(default)]
    pub scope_fingerprint: Option<String>,
    #[serde(default)]
    pub failure_reason: Option<String>,
}

/// Result returned by `DataMigrator::migrate_if_needed`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MigrationReport {
    pub outcome: MigrationOutcome,
    pub state: MigrationState,
}

static IN_PROCESS_MIGRATION_LOCKS: OnceLock<Mutex<HashSet<PathBuf>>> = OnceLock::new();

fn migration_lock_registry() -> &'static Mutex<HashSet<PathBuf>> {
    IN_PROCESS_MIGRATION_LOCKS.get_or_init(|| Mutex::new(HashSet::new()))
}

struct ExclusiveMigrationLock {
    canonical_path: PathBuf,
    _file: File,
}

impl ExclusiveMigrationLock {
    fn acquire(data_dir: &Path) -> Result<Self, ServiceError> {
        fs::create_dir_all(data_dir).map_err(|e| {
            ServiceError::fatal(
                "MIGRATION_DIR_CREATE_FAILED",
                format!(
                    "failed to create data directory {}: {e}",
                    data_dir.display()
                ),
            )
        })?;
        restrict_path_owner_only(data_dir, true)
            .map_err(|e| ServiceError::fatal("MIGRATION_ACL_FAILED", e))?;

        let lock_path = data_dir.join(MIGRATION_LOCK_FILENAME);
        let canonical = fs::canonicalize(data_dir)
            .unwrap_or_else(|_| data_dir.to_path_buf())
            .join(MIGRATION_LOCK_FILENAME);

        {
            let mut reg = migration_lock_registry().lock().map_err(|_| {
                ServiceError::fatal(
                    "MIGRATION_LOCK_POISONED",
                    "migration lock registry poisoned",
                )
            })?;
            if !reg.insert(canonical.clone()) {
                return Err(ServiceError::fatal(
                    "MIGRATION_LOCK_CONTENTION",
                    "another migration is already in progress for this data directory",
                ));
            }
        }

        match Self::acquire_os_lock(&lock_path, canonical.clone()) {
            Ok(lock) => Ok(lock),
            Err(err) => {
                if let Ok(mut reg) = migration_lock_registry().lock() {
                    reg.remove(&canonical);
                }
                Err(err)
            }
        }
    }

    #[cfg(unix)]
    fn acquire_os_lock(lock_path: &Path, canonical_path: PathBuf) -> Result<Self, ServiceError> {
        use std::os::unix::io::AsRawFd;

        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(false)
            .open(lock_path)
            .map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_LOCK_FAILED",
                    format!("failed to open migration lockfile: {e}"),
                )
            })?;
        restrict_path_owner_only(lock_path, false)
            .map_err(|e| ServiceError::fatal("MIGRATION_ACL_FAILED", e))?;

        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if rc != 0 {
            return Err(ServiceError::fatal(
                "MIGRATION_LOCK_CONTENTION",
                format!(
                    "migration lockfile held by another process: {}",
                    std::io::Error::last_os_error()
                ),
            ));
        }

        Ok(Self {
            canonical_path,
            _file: file,
        })
    }

    #[cfg(windows)]
    fn acquire_os_lock(lock_path: &Path, canonical_path: PathBuf) -> Result<Self, ServiceError> {
        use std::os::windows::fs::OpenOptionsExt;

        let file = OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(true)
            .share_mode(0)
            .open(lock_path)
            .map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_LOCK_CONTENTION",
                    format!("exclusive migration lockfile unavailable: {e}"),
                )
            })?;
        restrict_path_owner_only(lock_path, false)
            .map_err(|e| ServiceError::fatal("MIGRATION_ACL_FAILED", e))?;

        Ok(Self {
            canonical_path,
            _file: file,
        })
    }
}

impl Drop for ExclusiveMigrationLock {
    fn drop(&mut self) {
        #[cfg(unix)]
        {
            use std::os::unix::io::AsRawFd;
            unsafe {
                libc::flock(self._file.as_raw_fd(), libc::LOCK_UN);
            }
        }
        if let Ok(mut reg) = migration_lock_registry().lock() {
            reg.remove(&self.canonical_path);
        }
    }
}

fn now_epoch_ms() -> u64 {
    u64::try_from(
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis())
            .unwrap_or(0),
    )
    .unwrap_or(0)
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    hex_digest(&digest)
}

fn enrollment_scope_fingerprint(enr: &PersistedEnrollment) -> String {
    let mut h = Sha256::new();
    h.update(b"aiagent-migration-scope-v1");
    for part in [
        enr.server_origin.as_str(),
        enr.tenant_id.as_str(),
        enr.owner_user_id.as_str(),
        enr.device_id.as_str(),
    ] {
        h.update((part.len() as u64).to_be_bytes());
        h.update(part.as_bytes());
    }
    hex_digest(&h.finalize())
}

fn scope_key_fingerprint(key: &ScopeBindingKey) -> String {
    let mut h = Sha256::new();
    h.update(b"aiagent-migration-scope-v1");
    for part in [
        key.canonical_server_origin.as_str(),
        key.tenant_id.as_str(),
        key.owner_id.as_str(),
        key.device_id.as_str(),
    ] {
        h.update((part.len() as u64).to_be_bytes());
        h.update(part.as_bytes());
    }
    hex_digest(&h.finalize())
}

fn write_migration_state_atomic(
    data_dir: &Path,
    state: &MigrationState,
) -> Result<(), ServiceError> {
    let marker_path = data_dir.join(MIGRATION_STATE_FILENAME);
    let tmp_path = data_dir.join("migration-state.json.tmp");
    let payload = serde_json::to_string_pretty(state).map_err(|e| {
        ServiceError::fatal(
            "MIGRATION_STATE_SERIALIZE_FAILED",
            format!("failed to serialize migration-state.json: {e}"),
        )
    })?;

    {
        let mut f = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&tmp_path)
            .map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_STATE_WRITE_FAILED",
                    format!("failed to open temp migration-state.json: {e}"),
                )
            })?;
        f.write_all(payload.as_bytes()).map_err(|e| {
            ServiceError::fatal(
                "MIGRATION_STATE_WRITE_FAILED",
                format!("failed to write migration-state.json: {e}"),
            )
        })?;
        f.sync_all().map_err(|e| {
            ServiceError::fatal(
                "MIGRATION_STATE_WRITE_FAILED",
                format!("failed to fsync migration-state.json: {e}"),
            )
        })?;
    }
    restrict_path_owner_only(&tmp_path, false)
        .map_err(|e| ServiceError::fatal("MIGRATION_ACL_FAILED", e))?;
    fs::rename(&tmp_path, &marker_path).map_err(|e| {
        let _ = fs::remove_file(&tmp_path);
        ServiceError::fatal(
            "MIGRATION_STATE_WRITE_FAILED",
            format!("failed to atomically replace migration-state.json: {e}"),
        )
    })?;
    restrict_path_owner_only(&marker_path, false)
        .map_err(|e| ServiceError::fatal("MIGRATION_ACL_FAILED", e))?;
    Ok(())
}

fn inspect_identity_keys(data_dir: &Path) -> Result<Vec<String>, ServiceError> {
    let id_dir = data_dir.join(IDENTITY_STORE_DIR_NAME);
    let entries = match fs::read_dir(&id_dir) {
        Ok(rd) => rd,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(e) => {
            return Err(ServiceError::fatal(
                "MIGRATION_IDENTITY_DIR_UNREADABLE",
                format!("failed to read {}: {e}", id_dir.display()),
            ))
        }
    };

    let mut key_files = Vec::new();
    for entry_res in entries {
        let entry = entry_res.map_err(|e| {
            ServiceError::fatal(
                "MIGRATION_IDENTITY_DIR_UNREADABLE",
                format!("failed to enumerate identity key directory: {e}"),
            )
        })?;
        let path = entry.path();
        let is_key = path
            .extension()
            .and_then(|e| e.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("key"));
        if !is_key {
            continue;
        }
        let meta = fs::symlink_metadata(&path).map_err(|e| {
            ServiceError::fatal(
                "MIGRATION_IDENTITY_KEY_CORRUPT",
                format!("failed to inspect identity key {}: {e}", path.display()),
            )
        })?;
        if meta.file_type().is_symlink() || !meta.is_file() || meta.len() == 0 {
            return Err(ServiceError::fatal(
                "MIGRATION_IDENTITY_KEY_CORRUPT",
                format!(
                    "identity key {} is a symlink, non-regular file, or empty; explicit re-pair required",
                    path.display()
                ),
            ));
        }
        if let Some(name) = path.file_name().and_then(|n| n.to_str()) {
            key_files.push(name.to_owned());
        }
    }
    key_files.sort();
    Ok(key_files)
}

/// Versioned, idempotent, fail-closed in-place migrator for legacy `device-client` data directories.
pub struct DataMigrator;

impl DataMigrator {
    /// Migrates `data_dir` in-place if needed.
    ///
    /// Guarantees:
    /// - Acquires an exclusive `.migration.lock` before reading or writing any state.
    /// - Never overwrites or deletes `device-identities-v1/<digest>.key` files.
    /// - Fails closed on corrupt `journal.db`, `enrollment.json`, `service-state.json`,
    ///   `migration-state.json`, corrupt identity keys, or scope mismatch.
    /// - Monotonically preserves `Stopped`, `Revoked`, unresolved `UNKNOWN` effects, and
    ///   consumed permits across migration and re-runs.
    pub fn migrate_if_needed(
        data_dir: &Path,
        expected_scope: Option<&ScopeBindingKey>,
    ) -> Result<MigrationReport, ServiceError> {
        let _lock = ExclusiveMigrationLock::acquire(data_dir)?;
        let marker_path = data_dir.join(MIGRATION_STATE_FILENAME);

        // 1. Check existing migration-state.json for idempotent re-run or prior fail-closed state.
        if marker_path.exists() {
            let raw = fs::read_to_string(&marker_path).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_STATE_READ_FAILED",
                    format!("failed to read migration-state.json: {e}"),
                )
            })?;
            let existing: MigrationState = serde_json::from_str(&raw).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_STATE_CORRUPT",
                    format!("migration-state.json is corrupt; explicit re-pair required: {e}"),
                )
            })?;
            if existing.schema_version > CURRENT_DATA_SCHEMA_VERSION {
                return Err(ServiceError::fatal(
                    "MIGRATION_VERSION_UNSUPPORTED",
                    format!(
                        "unsupported future migration schema version {} (max supported: {})",
                        existing.schema_version, CURRENT_DATA_SCHEMA_VERSION
                    ),
                ));
            }
            if existing.status == MigrationStatus::FailedClosed {
                return Err(ServiceError::fatal(
                    "MIGRATION_PREVIOUSLY_FAILED",
                    existing.failure_reason.unwrap_or_else(|| {
                        "previous migration failed closed; explicit re-pair required".to_owned()
                    }),
                ));
            }
            if existing.schema_version == CURRENT_DATA_SCHEMA_VERSION {
                if let (Some(exp), Some(recorded)) =
                    (expected_scope, existing.scope_fingerprint.as_deref())
                {
                    let exp_fp = scope_key_fingerprint(exp);
                    if exp_fp != recorded {
                        return Err(ServiceError::fatal(
                            "MIGRATION_SCOPE_MISMATCH",
                            "migrated data directory belongs to a different account/origin scope; explicit re-pair required (existing keys preserved)",
                        ));
                    }
                }
                // Re-verify identity keys remain intact.
                let _ = inspect_identity_keys(data_dir)?;
                return Ok(MigrationReport {
                    outcome: MigrationOutcome::AlreadyMigratedIdempotent,
                    state: existing,
                });
            }
        }

        // 2. Inspect legacy files in-place without modifying or overwriting any identity keys.
        let journal_path = data_dir.join("journal.db");
        let enrollment_path = enrollment_file_path(&journal_path);
        let service_state_path = data_dir.join("service-state.json");

        let has_journal = journal_path.exists();
        let has_enrollment = enrollment_path.exists();
        let has_service_state = service_state_path.exists();
        let identity_key_files = inspect_identity_keys(data_dir)?;
        let has_legacy_data =
            has_journal || has_enrollment || has_service_state || !identity_key_files.is_empty();

        // 3. Validate legacy enrollment.json (if present) and check scope binding.
        let mut parsed_enrollment: Option<PersistedEnrollment> = None;
        let mut legacy_enrollment_sha256: Option<String> = None;
        let mut scope_fingerprint: Option<String> = None;

        if has_enrollment {
            let raw_bytes = fs::read(&enrollment_path).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_ENROLLMENT_READ_FAILED",
                    format!("failed to read legacy enrollment.json: {e}"),
                )
            })?;
            legacy_enrollment_sha256 = Some(sha256_hex(&raw_bytes));
            let enr: PersistedEnrollment = serde_json::from_slice(&raw_bytes).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_ENROLLMENT_CORRUPT",
                    format!("legacy enrollment.json is corrupt; explicit re-pair required: {e}"),
                )
            })?;
            validate_wss_endpoint(&enr.connect_url).map_err(|_| {
                ServiceError::fatal(
                    "MIGRATION_ENROLLMENT_CORRUPT",
                    "legacy enrollment.json has invalid connect_url; explicit re-pair required",
                )
            })?;
            if let Some(pin) = enr.ca_pin_sha256.as_deref() {
                validate_ca_pin_sha256(pin).map_err(|_| {
                    ServiceError::fatal(
                        "MIGRATION_ENROLLMENT_CORRUPT",
                        "legacy enrollment.json has invalid ca_pin_sha256",
                    )
                })?;
            }
            let enr_fp = enrollment_scope_fingerprint(&enr);
            if let Some(exp) = expected_scope {
                let exp_fp = scope_key_fingerprint(exp);
                if exp_fp != enr_fp {
                    return Err(ServiceError::fatal(
                        "MIGRATION_SCOPE_MISMATCH",
                        "legacy enrollment.json scope does not match target account/origin; explicit re-pair required (existing keys preserved)",
                    ));
                }
            }
            scope_fingerprint = Some(enr_fp);
            parsed_enrollment = Some(enr);
        } else if let Some(exp) = expected_scope {
            scope_fingerprint = Some(scope_key_fingerprint(exp));
        }

        // 4. Validate existing service-state.json if present (fail-closed on corruption).
        let existing_service_state = if has_service_state {
            load_service_state(&journal_path)?
        } else {
            None
        };

        // 5. Inspect legacy journal.db in-place (preserving Stopped/Revoked/UNKNOWN/consumed permits).
        let mut journal_stopped = false;
        let mut journal_revoked = false;
        let mut preserved_unknown_count = 0usize;
        let mut preserved_effect_count = 0usize;
        let mut journal_audit: Vec<String> = Vec::new();

        if has_journal {
            // Check raw 16-byte SQLite header first (bounded read) so corrupted bytes fail closed immediately.
            let mut header_buf = [0u8; 16];
            let mut jf = File::open(&journal_path).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_JOURNAL_CORRUPT",
                    format!("failed to open legacy journal.db: {e}"),
                )
            })?;
            if jf.read_exact(&mut header_buf).is_err() || &header_buf != b"SQLite format 3\0" {
                return Err(ServiceError::fatal(
                    "MIGRATION_JOURNAL_CORRUPT",
                    "legacy journal.db is not a valid SQLite database; explicit re-pair required",
                ));
            }

            let scope = if let Some(ref enr) = parsed_enrollment {
                let mut s = default_local_scope();
                s.tenant_id = enr.tenant_id.clone();
                s.owner_user_id = enr.owner_user_id.clone();
                s.device_identity_id = enr.device_identity_id.clone();
                s.device_id = enr.device_id.clone();
                s
            } else {
                default_local_scope()
            };

            let journal = LocalJournal::open(&journal_path, &scope).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_JOURNAL_CORRUPT",
                    format!("failed to open legacy journal.db: {e}"),
                )
            })?;
            let control = journal.load_control(Vec::new()).map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_JOURNAL_CORRUPT",
                    format!("failed to load legacy journal control state: {e}"),
                )
            })?;
            let effects = journal.list_effects().map_err(|e| {
                ServiceError::fatal(
                    "MIGRATION_JOURNAL_CORRUPT",
                    format!("failed to list legacy journal effects: {e}"),
                )
            })?;

            journal_stopped = control.stopped;
            journal_revoked = control.revoked;
            journal_audit = control.audit;
            preserved_effect_count = effects.len();
            preserved_unknown_count = effects
                .iter()
                .filter(|(_, st)| matches!(st, EffectState::Unknown | EffectState::Started))
                .count();

            // Also check default_local_scope() if enrollment scope differed, so legacy Stopped/Revoked
            // stored under default scope is NEVER lost during migration.
            if parsed_enrollment.is_some() {
                let def_scope = default_local_scope();
                if def_scope != scope {
                    if let Ok(def_journal) = LocalJournal::open(&journal_path, &def_scope) {
                        if let Ok(def_ctrl) = def_journal.load_control(Vec::new()) {
                            journal_stopped = journal_stopped || def_ctrl.stopped;
                            journal_revoked = journal_revoked || def_ctrl.revoked;
                        }
                        if let Ok(def_effects) = def_journal.list_effects() {
                            preserved_effect_count = preserved_effect_count.max(def_effects.len());
                            let def_unk = def_effects
                                .iter()
                                .filter(|(_, st)| {
                                    matches!(st, EffectState::Unknown | EffectState::Started)
                                })
                                .count();
                            preserved_unknown_count = preserved_unknown_count.max(def_unk);
                        }
                    }
                }
            }
        }

        // 6. Monotonic rollback-safe merge of Stopped/Revoked/Paused and endpoint config.
        let mut merged_state = existing_service_state.unwrap_or_default();
        let preserved_revoked = journal_revoked || merged_state.control.revoked;
        let preserved_stopped =
            journal_stopped || merged_state.control.stopped || preserved_revoked;
        let preserved_paused =
            merged_state.control.paused || preserved_stopped || preserved_unknown_count > 0;

        merged_state.control.revoked = preserved_revoked;
        merged_state.control.stopped = preserved_stopped;
        merged_state.control.paused = preserved_paused;

        if let Some(ref enr) = parsed_enrollment {
            if is_unconnected_endpoint(&merged_state.connection.server_endpoint) {
                merged_state.connection.server_endpoint = enr.connect_url.clone();
            }
            if merged_state.connection.ca_pin_sha256.is_none() {
                merged_state.connection.ca_pin_sha256 = enr.ca_pin_sha256.clone();
            }
        }

        // Persist monotonic service-state.json if any legacy data existed.
        if has_legacy_data {
            save_service_state(&journal_path, &merged_state)?;
            // If service-state.json or journal had Stopped/Revoked set, monotonically propagate
            // into journal.db for BOTH default_local_scope() AND the enrolled/active scope.
            if has_journal && (preserved_stopped || preserved_revoked) {
                let mut target_scopes = vec![default_local_scope()];
                if let Some(ref enr) = parsed_enrollment {
                    let mut enr_scope = default_local_scope();
                    enr_scope.tenant_id = enr.tenant_id.clone();
                    enr_scope.owner_user_id = enr.owner_user_id.clone();
                    enr_scope.device_identity_id = enr.device_identity_id.clone();
                    enr_scope.device_id = enr.device_id.clone();
                    if !target_scopes.contains(&enr_scope) {
                        target_scopes.push(enr_scope);
                    }
                }
                if let Some(ref active_key) = merged_state.active_scope {
                    let active_id = parsed_enrollment
                        .as_ref()
                        .map(|e| e.device_identity_id.clone())
                        .unwrap_or_else(|| default_local_scope().device_identity_id);
                    let active_scope = active_key.to_core_scope(active_id);
                    if !target_scopes.contains(&active_scope) {
                        target_scopes.push(active_scope);
                    }
                }
                for target_scope in target_scopes {
                    if let Ok(mut j) = LocalJournal::open(&journal_path, &target_scope) {
                        let mut audit = journal_audit.clone();
                        audit.push(
                            "DATA_MIGRATION_V1: monotonic control state preserved".to_owned(),
                        );
                        j.save_control(&ControlRecord {
                            stopped: preserved_stopped,
                            revoked: preserved_revoked,
                            audit,
                        })
                        .map_err(|e| ServiceError::fatal("MIGRATION_CONTROL_PERSIST_FAILED", e))?;
                    }
                }
            }
        }

        // 7. Atomically write versioned migration-state.json marker.
        let state = MigrationState {
            schema_version: CURRENT_DATA_SCHEMA_VERSION,
            status: MigrationStatus::Completed,
            migrated_at_epoch_ms: now_epoch_ms(),
            legacy_enrollment_sha256,
            identity_key_files,
            preserved_stopped,
            preserved_revoked,
            preserved_unknown_count,
            preserved_effect_count,
            scope_fingerprint,
            failure_reason: None,
        };
        write_migration_state_atomic(data_dir, &state)?;

        let outcome = if has_legacy_data {
            MigrationOutcome::MigratedFromLegacy
        } else {
            MigrationOutcome::FreshNoLegacyData
        };

        Ok(MigrationReport { outcome, state })
    }
}
