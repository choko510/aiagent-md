//! Security primitives for `device-exec`: directory-handle-anchored workspace path fencing
//! (TOCTOU-resistant on both Unix via `openat`/`O_NOFOLLOW` and Windows via `FILE_FLAG_OPEN_REPARSE_POINT`
//! and `GetFileInformationByHandle` + `GetFinalPathNameByHandleW`), sensitive path denial,
//! OS file identity verification, and handle-pinned SHA-256 executable verification.

use sha2::{Digest, Sha256};
use std::fs::{File, OpenOptions};
use std::io::Read;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;
use std::time::UNIX_EPOCH;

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

/// Verified OS-level file identity derived from an already-open file handle.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct FileIdentity {
    pub size: u64,
    pub mtime_ns: u128,
    pub dev_or_vol: u64,
    pub inode_or_index: u64,
}

/// Reads the OS-level [`FileIdentity`] directly from an open [`File`] handle (zero path re-lookup).
pub fn file_identity_from_file(file: &File) -> Result<FileIdentity, ExecSecurityError> {
    let meta = file
        .metadata()
        .map_err(|e| ExecSecurityError::Io(format!("handle metadata failed: {e}")))?;
    let mtime_ns = meta
        .modified()
        .ok()
        .and_then(|st| st.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);

    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Ok(FileIdentity {
            size: meta.len(),
            mtime_ns,
            dev_or_vol: meta.dev(),
            inode_or_index: meta.ino(),
        })
    }

    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawHandle;
        let info = win32_fs::get_file_info_by_handle(file.as_raw_handle())?;
        let index = ((info.nFileIndexHigh as u64) << 32) | (info.nFileIndexLow as u64);
        Ok(FileIdentity {
            size: ((info.nFileSizeHigh as u64) << 32) | (info.nFileSizeLow as u64),
            mtime_ns,
            dev_or_vol: info.dwVolumeSerialNumber as u64,
            inode_or_index: index,
        })
    }
}

#[cfg(windows)]
mod win32_fs {
    use super::ExecSecurityError;
    use crate::windows::runner::OwnedHandle;
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::path::Path;
    use std::ptr::null_mut;
    use windows_sys::Win32::Foundation::{GetLastError, HANDLE, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::Storage::FileSystem::{
        CreateFileW, GetFileInformationByHandle, GetFinalPathNameByHandleW,
        BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
        FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_NAME_NORMALIZED,
        FILE_READ_ATTRIBUTES, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
    };

    pub(super) fn to_wide_null(s: &OsStr) -> Vec<u16> {
        s.encode_wide().chain(std::iter::once(0)).collect()
    }

    pub(super) fn open_dir_handle_no_reparse(
        path: &Path,
    ) -> Result<OwnedHandle, ExecSecurityError> {
        let wide = to_wide_null(path.as_os_str());
        let raw = unsafe {
            CreateFileW(
                wide.as_ptr(),
                FILE_READ_ATTRIBUTES,
                // Omit FILE_SHARE_DELETE so the pinned directory cannot be renamed/deleted while open.
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                null_mut(),
                OPEN_EXISTING,
                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                null_mut(),
            )
        };
        if raw == INVALID_HANDLE_VALUE || raw.is_null() {
            return Err(ExecSecurityError::Io(format!(
                "CreateFileW('{}') failed: OS error {}",
                path.display(),
                unsafe { GetLastError() }
            )));
        }
        let handle = OwnedHandle(raw);
        let info = get_file_info_by_handle(handle.raw())?;
        if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                path.display().to_string(),
            ));
        }
        if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) == 0 {
            return Err(ExecSecurityError::InvalidPath("WORKSPACE_ROOT_NOT_DIR"));
        }
        Ok(handle)
    }

    pub(super) fn get_file_info_by_handle(
        raw: HANDLE,
    ) -> Result<BY_HANDLE_FILE_INFORMATION, ExecSecurityError> {
        let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
        let ok = unsafe { GetFileInformationByHandle(raw, &mut info) };
        if ok == 0 {
            return Err(ExecSecurityError::Io(format!(
                "GetFileInformationByHandle failed: OS error {}",
                unsafe { GetLastError() }
            )));
        }
        Ok(info)
    }

    pub(super) fn final_path_raw(raw: HANDLE) -> Result<String, ExecSecurityError> {
        let needed = unsafe { GetFinalPathNameByHandleW(raw, null_mut(), 0, FILE_NAME_NORMALIZED) };
        if needed == 0 {
            return Err(ExecSecurityError::Io(format!(
                "GetFinalPathNameByHandleW(len) failed: OS error {}",
                unsafe { GetLastError() }
            )));
        }
        let mut buf = vec![0u16; needed as usize + 1];
        let written = unsafe {
            GetFinalPathNameByHandleW(
                raw,
                buf.as_mut_ptr(),
                buf.len() as u32,
                FILE_NAME_NORMALIZED,
            )
        };
        if written == 0 || (written as usize) >= buf.len() {
            return Err(ExecSecurityError::Io(format!(
                "GetFinalPathNameByHandleW failed: OS error {}",
                unsafe { GetLastError() }
            )));
        }
        Ok(String::from_utf16_lossy(&buf[..written as usize]))
    }

    pub(super) fn final_path_normalized(raw: HANDLE) -> Result<String, ExecSecurityError> {
        Ok(final_path_raw(raw)?.to_ascii_lowercase())
    }

    pub(super) fn path_is_within_root(final_candidate: &str, final_root: &str) -> bool {
        if final_candidate == final_root {
            return true;
        }
        let root_trimmed = final_root.trim_end_matches('\\');
        match final_candidate.strip_prefix(root_trimmed) {
            Some(rest) => rest.starts_with('\\'),
            None => false,
        }
    }

    /// Verifies that a handle's normalized final path stays inside `final_root` AND that
    /// no resolved component (even after 8.3 short-name or trailing-dot normalization) matches
    /// the sensitive path denylist.
    pub(super) fn verify_final_path_within_workspace(
        final_candidate: &str,
        final_root: &str,
        display_path: &Path,
    ) -> Result<(), ExecSecurityError> {
        if !path_is_within_root(final_candidate, final_root) {
            return Err(ExecSecurityError::OutsideWorkspace(
                display_path.display().to_string(),
            ));
        }
        let root_trimmed = final_root.trim_end_matches('\\');
        if let Some(rest) = final_candidate.strip_prefix(root_trimmed) {
            for comp in rest.trim_start_matches('\\').split('\\') {
                if !comp.is_empty() && super::is_sensitive_component(comp) {
                    return Err(ExecSecurityError::SensitivePathDenied(
                        "SENSITIVE_RESOLVED_COMPONENT",
                    ));
                }
            }
        }
        Ok(())
    }

    pub(super) fn strip_extended_prefix(p: &str) -> &str {
        p.strip_prefix("\\\\?\\").unwrap_or(p)
    }
}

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

