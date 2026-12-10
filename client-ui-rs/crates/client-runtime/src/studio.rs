use client_transport::{
    ProductClient, StudioGenerateRequest, StudioGenerateResponse, StudioLifecycleRequest,
    StudioPreviewRequest, StudioPreviewResponse, StudioReleaseActionResponse,
    StudioRollbackRequest, StudioStateDto, TransportError,
};
use serde::{Deserialize, Serialize};
use std::fmt;

/// OS-independent Studio lifecycle commands executed against the Product API.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum StudioRuntimeCommand {
    RefreshState,
    Generate(StudioGenerateRequest),
    Preview(StudioPreviewRequest),
    Approve {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Install {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Activate {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Revoke {
        release_id: String,
        expected_artifact_sha256: Option<String>,
    },
    Rollback {
        confirm_reauth: bool,
        target_release_id: Option<String>,
    },
}

/// Typed result of a [`StudioRuntimeCommand`].
#[derive(Debug, Clone, PartialEq)]
pub enum StudioRuntimeOutcome {
    StateRefreshed(Box<StudioStateDto>),
    Generated(StudioGenerateResponse),
    Previewed(StudioPreviewResponse),
    Approved(StudioReleaseActionResponse),
    Installed(StudioReleaseActionResponse),
    Activated(StudioReleaseActionResponse),
    Revoked(StudioReleaseActionResponse),
    RolledBack(StudioReleaseActionResponse),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum StudioRuntimeError {
    ReauthRequired,
    InvalidReleaseId,
    DigestMismatch { expected: String, actual: String },
    Transport(TransportError),
}

impl fmt::Display for StudioRuntimeError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ReauthRequired => {
                write!(f, "confirm_reauth=true is required for Studio LKG rollback")
            }
            Self::InvalidReleaseId => write!(f, "release_id must not be empty"),
            Self::DigestMismatch { expected, actual } => {
                write!(
                    f,
                    "artifact SHA-256 digest mismatch: expected {expected}, got {actual}"
                )
            }
            Self::Transport(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for StudioRuntimeError {}

impl From<TransportError> for StudioRuntimeError {
    fn from(value: TransportError) -> Self {
        Self::Transport(value)
    }
}

fn verify_expected_digest(
    expected: Option<&str>,
    resp: &StudioReleaseActionResponse,
) -> Result<(), StudioRuntimeError> {
    if let Some(exp) = expected
        && !exp.trim().is_empty()
        && let Some(actual) = resp
            .release
            .as_ref()
            .and_then(|r| r.artifact_sha256.as_deref())
        && actual != exp
    {
        return Err(StudioRuntimeError::DigestMismatch {
            expected: exp.to_string(),
            actual: actual.to_string(),
        });
    }
    Ok(())
}

/// Executes a [`StudioRuntimeCommand`] against [`ProductClient`], enforcing
/// `confirm_reauth=true` on LKG rollback, non-empty `release_id`, and
/// `expected_artifact_sha256` digest verification.
pub fn execute_studio_runtime_command(
    client: &ProductClient,
    command: &StudioRuntimeCommand,
) -> Result<StudioRuntimeOutcome, StudioRuntimeError> {
    match command {
        StudioRuntimeCommand::RefreshState => Ok(StudioRuntimeOutcome::StateRefreshed(Box::new(
            client.get_studio_state()?,
        ))),
        StudioRuntimeCommand::Generate(req) => Ok(StudioRuntimeOutcome::Generated(
            client.studio_generate(req)?,
        )),
        StudioRuntimeCommand::Preview(req) => {
            Ok(StudioRuntimeOutcome::Previewed(client.studio_preview(req)?))
        }
        StudioRuntimeCommand::Approve {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioRuntimeError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            let resp = client.studio_approve(release_id, &req)?;
            verify_expected_digest(expected_artifact_sha256.as_deref(), &resp)?;
            Ok(StudioRuntimeOutcome::Approved(resp))
        }
        StudioRuntimeCommand::Install {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioRuntimeError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            let resp = client.studio_install(release_id, &req)?;
            verify_expected_digest(expected_artifact_sha256.as_deref(), &resp)?;
            Ok(StudioRuntimeOutcome::Installed(resp))
        }
        StudioRuntimeCommand::Activate {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioRuntimeError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            let resp = client.studio_activate(release_id, &req)?;
            verify_expected_digest(expected_artifact_sha256.as_deref(), &resp)?;
            Ok(StudioRuntimeOutcome::Activated(resp))
        }
        StudioRuntimeCommand::Revoke {
            release_id,
            expected_artifact_sha256,
        } => {
            if release_id.trim().is_empty() {
                return Err(StudioRuntimeError::InvalidReleaseId);
            }
            let req = StudioLifecycleRequest {
                expected_artifact_sha256: expected_artifact_sha256.clone(),
            };
            let resp = client.studio_revoke(release_id, &req)?;
            verify_expected_digest(expected_artifact_sha256.as_deref(), &resp)?;
            Ok(StudioRuntimeOutcome::Revoked(resp))
        }
        StudioRuntimeCommand::Rollback {
            confirm_reauth,
            target_release_id,
        } => {
            if !confirm_reauth {
                return Err(StudioRuntimeError::ReauthRequired);
            }
            let req = StudioRollbackRequest {
                confirm_reauth: true,
                target_release_id: target_release_id.clone(),
            };
            Ok(StudioRuntimeOutcome::RolledBack(
                client.studio_rollback(&req)?,
            ))
        }
    }
}
