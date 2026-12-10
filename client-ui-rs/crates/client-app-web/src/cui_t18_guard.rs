//! CUI-T18 Isolation Guard for the Rust/WASM DOM Web Application.
//!
//! Enforces the R0 ADR and Wave 4 CUI-T18 security boundary:
//! - ONLY pre-built, static trusted application WASM assets are permitted.
//! - Runtime-generated guest WASM (arbitrary byte compilation/instantiation, `blob:`/`data:` WASM,
//!   or `wasm_guest_enabled` capability flags) is strictly rejected (fail-closed).
//! - Dynamic code evaluation (`eval`, `new Function`, string `setTimeout`/`setInterval`) and
//!   arbitrary script injection (`<script>`, `javascript:`, inline `on*=` handlers) are rejected.
//! - Strict CSP (`script-src 'self' 'wasm-unsafe-eval'; style-src 'self'`) forbids inline `style=`.

use client_core::Capabilities;
use client_transport::sha256_hex;
use serde::{Deserialize, Serialize};
use std::fmt;

/// Default maximum allowed line count for the minimal JS bootstrap glue (`web-shell/bootstrap.mjs`).
pub const MAX_BOOTSTRAP_GLUE_LINES: usize = 120;

/// Allowlisted static paths for the pre-built trusted application WASM module.
pub const DEFAULT_ALLOWED_STATIC_WASM_PATHS: &[&str] = &[
    "/app/pkg/client_app_web_bg.wasm",
    "./pkg/client_app_web_bg.wasm",
    "/rust-web/pkg/client_app_web_bg.wasm",
    "/rust-web/client_app_web.wasm",
    "/pkg/client_app_web_bg.wasm",
    "/assets/pkg/client_app_web_bg.wasm",
];

/// Source descriptor for a WASM load request audited by [`CuiT18Policy`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum WasmSourceKind {
    /// Pre-built static trusted application WASM served from a same-origin static path.
    StaticTrustedUrl { path: String },
    /// Untrusted runtime-generated WASM bytes (always rejected by CUI-T18).
    RuntimeGeneratedBytes { byte_len: usize },
    /// Untrusted `blob:` or `data:` URL WASM load (always rejected by CUI-T18).
    DynamicObjectUrl { url: String },
}

/// Structured CUI-T18 policy violation.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub enum CuiT18Violation {
    DynamicGuestWasmForbidden { reason: String },
    UntrustedWasmSource { source: String },
    WasmDigestMismatch { expected: String, actual: String },
    DynamicCodeEvaluationForbidden { pattern: String },
    ScriptInjectionDetected { pattern: String },
    InlineEventHandlerDetected { attribute: String },
    InlineStyleAttributeDetected,
    UntrustedPackageKind { kind: String },
    CapabilityEscalationAttempt { capability: String },
    BootstrapGlueBudgetExceeded { lines: usize, max_lines: usize },
}

impl fmt::Display for CuiT18Violation {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::DynamicGuestWasmForbidden { reason } => {
                write!(f, "CUI-T18 violation: dynamic guest WASM forbidden ({reason})")
            }
            Self::UntrustedWasmSource { source } => {
                write!(f, "CUI-T18 violation: untrusted WASM source '{source}'")
            }
            Self::WasmDigestMismatch { expected, actual } => {
                write!(
                    f,
                    "CUI-T18 violation: trusted WASM sha256 mismatch (expected {expected}, got {actual})"
                )
            }
            Self::DynamicCodeEvaluationForbidden { pattern } => {
                write!(
                    f,
                    "CUI-T18 violation: dynamic code evaluation pattern '{pattern}' is forbidden"
                )
            }
            Self::ScriptInjectionDetected { pattern } => {
                write!(
                    f,
                    "CUI-T18 violation: script injection pattern '{pattern}' detected"
                )
            }
            Self::InlineEventHandlerDetected { attribute } => {
                write!(
                    f,
                    "CUI-T18 violation: inline DOM event handler '{attribute}' is forbidden"
                )
            }
            Self::InlineStyleAttributeDetected => f.write_str(
                "CUI-T18/CSP violation: inline style attribute is forbidden under strict style-src 'self'",
            ),
            Self::UntrustedPackageKind { kind } => {
                write!(
                    f,
                    "CUI-T18 violation: untrusted customization package kind '{kind}' is forbidden"
                )
            }
            Self::CapabilityEscalationAttempt { capability } => {
                write!(
                    f,
                    "CUI-T18 violation: forbidden capability '{capability}' cannot be enabled"
                )
            }
            Self::BootstrapGlueBudgetExceeded { lines, max_lines } => {
                write!(
                    f,
                    "CUI-T18 violation: bootstrap JS glue has {lines} lines (max {max_lines})"
                )
            }
        }
    }
}

impl std::error::Error for CuiT18Violation {}

/// Audit status snapshot exposed for diagnostics.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CuiT18Status {
    pub static_trusted_app_wasm_only: bool,
    pub runtime_guest_wasm_allowed: bool,
    pub dynamic_eval_allowed: bool,
    pub allowed_static_paths: Vec<String>,
    pub digest_pinning_enabled: bool,
}