fn hash_open_file_bounded(file: &mut File, max_bytes: u64) -> Result<String, ExecSecurityError> {
    use std::io::Seek;
    file.rewind()
        .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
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

#[cfg(target_os = "linux")]
fn copy_and_seal_verified_binary_linux(
    src: &mut File,
    max_bytes: u64,
) -> Result<(File, String), ExecSecurityError> {
    use std::ffi::CString;
    use std::io::{Seek, Write};
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
    use std::os::unix::fs::OpenOptionsExt;

    let name = CString::new("device-exec-pinned").expect("static cstr");
    let raw_memfd =
        unsafe { libc::memfd_create(name.as_ptr(), libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING) };
    if raw_memfd < 0 {
        return Err(ExecSecurityError::BinaryVerificationFailed(format!(
            "MEMFD_CREATE_FAILED:{}",
            std::io::Error::last_os_error()
        )));
    }
    let memfd_owned = unsafe { OwnedFd::from_raw_fd(raw_memfd) };
    let mut mem_file = File::from(memfd_owned);

    src.rewind()
        .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    let mut total: u64 = 0;
    loop {
        let n = match src.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(ExecSecurityError::BinaryVerificationFailed(e.to_string())),
        };
        total = total.saturating_add(n as u64);
        if total > max_bytes {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "BINARY_TOO_LARGE".into(),
            ));
        }
        hasher.update(&buf[..n]);
        mem_file
            .write_all(&buf[..n])
            .map_err(|e| ExecSecurityError::BinaryVerificationFailed(e.to_string()))?;
    }
    if total == 0 {
        return Err(ExecSecurityError::BinaryVerificationFailed(
            "INVALID_FILE_TYPE_OR_SIZE".into(),
        ));
    }

    // Seal the anonymous memfd against any future write, shrink, grow, or seal modification.
    // This completely eliminates same-inode write races between SHA-256 verification and execve.
    let seals = libc::F_SEAL_WRITE | libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;
    let rc = unsafe { libc::fcntl(mem_file.as_raw_fd(), libc::F_ADD_SEALS, seals) };
    if rc < 0 {
        return Err(ExecSecurityError::BinaryVerificationFailed(format!(
            "MEMFD_SEAL_FAILED:{}",
            std::io::Error::last_os_error()
        )));
    }

    // Re-open the sealed memfd read-only and close the writable fd so execve never hits ETXTBSY.
    let ro_path = format!("/proc/self/fd/{}", mem_file.as_raw_fd());
    let mut ro_opts = OpenOptions::new();
    ro_opts.read(true).custom_flags(libc::O_CLOEXEC);
    let ro_file = ro_opts.open(&ro_path).map_err(|e| {
        ExecSecurityError::BinaryVerificationFailed(format!("MEMFD_RO_OPEN_FAILED:{e}"))
    })?;
    drop(mem_file);

    Ok((ro_file, hex_lower(&hasher.finalize())))
}

