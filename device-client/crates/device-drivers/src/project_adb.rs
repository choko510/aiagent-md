//! Project Discovery, Fixed-Recipe Build, and Scoped Android ADB adapters.
//!
//! Enforces user-permitted roots only, full ancestor reparse-point / junction /
//! symlink verification before access, pinned binary SHA-256 verification, fixed
//! argument recipes (no arbitrary shell), Win32 Job Object containment, and
//! explicit serial + package + APK digest fencing for ADB.

use crate::job_object::ChildJobGuard;
use aiagent_device_core::discovery::{GitHead, ProjectCandidate, WorkspaceRoot};
use aiagent_device_core::protocol::hex_digest;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fs::{File, OpenOptions};
use std::io::Read;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

const MAX_BINARY_HASH_BYTES: u64 = 256 * 1024 * 1024;
const MAX_APK_HASH_BYTES: u64 = 512 * 1024 * 1024;
const MAX_OUTPUT_BYTES: usize = 64 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProjectAdbError {
    InvalidPath(&'static str),
    ReparseOrSymlinkDetected(String),
    SensitivePathDenied(&'static str),
    BinaryVerificationFailed(String),
    RecipeDenied(&'static str),
    AdbConsentRequired(&'static str),
    ApkDigestMismatch,
    ExecutionFailed(String),
    Timeout,
}

impl std::fmt::Display for ProjectAdbError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidPath(c)
            | Self::SensitivePathDenied(c)
            | Self::RecipeDenied(c)
            | Self::AdbConsentRequired(c) => write!(f, "{c}"),
            Self::ReparseOrSymlinkDetected(p) => write!(f, "REPARSE_OR_SYMLINK_DETECTED: {p}"),
            Self::BinaryVerificationFailed(m) => write!(f, "BINARY_VERIFICATION_FAILED: {m}"),
            Self::ApkDigestMismatch => write!(f, "APK_DIGEST_MISMATCH"),
            Self::ExecutionFailed(m) => write!(f, "EXECUTION_FAILED: {m}"),
            Self::Timeout => write!(f, "EXECUTION_TIMEOUT"),
        }
    }
}

impl std::error::Error for ProjectAdbError {}

fn is_reparse_or_symlink(path: &Path) -> Result<bool, ProjectAdbError> {
    let meta = std::fs::symlink_metadata(path)
        .map_err(|e| ProjectAdbError::ExecutionFailed(format!("metadata failed: {e}")))?;
    if meta.file_type().is_symlink() {
        return Ok(true);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Ok(true);
        }
    }
    Ok(false)
}

fn blocked_path_component(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    matches!(
        lower.as_str(),
        ".ssh"
            | ".aws"
            | ".azure"
            | ".gnupg"
            | "user data"
            | "chrome"
            | "chromium"
            | "firefox"
            | "brave-browser"
            | "bravesoftware"
            | "microsoftedge"
            | "credentials"
    )
}

/// Checks every ancestor component from filesystem root down to `path` for
/// symlinks, NTFS junctions, and reparse points before allowing any access.
pub fn verify_no_reparse_ancestors(path: &Path) -> Result<PathBuf, ProjectAdbError> {
    if !path.is_absolute() {
        return Err(ProjectAdbError::InvalidPath("ABSOLUTE_PATH_REQUIRED"));
    }
    let mut accumulated = PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(prefix) => accumulated.push(prefix.as_os_str()),
            Component::RootDir => accumulated.push(component.as_os_str()),
            Component::CurDir | Component::ParentDir => {
                return Err(ProjectAdbError::InvalidPath("DOT_COMPONENT_FORBIDDEN"));
            }
            Component::Normal(part) => {
                if let Some(s) = part.to_str() {
                    if blocked_path_component(s) {
                        return Err(ProjectAdbError::SensitivePathDenied(
                            "SENSITIVE_PATH_DENIED",
                        ));
                    }
                }
                accumulated.push(part);
                if is_reparse_or_symlink(&accumulated)? {
                    return Err(ProjectAdbError::ReparseOrSymlinkDetected(
                        accumulated.display().to_string(),
                    ));
                }
            }
        }
    }
    Ok(accumulated)
}

