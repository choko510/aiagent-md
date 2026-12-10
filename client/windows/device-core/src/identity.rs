//! Local identity primitives. Enrollment and authenticated account binding are
//! not implemented; these APIs are not exposed to the Tauri WebView or Agent.
#[cfg(any(windows, test, all(feature = "integration-fixture", debug_assertions)))]
use crate::protocol::{valid_field, valid_scope_id};
use ed25519_dalek::{Signer, SigningKey};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};
#[cfg(any(windows, test, all(feature = "integration-fixture", debug_assertions)))]
use url::Url;

/// Owner and tenant values must come from an authenticated server session.
/// This type binds them to a local key but does not authenticate those claims.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct IdentityBinding {
    os_user_sid: String,
    tenant_id: String,
    owner_user_id: String,
    device_identity_id: String,
    device_id: String,
    server_origin: String,
    revocation_generation: u64,
}

impl IdentityBinding {
    pub fn current_user(
        tenant_id: &str,
        owner_user_id: &str,
        device_identity_id: &str,
        device_id: &str,
        server_origin: &str,
        revocation_generation: u64,
    ) -> Result<Self, &'static str> {
        #[cfg(windows)]
        {
            let sid = crate::security::current_user_sid().map_err(|_| "OS_IDENTITY_UNAVAILABLE")?;
            Self::from_parts(
                &sid,
                tenant_id,
                owner_user_id,
                device_identity_id,
                device_id,
                server_origin,
                revocation_generation,
            )
        }
        #[cfg(not(windows))]
        {
            let _ = (
                tenant_id,
                owner_user_id,
                device_identity_id,
                device_id,
                server_origin,
                revocation_generation,
            );
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        }
    }

    #[cfg(any(windows, test, all(feature = "integration-fixture", debug_assertions)))]
    fn from_parts(
        sid: &str,
        tenant_id: &str,
        owner_user_id: &str,
        device_identity_id: &str,
        device_id: &str,
        server_origin: &str,
        revocation_generation: u64,
    ) -> Result<Self, &'static str> {
        if !valid_field(sid, 256)
            || ![tenant_id, owner_user_id, device_identity_id, device_id]
                .iter()
                .all(|part| valid_scope_id(part))
            || revocation_generation > i64::MAX as u64
        {
            return Err("INVALID_IDENTITY_BINDING");
        }
        let url = Url::parse(server_origin).map_err(|_| "INVALID_SERVER_ORIGIN")?;
        if url.scheme() != "https"
            || url.host_str().is_none()
            || !url.username().is_empty()
            || url.password().is_some()
            || url.path() != "/"
            || url.query().is_some()
            || url.fragment().is_some()
        {
            return Err("INVALID_SERVER_ORIGIN");
        }
        Ok(Self {
            os_user_sid: sid.into(),
            tenant_id: tenant_id.into(),
            owner_user_id: owner_user_id.into(),
            device_identity_id: device_identity_id.into(),
            device_id: device_id.into(),
            server_origin: url.origin().ascii_serialization(),
            revocation_generation,
        })
    }

    fn digest(&self) -> [u8; 32] {
        let mut hash = Sha256::new();
        hash.update(b"aiagent-device-identity-binding-v1");
        for part in [
            &self.os_user_sid,
            &self.tenant_id,
            &self.owner_user_id,
            &self.device_identity_id,
            &self.device_id,
            &self.server_origin,
        ] {
            hash.update((part.len() as u64).to_be_bytes());
            hash.update(part.as_bytes());
        }
        hash.update(self.revocation_generation.to_be_bytes());
        hash.finalize().into()
    }
}

/// A locally held key. It cannot authorize a Tool or attest an OS process.
pub struct DeviceIdentity {
    binding: IdentityBinding,
    key: SigningKey,
}

#[cfg(test)]
pub(crate) fn test_identity_for_origin(origin: &str) -> DeviceIdentity {
    DeviceIdentity {
        binding: IdentityBinding::from_parts(
            "sid",
            "tenant",
            "owner",
            "01010101-0101-0101-0101-010101010101",
            "device",
            origin,
            0,
        )
        .unwrap(),
        key: SigningKey::from_bytes(&[7; 32]),
    }
}