fn open_pinned_binary_file(
    path: &Path,
    max_bytes: u64,
    seal_for_exec: bool,
) -> Result<(File, PathBuf, String, FileIdentity), ExecSecurityError> {
    verify_no_reparse_ancestors(path)?;
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::{
            FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ,
        };
        // Share ONLY for reading (blocks concurrent write, truncate, delete, and rename across CreateProcessW).
        opts.share_mode(FILE_SHARE_READ)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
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
    let identity = file_identity_from_file(&file)?;
    #[cfg(windows)]
    let locked_path: PathBuf = {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Storage::FileSystem::{
            FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
        };
        let info = win32_fs::get_file_info_by_handle(file.as_raw_handle())?;
        if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                path.display().to_string(),
            ));
        }
        if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0 {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "INVALID_FILE_TYPE_OR_SIZE".into(),
            ));
        }
        let final_raw = win32_fs::final_path_raw(file.as_raw_handle())?;
        let final_cmp = win32_fs::strip_extended_prefix(&final_raw).to_ascii_lowercase();
        let expected_str = path.to_string_lossy();
        let expected_cmp = win32_fs::strip_extended_prefix(&expected_str).to_ascii_lowercase();
        if final_cmp != expected_cmp {
            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                path.display().to_string(),
            ));
        }
        PathBuf::from(win32_fs::strip_extended_prefix(&final_raw))
    };
    #[cfg(not(windows))]
    let locked_path: PathBuf = path.to_path_buf();

    #[cfg(target_os = "linux")]
    if seal_for_exec {
        let (sealed_file, digest) = copy_and_seal_verified_binary_linux(&mut file, max_bytes)?;
        return Ok((sealed_file, locked_path, digest, identity));
    }

    #[cfg(all(unix, not(target_os = "linux")))]
    if seal_for_exec {
        // Non-Linux Unix (e.g., macOS/BSD) lacks kernel-sealed immutable fd execution
        // (`memfd_create` + `F_ADD_SEALS`), so same-inode write races cannot be prevented.
        // Fail closed and treat non-Linux Unix pinned execution as an explicit external gate.
        return Err(ExecSecurityError::BinaryVerificationFailed(
            "NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE".into(),
        ));
    }

    let _ = seal_for_exec;
    let digest = hash_open_file_bounded(&mut file, max_bytes)?;
    Ok((file, locked_path, digest, identity))
}

/// Computes bounded lowercase hex SHA-256 of a regular non-reparse file.
pub fn sha256_file_bounded(path: &Path, max_bytes: u64) -> Result<String, ExecSecurityError> {
    let (_file, _locked_path, digest, _identity) = open_pinned_binary_file(path, max_bytes, false)?;
    Ok(digest)
}

/// Verified open file handle to a SHA-256 pinned executable.
///
/// Keeping this handle open across process spawn eliminates binary-swap TOCTOU:
/// - On Windows, the handle is opened with `FILE_SHARE_READ` only (no write/delete/rename share),
///   preventing any other process from modifying, deleting, or renaming the binary until spawn completes.
/// - On Linux, the verified binary is copied into a read-only, kernel-sealed `memfd`
///   (`F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL`) and executed via `/proc/self/fd/<fd>`,
///   blocking both path replacement and same-inode write races.
/// - On non-Linux Unix (e.g., macOS/BSD), pinned binary execution fails closed as an external gate.
#[derive(Debug)]
pub struct VerifiedExecutableHandle {
    path: PathBuf,
    file: File,
    identity: FileIdentity,
    sha256: String,
}

impl VerifiedExecutableHandle {
    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn sha256(&self) -> &str {
        &self.sha256
    }

    pub fn identity(&self) -> FileIdentity {
        self.identity
    }

    pub fn file(&self) -> &File {
        &self.file
    }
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

    /// Verifies `path` and returns a [`VerifiedExecutableHandle`] holding the open verified handle
    /// to prevent binary-swap TOCTOU between SHA-256 verification and process creation.
    pub fn verify_and_pin(&self) -> Result<VerifiedExecutableHandle, ExecSecurityError> {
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
        let (file, locked_path, actual, identity) =
            open_pinned_binary_file(&verified, MAX_PINNED_BINARY_BYTES, true)?;
        if actual != self.expected_sha256 {
            return Err(ExecSecurityError::BinaryVerificationFailed(
                "PINNED_BINARY_DIGEST_MISMATCH".into(),
            ));
        }
        Ok(VerifiedExecutableHandle {
            path: locked_path,
            file,
            identity,
            sha256: actual,
        })
    }