pub fn sha256_file_bounded(path: &Path, max_bytes: u64) -> Result<String, ProjectAdbError> {
    verify_no_reparse_ancestors(path)?;
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        opts.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    let mut file: File = opts
        .open(path)
        .map_err(|e| ProjectAdbError::BinaryVerificationFailed(e.to_string()))?;
    let meta = file
        .metadata()
        .map_err(|e| ProjectAdbError::BinaryVerificationFailed(e.to_string()))?;
    if !meta.is_file() || meta.len() == 0 || meta.len() > max_bytes {
        return Err(ProjectAdbError::BinaryVerificationFailed(
            "INVALID_FILE_TYPE_OR_SIZE".into(),
        ));
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(ProjectAdbError::ReparseOrSymlinkDetected(
                path.display().to_string(),
            ));
        }
    }
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 16 * 1024];
    let mut total: u64 = 0;
    loop {
        let n = file
            .read(&mut buf)
            .map_err(|e| ProjectAdbError::BinaryVerificationFailed(e.to_string()))?;
        if n == 0 {
            break;
        }
        total = total.saturating_add(n as u64);
        if total > max_bytes {
            return Err(ProjectAdbError::BinaryVerificationFailed(
                "FILE_TOO_LARGE".into(),
            ));
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex_digest(&hasher.finalize()))
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PinnedBinary {
    pub path: PathBuf,
    pub expected_sha256: String,
}

impl PinnedBinary {
    pub fn verify(&self) -> Result<PathBuf, ProjectAdbError> {
        if self.expected_sha256.len() != 64
            || !self
                .expected_sha256
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(ProjectAdbError::BinaryVerificationFailed(
                "INVALID_EXPECTED_DIGEST".into(),
            ));
        }
        let verified_path = verify_no_reparse_ancestors(&self.path)?;
        let actual = sha256_file_bounded(&verified_path, MAX_BINARY_HASH_BYTES)?;
        if actual != self.expected_sha256 {
            return Err(ProjectAdbError::BinaryVerificationFailed(
                "PINNED_BINARY_DIGEST_MISMATCH".into(),
            ));
        }
        Ok(verified_path)
    }
}

pub struct TrustedProjectRoot {
    pub workspace_id: String,
    pub root_path: PathBuf,
    pub trusted_for_build: bool,
    workspace: WorkspaceRoot,
}

impl TrustedProjectRoot {
    pub fn open_permitted(
        workspace_id: String,
        root_path: &Path,
        trusted_for_build: bool,
    ) -> Result<Self, ProjectAdbError> {
        if workspace_id.is_empty() || workspace_id.len() > 256 {
            return Err(ProjectAdbError::InvalidPath("INVALID_WORKSPACE_ID"));
        }
        let verified = verify_no_reparse_ancestors(root_path)?;
        let workspace = WorkspaceRoot::open_selected(&verified)
            .map_err(|e| ProjectAdbError::ExecutionFailed(e.to_owned()))?;
        Ok(Self {
            workspace_id,
            root_path: verified,
            trusted_for_build,
            workspace,
        })
    }

    pub fn discover_projects(&mut self) -> Result<Vec<ProjectCandidate>, ProjectAdbError> {
        verify_no_reparse_ancestors(&self.root_path)?;
        self.workspace
            .discover()
            .map_err(|e| ProjectAdbError::ExecutionFailed(e.to_owned()))
    }

    pub fn probe_git_readonly(
        &self,
        candidate_id: &str,
        generation: u64,
    ) -> Result<GitHead, ProjectAdbError> {
        verify_no_reparse_ancestors(&self.root_path)?;
        self.workspace
            .probe_git(candidate_id, generation)
            .map_err(|e| ProjectAdbError::ExecutionFailed(e.to_owned()))
    }

