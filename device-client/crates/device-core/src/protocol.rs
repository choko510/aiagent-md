use serde::{de, Deserialize, Deserializer, Serialize, Serializer};
use sha2::{Digest, Sha256};
use std::fmt;

/// Canonical signed-int64 nonnegative decimal string. Never serialize epochs as JSON numbers.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Epoch(pub u64);

impl Epoch {
    pub fn parse(value: &str) -> Result<Self, &'static str> {
        if value.is_empty()
            || (value.len() > 1 && value.starts_with('0'))
            || !value.bytes().all(|b| b.is_ascii_digit())
        {
            return Err("noncanonical decimal epoch");
        }
        let number: u64 = value.parse().map_err(|_| "epoch overflow")?;
        if number > i64::MAX as u64 {
            return Err("epoch exceeds signed int64");
        }
        Ok(Self(number))
    }
}
impl Serialize for Epoch {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&self.0.to_string())
    }
}
impl<'de> Deserialize<'de> for Epoch {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = String::deserialize(deserializer)?;
        Epoch::parse(&value).map_err(de::Error::custom)
    }
}
impl fmt::Display for Epoch {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.0)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Scope {
    pub os_user: String,
    pub tenant_id: String,
    pub owner_user_id: String,
    pub device_identity_id: String,
    pub device_id: String,
}
impl Scope {
    /// Only a namespace digest reaches disk; separate encrypted per-owner files are a later gate.
    pub fn namespace(&self) -> String {
        let mut hasher = Sha256::new();
        for part in [
            &self.os_user,
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
        ] {
            hasher.update((part.len() as u64).to_be_bytes());
            hasher.update(part.as_bytes());
        }
        hex_digest(&hasher.finalize())
    }
    pub fn valid(&self) -> bool {
        [
            &self.os_user,
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
        ]
        .iter()
        .all(|s| valid_field(s, 256))
    }
}

pub(crate) fn valid_field(value: &str, max_len: usize) -> bool {
    !value.is_empty()
        && value.len() <= max_len
        && value.trim() == value
        && !value.chars().any(char::is_control)
}

pub(crate) fn valid_scope_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 256
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._:-".contains(&c))
}