/// Fail-closed CUI-T18 isolation policy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CuiT18Policy {
    allowed_static_paths: Vec<String>,
    expected_wasm_sha256: Option<String>,
}

impl Default for CuiT18Policy {
    fn default() -> Self {
        Self {
            allowed_static_paths: DEFAULT_ALLOWED_STATIC_WASM_PATHS
                .iter()
                .map(|s| (*s).to_owned())
                .collect(),
            expected_wasm_sha256: None,
        }
    }
}

impl CuiT18Policy {
    /// Creates a policy pinned to a specific static WASM SHA-256 hex digest.
    #[must_use]
    pub fn with_expected_sha256(mut self, sha256_hex_digest: impl Into<String>) -> Self {
        self.expected_wasm_sha256 = Some(sha256_hex_digest.into().to_ascii_lowercase());
        self
    }

    /// Returns a serializable status summary confirming fail-closed CUI-T18 invariants.
    #[must_use]
    pub fn status(&self) -> CuiT18Status {
        CuiT18Status {
            static_trusted_app_wasm_only: true,
            runtime_guest_wasm_allowed: false,
            dynamic_eval_allowed: false,
            allowed_static_paths: self.allowed_static_paths.clone(),
            digest_pinning_enabled: self.expected_wasm_sha256.is_some(),
        }
    }

    /// Validates that a WASM load request targets ONLY a pre-built static trusted app WASM.
    pub fn verify_wasm_load(
        &self,
        source: &WasmSourceKind,
        actual_sha256: Option<&str>,
    ) -> Result<(), CuiT18Violation> {
        match source {
            WasmSourceKind::RuntimeGeneratedBytes { byte_len } => {
                Err(CuiT18Violation::DynamicGuestWasmForbidden {
                    reason: format!(
                        "runtime compilation/instantiation of {byte_len} guest WASM bytes is forbidden"
                    ),
                })
            }
            WasmSourceKind::DynamicObjectUrl { url } => {
                Err(CuiT18Violation::DynamicGuestWasmForbidden {
                    reason: format!("dynamic WASM URL '{url}' is forbidden"),
                })
            }
            WasmSourceKind::StaticTrustedUrl { path } => {
                let trimmed = path.trim();
                let lower = trimmed.to_ascii_lowercase();
                if lower.starts_with("data:")
                    || lower.starts_with("blob:")
                    || lower.starts_with("http://")
                    || lower.starts_with("https://")
                    || lower.starts_with("//")
                    || trimmed.contains("..")
                    || trimmed.contains('?')
                    || trimmed.contains('#')
                {
                    return Err(CuiT18Violation::UntrustedWasmSource {
                        source: trimmed.to_owned(),
                    });
                }
                if !self.allowed_static_paths.iter().any(|p| p == trimmed) {
                    return Err(CuiT18Violation::UntrustedWasmSource {
                        source: trimmed.to_owned(),
                    });
                }
                if let Some(ref expected) = self.expected_wasm_sha256 {
                    let actual = actual_sha256
                        .map(str::to_ascii_lowercase)
                        .unwrap_or_default();
                    if actual != *expected {
                        return Err(CuiT18Violation::WasmDigestMismatch {
                            expected: expected.clone(),
                            actual,
                        });
                    }
                }
                Ok(())
            }
        }
    }

    /// Always rejects any attempt to compile or instantiate arbitrary runtime guest WASM bytes.
    pub fn reject_runtime_guest_wasm_bytes(&self, bytes: &[u8]) -> Result<(), CuiT18Violation> {
        let digest = sha256_hex(bytes);
        Err(CuiT18Violation::DynamicGuestWasmForbidden {
            reason: format!(
                "refused dynamic guest WASM module ({} bytes, sha256={digest})",
                bytes.len()
            ),
        })
    }

    /// Verifies that server/session capabilities never enable untrusted guest WASM.
    pub fn verify_capabilities(&self, caps: &Capabilities) -> Result<(), CuiT18Violation> {
        if caps.wasm_guest_enabled {
            return Err(CuiT18Violation::CapabilityEscalationAttempt {
                capability: "wasm_guest_enabled".to_owned(),
            });
        }
        Ok(())
    }

    /// Verifies that a Studio package kind is strictly within Tier 0 / Tier 1 declarative kinds
    /// (supporting Platform 2.0 `client-theme`, `client-ui`, `ephemeral-reply`, and `manifest-v2`).
    pub fn verify_studio_package_kind(&self, kind: &str) -> Result<(), CuiT18Violation> {
        match kind.trim().to_ascii_lowercase().as_str() {
            "client-theme" | "client-ui" | "ephemeral-reply" | "manifest-v2" => Ok(()),
            other => Err(CuiT18Violation::UntrustedPackageKind {
                kind: other.to_owned(),
            }),
        }
    }