impl DeviceIdentity {
    pub(crate) fn matches_socket(
        &self,
        socket: &aiagent_device_transport::ServerVerifiedSocket,
    ) -> bool {
        socket.matches_https_origin(&self.binding.server_origin)
    }
    pub(crate) fn connection_scope(&self) -> (&str, &str, &str) {
        (
            &self.binding.tenant_id,
            &self.binding.owner_user_id,
            &self.binding.device_identity_id,
        )
    }
    pub(crate) fn pairing_scope(&self) -> (&str, &str, &str, &str) {
        (
            &self.binding.tenant_id,
            &self.binding.owner_user_id,
            &self.binding.device_identity_id,
            &self.binding.device_id,
        )
    }
    pub fn public_key(&self) -> [u8; 32] {
        self.key.verifying_key().to_bytes()
    }

    pub fn os_user_sid(&self) -> &str {
        &self.binding.os_user_sid
    }

    pub fn tenant_id(&self) -> &str {
        &self.binding.tenant_id
    }

    pub fn owner_user_id(&self) -> &str {
        &self.binding.owner_user_id
    }

    pub fn device_identity_id(&self) -> &str {
        &self.binding.device_identity_id
    }

    pub fn device_id(&self) -> &str {
        &self.binding.device_id
    }

    pub fn revocation_generation(&self) -> u64 {
        self.binding.revocation_generation
    }

    pub fn server_origin(&self) -> &str {
        &self.binding.server_origin
    }

