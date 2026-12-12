use client_core::ScopeEpoch;
use client_transport::routes::TransportIdentityEnvelope;
use client_transport::{
    AuthCredentials, ProductClient, ProductClientConfig, ProductOrigin, SecretStore,
    TlsTrustPolicy, TransportError,
};
use serde::{Deserialize, Serialize};
use std::fmt;
use std::sync::Arc;

/// Multi-tenant / account / workspace / channel / task scope carried on every
/// runtime request and response.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeScope {
    pub account_id: Option<String>,
    pub tenant_id: Option<String>,
    pub workspace_id: Option<String>,
    pub channel_id: Option<String>,
    pub task_id: Option<String>,
}

impl From<&ScopeEpoch> for RuntimeScope {
    fn from(value: &ScopeEpoch) -> Self {
        Self {
            account_id: value.account_id.clone(),
            tenant_id: value.tenant_id.clone(),
            workspace_id: value.workspace_id.clone(),
            channel_id: value.channel_id.clone(),
            task_id: value.task_id.clone(),
        }
    }
}

/// Security fence envelope attached to every async runtime command and event.
///
/// Any response whose `session_epoch`, `revocation_epoch`, `principal`,
/// `transport_identity` (`SessionInstanceId` + `TransportInstanceId` +
/// `session_generation` + `canonical_origin`), or tenant/account/workspace scope
/// does not match the active runtime envelope is treated as stale and discarded
/// without mutating application state.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeScopeEnvelope {
    pub session_epoch: u64,
    pub revocation_epoch: u64,
    pub principal: Option<String>,
    pub scope: RuntimeScope,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transport_identity: Option<TransportIdentityEnvelope>,
}

impl RuntimeScopeEnvelope {
    #[must_use]
    pub fn new(session_epoch: u64, revocation_epoch: u64) -> Self {
        Self {
            session_epoch,
            revocation_epoch,
            principal: None,
            scope: RuntimeScope::default(),
            transport_identity: None,
        }
    }

    #[must_use]
    pub fn from_core(scope: &ScopeEpoch, principal: Option<String>) -> Self {
        Self {
            session_epoch: scope.session_epoch,
            revocation_epoch: scope.revocation_epoch,
            principal,
            scope: RuntimeScope::from(scope),
            transport_identity: None,
        }
    }

    #[must_use]
    pub fn with_principal(mut self, principal: impl Into<String>) -> Self {
        self.principal = Some(principal.into());
        self
    }

    #[must_use]
    pub fn with_scope(mut self, scope: RuntimeScope) -> Self {
        self.scope = scope;
        self
    }

    #[must_use]
    pub fn with_transport_identity(mut self, identity: TransportIdentityEnvelope) -> Self {
        self.transport_identity = Some(identity);
        self
    }

    /// Returns `true` when `response` belongs to a stale session epoch, older
    /// revocation epoch, mismatched [`TransportIdentityEnvelope`] (including
    /// `A -> B -> A` origin switches), or mismatched principal/account/tenant/workspace scope.
    #[must_use]
    pub fn is_stale(&self, response: &Self) -> bool {
        if response.session_epoch != self.session_epoch {
            return true;
        }
        if response.revocation_epoch < self.revocation_epoch {
            return true;
        }
        if let Some(expected_id) = &self.transport_identity {
            match &response.transport_identity {
                Some(actual_id) => {
                    if expected_id.verify_match(actual_id).is_err() {
                        return true;
                    }
                }
                None => return true,
            }
        }
        if let (Some(expected), Some(actual)) = (&self.principal, &response.principal)
            && expected != actual
        {
            return true;
        }
        if let (Some(expected), Some(actual)) = (&self.scope.account_id, &response.scope.account_id)
            && expected != actual
        {
            return true;
        }
        if let (Some(expected), Some(actual)) = (&self.scope.tenant_id, &response.scope.tenant_id)
            && expected != actual
        {
            return true;
        }
        if let (Some(expected), Some(actual)) =
            (&self.scope.workspace_id, &response.scope.workspace_id)
            && expected != actual
        {
            return true;
        }
        false
    }
}

/// Returns `true` when an async response belongs to an older/purged `session_epoch`
/// and must be discarded without mutating application state.
#[must_use]
pub const fn is_stale_epoch(current_epoch: u64, response_epoch: u64) -> bool {
    response_epoch != current_epoch
}