    /// Verifies that `path` is absolute, free of symlink/reparse ancestors, is a regular file,
    /// and matches `expected_sha256`.
    pub fn verify(&self) -> Result<PathBuf, ExecSecurityError> {
        self.verify_and_pin().map(|h| h.path)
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

/// Workspace path boundary anchored to an open root directory handle, enforcing containment,
/// zero symlink/reparse traversal, and sensitive-path denial without check-then-open TOCTOU.
/// Verified directory entry returned by [`WorkspacePathFence::read_dir_in_workspace`].
#[derive(Debug, Clone)]
pub struct WorkspaceDirEntry {
    pub name: String,
    pub path: PathBuf,
    pub is_dir: bool,
    pub is_file: bool,
    pub size_bytes: u64,
    pub modified_epoch_ms: Option<u64>,
}

#[derive(Clone, Debug)]
pub struct WorkspacePathFence {
    root: PathBuf,
    #[cfg(unix)]
    root_fd: Arc<std::os::fd::OwnedFd>,
    #[cfg(windows)]
    _root_handle: Arc<crate::windows::runner::OwnedHandle>,
    #[cfg(windows)]
    root_final_path: String,
}

impl WorkspacePathFence {
    /// Opens a workspace fence after verifying that `root` is an absolute, existing directory
    /// with no symlink/reparse ancestors or sensitive path components, pinning its directory handle.
    pub fn new(root: &Path) -> Result<Self, ExecSecurityError> {
        let verified = verify_no_reparse_ancestors(root)?;
        if !verified.is_dir() {
            return Err(ExecSecurityError::InvalidPath("WORKSPACE_ROOT_NOT_DIR"));
        }

        #[cfg(unix)]
        {
            use std::ffi::CString;
            use std::os::fd::{FromRawFd, OwnedFd};
            use std::os::unix::ffi::OsStrExt;
            let c_root = CString::new(verified.as_os_str().as_bytes())
                .map_err(|_| ExecSecurityError::InvalidPath("EMBEDDED_NUL_IN_PATH"))?;
            let fd = unsafe {
                libc::open(
                    c_root.as_ptr(),
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                )
            };
            if fd < 0 {
                let err = std::io::Error::last_os_error();
                if err.raw_os_error() == Some(libc::ELOOP) {
                    return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                        verified.display().to_string(),
                    ));
                }
                return Err(ExecSecurityError::Io(format!(
                    "open workspace root '{}': {err}",
                    verified.display()
                )));
            }
            let owned = unsafe { OwnedFd::from_raw_fd(fd) };
            Ok(Self {
                root: verified,
                root_fd: Arc::new(owned),
            })
        }

        #[cfg(windows)]
        {
            let handle = win32_fs::open_dir_handle_no_reparse(&verified)?;
            let final_path = win32_fs::final_path_normalized(handle.raw())?;
            Ok(Self {
                root: verified,
                _root_handle: Arc::new(handle),
                root_final_path: final_path,
            })
        }
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Extracts validated relative normal components inside `self.root`, rejecting `..`,
    /// sensitive components, and paths outside `self.root`.
    fn relative_components_for(
        &self,
        candidate: &Path,
    ) -> Result<(PathBuf, Vec<std::ffi::OsString>), ExecSecurityError> {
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

        let rel_path: PathBuf = if candidate.is_absolute() {
            match candidate.strip_prefix(&self.root) {
                Ok(rel) => rel.to_path_buf(),
                Err(_) => {
                    return Err(ExecSecurityError::OutsideWorkspace(
                        candidate.display().to_string(),
                    ));
                }
            }
        } else {
            candidate.to_path_buf()
        };

        let mut parts = Vec::new();
        let mut joined = self.root.clone();
        for comp in rel_path.components() {
            match comp {
                Component::CurDir => {}
                Component::Normal(p) => {
                    if let Some(s) = p.to_str() {
                        if is_sensitive_component(s) {
                            return Err(ExecSecurityError::SensitivePathDenied(
                                "SENSITIVE_PATH_DENIED",
                            ));
                        }
                    }
                    joined.push(p);
                    parts.push(p.to_os_string());
                }
                _ => {
                    return Err(ExecSecurityError::InvalidPath("INVALID_RELATIVE_COMPONENT"));
                }
            }
        }
        Ok((joined, parts))
    }

    /// Resolves a workspace-relative (or already-contained absolute) path strictly inside `root`.
    /// Rejects `..`, symlinks/reparse points, sensitive components, and escapes outside `root`.
    pub fn resolve_existing(&self, candidate: &Path) -> Result<PathBuf, ExecSecurityError> {
        let (joined, _parts) = self.relative_components_for(candidate)?;
        let verified = verify_no_reparse_ancestors(&joined)?;
        if !verified.starts_with(&self.root) {
            return Err(ExecSecurityError::OutsideWorkspace(
                verified.display().to_string(),
            ));
        }
        Ok(verified)
    }

    /// Opens a regular file strictly inside the workspace anchored to the pinned root directory
    /// handle (zero check-then-open TOCTOU).
    pub fn open_file_in_workspace(
        &self,
        candidate: &Path,
    ) -> Result<(PathBuf, File), ExecSecurityError> {
        let (joined, parts) = self.relative_components_for(candidate)?;
        if parts.is_empty() {
            return Err(ExecSecurityError::InvalidPath("TARGET_NOT_REGULAR_FILE"));
        }

        #[cfg(unix)]
        {
            use std::ffi::CString;
            use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
            use std::os::unix::ffi::OsStrExt;

            let mut cur_owned: Option<OwnedFd> = None;
            let last_idx = parts.len() - 1;
            for (idx, part) in parts.iter().enumerate() {
                let c_part = CString::new(part.as_bytes())
                    .map_err(|_| ExecSecurityError::InvalidPath("EMBEDDED_NUL_IN_PATH"))?;
                let dir_fd = match &cur_owned {
                    Some(fd) => fd.as_raw_fd(),
                    None => self.root_fd.as_raw_fd(),
                };
                let is_last = idx == last_idx;
                let flags = if is_last {
                    libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK
                } else {
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC
                };
                let next_fd = unsafe { libc::openat(dir_fd, c_part.as_ptr(), flags) };
                if next_fd < 0 {
                    let err = std::io::Error::last_os_error();
                    let raw = err.raw_os_error();
                    if raw == Some(libc::ELOOP) {
                        return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                            joined.display().to_string(),
                        ));
                    }
                    if !is_last && raw == Some(libc::ENOTDIR) {
                        let mut st: libc::stat = unsafe { std::mem::zeroed() };
                        if unsafe {
                            libc::fstatat(
                                dir_fd,
                                c_part.as_ptr(),
                                &mut st,
                                libc::AT_SYMLINK_NOFOLLOW,
                            )
                        } == 0
                            && (st.st_mode & libc::S_IFMT) == libc::S_IFLNK
                        {
                            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                                joined.display().to_string(),
                            ));
                        }
                    }
                    return Err(ExecSecurityError::Io(format!(
                        "openat '{}': {err}",
                        joined.display()
                    )));
                }
                cur_owned = Some(unsafe { OwnedFd::from_raw_fd(next_fd) });
            }

            let final_fd = cur_owned.expect("parts is non-empty");
            let file = File::from(final_fd);
            let meta = file
                .metadata()
                .map_err(|e| ExecSecurityError::Io(format!("fstat '{}': {e}", joined.display())))?;
            if !meta.is_file() {
                return Err(ExecSecurityError::InvalidPath("TARGET_NOT_REGULAR_FILE"));
            }
            Ok((joined, file))
        }

        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            use std::os::windows::io::AsRawHandle;
            use windows_sys::Win32::Storage::FileSystem::{
                FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
                FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE,
            };

            let verified = verify_no_reparse_ancestors(&joined)?;
            let mut opts = OpenOptions::new();
            opts.read(true)
                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
                .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
            let file = opts.open(&verified).map_err(|e| {
                ExecSecurityError::Io(format!("open '{}': {e}", verified.display()))
            })?;

            // Inspect the OPENED handle directly to eliminate check-then-open TOCTOU.
            let info = win32_fs::get_file_info_by_handle(file.as_raw_handle())?;
            if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
                return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                    verified.display().to_string(),
                ));
            }
            if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0 {
                return Err(ExecSecurityError::InvalidPath("TARGET_NOT_REGULAR_FILE"));
            }
            let final_path = win32_fs::final_path_normalized(file.as_raw_handle())?;
            win32_fs::verify_final_path_within_workspace(
                &final_path,
                &self.root_final_path,
                &verified,
            )?;
            Ok((verified, file))
        }
    }

    /// Reads verified metadata for a file or directory strictly inside the workspace anchored
    /// to the pinned root directory handle.
    pub fn metadata_in_workspace(
        &self,
        candidate: &Path,
    ) -> Result<(PathBuf, std::fs::Metadata), ExecSecurityError> {
        #[allow(unused_variables)]
        let (joined, parts) = self.relative_components_for(candidate)?;

        #[cfg(unix)]
        {
            use std::ffi::CString;
            use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
            use std::os::unix::ffi::OsStrExt;

            if parts.is_empty() {
                let dup_fd =
                    unsafe { libc::fcntl(self.root_fd.as_raw_fd(), libc::F_DUPFD_CLOEXEC, 0) };
                if dup_fd < 0 {
                    return Err(ExecSecurityError::Io(format!(
                        "dup root fd: {}",
                        std::io::Error::last_os_error()
                    )));
                }
                let f = File::from(unsafe { OwnedFd::from_raw_fd(dup_fd) });
                let meta = f
                    .metadata()
                    .map_err(|e| ExecSecurityError::Io(format!("fstat root: {e}")))?;
                return Ok((joined, meta));
            }

            let mut cur_owned: Option<OwnedFd> = None;
            let last_idx = parts.len() - 1;
            for (idx, part) in parts.iter().enumerate() {
                let c_part = CString::new(part.as_bytes())
                    .map_err(|_| ExecSecurityError::InvalidPath("EMBEDDED_NUL_IN_PATH"))?;
                let dir_fd = match &cur_owned {
                    Some(fd) => fd.as_raw_fd(),
                    None => self.root_fd.as_raw_fd(),
                };
                let is_last = idx == last_idx;
                let flags = if is_last {
                    libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK
                } else {
                    libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC
                };
                let next_fd = unsafe { libc::openat(dir_fd, c_part.as_ptr(), flags) };
                if next_fd < 0 {
                    let err = std::io::Error::last_os_error();
                    let raw = err.raw_os_error();
                    if raw == Some(libc::ELOOP) {
                        return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                            joined.display().to_string(),
                        ));
                    }
                    if !is_last && raw == Some(libc::ENOTDIR) {
                        let mut st: libc::stat = unsafe { std::mem::zeroed() };
                        if unsafe {
                            libc::fstatat(
                                dir_fd,
                                c_part.as_ptr(),
                                &mut st,
                                libc::AT_SYMLINK_NOFOLLOW,
                            )
                        } == 0
                            && (st.st_mode & libc::S_IFMT) == libc::S_IFLNK
                        {
                            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                                joined.display().to_string(),
                            ));
                        }
                    }
                    return Err(ExecSecurityError::Io(format!(
                        "openat '{}': {err}",
                        joined.display()
                    )));
                }
                cur_owned = Some(unsafe { OwnedFd::from_raw_fd(next_fd) });
            }
            let file = File::from(cur_owned.expect("parts is non-empty"));
            let meta = file
                .metadata()
                .map_err(|e| ExecSecurityError::Io(format!("fstat '{}': {e}", joined.display())))?;
            Ok((joined, meta))
        }

        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            use std::os::windows::io::AsRawHandle;
            use windows_sys::Win32::Storage::FileSystem::{
                FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS,
                FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES, FILE_SHARE_DELETE,
                FILE_SHARE_READ, FILE_SHARE_WRITE,
            };

            let verified = verify_no_reparse_ancestors(&joined)?;
            let mut opts = OpenOptions::new();
            opts.access_mode(FILE_READ_ATTRIBUTES)
                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
                .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT);
            let file = opts.open(&verified).map_err(|e| {
                ExecSecurityError::Io(format!("open '{}': {e}", verified.display()))
            })?;
            let info = win32_fs::get_file_info_by_handle(file.as_raw_handle())?;
            if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
                return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                    verified.display().to_string(),
                ));
            }
            let final_path = win32_fs::final_path_normalized(file.as_raw_handle())?;
            win32_fs::verify_final_path_within_workspace(
                &final_path,
                &self.root_final_path,
                &verified,
            )?;
            let meta = file.metadata().map_err(|e| {
                ExecSecurityError::Io(format!("metadata '{}': {e}", verified.display()))
            })?;
            Ok((verified, meta))
        }
    }

    /// Enumerates entries of a directory strictly inside the workspace using a handle-anchored
    /// directory descriptor (`openat(O_DIRECTORY|O_NOFOLLOW)` + `fdopendir` + `fstatat` on Unix;
    /// `open_dir_handle_no_reparse` + `GetFinalPathNameByHandleW` on Windows), eliminating
    /// path-based `read_dir` TOCTOU and filtering symlinks, reparse points, and sensitive names.
    pub fn read_dir_in_workspace(
        &self,
        candidate: &Path,
    ) -> Result<(PathBuf, Vec<WorkspaceDirEntry>), ExecSecurityError> {
        #[allow(unused_variables)]
        let (joined, parts) = self.relative_components_for(candidate)?;

        #[cfg(unix)]
        {
            use std::ffi::{CStr, CString};
            use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd};
            use std::os::unix::ffi::OsStrExt;

            let dir_owned: OwnedFd = if parts.is_empty() {
                // Open an independent open file description for '.' so concurrent/repeated
                // fdopendir+readdir calls do not share a directory stream offset with root_fd.
                let dot = CString::new(".").expect("static dot");
                let fresh_fd = unsafe {
                    libc::openat(
                        self.root_fd.as_raw_fd(),
                        dot.as_ptr(),
                        libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
                    )
                };
                if fresh_fd < 0 {
                    return Err(ExecSecurityError::Io(format!(
                        "openat root '.': {}",
                        std::io::Error::last_os_error()
                    )));
                }
                unsafe { OwnedFd::from_raw_fd(fresh_fd) }
            } else {
                let mut cur_owned: Option<OwnedFd> = None;
                for part in &parts {
                    let c_part = CString::new(part.as_bytes())
                        .map_err(|_| ExecSecurityError::InvalidPath("EMBEDDED_NUL_IN_PATH"))?;
                    let dir_fd = match &cur_owned {
                        Some(fd) => fd.as_raw_fd(),
                        None => self.root_fd.as_raw_fd(),
                    };
                    let next_fd = unsafe {
                        libc::openat(
                            dir_fd,
                            c_part.as_ptr(),
                            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                        )
                    };
                    if next_fd < 0 {
                        let err = std::io::Error::last_os_error();
                        let raw = err.raw_os_error();
                        if raw == Some(libc::ELOOP) {
                            return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                                joined.display().to_string(),
                            ));
                        }
                        if raw == Some(libc::ENOTDIR) {
                            let mut st: libc::stat = unsafe { std::mem::zeroed() };
                            if unsafe {
                                libc::fstatat(
                                    dir_fd,
                                    c_part.as_ptr(),
                                    &mut st,
                                    libc::AT_SYMLINK_NOFOLLOW,
                                )
                            } == 0
                                && (st.st_mode & libc::S_IFMT) == libc::S_IFLNK
                            {
                                return Err(ExecSecurityError::ReparseOrSymlinkDetected(
                                    joined.display().to_string(),
                                ));
                            }
                            return Err(ExecSecurityError::InvalidPath("TARGET_NOT_DIRECTORY"));
                        }
                        return Err(ExecSecurityError::Io(format!(
                            "openat dir '{}': {err}",
                            joined.display()
                        )));
                    }
                    cur_owned = Some(unsafe { OwnedFd::from_raw_fd(next_fd) });
                }
                cur_owned.expect("parts is non-empty")
            };

            let raw_fd = dir_owned.into_raw_fd();
            let dir_ptr = unsafe { libc::fdopendir(raw_fd) };
            if dir_ptr.is_null() {
                let err = std::io::Error::last_os_error();
                unsafe { libc::close(raw_fd) };
                return Err(ExecSecurityError::Io(format!(
                    "fdopendir '{}': {err}",
                    joined.display()
                )));
            }

            struct DirGuard(*mut libc::DIR);
            impl Drop for DirGuard {
                fn drop(&mut self) {
                    unsafe {
                        libc::closedir(self.0);
                    }
                }
            }
            let guard = DirGuard(dir_ptr);
            let dir_fd = unsafe { libc::dirfd(guard.0) };
            let mut entries = Vec::new();
            loop {
                let ent = unsafe { libc::readdir(guard.0) };
                if ent.is_null() {
                    break;
                }
                let name_cstr = unsafe { CStr::from_ptr((*ent).d_name.as_ptr()) };
                let name_bytes = name_cstr.to_bytes();
                if name_bytes == b"." || name_bytes == b".." {
                    continue;
                }
                let name = String::from_utf8_lossy(name_bytes).into_owned();
                if is_sensitive_component(&name) {
                    continue;
                }
                let mut st: libc::stat = unsafe { std::mem::zeroed() };
                if unsafe {
                    libc::fstatat(
                        dir_fd,
                        name_cstr.as_ptr(),
                        &mut st,
                        libc::AT_SYMLINK_NOFOLLOW,
                    )
                } != 0
                {
                    continue;
                }
                let ftype = st.st_mode & libc::S_IFMT;
                if ftype == libc::S_IFLNK {
                    continue;
                }
                let is_dir = ftype == libc::S_IFDIR;
                let is_file = ftype == libc::S_IFREG;
                if !is_dir && !is_file {
                    continue;
                }
                let modified_epoch_ms = if st.st_mtime >= 0 {
                    Some((st.st_mtime as u64).saturating_mul(1000))
                } else {
                    None
                };
                entries.push(WorkspaceDirEntry {
                    path: joined.join(&name),
                    name,
                    is_dir,
                    is_file,
                    size_bytes: if is_file && st.st_size >= 0 {
                        st.st_size as u64
                    } else {
                        0
                    },
                    modified_epoch_ms,
                });
            }
            Ok((joined, entries))
        }

        #[cfg(windows)]
        {
            let verified = verify_no_reparse_ancestors(&joined)?;
            let dir_handle = win32_fs::open_dir_handle_no_reparse(&verified)?;
            let final_path = win32_fs::final_path_normalized(dir_handle.raw())?;
            win32_fs::verify_final_path_within_workspace(
                &final_path,
                &self.root_final_path,
                &verified,
            )?;
            let final_raw = win32_fs::final_path_raw(dir_handle.raw())?;
            let read_target = PathBuf::from(win32_fs::strip_extended_prefix(&final_raw));
            let rd = std::fs::read_dir(&read_target).map_err(|e| {
                ExecSecurityError::Io(format!("read_dir '{}': {e}", verified.display()))
            })?;
            let mut entries = Vec::new();
            for item in rd {
                let Ok(entry) = item else { continue };
                let name = entry.file_name().to_string_lossy().into_owned();
                if is_sensitive_component(&name) {
                    continue;
                }
                let p = entry.path();
                if is_reparse_or_symlink(&p).unwrap_or(true) {
                    continue;
                }
                let Ok(meta) = std::fs::symlink_metadata(&p) else {
                    continue;
                };
                let is_dir = meta.is_dir();
                let is_file = meta.is_file();
                if !is_dir && !is_file {
                    continue;
                }
                let modified_epoch_ms = meta
                    .modified()
                    .ok()
                    .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                    .map(|d| d.as_millis() as u64);
                entries.push(WorkspaceDirEntry {
                    path: verified.join(&name),
                    name,
                    is_dir,
                    is_file,
                    size_bytes: if is_file { meta.len() } else { 0 },
                    modified_epoch_ms,
                });
            }
            drop(dir_handle);
            Ok((verified, entries))
        }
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

        // Handle-anchored open works on valid regular file
        let (opened_path, mut opened_file) = fence
            .open_file_in_workspace(Path::new("src/main.rs"))
            .unwrap();
        assert_eq!(opened_path, ok_file);
        let mut content = String::new();
        opened_file.read_to_string(&mut content).unwrap();
        assert_eq!(content, "fn main() {}\n");

        // Handle-anchored metadata works on both file and directory
        let (_mp, meta) = fence
            .metadata_in_workspace(Path::new("src/main.rs"))
            .unwrap();
        assert!(meta.is_file());
        let (_dp, dir_meta) = fence.metadata_in_workspace(Path::new("src")).unwrap();
        assert!(dir_meta.is_dir());

        // Traversal rejected
        assert!(matches!(
            fence.open_file_in_workspace(Path::new("../outside")),
            Err(ExecSecurityError::InvalidPath("PATH_TRAVERSAL_FORBIDDEN"))
        ));

        // Sensitive path rejected
        let ssh = root.join(".ssh/id_rsa");
        std::fs::create_dir_all(ssh.parent().unwrap()).unwrap();
        std::fs::write(&ssh, "secret").unwrap();
        assert!(matches!(
            fence.open_file_in_workspace(Path::new(".ssh/id_rsa")),
            Err(ExecSecurityError::SensitivePathDenied(
                "SENSITIVE_PATH_DENIED"
            ))
        ));

        // Symlink escape rejected (Unix) on both leaf and intermediate directory
        #[cfg(unix)]
        {
            let outside = tempdir().unwrap();
            let target = outside.path().join("secret.txt");
            std::fs::write(&target, "outside").unwrap();
            let link = root.join("escape_link");
            std::os::unix::fs::symlink(&target, &link).unwrap();
            assert!(matches!(
                fence.open_file_in_workspace(Path::new("escape_link")),
                Err(ExecSecurityError::ReparseOrSymlinkDetected(_))
            ));

            let dir_link = root.join("sub_escape");
            std::os::unix::fs::symlink(outside.path(), &dir_link).unwrap();
            assert!(matches!(
                fence.open_file_in_workspace(Path::new("sub_escape/secret.txt")),
                Err(ExecSecurityError::ReparseOrSymlinkDetected(_))
            ));
        }
    }

    #[cfg(all(unix, not(target_os = "linux")))]
    #[test]
    fn non_linux_unix_pinned_executable_fails_closed_external_gate() {
        let dir = tempdir().unwrap();
        let fake_bin = dir.path().canonicalize().unwrap().join("tool");
        std::fs::write(&fake_bin, b"#!/bin/sh\nexit 0\n").unwrap();
        let pin = PinnedExecutable::pin_for_test(fake_bin).unwrap();
        let err = pin.verify_and_pin().unwrap_err();
        assert_eq!(
            err,
            ExecSecurityError::BinaryVerificationFailed(
                "NON_LINUX_UNIX_PINNED_EXEC_UNSUPPORTED_EXTERNAL_GATE".into()
            )
        );
    }

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn pinned_executable_verify_and_pin_holds_identity() {
        let exe = std::env::current_exe().unwrap().canonicalize().unwrap();
        let pin = PinnedExecutable::pin_for_test(exe.clone()).unwrap();
        let handle = pin.verify_and_pin().unwrap();
        assert_eq!(handle.path().canonicalize().unwrap(), exe);
        assert_eq!(handle.sha256(), pin.expected_sha256);
        assert!(handle.identity().size > 0);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_sealed_memfd_blocks_same_inode_overwrite_after_verification() {
        use std::io::{Read, Seek, SeekFrom, Write};
        let dir = tempdir().unwrap();
        let bin_path = dir.path().join("pinned_payload.bin");
        let original = b"verified-immutable-binary-bytes-v1";
        std::fs::write(&bin_path, original).unwrap();
        let canon = bin_path.canonicalize().unwrap();

        let pin = PinnedExecutable::pin_for_test(canon.clone()).unwrap();
        let handle = pin.verify_and_pin().unwrap();

        // Overwrite the exact same inode in place after verification (simulating a same-inode write race).
        {
            let mut f = OpenOptions::new().write(true).open(&canon).unwrap();
            f.seek(SeekFrom::Start(0)).unwrap();
            f.write_all(b"ATTACKER_IN_PLACE_INODE_OVERWRITE!").unwrap();
            f.sync_all().unwrap();
        }

        // The sealed memfd held by VerifiedExecutableHandle still contains the exact verified bytes.
        let mut sealed = handle.file().try_clone().unwrap();
        sealed.seek(SeekFrom::Start(0)).unwrap();
        let mut got = Vec::new();
        sealed.read_to_end(&mut got).unwrap();
        assert_eq!(got.as_slice(), original);
    }
}
