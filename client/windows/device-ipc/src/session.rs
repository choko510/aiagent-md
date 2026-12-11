use crate::error::IpcError;
use crate::protocol::{
    CommandRequest, DeviceStatusSnapshot, HandshakeAck, HandshakeHello, LeaseSummary,
    IPC_PROTOCOL_VERSION,
};
use crate::security::{compute_handshake_digest, generate_random_id, SecretNonce};

/// Default controller lease TTL in milliseconds (30 seconds).
pub const DEFAULT_LEASE_TTL_MS: u64 = 30_000;

/// Single-writer controller lease held by at most one authenticated UI/controller client at a time.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ControllerLease {
    pub lease_id: String,
    pub owner_pid: u32,
    pub owner_session_id: String,
    pub acquired_at_epoch_ms: u64,
    pub last_heartbeat_epoch_ms: u64,
    pub ttl_ms: u64,
}

impl ControllerLease {
    pub fn expires_at_epoch_ms(&self) -> u64 {
        self.last_heartbeat_epoch_ms.saturating_add(self.ttl_ms)
    }

    pub fn is_expired(&self, now_epoch_ms: u64) -> bool {
        now_epoch_ms >= self.expires_at_epoch_ms()
    }

    pub fn heartbeat(&mut self, now_epoch_ms: u64) {
        if now_epoch_ms > self.last_heartbeat_epoch_ms {
            self.last_heartbeat_epoch_ms = now_epoch_ms;
        }
    }

    pub fn to_summary(&self) -> LeaseSummary {
        LeaseSummary {
            lease_id: self.lease_id.clone(),
            owner_pid: self.owner_pid,
            acquired_at_epoch_ms: self.acquired_at_epoch_ms,
            expires_at_epoch_ms: self.expires_at_epoch_ms(),
        }
    }
}

/// Manages single-controller lease exclusivity, heartbeat renewal, expiry, and emergency-stop preemption.
#[derive(Debug, Clone)]
pub struct LeaseManager {
    active_lease: Option<ControllerLease>,
    default_ttl_ms: u64,
}

impl Default for LeaseManager {
    fn default() -> Self {
        Self::new(DEFAULT_LEASE_TTL_MS)
    }
}

impl LeaseManager {
    pub fn new(default_ttl_ms: u64) -> Self {
        Self {
            active_lease: None,
            default_ttl_ms: default_ttl_ms.max(1),
        }
    }

    /// Returns the currently active (non-expired) lease summary, clearing it if expired.
    pub fn active_summary(&mut self, now_epoch_ms: u64) -> Option<LeaseSummary> {
        self.evict_if_expired(now_epoch_ms);
        self.active_lease.as_ref().map(ControllerLease::to_summary)
    }

    /// Acquires or re-acquires the single controller lease.
    /// Rejects competing writers with `IpcError::LeaseContention` while an active lease is unexpired.
    pub fn acquire(
        &mut self,
        session_id: &str,
        owner_pid: u32,
        now_epoch_ms: u64,
    ) -> Result<ControllerLease, IpcError> {
        self.evict_if_expired(now_epoch_ms);
        if let Some(existing) = &mut self.active_lease {
            if existing.owner_pid == owner_pid && existing.owner_session_id == session_id {
                existing.heartbeat(now_epoch_ms);
                return Ok(existing.clone());
            }
            return Err(IpcError::LeaseContention {
                current_owner_pid: existing.owner_pid,
                requester_pid: owner_pid,
            });
        }
        let lease = ControllerLease {
            lease_id: generate_random_id("lease")?,
            owner_pid,
            owner_session_id: session_id.to_string(),
            acquired_at_epoch_ms: now_epoch_ms,
            last_heartbeat_epoch_ms: now_epoch_ms,
            ttl_ms: self.default_ttl_ms,
        };
        self.active_lease = Some(lease.clone());
        Ok(lease)
    }

    /// Renews an existing lease owned by `owner_pid`.
    pub fn renew(
        &mut self,
        lease_id: &str,
        owner_pid: u32,
        now_epoch_ms: u64,
    ) -> Result<LeaseSummary, IpcError> {
        self.evict_if_expired(now_epoch_ms);
        let Some(lease) = &mut self.active_lease else {
            return Err(IpcError::LeaseExpired {
                lease_id: lease_id.to_string(),
            });
        };
        if lease.owner_pid != owner_pid {
            return Err(IpcError::LeaseOwnerMismatch {
                expected_pid: lease.owner_pid,
                actual_pid: owner_pid,
            });
        }
        if lease.lease_id != lease_id {
            return Err(IpcError::LeaseContention {
                current_owner_pid: lease.owner_pid,
                requester_pid: owner_pid,
            });
        }
        lease.heartbeat(now_epoch_ms);
        Ok(lease.to_summary())
    }