pub(crate) fn valid_browser_origin(origin: &str) -> bool {
    if !valid_field(origin, 256) {
        return false;
    }
    let Some(authority) = origin
        .strip_prefix("https://")
        .or_else(|| origin.strip_prefix("http://"))
    else {
        return false;
    };
    !authority.is_empty()
        && !authority.contains(['/', '?', '#', '@'])
        && !authority.chars().any(char::is_whitespace)
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Fence {
    pub device_claim_epoch: Epoch,
    pub lease_epoch: Epoch,
    pub restore_incarnation: Epoch,
    pub connection_generation: Epoch,
    pub goal_revision: Epoch,
    pub policy_revision: Epoch,
}
impl Fence {
    pub fn valid(&self) -> bool {
        [
            self.device_claim_epoch,
            self.lease_epoch,
            self.restore_incarnation,
            self.connection_generation,
            self.goal_revision,
            self.policy_revision,
        ]
        .iter()
        .all(|value| value.0 <= i64::MAX as u64)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Operation {
    DesktopInspect,
    DesktopClick,
    BrowserInspect,
    BrowserClick,
    BuildRun,
    AndroidInstall,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Target {
    Desktop {
        app_id: String,
        window_token: String,
        process_generation: String,
        browser_like: bool,
    },
    Browser {
        origin: String,
        profile_id: String,
        tab_id: String,
        document_generation: String,
    },
    Build {
        workspace_id: String,
    },
    Android {
        serial: String,
        package_id: String,
    },
}

impl Target {
    pub fn valid(&self) -> bool {
        match self {
            Self::Desktop {
                app_id,
                window_token,
                process_generation,
                ..
            } => {
                valid_field(app_id, 256)
                    && valid_field(window_token, 256)
                    && valid_field(process_generation, 256)
            }
            Self::Browser {
                origin,
                profile_id,
                tab_id,
                document_generation,
            } => {
                valid_browser_origin(origin)
                    && valid_field(profile_id, 256)
                    && valid_field(tab_id, 256)
                    && valid_field(document_generation, 256)
            }
            Self::Build { workspace_id } => valid_field(workspace_id, 256),
            Self::Android { serial, package_id } => {
                valid_field(serial, 256) && valid_field(package_id, 256)
            }
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ActionRequest {
    pub scope: Scope,
    pub fence: Fence,
    pub tool_intent_id: String,
    pub attempt_fence: Epoch,
    pub operation: Operation,
    pub target: Target,
    /// Digest of validated arguments; derived from bytes, not from model-supplied hash.
    pub args_sha256: String,
    /// This mock deliberately does not persist or log argument bytes.
    pub args: Vec<u8>,
}
impl ActionRequest {
    pub fn new(
        scope: Scope,
        fence: Fence,
        tool_intent_id: String,
        attempt_fence: Epoch,
        operation: Operation,
        target: Target,
        args: Vec<u8>,
    ) -> Self {
        let args_sha256 = hex_digest(&Sha256::digest(&args));
        Self {
            scope,
            fence,
            tool_intent_id,
            attempt_fence,
            operation,
            target,
            args_sha256,
            args,
        }
    }
    /// Internal journal identity: prevents a reused intent changing operation/target/fences.
    /// This is a local digest, not the canonical Cloud Tool Gateway request hash.
    pub fn journal_fingerprint(&self) -> String {
        let mut hasher = Sha256::new();
        for part in [
            self.scope.namespace(),
            self.tool_intent_id.clone(),
            self.attempt_fence.to_string(),
            serde_json::to_string(&self.fence).expect("typed fence"),
            serde_json::to_string(&self.operation).expect("typed operation"),
            serde_json::to_string(&self.target).expect("typed target"),
            self.args_sha256.clone(),
        ] {
            hasher.update((part.len() as u64).to_be_bytes());
            hasher.update(part.as_bytes());
        }
        hex_digest(&hasher.finalize())
    }
    pub fn has_valid_shape(&self) -> bool {
        valid_field(&self.tool_intent_id, 256)
            && self.args.len() <= 64 * 1024
            && self.scope.valid()
            && self.target.valid()
            && self.args_sha256 == hex_digest(&Sha256::digest(&self.args))
            && self.attempt_fence.0 <= i64::MAX as u64
            && self.fence.valid()
    }
}

/// MOCK-ONLY placeholder for an authenticated Cloud grant; NOT a cryptographic signature.
#[derive(Clone, Debug)]
pub struct CloudGrant {
    pub scope: Scope,
    pub fence: Fence,
    pub tool_intent_id: String,
    pub attempt_fence: Epoch,
    pub args_sha256: String,
    pub operation: Operation,
    pub target: Target,
    pub nonce: String,
    pub expires_at_ms: u64,
}
impl CloudGrant {
    pub fn matches(&self, req: &ActionRequest, now_ms: u64) -> bool {
        self.scope == req.scope
            && self.fence == req.fence
            && self.tool_intent_id == req.tool_intent_id
            && self.attempt_fence == req.attempt_fence
            && self.args_sha256 == req.args_sha256
            && self.operation == req.operation
            && self.target == req.target
            && valid_field(&self.nonce, 256)
            && self.expires_at_ms > now_ms
    }
}

/// MOCK-ONLY start permit. Real implementation MUST verify server authentication and CAS.
#[derive(Clone, Debug)]
pub struct StartPermit {
    pub grant: CloudGrant,
    pub permit_nonce: String,
    pub expires_at_ms: u64,
}
impl StartPermit {
    pub fn matches(&self, req: &ActionRequest, grant: &CloudGrant, now_ms: u64) -> bool {
        self.grant.matches(req, now_ms)
            && self.grant.nonce == grant.nonce
            && self.expires_at_ms > now_ms
            && self.expires_at_ms <= grant.expires_at_ms
            && valid_field(&self.permit_nonce, 256)
    }
}
pub fn hex_digest(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        out.push(DIGITS[(b >> 4) as usize] as char);
        out.push(DIGITS[(b & 15) as usize] as char);
    }
    out
}