/// Returns `true` when `response` fails epoch/revocation/identity/principal/scope fencing
/// against `current`.
#[must_use]
pub fn is_stale_envelope(current: &RuntimeScopeEnvelope, response: &RuntimeScopeEnvelope) -> bool {
    current.is_stale(response)
}

/// Credentials passed into [`build_runtime_client`].
///
/// Manual `Debug` implementation strictly redacts every secret field.
#[derive(Clone, Default)]
pub struct RuntimeCredentials {
    pub bearer_token: Option<String>,
    pub cookie: Option<String>,
    pub csrf_token: Option<String>,
}

impl RuntimeCredentials {
    #[must_use]
    pub fn none() -> Self {
        Self::default()
    }

    #[must_use]
    pub fn bearer(token: impl Into<String>) -> Self {
        Self {
            bearer_token: Some(token.into()),
            cookie: None,
            csrf_token: None,
        }
    }

    #[must_use]
    pub fn session_cookie(cookie: impl Into<String>, csrf_token: Option<String>) -> Self {
        Self {
            bearer_token: None,
            cookie: Some(cookie.into()),
            csrf_token,
        }
    }
}

impl fmt::Debug for RuntimeCredentials {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RuntimeCredentials")
            .field(
                "bearer_token",
                &self.bearer_token.as_ref().map(|_| "[REDACTED]"),
            )
            .field("cookie", &self.cookie.as_ref().map(|_| "[REDACTED]"))
            .field(
                "csrf_token",
                &self.csrf_token.as_ref().map(|_| "[REDACTED]"),
            )
            .finish()
    }
}

/// Builds a TLS-enforced [`ProductClient`].
///
/// Release/default builds strictly require `https://`. Plaintext loopback HTTP
/// (`http://127.0.0.1` / `http://localhost` / `http://[::1]`) is only accepted
/// when the `allow-loopback-http` feature is explicitly enabled for dev/tests.
pub fn build_runtime_client(
    server_url: &str,
    bearer_token: Option<String>,
    cookie: Option<String>,
    csrf_token: Option<String>,
) -> Result<ProductClient, TransportError> {
    build_runtime_client_with_store(server_url, bearer_token, cookie, csrf_token, None)
}

/// Builds a TLS-enforced [`ProductClient`] attached to an optional OS [`SecretStore`].
pub fn build_runtime_client_with_store(
    server_url: &str,
    bearer_token: Option<String>,
    cookie: Option<String>,
    csrf_token: Option<String>,
    secret_store: Option<Arc<dyn SecretStore>>,
) -> Result<ProductClient, TransportError> {
    build_runtime_client_with_options(
        server_url,
        bearer_token,
        cookie,
        csrf_token,
        secret_store,
        TlsTrustPolicy::SystemRoots,
        None,
    )
}

/// Builds a TLS-enforced [`ProductClient`] with explicit trust policy, profile scope, and secret store.
#[allow(clippy::too_many_arguments)]
pub fn build_runtime_client_with_options(
    server_url: &str,
    bearer_token: Option<String>,
    cookie: Option<String>,
    csrf_token: Option<String>,
    secret_store: Option<Arc<dyn SecretStore>>,
    tls_trust_policy: TlsTrustPolicy,
    profile_id: Option<String>,
) -> Result<ProductClient, TransportError> {
    #[cfg(feature = "allow-loopback-http")]
    let origin = ProductOrigin::parse_allowing_loopback_http(server_url)?;
    #[cfg(not(feature = "allow-loopback-http"))]
    let origin = ProductOrigin::parse(server_url)?;

    let creds = if let Some(tok) = bearer_token.filter(|s| !s.trim().is_empty()) {
        AuthCredentials::bearer(tok)?
    } else if let Some(ck) = cookie.filter(|s| !s.trim().is_empty()) {
        AuthCredentials::session_cookie(ck, csrf_token)?
    } else {
        AuthCredentials::None
    };

    let mut config =
        ProductClientConfig::new(origin, creds).with_tls_trust_policy(tls_trust_policy);
    if let Some(pid) = profile_id {
        config = config.with_profile_id(pid);
    }
    ProductClient::with_secret_store(config, secret_store)
}
