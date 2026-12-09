//! Security primitives for `device-exec`: ancestor reparse/symlink/junction verification,
//! sensitive path denial, workspace path fencing, and SHA-256 pinned executable verification.

use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::io::Read;
use std::path::{Component, Path, PathBuf};

/// Maximum binary size hashed during `PinnedExecutable::verify` (256 MiB).
pub const MAX_PINNED_BINARY_BYTES: u64 = 256 * 1024 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ExecSecurityError {
    InvalidPath(&'static str),
    ReparseOrSymlinkDetected(String),
    SensitivePathDenied(&'static str),
    OutsideWorkspace(String),
    BinaryVerificationFailed(String),
    Io(String),
}

impl std::fmt::Display for ExecSecurityError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidPath(c) | Self::SensitivePathDenied(c) => write!(f, "{c}"),
            Self::ReparseOrSymlinkDetected(p) => write!(f, "REPARSE_OR_SYMLINK_DETECTED: {p}"),
            Self::OutsideWorkspace(p) => write!(f, "PATH_OUTSIDE_WORKSPACE: {p}"),
            Self::BinaryVerificationFailed(m) => write!(f, "BINARY_VERIFICATION_FAILED: {m}"),
            Self::Io(m) => write!(f, "SECURITY_IO_ERROR: {m}"),
        }
    }
}

impl std::error::Error for ExecSecurityError {}

/// Returns `true` if `path` is a symlink or (on Windows) a reparse point / NTFS junction.
pub fn is_reparse_or_symlink(path: &Path) -> Result<bool, ExecSecurityError> {
    let meta =
        std::fs::symlink_metadata(path).map_err(|e| ExecSecurityError::Io(format!("{e}")))?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
        Ok(meta.file_type().is_symlink()
            || (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
    }
    #[cfg(not(windows))]
    {
        Ok(meta.file_type().is_symlink())
    }
}

/// Sensitive path component denylist matching `aiagent-device-drivers::project_adb`.
pub fn is_sensitive_component(name: &str) -> bool {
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

/// Verifies every ancestor component from filesystem root down to `path` for symlinks,
/// NTFS junctions/reparse points, `..` traversal, and sensitive path components.
pub fn verify_no_reparse_ancestors(path: &Path) -> Result<PathBuf, ExecSecurityError> {
    if !path.is_absolute() {
        return Err(ExecSecurityError::InvalidPath("ABSOLUTE_PATH_REQUIRED"));
    }
    let mut accumulated = PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(prefix) => accumulated.push(prefix.as_os_str()),
            Component::RootDir => accumulated.push(component.as_os_str()),
            Component::CurDir | Component::ParentDir => {
                return Err(ExecSecurityError::InvalidPath("DOT_COMPONENT_FORBIDDEN"));
            }
            Component::Normal(part) => {
                if let Some(s) = part.to_str() {
                    if is_sensitive_component(s) {
                        return Err(ExecSecurityError::SensitivePathDenied(
                            "SENSITIVE_PATH_DENIED",
                        ));
                    }
                }
                accumulated.push(part);
                if is_reparse_or_symlink(&accumulated)? {
                    return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                        accumulated.display().to_string(),
                    ));
                }
            }
        }
    }
    Ok(accumulated)
}

fn hex_lower(bytes: &[u8]) -> String {
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut s, "{b:02x}");
    }
    s
}

/// Computes bounded lowercase hex SHA-256 of a regular non-reparse file.
pub fn sha256_file_bounded(path: &Path, max_bytes: u64) -> Result<String, ExecSecurityError> {
    verify_no_reparse_ancestors(path)?;
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        opts.custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW);
    }
    let mut file: File = opts
        .open(path)
        .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
    let meta = file
        .metadata()
        .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
    if !meta.is_file() || meta.len() == 0 || meta.len() > max_bytes {
        return Err(ExecSecurityError::BinaryVerificationFailed(
            "INVALID_FILE_TYPE_OR_SIZE".into(),
        ));
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0000_0400;
        if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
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
            .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
        if n == 0 {
            break;
        }
        total = total.saturating_add(n as u64);
        if total > max_bytes {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "FILE_TOO_LARGE".into(),
            ));
        }
        hasher.update(&buf[..n]);
    }
    Ok(hex_lower(&hasher.finalize()))
}

/// Pinned executable binary with mandatory SHA-256 digest verification (zero PATH lookup).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PinnedExecutable {
    pub path: PathBuf,
    pub expected_sha256: String,
}

impl PinnedExecutable {
    pub fn new(path: PathBuf, expected_sha256: String) -> Self {
        Self {
            path,
            expected_sha256,
        }
    }