    /// Verifies a Platform 2.0 declarative manifest (`schemaVersion: 2`, `tier: 0 | 1`) under
    /// CUI-T18: strictly rejects Tier 2+ (Guest WASM), unknown schema versions, and any
    /// embedded script/eval/WASM payload while allowing validated declarative v2 manifests.
    pub fn verify_declarative_manifest_v2(
        &self,
        manifest: &client_transport::client_ui_model::ManifestV2,
    ) -> Result<(), CuiT18Violation> {
        if manifest.schema_version != client_transport::client_ui_model::SCHEMA_VERSION_V1
            && manifest.schema_version != client_transport::client_ui_model::SCHEMA_VERSION_V2
        {
            return Err(CuiT18Violation::UntrustedPackageKind {
                kind: format!("schemaVersion:{}", manifest.schema_version),
            });
        }
        if manifest.tier > 1 {
            return Err(CuiT18Violation::DynamicGuestWasmForbidden {
                reason: format!(
                    "tier {} extensions (Guest WASM / arbitrary code) are strictly forbidden",
                    manifest.tier
                ),
            });
        }
        for cap in &manifest.capabilities {
            let lower = cap.to_ascii_lowercase();
            if lower.contains("wasm") || lower.contains("invoke_tool") || lower.contains("eval") {
                return Err(CuiT18Violation::CapabilityEscalationAttempt {
                    capability: cap.clone(),
                });
            }
        }
        Ok(())
    }

    /// Audits JavaScript glue source to guarantee zero `eval`, `new Function`, dynamic WASM
    /// compilation, or arbitrary script injection, and enforces the line-count budget.
    pub fn audit_js_glue_source(
        &self,
        source: &str,
        max_lines: Option<usize>,
    ) -> Result<(), CuiT18Violation> {
        if let Some(limit) = max_lines {
            let line_count = source.lines().count();
            if line_count > limit {
                return Err(CuiT18Violation::BootstrapGlueBudgetExceeded {
                    lines: line_count,
                    max_lines: limit,
                });
            }
        }

        let lower = source.to_ascii_lowercase();
        let forbidden_patterns = [
            "eval(",
            "new function",
            "function(",
            "webassembly.compile(",
            "webassembly.instantiate(",
            "webassembly.module(",
            "document.write(",
            "javascript:",
            "vbscript:",
            "import(\"data:",
            "import('data:",
            "import(\"blob:",
            "import('blob:",
            "settimeout(\"",
            "settimeout('",
            "setinterval(\"",
            "setinterval('",
            "<script",
        ];

        for pattern in forbidden_patterns {
            if lower.contains(pattern) {
                return Err(CuiT18Violation::DynamicCodeEvaluationForbidden {
                    pattern: pattern.to_owned(),
                });
            }
        }
        Ok(())
    }

    /// Audits an HTML/DOM fragment to guarantee no `<script>`, active embedded elements,
    /// dangerous URI schemes, or inline `on*=` event handlers are injected.
    pub fn audit_dom_fragment(&self, html: &str) -> Result<(), CuiT18Violation> {
        let lower = html.to_ascii_lowercase();
        let forbidden_tokens = [
            "<script",
            "</script",
            "<iframe",
            "<object",
            "<embed",
            "javascript:",
            "vbscript:",
            "data:text/html",
            "data:application/javascript",
        ];
        for token in forbidden_tokens {
            if lower.contains(token) {
                return Err(CuiT18Violation::ScriptInjectionDetected {
                    pattern: token.to_owned(),
                });
            }
        }

        // Check for inline `on<event>=` attributes inside tags.
        let bytes = lower.as_bytes();
        let mut i = 0;
        while i + 3 < bytes.len() {
            if (bytes[i] == b' ' || bytes[i] == b'\t' || bytes[i] == b'\n' || bytes[i] == b'/')
                && bytes[i + 1] == b'o'
                && bytes[i + 2] == b'n'
                && bytes[i + 3].is_ascii_alphabetic()
            {
                let mut j = i + 3;
                while j < bytes.len() && bytes[j].is_ascii_alphabetic() {
                    j += 1;
                }
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == b'=' {
                    let attr = &lower[i + 1..j].trim();
                    return Err(CuiT18Violation::InlineEventHandlerDetected {
                        attribute: (*attr).to_owned(),
                    });
                }
            }
            i += 1;
        }

        Ok(())
    }

    /// Audits an HTML/DOM fragment under strict CSP (`script-src 'self' 'wasm-unsafe-eval'; style-src 'self'`),
    /// rejecting both script injection / inline handlers AND inline `style="..."` attributes.
    pub fn audit_strict_csp_html(&self, html: &str) -> Result<(), CuiT18Violation> {
        self.audit_dom_fragment(html)?;
        let lower = html.to_ascii_lowercase();
        let bytes = lower.as_bytes();
        let mut i = 0;
        while i + 6 < bytes.len() {
            if (bytes[i] == b' ' || bytes[i] == b'\t' || bytes[i] == b'\n')
                && &bytes[i + 1..i + 6] == b"style"
            {
                let mut j = i + 6;
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == b'=' {
                    return Err(CuiT18Violation::InlineStyleAttributeDetected);
                }
            }
            i += 1;
        }
        Ok(())
    }
}
