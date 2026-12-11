//! Mobile Background / Resume / Revocation lifecycle state machine.
//!
//! Enforces fail-closed security invariants shared across Android, iOS, and Mobile Web:
//! - `ForegroundActive` -> `Backgrounded`: disconnects SSE, disconnects Observe WebSocket,
//!   immediately wipes Observe texture/raw frame bytes, cancels in-flight requests, and locks
//!   protected operations.
//! - `Backgrounded` -> `Resuming`: requires session reauthorization (`RequireReauthorization`)
//!   and fresh snapshot resync (`ReloadSnapshot`), keeping protected operations (approvals,
//!   message sends, takeover, Studio approve/rollback) locked until reauthorization completes.
//! - `RevocationEpochAdvanced`: immediately purges sensitive state/frames and transitions to
//!   `ReauthorizationRequired`.

use client_core::{Action, AppState, Effect, logout_and_purge, reduce, zeroize_bytes};
use serde::{Deserialize, Serialize};
use std::fmt;

/// Lifecycle state of the mobile shell.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum MobileLifecycleState {
    /// App is in the foreground, authorized, and ready for protected operations.
    ForegroundActive,
    /// App is backgrounded or occluded; all streams disconnected and observe frames wiped.
    Backgrounded,
    /// App returned to foreground and is awaiting reauthorization and/or snapshot resync.
    Resuming {
        reauth_required: bool,
        snapshot_sync_required: bool,
    },
    /// Session was revoked or invalidated; full purge completed and reauthorization is mandatory.
    ReauthorizationRequired { reason: String },
}

/// Lifecycle events delivered by Android (`ProcessLifecycleOwner` / `Activity`) or
/// iOS (`UISceneDelegate` / `UIApplication`) or Mobile Web (`visibilitychange` / `pagehide`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "event", rename_all = "snake_case")]
pub enum MobileLifecycleEvent {
    /// OS moved the app to background or locked the screen.
    EnterBackground { reason: Option<String> },
    /// OS brought the app back to the foreground.
    EnterForeground,
    /// Host completed fresh session reauthorization (biometric / token refresh / re-login).
    ReauthorizationCompleted {
        session_epoch: u64,
        revocation_epoch: u64,
    },
    /// Host finished reloading the latest workspace/channel snapshot for `session_epoch`.
    SnapshotReloaded { session_epoch: u64 },
    /// Backend or SSE/Observe reported a newer `revocation_epoch`.
    RevocationEpochAdvanced { new_revocation_epoch: u64 },
    /// OS signaled memory pressure; wipe volatile observe frame memory immediately.
    MemoryWarning,
}

/// Side-effect commands emitted by [`MobileLifecycleController`] for the host shell.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "command", rename_all = "snake_case")]
pub enum LifecycleCommand {
    /// Immediately close active SSE event stream.
    DisconnectSseStream,
    /// Immediately close Browser Live Observe WebSocket.
    DisconnectObserveWebSocket,
    /// Immediately zeroize raw Observe frame bytes and release GPU/WebView texture backing.
    WipeObserveFrameMemory,
    /// Cancel all in-flight HTTP/transport requests.
    CancelInFlightRequests { reason: String },
    /// Require fresh session reauthorization before unlocking protected actions.
    RequireReauthorization { reason: String },
    /// Request a fresh full snapshot reload from the backend for `session_epoch`.
    ReloadSnapshot { session_epoch: u64, reason: String },
    /// Lock protected actions (send, approve, browser takeover, Studio approve/rollback).
    LockProtectedActions { reason: String },
    /// Unlock protected actions after reauthorization succeeds.
    UnlockProtectedActions,
    /// Purge sensitive in-memory / local caches (object URLs, previews, volatile tokens).
    PurgeSensitiveCaches { reason: String },
}

/// Security-sensitive operations gated by the mobile lifecycle lock.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProtectedOperation {
    SendMessage,
    SubmitApprovalDecision,
    BrowserTakeover,
    StudioApproveOrRollback,
}

/// Reason a protected operation was refused (fail-closed).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "reason", rename_all = "snake_case")]
pub enum ProtectedOperationDenied {
    Backgrounded {
        operation: ProtectedOperation,
    },
    ReauthorizationPending {
        operation: ProtectedOperation,
    },
    Revoked {
        operation: ProtectedOperation,
        detail: String,
    },
}

impl fmt::Display for ProtectedOperationDenied {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Backgrounded { operation } => {
                write!(
                    f,
                    "protected operation {operation:?} denied while app is backgrounded"
                )
            }
            Self::ReauthorizationPending { operation } => {
                write!(
                    f,
                    "protected operation {operation:?} locked until session reauthorization completes"
                )
            }
            Self::Revoked { operation, detail } => {
                write!(
                    f,
                    "protected operation {operation:?} denied after session revocation: {detail}"
                )
            }
        }
    }
}

impl std::error::Error for ProtectedOperationDenied {}