    /// Verifies that `path` is absolute, free of symlink/reparse ancestors, is a regular file,
    /// and matches `expected_sha256`.
    pub fn verify(&self) -> Result<PathBuf, ExecSecurityError> {
        if self.expected_sha256.len() != 64
            || !self
                .expected_sha256
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "INVALID_EXPECTED_DIGEST".into(),
            ));
        }
        let verified = verify_no_reparse_ancestors(&self.path)?;
        let actual = sha256_file_bounded(&verified, MAX_PINNED_BINARY_BYTES)?;
        if actual != self.expected_sha256 {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "PINNED_BINARY_DIGEST_MISMATCH".into(),
            ));
        }
        Ok(verified)
    }

    /// Helper for tests that pin a known test binary (e.g. `std::env::current_exe()`).
    #[cfg(test)]
    pub fn pin_for_test(path: PathBuf) -> Result<Self, ExecSecurityError> {
        let digest = sha256_file_bounded(&path, MAX_PINNED_BINARY_BYTES)?;
        Ok(Self {
            path,
            expected_sha256: digest,
        })
    }
}

/// Workspace path boundary enforcing containment, no reparse/symlink traversal, and sensitive-path denial.
#[derive(Clone, Debug)]
pub struct WorkspacePathFence {
    root: PathBuf,
}

impl WorkspacePathFence {
    /// Opens a workspace fence after verifying that `root` is an absolute, existing directory
    /// with no symlink/reparse ancestors or sensitive path components.
    pub fn new(root: &Path) -> Result<Self, ExecSecurityError> {
        let verified = verify_no_reparse_ancestors(root)?;
        if !verified.is_dir() {
            return Err(ExecSecurityError::InvalidPath("WORKSPACE_ROOT_NOT_DIR"));
        }
        Ok(Self { root: verified })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Resolves a workspace-relative (or already-contained absolute) path strictly inside `root`.
    /// Rejects `..`, symlinks/reparse points, sensitive components, and escapes outside `root`.
    pub fn resolve_existing(&self, candidate: &Path) -> Result<PathBuf, ExecSecurityError> {
        // Reject raw `..` components immediately.
        for comp in candidate.components() {
            if matches!(comp, Component::ParentDir) {
                return Err(ExecSecurityError::InvalidPath("PATH_TRAVERSAL_FORBIDDEN"));
            }
            if let Component::Normal(part) = comp {
                if let Some(s) = part.to_str() {
                    if is_sensitive_component(s) {
                        return Err(ExecSecurityError::SensitivePathDenied(
                            "SENSITIVE_PATH_DENIED",
                        ));
                    }
                }
            }
        }

        let joined = if candidate.is_absolute() {
            candidate.to_path_buf()
        } else {
            let mut buf = self.root.clone();
            for comp in candidate.components() {
                match comp {
                    Component::CurDir => {}
                    Component::Normal(p) => buf.push(p),
                    _ => {
                        return Err(ExecSecurityError::InvalidPath("INVALID_RELATIVE_COMPONENT"));
                    }
                }
            }
            buf
        };

        let verified = verify_no_reparse_ancestors(&joined)?;
        if !verified.starts_with(&self.root) {
            return Err(ExecSecurityError::OutsideWorkspace(
                verified.display().to_string(),
            ));
        }
        Ok(verified)
    }

    /// Formats a verified path inside the workspace as a normalized forward-slash relative string.
    pub fn relative_display(&self, verified: &Path) -> String {
        verified
            .strip_prefix(&self.root)
            .unwrap_or(verified)
            .to_string_lossy()
            .replace('\\', "/")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn fence_blocks_traversal_sensitive_and_symlinks() {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let fence = WorkspacePathFence::new(&root).unwrap();

        let ok_file = root.join("src/main.rs");
        std::fs::create_dir_all(ok_file.parent().unwrap()).unwrap();
        std::fs::write(&ok_file, "fn main() {}\n").unwrap();
        assert_eq!(
            fence.resolve_existing(Path::new("src/main.rs")).unwrap(),
            ok_file
        );

        // Traversal rejected
        assert!(matches!(
            fence.resolve_existing(Path::new("../outside")),
            Err(ExecSecurityError::InvalidPath("PATH_TRAVERSAL_FORBIDDEN"))
        ));

        // Sensitive path rejected
        let ssh = root.join(".ssh/id_rsa");
        std::fs::create_dir_all(ssh.parent().unwrap()).unwrap();
        std::fs::write(&ssh, "secret").unwrap();
        assert!(matches!(
            fence.resolve_existing(Path::new(".ssh/id_rsa")),
            Err(ExecSecurityError::SensitivePathDenied(
                "SENSITIVE_PATH_DENIED"
            ))
        ));

        // Symlink escape rejected (Unix)
        #[cfg(unix)]
        {
            let outside = tempdir().unwrap();
            let target = outside.path().join("secret.txt");
            std::fs::write(&target, "outside").unwrap();
            let link = root.join("escape_link");
            std::os::unix::fs::symlink(&target, &link).unwrap();
            assert!(matches!(
                fence.resolve_existing(Path::new("escape_link")),
                Err(ExecSecurityError::ReparseOrSymlinkDetected(_))
            ));
        }
    }
}