    pub fn invalidate(&self) {
        let _ = self.workspace.invalidate_candidates();
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BuildRecipeKind {
    CargoCheck,
    CargoTest,
    GradleAssembleDebug,
    GradleTestDebug,
    GitStatusReadOnly,
}

#[derive(Clone, Debug)]
pub struct BuildOutput {
    pub exit_code: Option<i32>,
    pub stdout: String,
    pub stderr: String,
    pub truncated: bool,
}

#[derive(Clone, Debug, Default)]
pub struct BuildToolchainPins {
    pub cargo: Option<PinnedBinary>,
    pub gradle: Option<PinnedBinary>,
    pub git: Option<PinnedBinary>,
}

pub fn run_fixed_build_recipe(
    root: &TrustedProjectRoot,
    pins: &BuildToolchainPins,
    recipe: BuildRecipeKind,
    timeout: Duration,
) -> Result<BuildOutput, ProjectAdbError> {
    if !root.trusted_for_build {
        return Err(ProjectAdbError::RecipeDenied(
            "WORKSPACE_NOT_TRUSTED_FOR_BUILD",
        ));
    }
    let cwd = verify_no_reparse_ancestors(&root.root_path)?;
    if !cwd.is_dir() {
        return Err(ProjectAdbError::InvalidPath("WORKSPACE_ROOT_NOT_DIR"));
    }

    let (bin_path, fixed_args, extra_env): (
        PathBuf,
        Vec<&'static str>,
        Vec<(&'static str, &'static str)>,
    ) = match recipe {
        BuildRecipeKind::CargoCheck => {
            let pin = pins
                .cargo
                .as_ref()
                .ok_or(ProjectAdbError::RecipeDenied("CARGO_PIN_MISSING"))?;
            (
                pin.verify()?,
                vec!["check", "--offline", "--locked"],
                vec![],
            )
        }
        BuildRecipeKind::CargoTest => {
            let pin = pins
                .cargo
                .as_ref()
                .ok_or(ProjectAdbError::RecipeDenied("CARGO_PIN_MISSING"))?;
            (pin.verify()?, vec!["test", "--offline", "--locked"], vec![])
        }
        BuildRecipeKind::GradleAssembleDebug => {
            let pin = pins
                .gradle
                .as_ref()
                .ok_or(ProjectAdbError::RecipeDenied("GRADLE_PIN_MISSING"))?;
            (
                pin.verify()?,
                vec!["assembleDebug", "--offline", "--no-daemon"],
                vec![],
            )
        }
        BuildRecipeKind::GradleTestDebug => {
            let pin = pins
                .gradle
                .as_ref()
                .ok_or(ProjectAdbError::RecipeDenied("GRADLE_PIN_MISSING"))?;
            (
                pin.verify()?,
                vec!["testDebugUnitTest", "--offline", "--no-daemon"],
                vec![],
            )
        }
        BuildRecipeKind::GitStatusReadOnly => {
            let pin = pins
                .git
                .as_ref()
                .ok_or(ProjectAdbError::RecipeDenied("GIT_PIN_MISSING"))?;
            let null_dev = if cfg!(windows) { "NUL" } else { "/dev/null" };
            (
                pin.verify()?,
                vec![
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    if cfg!(windows) {
                        "core.hooksPath=NUL"
                    } else {
                        "core.hooksPath=/dev/null"
                    },
                    "-c",
                    "protocol.ext.allow=never",
                    "status",
                    "--porcelain=v1",
                ],
                vec![
                    ("GIT_CONFIG_NOSYSTEM", "1"),
                    ("GIT_CONFIG_GLOBAL", null_dev),
                    ("GIT_TERMINAL_PROMPT", "0"),
                ],
            )
        }
    };

    spawn_bounded_command(&bin_path, &fixed_args, &cwd, &extra_env, timeout)
}

#[derive(Clone, Debug, Default)]
pub struct AdbConsent {
    pub allowed_serials: HashSet<String>,
    pub allowed_packages: HashSet<String>,
    /// Map of package_id -> approved 64-hex lowercase APK SHA-256 digest.
    pub approved_apk_digests: HashMap<String, String>,
    pub allow_list: bool,
    pub allow_install: bool,
    pub allow_launch: bool,
    pub allow_logcat: bool,
}

impl AdbConsent {
    pub fn allow_serial(&mut self, serial: &str) -> Result<(), ProjectAdbError> {
        if !valid_android_serial(serial) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "INVALID_ANDROID_SERIAL",
            ));
        }
        self.allowed_serials.insert(serial.to_owned());
        Ok(())
    }

    pub fn allow_package_with_apk(
        &mut self,
        package_id: &str,
        apk_sha256: &str,
    ) -> Result<(), ProjectAdbError> {
        if !valid_android_package(package_id) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "INVALID_ANDROID_PACKAGE",
            ));
        }
        if apk_sha256.len() != 64
            || !apk_sha256
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(ProjectAdbError::AdbConsentRequired("INVALID_APK_DIGEST"));
        }
        self.allowed_packages.insert(package_id.to_owned());
        self.approved_apk_digests
            .insert(package_id.to_owned(), apk_sha256.to_owned());
        Ok(())
    }
}

pub struct ApkInstallRequest<'a> {
    pub serial: &'a str,
    pub package_id: &'a str,
    pub apk_path: &'a Path,
    pub expected_apk_sha256: &'a str,
    pub timeout: Duration,
}

pub struct AdbAdapter {
    pub adb_pin: PinnedBinary,
}