/// Pure-Rust mobile lifecycle state machine shared across Android, iOS, and Mobile Web.
#[derive(Debug, Clone)]
pub struct MobileLifecycleController {
    state: MobileLifecycleState,
    session_epoch: u64,
    revocation_epoch: u64,
    observe_frame_buffer: Vec<u8>,
}

impl Default for MobileLifecycleController {
    fn default() -> Self {
        Self::new(1, 0)
    }
}

impl MobileLifecycleController {
    /// Creates a new lifecycle controller starting in [`MobileLifecycleState::ForegroundActive`].
    #[must_use]
    pub const fn new(session_epoch: u64, revocation_epoch: u64) -> Self {
        Self {
            state: MobileLifecycleState::ForegroundActive,
            session_epoch,
            revocation_epoch,
            observe_frame_buffer: Vec::new(),
        }
    }

    #[must_use]
    pub fn state(&self) -> &MobileLifecycleState {
        &self.state
    }

    #[must_use]
    pub const fn session_epoch(&self) -> u64 {
        self.session_epoch
    }

    #[must_use]
    pub const fn revocation_epoch(&self) -> u64 {
        self.revocation_epoch
    }

    /// Stores raw Observe frame bytes only when in `ForegroundActive`.
    /// Returns `false` and immediately zeroizes the input if the shell is not active.
    pub fn store_observe_frame_bytes(&mut self, mut bytes: Vec<u8>) -> bool {
        if self.state != MobileLifecycleState::ForegroundActive {
            zeroize_bytes(&mut bytes);
            return false;
        }
        self.wipe_local_observe_buffer();
        self.observe_frame_buffer = bytes;
        true
    }

    /// Returns a slice of the currently held raw Observe frame bytes (empty once wiped).
    #[must_use]
    pub fn observe_frame_bytes(&self) -> &[u8] {
        &self.observe_frame_buffer
    }

    /// Returns `true` when protected operations (approvals, sends, takeover) are currently locked.
    #[must_use]
    pub fn is_protected_actions_locked(&self) -> bool {
        match &self.state {
            MobileLifecycleState::ForegroundActive => false,
            MobileLifecycleState::Backgrounded => true,
            MobileLifecycleState::Resuming {
                reauth_required, ..
            } => *reauth_required,
            MobileLifecycleState::ReauthorizationRequired { .. } => true,
        }
    }

    /// Returns `true` when a snapshot resync is still pending after resuming.
    #[must_use]
    pub fn is_snapshot_sync_pending(&self) -> bool {
        matches!(
            self.state,
            MobileLifecycleState::Resuming {
                snapshot_sync_required: true,
                ..
            }
        )
    }

    /// Fail-closed gate for protected operations (message send, approval decision, takeover, Studio).
    pub fn check_protected_operation(
        &self,
        operation: ProtectedOperation,
    ) -> Result<(), ProtectedOperationDenied> {
        match &self.state {
            MobileLifecycleState::ForegroundActive => Ok(()),
            MobileLifecycleState::Backgrounded => {
                Err(ProtectedOperationDenied::Backgrounded { operation })
            }
            MobileLifecycleState::Resuming {
                reauth_required: true,
                ..
            } => Err(ProtectedOperationDenied::ReauthorizationPending { operation }),
            MobileLifecycleState::Resuming {
                reauth_required: false,
                ..
            } => Ok(()),
            MobileLifecycleState::ReauthorizationRequired { reason } => {
                Err(ProtectedOperationDenied::Revoked {
                    operation,
                    detail: reason.clone(),
                })
            }
        }
    }