    /// Releases an active lease owned by `owner_pid`.
    pub fn release(&mut self, lease_id: &str, owner_pid: u32) -> Result<(), IpcError> {
        let Some(lease) = &self.active_lease else {
            return Ok(());
        };
        if lease.owner_pid != owner_pid {
            return Err(IpcError::LeaseOwnerMismatch {
                expected_pid: lease.owner_pid,
                actual_pid: owner_pid,
            });
        }
        if lease.lease_id != lease_id {
            return Err(IpcError::LeaseContention {
                current_owner_pid: lease.owner_pid,
                requester_pid: owner_pid,
            });
        }
        self.active_lease = None;
        Ok(())
    }

    /// Authorizes a `CommandRequest` against the single-controller lease rules.
    ///
    /// Returns `Ok(true)` if an active competing lease was preempted by a valid `EmergencyStop`,
    /// or `Ok(false)` otherwise.
    pub fn authorize_command(
        &mut self,
        req: &CommandRequest,
        now_epoch_ms: u64,
    ) -> Result<bool, IpcError> {
        self.evict_if_expired(now_epoch_ms);

        // Read-only commands do not require holding the controller lease.
        if !req.command.is_mutating() {
            if let Some(lease) = &mut self.active_lease {
                if lease.owner_pid == req.client_pid
                    && lease.owner_session_id == req.session_id
                    && req.lease_id.as_deref() == Some(lease.lease_id.as_str())
                {
                    lease.heartbeat(now_epoch_ms);
                }
            }
            return Ok(false);
        }

        // EmergencyStop is explicitly allowed to preempt a competing active controller lease.
        if req.command.can_preempt_lease() {
            let preempted = if let Some(lease) = &self.active_lease {
                let competing =
                    lease.owner_pid != req.client_pid || lease.owner_session_id != req.session_id;
                if competing {
                    self.active_lease = None;
                    true
                } else {
                    false
                }
            } else {
                false
            };
            return Ok(preempted);
        }

        // All other mutating commands require holding the active, unexpired controller lease.
        let Some(lease) = &mut self.active_lease else {
            return Err(IpcError::LeaseExpired {
                lease_id: req
                    .lease_id
                    .clone()
                    .unwrap_or_else(|| "<missing>".to_string()),
            });
        };

        if lease.owner_pid != req.client_pid {
            return Err(IpcError::LeaseOwnerMismatch {
                expected_pid: lease.owner_pid,
                actual_pid: req.client_pid,
            });
        }
        if lease.owner_session_id != req.session_id {
            return Err(IpcError::SessionMismatch {
                expected: lease.owner_session_id.clone(),
                actual: req.session_id.clone(),
            });
        }
        if req.lease_id.as_deref() != Some(lease.lease_id.as_str()) {
            return Err(IpcError::LeaseContention {
                current_owner_pid: lease.owner_pid,
                requester_pid: req.client_pid,
            });
        }

        lease.heartbeat(now_epoch_ms);
        Ok(false)
    }

    /// Unconditionally clears any active controller lease (used by out-of-band Emergency Stop).
    /// Returns `true` if a lease was active and cleared.
    pub fn preempt_all(&mut self) -> bool {
        self.active_lease.take().is_some()
    }

    /// Releases the active controller lease if and only if it belongs to `session_id`.
    /// Returns `true` if a matching lease was released.
    pub fn release_for_session(&mut self, session_id: &str) -> bool {
        let matches_session = self
            .active_lease
            .as_ref()
            .is_some_and(|lease| lease.owner_session_id == session_id);
        if matches_session {
            self.active_lease = None;
            true
        } else {
            false
        }
    }

    fn evict_if_expired(&mut self, now_epoch_ms: u64) {
        if let Some(lease) = &self.active_lease {
            if lease.is_expired(now_epoch_ms) {
                self.active_lease = None;
            }
        }
    }
}