impl AdbAdapter {
    pub fn list_permitted_devices(
        &self,
        consent: &AdbConsent,
        cwd: &Path,
        timeout: Duration,
    ) -> Result<Vec<String>, ProjectAdbError> {
        if !consent.allow_list {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_LIST_CONSENT_REQUIRED",
            ));
        }
        let bin = self.adb_pin.verify()?;
        let cwd = verify_no_reparse_ancestors(cwd)?;
        let out = spawn_bounded_command(&bin, &["devices"], &cwd, &[], timeout)?;
        let mut visible = Vec::new();
        for line in out.stdout.lines() {
            let trimmed = line.trim();
            if trimmed.is_empty() || trimmed.starts_with("List of devices") {
                continue;
            }
            if let Some((serial, _rest)) = trimmed.split_once(char::is_whitespace) {
                if consent.allowed_serials.contains(serial) {
                    visible.push(serial.to_owned());
                }
            }
        }
        Ok(visible)
    }

    pub fn install_verified_apk(
        &self,
        consent: &AdbConsent,
        permitted_root: &TrustedProjectRoot,
        req: &ApkInstallRequest<'_>,
    ) -> Result<BuildOutput, ProjectAdbError> {
        if !consent.allow_install {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_INSTALL_CONSENT_REQUIRED",
            ));
        }
        if !consent.allowed_serials.contains(req.serial) || !valid_android_serial(req.serial) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_SERIAL_NOT_PERMITTED",
            ));
        }
        if !consent.allowed_packages.contains(req.package_id)
            || !valid_android_package(req.package_id)
        {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_PACKAGE_NOT_PERMITTED",
            ));
        }
        let Some(approved_digest) = consent.approved_apk_digests.get(req.package_id) else {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_APK_DIGEST_NOT_APPROVED",
            ));
        };
        if approved_digest != req.expected_apk_sha256 {
            return Err(ProjectAdbError::ApkDigestMismatch);
        }

        let root_verified = verify_no_reparse_ancestors(&permitted_root.root_path)?;
        let apk_verified = verify_no_reparse_ancestors(req.apk_path)?;
        if !apk_verified.starts_with(&root_verified) {
            return Err(ProjectAdbError::InvalidPath("APK_OUTSIDE_PERMITTED_ROOT"));
        }
        let actual_sha = sha256_file_bounded(&apk_verified, MAX_APK_HASH_BYTES)?;
        if actual_sha != req.expected_apk_sha256 {
            return Err(ProjectAdbError::ApkDigestMismatch);
        }

        let bin = self.adb_pin.verify()?;
        let apk_str = apk_verified
            .to_str()
            .ok_or(ProjectAdbError::InvalidPath("NON_UTF8_APK_PATH"))?;
        spawn_bounded_command(
            &bin,
            &["-s", req.serial, "install", "-r", "-d", apk_str],
            &root_verified,
            &[],
            req.timeout,
        )
    }

    pub fn launch_permitted_activity(
        &self,
        consent: &AdbConsent,
        cwd: &Path,
        serial: &str,
        package_id: &str,
        activity_name: &str,
        timeout: Duration,
    ) -> Result<BuildOutput, ProjectAdbError> {
        if !consent.allow_launch {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_LAUNCH_CONSENT_REQUIRED",
            ));
        }
        if !consent.allowed_serials.contains(serial) || !valid_android_serial(serial) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_SERIAL_NOT_PERMITTED",
            ));
        }
        if !consent.allowed_packages.contains(package_id) || !valid_android_package(package_id) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_PACKAGE_NOT_PERMITTED",
            ));
        }
        if !valid_android_activity(activity_name) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "INVALID_ANDROID_ACTIVITY",
            ));
        }
        let bin = self.adb_pin.verify()?;
        let cwd = verify_no_reparse_ancestors(cwd)?;
        let component = format!("{package_id}/{activity_name}");
        spawn_bounded_command(
            &bin,
            &["-s", serial, "shell", "am", "start", "-n", &component],
            &cwd,
            &[],
            timeout,
        )
    }

    pub fn read_bounded_logcat(
        &self,
        consent: &AdbConsent,
        cwd: &Path,
        serial: &str,
        package_id: &str,
        timeout: Duration,
    ) -> Result<BuildOutput, ProjectAdbError> {
        if !consent.allow_logcat {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_LOGCAT_CONSENT_REQUIRED",
            ));
        }
        if !consent.allowed_serials.contains(serial) || !valid_android_serial(serial) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_SERIAL_NOT_PERMITTED",
            ));
        }
        if !consent.allowed_packages.contains(package_id) || !valid_android_package(package_id) {
            return Err(ProjectAdbError::AdbConsentRequired(
                "ADB_PACKAGE_NOT_PERMITTED",
            ));
        }
        let bin = self.adb_pin.verify()?;
        let cwd = verify_no_reparse_ancestors(cwd)?;
        let mut out = spawn_bounded_command(
            &bin,
            &["-s", serial, "logcat", "-d", "-t", "200"],
            &cwd,
            &[],
            timeout,
        )?;
        out.stdout = redact_sensitive_lines(&out.stdout);
        out.stderr = redact_sensitive_lines(&out.stderr);
        Ok(out)
    }
}

