use client_transport::{DownloadedArtifact, ProductClient, TransportError};
use serde::{Deserialize, Serialize};
use std::fmt;

pub const DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES: usize = 10 * 1024 * 1024; // 10 MiB
pub const DEFAULT_MAX_ARTIFACT_DOWNLOAD_BYTES: usize = 100 * 1024 * 1024; // 100 MiB

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ArtifactPolicy {
    pub max_preview_bytes: usize,
    pub max_download_bytes: usize,
}

impl Default for ArtifactPolicy {
    fn default() -> Self {
        Self {
            max_preview_bytes: DEFAULT_MAX_ARTIFACT_PREVIEW_BYTES,
            max_download_bytes: DEFAULT_MAX_ARTIFACT_DOWNLOAD_BYTES,
        }
    }
}

/// Safe classification of a downloaded artifact for preview.
///
/// Raw HTML / XHTML / SVG / JavaScript is strictly refused from active execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ArtifactPreviewDisposition {
    SafePreview {
        artifact_id: String,
        mime_type: String,
        bytes: Vec<u8>,
    },
    RawHtmlExecutionRejected {
        artifact_id: String,
        mime_type: String,
        byte_length: usize,
        reason: String,
    },
    SizeLimitExceeded {
        artifact_id: String,
        byte_length: usize,
        max_bytes: usize,
    },
}

impl ArtifactPreviewDisposition {
    #[must_use]
    pub const fn executes_raw_html(&self) -> bool {
        false
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArtifactError {
    SizeLimitExceeded {
        artifact_id: String,
        byte_length: usize,
        max_bytes: usize,
    },
    RawHtmlExecutionRejected {
        artifact_id: String,
        mime_type: String,
    },
    Transport(TransportError),
}

impl fmt::Display for ArtifactError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::SizeLimitExceeded {
                artifact_id,
                byte_length,
                max_bytes,
            } => write!(
                f,
                "artifact '{artifact_id}' size {byte_length} bytes exceeds limit {max_bytes} bytes"
            ),
            Self::RawHtmlExecutionRejected {
                artifact_id,
                mime_type,
            } => write!(
                f,
                "artifact '{artifact_id}' ({mime_type}) raw HTML/script execution is blocked"
            ),
            Self::Transport(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for ArtifactError {}

impl From<TransportError> for ArtifactError {
    fn from(value: TransportError) -> Self {
        Self::Transport(value)
    }
}

/// Returns `true` for MIME types or payload prefixes that could execute raw HTML/JS/SVG.
#[must_use]
pub fn is_raw_html_or_active_script(mime_type: &str, bytes: &[u8]) -> bool {
    let base = mime_type
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if matches!(
        base.as_str(),
        "text/html"
            | "application/xhtml+xml"
            | "image/svg+xml"
            | "application/javascript"
            | "text/javascript"
            | "application/ecmascript"
    ) {
        return true;
    }

    // Content-sniffing defense-in-depth for mislabeled HTML/SVG/script payloads.
    let prefix_len = bytes.len().min(512);
    if let Ok(head) = std::str::from_utf8(&bytes[..prefix_len]) {
        let trimmed = head.trim_start().to_ascii_lowercase();
        if trimmed.starts_with("<!doctype html")
            || trimmed.starts_with("<html")
            || trimmed.starts_with("<script")
            || trimmed.starts_with("<svg")
        {
            return true;
        }
    }
    false
}

/// Classifies an already-downloaded artifact against [`ArtifactPolicy`].
#[must_use]
pub fn classify_artifact_preview(
    artifact_id: &str,
    artifact: DownloadedArtifact,
    policy: ArtifactPolicy,
) -> ArtifactPreviewDisposition {
    let mime_type = artifact
        .content_type
        .unwrap_or_else(|| "application/octet-stream".to_string());
    if artifact.bytes.len() > policy.max_preview_bytes {
        return ArtifactPreviewDisposition::SizeLimitExceeded {
            artifact_id: artifact_id.to_string(),
            byte_length: artifact.bytes.len(),
            max_bytes: policy.max_preview_bytes,
        };
    }
    if is_raw_html_or_active_script(&mime_type, &artifact.bytes) {
        return ArtifactPreviewDisposition::RawHtmlExecutionRejected {
            artifact_id: artifact_id.to_string(),
            mime_type,
            byte_length: artifact.bytes.len(),
            reason: "raw HTML/SVG/script execution is strictly prohibited in preview".to_string(),
        };
    }
    ArtifactPreviewDisposition::SafePreview {
        artifact_id: artifact_id.to_string(),
        mime_type,
        bytes: artifact.bytes,
    }
}

/// Fetches an artifact for safe preview, enforcing size cap and raw HTML rejection.
pub fn fetch_artifact_preview(
    client: &ProductClient,
    artifact_id: &str,
    policy: ArtifactPolicy,
) -> Result<ArtifactPreviewDisposition, TransportError> {
    let downloaded = client.download_artifact(artifact_id)?;
    Ok(classify_artifact_preview(artifact_id, downloaded, policy))
}

/// Fetches an artifact for download, enforcing the configured download byte cap.
pub fn fetch_artifact_download(
    client: &ProductClient,
    artifact_id: &str,
    policy: ArtifactPolicy,
) -> Result<DownloadedArtifact, ArtifactError> {
    let downloaded = client.download_artifact(artifact_id)?;
    if downloaded.bytes.len() > policy.max_download_bytes {
        return Err(ArtifactError::SizeLimitExceeded {
            artifact_id: artifact_id.to_string(),
            byte_length: downloaded.bytes.len(),
            max_bytes: policy.max_download_bytes,
        });
    }
    Ok(downloaded)
}