    /// Debug-only integration fixture identity constructor for cross-platform
    /// Python-Gateway <-> Rust-Device-Client WSS E2E tests. Never compiled in release builds.
    #[cfg(all(feature = "integration-fixture", debug_assertions))]
    #[allow(clippy::too_many_arguments)]
    pub fn from_integration_fixture(
        os_user_sid: &str,
        tenant_id: &str,
        owner_user_id: &str,
        device_identity_id: &str,
        device_id: &str,
        server_origin: &str,
        revocation_generation: u64,
        signing_seed: [u8; 32],
    ) -> Result<Self, &'static str> {
        let binding = IdentityBinding::from_parts(
            os_user_sid,
            tenant_id,
            owner_user_id,
            device_identity_id,
            device_id,
            server_origin,
            revocation_generation,
        )?;
        Ok(Self {
            binding,
            key: SigningKey::from_bytes(&signing_seed),
        })
    }

    /// Sign a canonical dispatch receipt payload with the DPAPI-protected Ed25519 key.
    pub fn sign_receipt_bytes(&self, payload: &[u8]) -> [u8; 64] {
        let mut msg = Vec::with_capacity(26 + payload.len());
        msg.extend_from_slice(b"aiagent-device-receipt-v1\0");
        msg.extend_from_slice(payload);
        self.key.sign(&msg).to_bytes()
    }

    /// A key-derived pseudonym; this does not attest that the OS user is genuine.
    pub fn local_user_commitment(&self) -> [u8; 32] {
        let mut input = b"aiagent-device-local-user-commitment-v1".to_vec();
        input.extend_from_slice(&self.binding.digest());
        Sha256::digest(self.key.sign(&input).to_bytes()).into()
    }

    /// Recomputable from server-known scope and the client-asserted commitment.
    pub fn binding_digest(&self) -> [u8; 32] {
        let mut hash = Sha256::new();
        hash.update(b"aiagent-device-server-binding-v1");
        hash.update(self.local_user_commitment());
        for part in [
            &self.binding.tenant_id,
            &self.binding.owner_user_id,
            &self.binding.device_identity_id,
            &self.binding.device_id,
            &self.binding.server_origin,
        ] {
            hash.update((part.len() as u64).to_be_bytes());
            hash.update(part.as_bytes());
        }
        hash.update(self.binding.revocation_generation.to_be_bytes());
        hash.finalize().into()
    }

    pub(crate) fn sign_heartbeat(
        &self,
        socket: &aiagent_device_transport::ServerVerifiedSocket,
        channel: [u8; 32],
        generation: u64,
        sequence: u64,
    ) -> Result<[u8; 64], &'static str> {
        if !self.matches_socket(socket)
            || channel == [0; 32]
            || generation == 0
            || sequence == 0
            || generation > i64::MAX as u64
            || sequence > i64::MAX as u64
        {
            return Err("INVALID_HEARTBEAT");
        }
        let mut message = b"aiagent-device-heartbeat-candidate-v1".to_vec();
        message.extend_from_slice(&self.binding_digest());
        message.extend_from_slice(&self.public_key());
        message.extend_from_slice(&channel);
        message.extend_from_slice(&generation.to_be_bytes());
        message.extend_from_slice(&sequence.to_be_bytes());
        Ok(self.key.sign(&message).to_bytes())
    }

    /// Candidate pairing possession proof; not a Tool grant or authorization.
    /// The caller must receive the challenge over a verified server connection.
    pub fn sign_pairing_challenge(
        &self,
        socket: &aiagent_device_transport::ServerVerifiedSocket,
        pairing_id: [u8; 16],
        nonce: [u8; 32],
        issued_at_ms: u64,
        expires_at_ms: u64,
    ) -> Result<[u8; 64], &'static str> {
        if !socket.matches_https_origin(&self.binding.server_origin) {
            return Err("SERVER_ORIGIN_MISMATCH_OR_OFFLINE");
        }
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(|_| "CLOCK_UNAVAILABLE")?
            .as_millis();
        self.sign_pairing_at(
            pairing_id,
            nonce,
            issued_at_ms,
            expires_at_ms,
            u64::try_from(now).map_err(|_| "CLOCK_UNAVAILABLE")?,
        )
    }

    fn sign_pairing_at(
        &self,
        pairing_id: [u8; 16],
        nonce: [u8; 32],
        issued: u64,
        expires: u64,
        now: u64,
    ) -> Result<[u8; 64], &'static str> {
        if pairing_id == [0; 16]
            || nonce == [0; 32]
            || issued > i64::MAX as u64
            || expires > i64::MAX as u64
            || issued > now.saturating_add(5_000)
            || issued < now.saturating_sub(120_000)
            || expires <= now
            || expires <= issued
            || expires.saturating_sub(issued) > 120_000
        {
            return Err("INVALID_CHALLENGE");
        }
        let mut message = b"aiagent-device-pairing-proof-candidate-v2".to_vec();
        message.extend_from_slice(&pairing_id);
        message.extend_from_slice(&self.binding_digest());
        message.extend_from_slice(&self.public_key());
        message.extend_from_slice(&nonce);
        message.extend_from_slice(&issued.to_be_bytes());
        message.extend_from_slice(&expires.to_be_bytes());
        for part in [
            &self.binding.tenant_id,
            &self.binding.owner_user_id,
            &self.binding.device_identity_id,
            &self.binding.device_id,
            &self.binding.server_origin,
        ] {
            message.extend_from_slice(&(part.len() as u64).to_be_bytes());
            message.extend_from_slice(part.as_bytes());
        }
        message.extend_from_slice(&self.binding.revocation_generation.to_be_bytes());
        Ok(self.key.sign(&message).to_bytes())
    }

    /// Candidate v2 binds the proof to a server-generated per-socket value.
    /// The socket must be open and server-verified for this identity's origin.
    pub fn sign_bound_connection_challenge(
        &self,
        socket: &aiagent_device_transport::ServerVerifiedSocket,
        nonce: [u8; 32],
        channel_digest: [u8; 32],
        generation: u64,
        issued: u64,
        expires: u64,
    ) -> Result<[u8; 64], &'static str> {
        if !socket.matches_https_origin(&self.binding.server_origin) {
            return Err("SERVER_ORIGIN_MISMATCH_OR_OFFLINE");
        }
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(|_| "CLOCK_UNAVAILABLE")?
            .as_millis();
        self.sign_bound_at(
            nonce,
            channel_digest,
            generation,
            issued,
            expires,
            u64::try_from(now).map_err(|_| "CLOCK_UNAVAILABLE")?,
        )
    }

    fn sign_bound_at(
        &self,
        nonce: [u8; 32],
        channel_digest: [u8; 32],
        generation: u64,
        issued: u64,
        expires: u64,
        now: u64,
    ) -> Result<[u8; 64], &'static str> {
        if nonce == [0; 32]
            || channel_digest == [0; 32]
            || generation == 0
            || generation > i64::MAX as u64
            || issued > i64::MAX as u64
            || expires > i64::MAX as u64
            || issued > now.saturating_add(5_000)
            || issued < now.saturating_sub(60_000)
            || expires <= now
            || expires <= issued
            || expires.saturating_sub(issued) > 60_000
        {
            return Err("INVALID_CHALLENGE");
        }
        let mut message = b"aiagent-device-connect-proof-candidate-v2".to_vec();
        message.extend_from_slice(&self.binding_digest());
        message.extend_from_slice(&self.public_key());
        message.extend_from_slice(&nonce);
        message.extend_from_slice(&channel_digest);
        message.extend_from_slice(&generation.to_be_bytes());
        message.extend_from_slice(&issued.to_be_bytes());
        message.extend_from_slice(&expires.to_be_bytes());
        Ok(self.key.sign(&message).to_bytes())
    }

    #[cfg(test)]
    fn sign_at(
        &self,
        nonce: [u8; 32],
        generation: u64,
        issued: u64,
        expires: u64,
        now: u64,
    ) -> Result<[u8; 64], &'static str> {
        if nonce == [0; 32]
            || generation == 0
            || generation > i64::MAX as u64
            || issued > i64::MAX as u64
            || expires > i64::MAX as u64
            || issued > now.saturating_add(5_000)
            || issued < now.saturating_sub(60_000)
            || expires <= now
            || expires <= issued
            || expires.saturating_sub(issued) > 60_000
        {
            return Err("INVALID_CHALLENGE");
        }
        let mut message = b"aiagent-device-connect-proof-candidate-v1".to_vec();
        message.extend_from_slice(&self.binding_digest());
        message.extend_from_slice(&self.public_key());
        message.extend_from_slice(&nonce);
        message.extend_from_slice(&generation.to_be_bytes());
        message.extend_from_slice(&issued.to_be_bytes());
        message.extend_from_slice(&expires.to_be_bytes());
        Ok(self.key.sign(&message).to_bytes())
    }
}