fn redact_sensitive_lines(raw: &str) -> String {
    raw.lines()
        .map(|line| {
            let lower = line.to_ascii_lowercase();
            if lower.contains("authorization:")
                || lower.contains("bearer ")
                || lower.contains("cookie:")
                || lower.contains("password=")
                || lower.contains("token=")
            {
                "[REDACTED_SENSITIVE_LINE]"
            } else {
                line
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn spawn_bounded_command(
    bin: &Path,
    args: &[&str],
    cwd: &Path,
    extra_env: &[(&str, &str)],
    timeout: Duration,
) -> Result<BuildOutput, ProjectAdbError> {
    let mut cmd = Command::new(bin);
    cmd.args(args)
        .current_dir(cwd)
        .env_clear()
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(sys_root) = std::env::var_os("SystemRoot") {
        cmd.env("SystemRoot", sys_root);
    }
    for (k, v) in extra_env {
        cmd.env(k, v);
    }
    let child = cmd
        .spawn()
        .map_err(|e| ProjectAdbError::ExecutionFailed(e.to_string()))?;
    let mut guard =
        ChildJobGuard::bind(child).map_err(|e| ProjectAdbError::ExecutionFailed(e.to_string()))?;
    let (stdout_pipe, stderr_pipe) = {
        let ch = guard
            .child_mut()
            .ok_or_else(|| ProjectAdbError::ExecutionFailed("child missing".into()))?;
        (ch.stdout.take(), ch.stderr.take())
    };
    let out_rx = spawn_bounded_reader(stdout_pipe);
    let err_rx = spawn_bounded_reader(stderr_pipe);

    let status = match guard.wait_bounded(timeout) {
        Ok(st) => st,
        Err(e) if e.code == "CHILD_TIMEOUT" => return Err(ProjectAdbError::Timeout),
        Err(e) => return Err(ProjectAdbError::ExecutionFailed(e.to_string())),
    };
    let (stdout_raw, out_trunc) = out_rx
        .recv_timeout(Duration::from_secs(2))
        .unwrap_or_default();
    let (stderr_raw, err_trunc) = err_rx
        .recv_timeout(Duration::from_secs(2))
        .unwrap_or_default();
    Ok(BuildOutput {
        exit_code: status.code(),
        stdout: String::from_utf8_lossy(&stdout_raw).into_owned(),
        stderr: String::from_utf8_lossy(&stderr_raw).into_owned(),
        truncated: out_trunc || err_trunc,
    })
}

fn spawn_bounded_reader<R: Read + Send + 'static>(
    pipe: Option<R>,
) -> mpsc::Receiver<(Vec<u8>, bool)> {
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let Some(mut reader) = pipe else {
            let _ = tx.send((Vec::new(), false));
            return;
        };
        let mut buf = Vec::new();
        let mut chunk = [0u8; 4096];
        let mut truncated = false;
        let deadline = Instant::now() + Duration::from_secs(30);
        while Instant::now() < deadline {
            match reader.read(&mut chunk) {
                Ok(0) => break,
                Ok(n) => {
                    let remain = MAX_OUTPUT_BYTES.saturating_sub(buf.len());
                    if remain == 0 {
                        truncated = true;
                        continue;
                    }
                    let take = remain.min(n);
                    buf.extend_from_slice(&chunk[..take]);
                    if take < n {
                        truncated = true;
                    }
                }
                Err(_) => break,
            }
        }
        let _ = tx.send((buf, truncated));
    });
    rx
}

pub fn valid_android_serial(serial: &str) -> bool {
    !serial.is_empty()
        && serial.len() <= 128
        && serial
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b':' | b'-' | b'_'))
}

pub fn valid_android_package(pkg: &str) -> bool {
    !pkg.is_empty()
        && pkg.len() <= 256
        && pkg.contains('.')
        && pkg.split('.').all(|seg| {
            !seg.is_empty() && seg.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
        })
}