/// Per-connection session and monotonic generation fence rejecting replayed, stale,
/// cross-session, or wrong-PID requests.
#[derive(Debug, Clone)]
pub struct SessionFence {
    pub session_id: String,
    pub peer_pid: u32,
    last_accepted_generation: u64,
}

impl SessionFence {
    pub fn new(session_id: String, peer_pid: u32, initial_generation: u64) -> Self {
        Self {
            session_id,
            peer_pid,
            last_accepted_generation: initial_generation,
        }
    }

    pub fn last_accepted_generation(&self) -> u64 {
        self.last_accepted_generation
    }

    /// Validates protocol version, session ID, verified peer PID, and strictly monotonic generation.
    pub fn validate_and_advance(
        &mut self,
        req: &CommandRequest,
        verified_peer_pid: u32,
    ) -> Result<(), IpcError> {
        if req.protocol_version != IPC_PROTOCOL_VERSION {
            return Err(IpcError::VersionMismatch {
                client: req.protocol_version,
                server: IPC_PROTOCOL_VERSION,
            });
        }
        if req.session_id != self.session_id {
            return Err(IpcError::SessionMismatch {
                expected: self.session_id.clone(),
                actual: req.session_id.clone(),
            });
        }
        if verified_peer_pid != self.peer_pid || req.client_pid != verified_peer_pid {
            return Err(IpcError::UnauthorizedPeer {
                reason: format!(
                    "peer PID mismatch: session_pid={}, transport_pid={}, request_pid={}",
                    self.peer_pid, verified_peer_pid, req.client_pid
                ),
            });
        }
        if req.generation == 0 {
            return Err(IpcError::StaleGeneration {
                expected_min: self.last_accepted_generation.saturating_add(1),
                actual: 0,
            });
        }
        if req.generation == self.last_accepted_generation {
            return Err(IpcError::ReplayDetected {
                generation: req.generation,
            });
        }
        if req.generation < self.last_accepted_generation {
            return Err(IpcError::StaleGeneration {
                expected_min: self.last_accepted_generation.saturating_add(1),
                actual: req.generation,
            });
        }
        self.last_accepted_generation = req.generation;
        Ok(())
    }
}

/// Validates a client `HandshakeHello` against protocol version, transport-verified peer PID,
/// and `account_scope` syntax.
///
/// An empty `account_scope` is permitted at the handshake syntax layer for unpaired/bootstrap
/// sessions; enrolled daemons MUST still reject empty or mismatched scopes against their active
/// bound account scope.
pub fn validate_handshake_hello(
    hello: &HandshakeHello,
    verified_peer_pid: u32,
) -> Result<(), IpcError> {
    if hello.protocol_version != IPC_PROTOCOL_VERSION {
        return Err(IpcError::VersionMismatch {
            client: hello.protocol_version,
            server: IPC_PROTOCOL_VERSION,
        });
    }
    if hello.client_pid != verified_peer_pid {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!(
                "handshake client_pid={} does not match verified transport peer_pid={}",
                hello.client_pid, verified_peer_pid
            ),
        });
    }
    if hello.account_scope.len() > 512 || hello.account_scope.chars().any(char::is_control) {
        return Err(IpcError::InvalidScope(
            "account_scope must be <= 512 chars and contain no control characters".to_string(),
        ));
    }
    let scope = hello.account_scope.trim();
    if scope.eq_ignore_ascii_case("default") {
        return Err(IpcError::InvalidScope(
            "forbidden sentinel account_scope 'default' rejected".to_string(),
        ));
    }
    Ok(())
}