/// Per-user identity key storage. Non-Windows platforms deliberately fail closed.
pub struct IdentityStore {
    root: PathBuf,
}

impl IdentityStore {
    pub fn open(root: &Path) -> Result<Self, &'static str> {
        #[cfg(windows)]
        {
            windows::open(root)
        }
        #[cfg(not(windows))]
        {
            let _ = root;
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        }
    }

    pub fn create(&self, binding: IdentityBinding) -> Result<DeviceIdentity, &'static str> {
        #[cfg(windows)]
        {
            windows::create(&self.root, binding)
        }
        #[cfg(not(windows))]
        {
            let _ = (&self.root, binding);
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        }
    }

    pub fn load(&self, binding: IdentityBinding) -> Result<DeviceIdentity, &'static str> {
        #[cfg(windows)]
        {
            windows::load(&self.root, binding)
        }
        #[cfg(not(windows))]
        {
            let _ = (&self.root, binding);
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        }
    }
}

#[cfg(windows)]
mod windows {
    use super::*;
    use crate::security::{
        current_user_sid, protect_identity_key, random_bytes, restrict_path_owner_only,
        unprotect_identity_key, verify_file_owner_only_acl, verify_owner_only_acl,
    };
    use std::{
        fs::{self, OpenOptions},
        io::{Read, Write},
        os::windows::fs::{MetadataExt, OpenOptionsExt},
    };
    use zeroize::Zeroizing;

    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    const HEADER: &[u8] = b"ADI1";