pub fn valid_android_activity(activity: &str) -> bool {
    !activity.is_empty()
        && activity.len() <= 256
        && activity
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'$'))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn ancestor_symlink_and_sensitive_components_are_rejected() {
        let dir = tempdir().unwrap();
        let ssh = dir.path().join(".ssh");
        std::fs::create_dir_all(&ssh).unwrap();
        assert!(matches!(
            verify_no_reparse_ancestors(&ssh),
            Err(ProjectAdbError::SensitivePathDenied(_))
        ));

        let safe = dir.path().join("workspace");
        std::fs::create_dir_all(&safe).unwrap();
        assert!(verify_no_reparse_ancestors(&safe).is_ok());

        #[cfg(unix)]
        {
            let target = dir.path().join("real_outside");
            std::fs::create_dir_all(&target).unwrap();
            let link = dir.path().join("escaped_link");
            std::os::unix::fs::symlink(&target, &link).unwrap();
            let inside = link.join("Cargo.toml");
            assert!(matches!(
                verify_no_reparse_ancestors(&inside),
                Err(ProjectAdbError::ReparseOrSymlinkDetected(_))
            ));
        }
    }

    #[test]
    fn pinned_binary_and_adb_consent_enforced() {
        let dir = tempdir().unwrap();
        let fake_bin = dir.path().join("adb.bin");
        std::fs::write(&fake_bin, b"adb-fixture-binary").unwrap();
        let digest = sha256_file_bounded(&fake_bin, MAX_BINARY_HASH_BYTES).unwrap();

        let pin = PinnedBinary {
            path: fake_bin.clone(),
            expected_sha256: digest.clone(),
        };
        assert!(pin.verify().is_ok());

        let bad_pin = PinnedBinary {
            path: fake_bin,
            expected_sha256: "0".repeat(64),
        };
        assert!(matches!(
            bad_pin.verify(),
            Err(ProjectAdbError::BinaryVerificationFailed(_))
        ));

        let ws_dir = dir.path().join("proj");
        std::fs::create_dir_all(&ws_dir).unwrap();
        let root = TrustedProjectRoot::open_permitted("ws-1".into(), &ws_dir, false).unwrap();
        let apk = ws_dir.join("app-debug.apk");
        std::fs::write(&apk, b"fake-apk-payload").unwrap();
        let apk_sha = sha256_file_bounded(&apk, MAX_APK_HASH_BYTES).unwrap();

        let mut consent = AdbConsent::default();
        consent.allow_serial("emulator-5554").unwrap();
        consent
            .allow_package_with_apk("com.example.app", &apk_sha)
            .unwrap();
        consent.allow_install = true;

        let adb = AdbAdapter { adb_pin: pin };
        assert!(matches!(
            adb.install_verified_apk(
                &consent,
                &root,
                &ApkInstallRequest {
                    serial: "other-serial",
                    package_id: "com.example.app",
                    apk_path: &apk,
                    expected_apk_sha256: &apk_sha,
                    timeout: Duration::from_secs(1),
                },
            ),
            Err(ProjectAdbError::AdbConsentRequired(
                "ADB_SERIAL_NOT_PERMITTED"
            ))
        ));
        assert!(matches!(
            adb.install_verified_apk(
                &consent,
                &root,
                &ApkInstallRequest {
                    serial: "emulator-5554",
                    package_id: "com.evil.app",
                    apk_path: &apk,
                    expected_apk_sha256: &apk_sha,
                    timeout: Duration::from_secs(1),
                },
            ),
            Err(ProjectAdbError::AdbConsentRequired(
                "ADB_PACKAGE_NOT_PERMITTED"
            ))
        ));
        let bad_sha = "f".repeat(64);
        assert!(matches!(
            adb.install_verified_apk(
                &consent,
                &root,
                &ApkInstallRequest {
                    serial: "emulator-5554",
                    package_id: "com.example.app",
                    apk_path: &apk,
                    expected_apk_sha256: &bad_sha,
                    timeout: Duration::from_secs(1),
                },
            ),
            Err(ProjectAdbError::ApkDigestMismatch)
        ));
        assert!(matches!(
            run_fixed_build_recipe(
                &root,
                &BuildToolchainPins::default(),
                BuildRecipeKind::CargoCheck,
                Duration::from_secs(1)
            ),
            Err(ProjectAdbError::RecipeDenied(
                "WORKSPACE_NOT_TRUSTED_FOR_BUILD"
            ))
        ));
    }
}