    /// Processes a [`MobileLifecycleEvent`] and returns the mandatory [`LifecycleCommand`] sequence.
    pub fn handle_event(&mut self, event: MobileLifecycleEvent) -> Vec<LifecycleCommand> {
        match event {
            MobileLifecycleEvent::EnterBackground { reason } => {
                let detail = reason.unwrap_or_else(|| "app_backgrounded".to_owned());
                self.wipe_local_observe_buffer();
                self.state = MobileLifecycleState::Backgrounded;
                vec![
                    LifecycleCommand::DisconnectSseStream,
                    LifecycleCommand::DisconnectObserveWebSocket,
                    LifecycleCommand::WipeObserveFrameMemory,
                    LifecycleCommand::CancelInFlightRequests {
                        reason: detail.clone(),
                    },
                    LifecycleCommand::LockProtectedActions { reason: detail },
                ]
            }

            MobileLifecycleEvent::EnterForeground => match &self.state {
                MobileLifecycleState::Backgrounded => {
                    self.state = MobileLifecycleState::Resuming {
                        reauth_required: true,
                        snapshot_sync_required: true,
                    };
                    vec![
                        LifecycleCommand::LockProtectedActions {
                            reason: "resuming_requires_reauthorization".to_owned(),
                        },
                        LifecycleCommand::RequireReauthorization {
                            reason: "resumed_from_background".to_owned(),
                        },
                        LifecycleCommand::ReloadSnapshot {
                            session_epoch: self.session_epoch,
                            reason: "resumed_from_background".to_owned(),
                        },
                    ]
                }
                MobileLifecycleState::ReauthorizationRequired { reason } => {
                    vec![
                        LifecycleCommand::LockProtectedActions {
                            reason: reason.clone(),
                        },
                        LifecycleCommand::RequireReauthorization {
                            reason: reason.clone(),
                        },
                    ]
                }
                MobileLifecycleState::ForegroundActive | MobileLifecycleState::Resuming { .. } => {
                    Vec::new()
                }
            },

            MobileLifecycleEvent::ReauthorizationCompleted {
                session_epoch,
                revocation_epoch,
            } => {
                // Fail-closed: reject stale or regressed epochs.
                if session_epoch < self.session_epoch || revocation_epoch < self.revocation_epoch {
                    return Vec::new();
                }

                self.session_epoch = session_epoch;
                self.revocation_epoch = revocation_epoch;

                match &self.state {
                    MobileLifecycleState::Resuming {
                        snapshot_sync_required,
                        ..
                    } => {
                        if *snapshot_sync_required {
                            self.state = MobileLifecycleState::Resuming {
                                reauth_required: false,
                                snapshot_sync_required: true,
                            };
                        } else {
                            self.state = MobileLifecycleState::ForegroundActive;
                        }
                        vec![LifecycleCommand::UnlockProtectedActions]
                    }
                    MobileLifecycleState::ReauthorizationRequired { .. } => {
                        self.state = MobileLifecycleState::Resuming {
                            reauth_required: false,
                            snapshot_sync_required: true,
                        };
                        vec![
                            LifecycleCommand::UnlockProtectedActions,
                            LifecycleCommand::ReloadSnapshot {
                                session_epoch: self.session_epoch,
                                reason: "reauthorized_after_revocation".to_owned(),
                            },
                        ]
                    }
                    MobileLifecycleState::ForegroundActive | MobileLifecycleState::Backgrounded => {
                        Vec::new()
                    }
                }
            }

            MobileLifecycleEvent::SnapshotReloaded { session_epoch } => {
                if session_epoch < self.session_epoch {
                    return Vec::new();
                }
                if let MobileLifecycleState::Resuming {
                    reauth_required, ..
                } = self.state
                {
                    if reauth_required {
                        self.state = MobileLifecycleState::Resuming {
                            reauth_required: true,
                            snapshot_sync_required: false,
                        };
                    } else {
                        self.state = MobileLifecycleState::ForegroundActive;
                    }
                }
                Vec::new()
            }

            MobileLifecycleEvent::RevocationEpochAdvanced {
                new_revocation_epoch,
            } => {
                if new_revocation_epoch <= self.revocation_epoch {
                    return Vec::new();
                }
                let reason = format!(
                    "revocation_epoch_advanced:{}_to_{}",
                    self.revocation_epoch, new_revocation_epoch
                );
                self.revocation_epoch = new_revocation_epoch;
                self.session_epoch = self.session_epoch.saturating_add(1);
                self.wipe_local_observe_buffer();
                self.state = MobileLifecycleState::ReauthorizationRequired {
                    reason: reason.clone(),
                };
                vec![
                    LifecycleCommand::DisconnectSseStream,
                    LifecycleCommand::DisconnectObserveWebSocket,
                    LifecycleCommand::WipeObserveFrameMemory,
                    LifecycleCommand::CancelInFlightRequests {
                        reason: reason.clone(),
                    },
                    LifecycleCommand::PurgeSensitiveCaches {
                        reason: reason.clone(),
                    },
                    LifecycleCommand::LockProtectedActions {
                        reason: reason.clone(),
                    },
                    LifecycleCommand::RequireReauthorization { reason },
                ]
            }

            MobileLifecycleEvent::MemoryWarning => {
                self.wipe_local_observe_buffer();
                vec![LifecycleCommand::WipeObserveFrameMemory]
            }
        }
    }

    /// Processes a [`MobileLifecycleEvent`] and synchronizes the shared `client-core` [`AppState`],
    /// returning both [`LifecycleCommand`]s and any `client-core` [`Effect`]s.
    pub fn handle_event_with_app_state(
        &mut self,
        event: MobileLifecycleEvent,
        app_state: &mut AppState,
    ) -> (Vec<LifecycleCommand>, Vec<Effect>) {
        let core_effects = match &event {
            MobileLifecycleEvent::EnterBackground { .. } => {
                reduce(app_state, Action::AppBackgrounded)
            }
            MobileLifecycleEvent::RevocationEpochAdvanced {
                new_revocation_epoch,
            } if *new_revocation_epoch > self.revocation_epoch => {
                let reason = format!("revocation_epoch_advanced:{new_revocation_epoch}");
                logout_and_purge(app_state, Some(reason))
            }
            MobileLifecycleEvent::MemoryWarning => {
                app_state.browser_observe.purge();
                Vec::new()
            }
            _ => Vec::new(),
        };

        let commands = self.handle_event(event);
        (commands, core_effects)
    }

    fn wipe_local_observe_buffer(&mut self) {
        zeroize_bytes(&mut self.observe_frame_buffer);
        self.observe_frame_buffer.clear();
        self.observe_frame_buffer.shrink_to_fit();
    }
}