    struct PendingFile(PathBuf);
    impl Drop for PendingFile {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
        }
    }

    fn check_path(path: &Path) -> Result<(), &'static str> {
        use std::path::{Component, Prefix};
        if !path.is_absolute() {
            return Err("INVALID_STORE_PATH");
        }
        if !matches!(path.components().next(), Some(Component::Prefix(prefix))
            if matches!(prefix.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)))
        {
            return Err("INVALID_STORE_PATH");
        }
        for ancestor in path.ancestors() {
            let meta = fs::symlink_metadata(ancestor).map_err(|_| "STORE_PATH_UNAVAILABLE")?;
            if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
                return Err("REPARSE_POINT_DENIED");
            }
        }
        Ok(())
    }

    pub(super) fn open(parent: &Path) -> Result<IdentityStore, &'static str> {
        check_path(parent)?;
        if !parent.is_dir() {
            return Err("INVALID_STORE_PATH");
        }
        // Require an already protected parent before creating anything under it.
        if !verify_owner_only_acl(parent).map_err(|_| "STORE_ACL_FAILED")? {
            return Err("STORE_ACL_FAILED");
        }
        let root = parent.join("device-identities-v1");
        match fs::create_dir(&root) {
            Ok(()) => restrict_path_owner_only(&root, true).map_err(|_| "STORE_ACL_FAILED")?,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => (),
            Err(_) => return Err("STORE_UNAVAILABLE"),
        }
        check_path(&root)?;
        if !root.is_dir() || !verify_owner_only_acl(&root).map_err(|_| "STORE_ACL_FAILED")? {
            return Err("STORE_ACL_FAILED");
        }
        Ok(IdentityStore { root })
    }

    pub(super) fn checked_path(
        root: &Path,
        binding: &IdentityBinding,
    ) -> Result<PathBuf, &'static str> {
        check_path(root)?;
        if !verify_owner_only_acl(root).map_err(|_| "STORE_ACL_FAILED")?
            || current_user_sid().map_err(|_| "OS_IDENTITY_UNAVAILABLE")? != binding.os_user_sid
        {
            return Err("IDENTITY_SCOPE_MISMATCH");
        }
        Ok(root.join(format!(
            "{}.key",
            crate::protocol::hex_digest(&binding.digest())
        )))
    }

    pub(super) fn create(
        root: &Path,
        binding: IdentityBinding,
    ) -> Result<DeviceIdentity, &'static str> {
        let path = checked_path(root, &binding)?;
        let seed = Zeroizing::new(random_bytes::<32>().map_err(|_| "RANDOM_UNAVAILABLE")?);
        let key = SigningKey::from_bytes(&seed);
        let blob = protect_identity_key(seed.as_ref(), &binding.digest())
            .map_err(|_| "KEY_PROTECTION_FAILED")?;
        let random_name =
            crate::protocol::hex_digest(&random_bytes::<16>().map_err(|_| "RANDOM_UNAVAILABLE")?);
        let temporary = PendingFile(root.join(format!(".pending-{random_name}")));
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
            .open(&temporary.0)
            .map_err(|_| "IDENTITY_CREATE_FAILED")?;
        restrict_path_owner_only(&temporary.0, false).map_err(|_| "STORE_ACL_FAILED")?;
        if file
            .metadata()
            .map_err(|_| "STORE_UNAVAILABLE")?
            .file_attributes()
            & FILE_ATTRIBUTE_REPARSE_POINT
            != 0
            || !verify_file_owner_only_acl(&file).map_err(|_| "STORE_ACL_FAILED")?
        {
            return Err("STORE_ACL_FAILED");
        }
        file.write_all(HEADER)
            .and_then(|_| file.write_all(&blob))
            .and_then(|_| file.sync_all())
            .map_err(|_| "IDENTITY_WRITE_FAILED")?;
        drop(file);
        // CreateHardLink is an atomic no-replace publication on the same volume.
        // A crash can leave a temporary hardlink; cleanup and directory durability
        // require a separate recovery protocol before production enablement.
        fs::hard_link(&temporary.0, &path).map_err(|_| "IDENTITY_CREATE_FAILED")?;
        fs::remove_file(&temporary.0).map_err(|_| "IDENTITY_PUBLISH_UNKNOWN")?;
        Ok(DeviceIdentity { binding, key })
    }

    pub(super) fn load(
        root: &Path,
        binding: IdentityBinding,
    ) -> Result<DeviceIdentity, &'static str> {
        let path = checked_path(root, &binding)?;
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
            .open(&path)
            .map_err(|_| "IDENTITY_NOT_FOUND")?;
        let meta = file.metadata().map_err(|_| "STORE_UNAVAILABLE")?;
        let cap_file =
            cap_std::fs::File::from_std(file.try_clone().map_err(|_| "STORE_UNAVAILABLE")?);
        let cap_meta = cap_file.metadata().map_err(|_| "STORE_UNAVAILABLE")?;
        let links = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            cap_fs_ext::MetadataExt::nlink(&cap_meta)
        }))
        .map_err(|_| "STORE_UNAVAILABLE")?;
        if !meta.is_file()
            || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
            || meta.len() > 4096
            || links != 1
            || !verify_file_owner_only_acl(&file).map_err(|_| "STORE_ACL_FAILED")?
        {
            return Err("STORE_ACL_FAILED");
        }
        let mut bytes = Vec::new();
        file.take(4097)
            .read_to_end(&mut bytes)
            .map_err(|_| "IDENTITY_READ_FAILED")?;
        if bytes.len() > 4096 || !bytes.starts_with(HEADER) {
            return Err("IDENTITY_INVALID");
        }
        let seed = Zeroizing::new(
            unprotect_identity_key(&bytes[HEADER.len()..], &binding.digest())
                .map_err(|_| "KEY_UNPROTECTION_FAILED")?,
        );
        let seed_array: &[u8; 32] = seed.as_slice().try_into().map_err(|_| "IDENTITY_INVALID")?;
        Ok(DeviceIdentity {
            binding,
            key: SigningKey::from_bytes(seed_array),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::{Signature, VerifyingKey};

    fn binding(owner: &str) -> IdentityBinding {
        IdentityBinding::from_parts(
            "S-1-5-21-1",
            "tenant",
            owner,
            "identity",
            "device",
            "https://example.com",
            3,
        )
        .unwrap()
    }

    #[test]
    fn candidate_signature_binds_identity_nonce_and_generation() {
        let identity = DeviceIdentity {
            binding: binding("alice"),
            key: SigningKey::from_bytes(&[7; 32]),
        };
        let sig = identity.sign_at([9; 32], 4, 1_000, 31_000, 2_000).unwrap();
        let vector: serde_json::Value = serde_json::from_str(include_str!(
            "../../../fixtures/connection-proof-v1-binding-v2.json"
        ))
        .unwrap();
        assert_eq!(
            crate::protocol::hex_digest(&sig),
            vector["signatureHex"].as_str().unwrap()
        );
        let v2: serde_json::Value = serde_json::from_str(include_str!(
            "../../../fixtures/connection-proof-v2-binding-v2.json"
        ))
        .unwrap();
        let bound = identity
            .sign_bound_at([9; 32], [8; 32], 4, 1_000, 31_000, 2_000)
            .unwrap();
        assert_eq!(
            crate::protocol::hex_digest(&bound),
            v2["signatureHex"].as_str().unwrap()
        );
        assert!(identity
            .sign_bound_at([9; 32], [0; 32], 4, 1_000, 31_000, 2_000)
            .is_err());
        let mut message = b"aiagent-device-connect-proof-candidate-v1".to_vec();
        message.extend_from_slice(&identity.binding_digest());
        message.extend_from_slice(&identity.public_key());
        message.extend_from_slice(&[9; 32]);
        message.extend_from_slice(&4u64.to_be_bytes());
        message.extend_from_slice(&1_000u64.to_be_bytes());
        message.extend_from_slice(&31_000u64.to_be_bytes());
        let public = VerifyingKey::from_bytes(&identity.public_key()).unwrap();
        assert!(public
            .verify_strict(&message, &Signature::from_bytes(&sig))
            .is_ok());
        message[42] ^= 1;
        assert!(public
            .verify_strict(&message, &Signature::from_bytes(&sig))
            .is_err());
        assert_ne!(binding("alice").digest(), binding("bob").digest());
        let different_origin = IdentityBinding::from_parts(
            "S-1-5-21-1",
            "tenant",
            "alice",
            "identity",
            "device",
            "https://other.example",
            3,
        )
        .unwrap();
        let revoked_generation = IdentityBinding::from_parts(
            "S-1-5-21-1",
            "tenant",
            "alice",
            "identity",
            "device",
            "https://example.com",
            4,
        )
        .unwrap();
        assert_ne!(binding("alice").digest(), different_origin.digest());
        assert_ne!(binding("alice").digest(), revoked_generation.digest());
        assert!(identity.sign_at([0; 32], 4, 1_000, 31_000, 2_000).is_err());
        assert!(identity.sign_at([9; 32], 0, 1_000, 31_000, 2_000).is_err());
        assert!(identity.sign_at([9; 32], 4, 1_000, 61_001, 2_000).is_err());
        assert!(identity.sign_at([9; 32], 4, 1_000, 2_000, 2_000).is_err());
        assert!(IdentityBinding::from_parts(
            "sid",
            "t",
            "o",
            "i",
            "d",
            "https://u:p@example.com",
            1
        )
        .is_err());
        assert!(
            IdentityBinding::from_parts("sid", "t", "o", "i", "d", "http://example.com", 1)
                .is_err()
        );
    }

    #[test]
    fn pairing_proof_matches_shared_public_test_vector() {
        let vector: serde_json::Value =
            serde_json::from_str(include_str!("../../../fixtures/pairing-proof-v3.json")).unwrap();
        let identity = DeviceIdentity {
            binding: binding("alice"),
            key: SigningKey::from_bytes(&[7; 32]),
        };
        let signature = identity
            .sign_pairing_at([1; 16], [9; 32], 1_000, 61_000, 2_000)
            .unwrap();
        assert_eq!(
            crate::protocol::hex_digest(&identity.binding_digest()),
            vector["bindingDigestHex"].as_str().unwrap()
        );
        assert_eq!(
            crate::protocol::hex_digest(&identity.local_user_commitment()),
            vector["localCommitmentHex"].as_str().unwrap()
        );
        assert_eq!(
            crate::protocol::hex_digest(&identity.public_key()),
            vector["publicKeyHex"].as_str().unwrap()
        );
        assert_eq!(
            crate::protocol::hex_digest(&signature),
            vector["signatureHex"].as_str().unwrap()
        );
        assert!(identity
            .sign_pairing_at([0; 16], [9; 32], 1_000, 61_000, 2_000)
            .is_err());
        assert!(identity
            .sign_pairing_at([1; 16], [9; 32], 1_000, 121_001, 2_000)
            .is_err());
    }

    #[tokio::test]
    #[allow(clippy::result_large_err)] // tungstenite's required server callback error type
    async fn signing_requires_unclosed_socket_with_matching_verified_origin() {
        use futures_util::StreamExt;
        use rustls::{pki_types::PrivatePkcs8KeyDer, RootCertStore, ServerConfig};
        use std::sync::Arc;
        use tokio::net::TcpListener;
        use tokio_rustls::TlsAcceptor;
        let rcgen::CertifiedKey { cert, key_pair } =
            rcgen::generate_simple_self_signed(vec!["localhost".into()]).unwrap();
        let cert = cert.der().clone();
        let key = PrivatePkcs8KeyDer::from(key_pair.serialize_der());
        let config = {
            #[allow(deprecated)]
            let p = Arc::new(rustls::crypto::ring::default_provider());
            ServerConfig::builder_with_provider(p)
        }
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(vec![cert.clone()], key.into())
        .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let tls = TlsAcceptor::from(Arc::new(config))
                .accept(stream)
                .await
                .unwrap();
            let mut ws = tokio_tungstenite::accept_hdr_async(tls, |_request: &tokio_tungstenite::tungstenite::handshake::server::Request,
                mut response: tokio_tungstenite::tungstenite::handshake::server::Response| {
                    response.headers_mut().insert("Sec-WebSocket-Protocol", tokio_tungstenite::tungstenite::http::HeaderValue::from_static("aiagent-device.v1"));
                    Ok(response)
                }).await.unwrap();
            let _ = ws.next().await;
        });
        let mut roots = RootCertStore::empty();
        roots.add(cert).unwrap();
        let mut socket = aiagent_device_transport::ServerVerifiedSocket::connect_with_test_ca(
            &format!("wss://localhost:{port}/device"),
            roots,
        )
        .await
        .unwrap();
        let valid = DeviceIdentity {
            binding: IdentityBinding::from_parts(
                "sid",
                "tenant",
                "owner",
                "identity",
                "device",
                &format!("https://localhost:{port}"),
                0,
            )
            .unwrap(),
            key: SigningKey::from_bytes(&[7; 32]),
        };
        let wrong = DeviceIdentity {
            binding: binding("alice"),
            key: SigningKey::from_bytes(&[7; 32]),
        };
        let now = u64::try_from(
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_millis(),
        )
        .unwrap();
        assert!(valid
            .sign_bound_connection_challenge(&socket, [9; 32], [8; 32], 1, now, now + 30_000)
            .is_ok());
        assert_eq!(
            wrong.sign_bound_connection_challenge(&socket, [9; 32], [8; 32], 1, now, now + 30_000),
            Err("SERVER_ORIGIN_MISMATCH_OR_OFFLINE")
        );
        assert!(valid
            .sign_pairing_challenge(&socket, [1; 16], [9; 32], now, now + 30_000)
            .is_ok());
        assert_eq!(
            wrong.sign_pairing_challenge(&socket, [1; 16], [9; 32], now, now + 30_000),
            Err("SERVER_ORIGIN_MISMATCH_OR_OFFLINE")
        );
        socket.close().await;
        assert_eq!(
            valid.sign_pairing_challenge(&socket, [1; 16], [9; 32], now, now + 30_000),
            Err("SERVER_ORIGIN_MISMATCH_OR_OFFLINE")
        );
        server.await.unwrap();
    }

    #[cfg(not(windows))]
    #[test]
    fn no_plaintext_fallback_when_secure_store_missing() {
        assert!(matches!(
            IdentityStore::open(Path::new("/tmp")),
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        ));
        assert!(matches!(
            IdentityBinding::current_user("t", "o", "i", "d", "https://example.com", 1),
            Err("SECURE_IDENTITY_STORE_UNSUPPORTED")
        ));
    }

    #[cfg(windows)]
    #[test]
    fn dpapi_keys_are_distinct_scoped_and_not_replaceable() {
        use crate::security::{restrict_path_owner_only, verify_owner_only_acl};
        let dir = tempfile::tempdir().unwrap();
        restrict_path_owner_only(dir.path(), true).unwrap();
        let store = IdentityStore::open(dir.path()).unwrap();
        let alice = IdentityBinding::current_user("t", "alice", "i", "d", "https://example.com", 1)
            .unwrap();
        let bob =
            IdentityBinding::current_user("t", "bob", "i", "d", "https://example.com", 1).unwrap();
        let a = store.create(alice.clone()).unwrap();
        let b = store.create(bob.clone()).unwrap();
        assert_ne!(a.public_key(), b.public_key());
        assert_eq!(
            a.public_key(),
            store.load(alice.clone()).unwrap().public_key()
        );
        assert!(store.create(alice.clone()).is_err());
        let a_path = windows::checked_path(&store.root, &alice).unwrap();
        let b_path = windows::checked_path(&store.root, &bob).unwrap();
        assert!(verify_owner_only_acl(&a_path).unwrap());
        let mut encrypted = std::fs::read(&a_path).unwrap();
        let secret = zeroize::Zeroizing::new(a.key.to_bytes());
        assert!(!encrypted
            .windows(secret.len())
            .any(|window| window == secret.as_ref()));
        std::fs::copy(&a_path, b_path).unwrap();
        assert!(store.load(bob).is_err());
        let last = encrypted.last_mut().unwrap();
        *last ^= 1;
        std::fs::write(a_path, encrypted).unwrap();
        assert!(store.load(alice).is_err());
        assert!(matches!(
            IdentityStore::open(Path::new(r"\\server\share")),
            Err("INVALID_STORE_PATH")
        ));
    }

    #[cfg(windows)]
    #[test]
    fn concurrent_key_publication_has_one_winner() {
        use std::sync::{Arc, Barrier};
        let dir = tempfile::tempdir().unwrap();
        crate::security::restrict_path_owner_only(dir.path(), true).unwrap();
        let store = Arc::new(IdentityStore::open(dir.path()).unwrap());
        let binding =
            IdentityBinding::current_user("t", "alice", "i", "d", "https://example.com", 1)
                .unwrap();
        let barrier = Arc::new(Barrier::new(2));
        let handles: Vec<_> = (0..2)
            .map(|_| {
                let store = Arc::clone(&store);
                let barrier = Arc::clone(&barrier);
                let binding = binding.clone();
                std::thread::spawn(move || {
                    barrier.wait();
                    store.create(binding).map(|key| key.public_key())
                })
            })
            .collect();
        let results: Vec<_> = handles
            .into_iter()
            .map(|handle| handle.join().unwrap())
            .collect();
        assert_eq!(results.iter().filter(|result| result.is_ok()).count(), 1);
        let winner = *results
            .iter()
            .find_map(|result| result.as_ref().ok())
            .unwrap();
        assert_eq!(store.load(binding.clone()).unwrap().public_key(), winner);
        let published = windows::checked_path(&store.root, &binding).unwrap();
        let leftover = store.root.join(".pending-test-leftover");
        std::fs::hard_link(&published, &leftover).unwrap();
        assert!(store.load(binding.clone()).is_err());
        std::fs::remove_file(leftover).unwrap();
        assert_eq!(store.load(binding).unwrap().public_key(), winner);
    }

    #[cfg(windows)]
    #[test]
    fn acl_check_uses_open_file_after_path_rename() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("key");
        let moved = dir.path().join("moved");
        std::fs::write(&path, b"fixture").unwrap();
        crate::security::restrict_path_owner_only(&path, false).unwrap();
        let file = std::fs::File::open(&path).unwrap();
        std::fs::rename(&path, &moved).unwrap();
        assert!(!path.exists());
        assert!(crate::security::verify_file_owner_only_acl(&file).unwrap());
    }
}