/// Completes the server side of a handshake, generating a fresh CSPRNG session ID and server nonce,
/// computing the challenge digest, optionally acquiring the controller lease, and returning the
/// `HandshakeAck` + `SessionFence`.
pub fn accept_handshake(
    hello: &HandshakeHello,
    verified_peer_pid: u32,
    server_pid: u32,
    lease_manager: &mut LeaseManager,
    snapshot: DeviceStatusSnapshot,
    now_epoch_ms: u64,
) -> Result<(HandshakeAck, SessionFence), IpcError> {
    validate_handshake_hello(hello, verified_peer_pid)?;

    let session_id = generate_random_id("sess")?;
    let server_nonce = SecretNonce::generate()?;
    let challenge_digest = compute_handshake_digest(
        IPC_PROTOCOL_VERSION,
        &session_id,
        &hello.client_nonce,
        &server_nonce,
    );

    let lease = if hello.request_controller_lease {
        match lease_manager.acquire(&session_id, verified_peer_pid, now_epoch_ms) {
            Ok(lease) => Some(lease.to_summary()),
            Err(IpcError::LeaseContention { .. }) => {
                // Handshake can still succeed in read-only observer mode; caller sees lease=None
                // and snapshot.active_lease shows the current owner.
                None
            }
            Err(e) => return Err(e),
        }
    } else {
        None
    };

    let mut snap = snapshot;
    snap.active_lease = lease_manager.active_summary(now_epoch_ms);

    let initial_generation = 0;
    let fence = SessionFence::new(session_id.clone(), verified_peer_pid, initial_generation);
    let ack = HandshakeAck {
        protocol_version: IPC_PROTOCOL_VERSION,
        session_id,
        server_pid,
        server_nonce,
        challenge_digest,
        initial_generation,
        lease,
        snapshot: snap,
    };
    Ok((ack, fence))
}

/// Validates a server `HandshakeAck` on the client side, checking protocol version, server PID,
/// and constant-time challenge digest binding.
pub fn verify_handshake_ack(
    hello: &HandshakeHello,
    ack: &HandshakeAck,
    verified_server_pid: u32,
) -> Result<(), IpcError> {
    if ack.protocol_version != IPC_PROTOCOL_VERSION {
        return Err(IpcError::VersionMismatch {
            client: IPC_PROTOCOL_VERSION,
            server: ack.protocol_version,
        });
    }
    if ack.server_pid != verified_server_pid {
        return Err(IpcError::UnauthorizedPeer {
            reason: format!(
                "handshake server_pid={} does not match verified transport server_pid={}",
                ack.server_pid, verified_server_pid
            ),
        });
    }
    let expected = compute_handshake_digest(
        IPC_PROTOCOL_VERSION,
        &ack.session_id,
        &hello.client_nonce,
        &ack.server_nonce,
    );
    if !ack.challenge_digest.ct_eq(&expected) {
        return Err(IpcError::HandshakeFailed(
            "server challenge digest verification failed".to_string(),
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_hello(account_scope: &str) -> HandshakeHello {
        HandshakeHello {
            protocol_version: IPC_PROTOCOL_VERSION,
            client_pid: 4242,
            client_nonce: SecretNonce::generate().expect("generate nonce"),
            request_controller_lease: true,
            account_scope: account_scope.to_string(),
        }
    }

    #[test]
    fn validate_handshake_hello_allows_empty_scope_for_unpaired_and_rejects_default_or_invalid() {
        assert!(validate_handshake_hello(&sample_hello(""), 4242).is_ok());
        assert!(validate_handshake_hello(&sample_hello("   "), 4242).is_ok());
        assert!(validate_handshake_hello(
            &sample_hello("https://spaces.example.com|tenant|user|dev|id"),
            4242
        )
        .is_ok());

        assert!(matches!(
            validate_handshake_hello(&sample_hello("default"), 4242),
            Err(IpcError::InvalidScope(_))
        ));
        assert!(matches!(
            validate_handshake_hello(&sample_hello("DEFAULT"), 4242),
            Err(IpcError::InvalidScope(_))
        ));
        assert!(matches!(
            validate_handshake_hello(&sample_hello(&"a".repeat(513)), 4242),
            Err(IpcError::InvalidScope(_))
        ));
        assert!(matches!(
            validate_handshake_hello(&sample_hello("scope\nwith-newline"), 4242),
            Err(IpcError::InvalidScope(_))
        ));
    }

    #[test]
    fn lease_manager_release_for_session_only_releases_matching_owner() {
        let mut lm = LeaseManager::new(30_000);
        let lease = lm.acquire("sess-a", 1001, 1_000).expect("acquire sess-a");
        assert_eq!(lease.owner_session_id, "sess-a");

        // Mismatched session must NOT release the active lease.
        assert!(!lm.release_for_session("sess-b"));
        assert!(lm.active_summary(1_100).is_some());

        // Matching session releases the active lease cleanly.
        assert!(lm.release_for_session("sess-a"));
        assert!(lm.active_summary(1_100).is_none());

        // Subsequent controller can acquire immediately without LeaseContention.
        let next = lm.acquire("sess-b", 1002, 1_200).expect("acquire sess-b");
        assert_eq!(next.owner_session_id, "sess-b");
    }
}
