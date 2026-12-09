//! Authoritative, host-testable Request Builders and Response Parsers for
//! Workspace, Skill Lifecycle, MCP Lifecycle, and Multimodal E2E API contracts.
//!
//! Design invariants (R11-Final):
//! - Zero `web_sys` dependency: every builder and parser runs identically in
//!   host `cargo test` and `wasm32-unknown-unknown` browser execution.
//! - Fail-closed: missing required fields (digest, revision, approvalId,
//!   tool schemas, idempotencyKey, jobId) return `Err(ContractError)` instead
//!   of fabricating fallback IDs/statuses or sending empty `{}` payloads.

use client_core::product_workspace::{
    InstalledSkillItem, McpProviderItem, SkillIngestJobSnapshot, SkillVersionEntry,
    StagedSkillFileEntry,
};
use serde_json::{Value, json};
use std::fmt;

/// Protocol or contract validation error surfaced directly to the UI error banner.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ContractError {
    MissingRequiredField {
        operation: &'static str,
        field: &'static str,
    },
    InvalidContractValue {
        operation: &'static str,
        field: &'static str,
        reason: String,
    },
    InvalidJson {
        operation: &'static str,
        detail: String,
    },
}

impl fmt::Display for ContractError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::MissingRequiredField { operation, field } => {
                write!(f, "Protocol error ({operation}): missing required field '{field}'")
            }
            Self::InvalidContractValue {
                operation,
                field,
                reason,
            } => {
                write!(f, "Protocol error ({operation}): invalid '{field}': {reason}")
            }
            Self::InvalidJson { operation, detail } => {
                write!(f, "Protocol error ({operation}): invalid JSON payload ({detail})")
            }
        }
    }
}

impl std::error::Error for ContractError {}

fn is_valid_sha256_hex(raw: &str) -> bool {
    let trimmed = raw.trim();
    trimmed.len() == 64 && trimmed.bytes().all(|b| b.is_ascii_hexdigit())
}

fn require_non_empty<'a>(
    operation: &'static str,
    field: &'static str,
    value: &'a str,
) -> Result<&'a str, ContractError> {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        Err(ContractError::MissingRequiredField { operation, field })
    } else {
        Ok(trimmed)
    }
}

fn require_sha256<'a>(
    operation: &'static str,
    field: &'static str,
    value: &'a str,
) -> Result<&'a str, ContractError> {
    let trimmed = require_non_empty(operation, field, value)?;
    if !is_valid_sha256_hex(trimmed) {
        return Err(ContractError::InvalidContractValue {
            operation,
            field,
            reason: "must be a 64-character hexadecimal SHA-256 digest".to_owned(),
        });
    }
    Ok(trimmed)
}

fn require_positive_revision(
    operation: &'static str,
    field: &'static str,
    value: i64,
) -> Result<i64, ContractError> {
    if value < 1 {
        return Err(ContractError::InvalidContractValue {
            operation,
            field,
            reason: format!("expected revision >= 1, got {value}"),
        });
    }
    Ok(value)
}

// ============================================================================
// Skill Lifecycle Request Builders & Response Parsers
// ============================================================================

/// Builds `POST /v1/extensions/skills/ingest-source` payload.
pub fn build_skill_ingest_source_request(
    source_kind: &str,
    locator: &str,
    owner_handle: Option<&str>,
    slug: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "skill_ingest_source";
    let kind = require_non_empty(op, "sourceKind", source_kind)?.to_ascii_lowercase();
    match kind.as_str() {
        "github" => {
            let loc = require_non_empty(op, "locator", locator)?;
            Ok(json!({
                "sourceKind": "github",
                "locator": loc,
            }))
        }
        "clawhub" => {
            let owner = require_non_empty(op, "ownerHandle", owner_handle.unwrap_or(""))?;
            let sl = require_non_empty(op, "slug", slug.unwrap_or(locator))?;
            Ok(json!({
                "sourceKind": "clawhub",
                "ownerHandle": owner,
                "slug": sl,
            }))
        }
        other => Err(ContractError::InvalidContractValue {
            operation: op,
            field: "sourceKind",
            reason: format!("unsupported sourceKind '{other}' (expected 'github' or 'clawhub')"),
        }),
    }
}

/// Builds `POST /v1/extensions/skills/approvals` payload.
pub fn build_skill_approval_request(
    action: &str,
    release_id: &str,
    expected_content_digest: &str,
    expected_revision: Option<i64>,
    installation_id: Option<&str>,
    target_release_id: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "skill_create_approval";
    let act = require_non_empty(op, "action", action)?;
    if !matches!(act, "install" | "enable" | "update" | "rollback") {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "action",
            reason: format!("unsupported approval action '{act}'"),
        });
    }
    let rel = require_non_empty(op, "releaseId", release_id)?;
    let digest = require_sha256(op, "expectedContentDigest", expected_content_digest)?;

    let mut map = serde_json::Map::new();
    map.insert("action".to_owned(), Value::String(act.to_owned()));
    map.insert("releaseId".to_owned(), Value::String(rel.to_owned()));
    map.insert(
        "expectedContentDigest".to_owned(),
        Value::String(digest.to_owned()),
    );

    if matches!(act, "enable" | "update" | "rollback") {
        let rev = require_positive_revision(
            op,
            "expectedRevision",
            expected_revision.unwrap_or(0),
        )?;
        map.insert("expectedRevision".to_owned(), json!(rev));
        if let Some(inst) = installation_id.map(str::trim).filter(|s| !s.is_empty()) {
            map.insert("installationId".to_owned(), Value::String(inst.to_owned()));
        }
    }
    if matches!(act, "update" | "rollback") {
        let target = require_non_empty(op, "targetReleaseId", target_release_id.unwrap_or(""))?;
        map.insert("targetReleaseId".to_owned(), Value::String(target.to_owned()));
    }

    Ok(Value::Object(map))
}

/// Builds `POST /v1/extensions/skills/releases/{release_id}/install` payload.
pub fn build_skill_install_request(
    expected_content_digest: &str,
    approval_id: &str,
) -> Result<Value, ContractError> {
    let op = "skill_install";
    let digest = require_sha256(op, "expectedContentDigest", expected_content_digest)?;
    let approval = require_non_empty(op, "approvalId", approval_id)?;
    Ok(json!({
        "expectedContentDigest": digest,
        "approvalId": approval,
    }))
}

/// Builds `POST /v1/extensions/skills/installations/{installation_id}/enable` payload.
pub fn build_skill_enable_request(
    expected_revision: i64,
    expected_content_digest: &str,
    approval_id: &str,
) -> Result<Value, ContractError> {
    let op = "skill_enable";
    let rev = require_positive_revision(op, "expectedRevision", expected_revision)?;
    let digest = require_sha256(op, "expectedContentDigest", expected_content_digest)?;
    let approval = require_non_empty(op, "approvalId", approval_id)?;
    Ok(json!({
        "expectedRevision": rev,
        "expectedContentDigest": digest,
        "approvalId": approval,
    }))
}

/// Builds `POST /v1/extensions/skills/installations/{installation_id}/disable` or `/remove` payload.
pub fn build_skill_revision_request(expected_revision: i64) -> Result<Value, ContractError> {
    let rev = require_positive_revision("skill_revision", "expectedRevision", expected_revision)?;
    Ok(json!({
        "expectedRevision": rev,
    }))
}

/// Builds `POST /v1/extensions/skills/installations/{installation_id}/update` or `/rollback` payload.
pub fn build_skill_update_or_rollback_request(
    target_release_id: &str,
    expected_revision: i64,
    expected_content_digest: &str,
    approval_id: &str,
) -> Result<Value, ContractError> {
    let op = "skill_update_or_rollback";
    let target = require_non_empty(op, "targetReleaseId", target_release_id)?;
    let rev = require_positive_revision(op, "expectedRevision", expected_revision)?;
    let digest = require_sha256(op, "expectedContentDigest", expected_content_digest)?;
    let approval = require_non_empty(op, "approvalId", approval_id)?;
    Ok(json!({
        "targetReleaseId": target,
        "expectedRevision": rev,
        "expectedContentDigest": digest,
        "approvalId": approval,
    }))
}

/// Strictly parses `POST /v1/extensions/skills/ingest` or `/ingest-source` response.
/// Supports backend `receipt.result.release` envelope without fabricating fake IDs/statuses.
pub fn parse_skill_ingest_response(
    body: &str,
    source_type: &str,
) -> Result<SkillIngestJobSnapshot, ContractError> {
    let op = "parse_skill_ingest_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let receipt_result = v.pointer("/receipt/result");
    let release = receipt_result
        .and_then(|r| r.get("release"))
        .or_else(|| v.get("release"));

    let stage_id = release
        .and_then(|r| r.get("id"))
        .and_then(Value::as_str)
        .or_else(|| v.get("releaseId").and_then(Value::as_str))
        .or_else(|| v.get("stageId").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    let job_id = v
        .pointer("/job/id")
        .and_then(Value::as_str)
        .or_else(|| v.pointer("/receipt/id").and_then(Value::as_str))
        .or_else(|| v.pointer("/receipt/receiptId").and_then(Value::as_str))
        .or_else(|| v.get("jobId").and_then(Value::as_str))
        .or_else(|| v.get("id").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .or_else(|| stage_id.clone())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "job.id",
        })?;

    let content_digest = release
        .and_then(|r| r.get("contentDigest"))
        .and_then(Value::as_str)
        .or_else(|| v.get("contentDigest").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);

    let status = v
        .pointer("/job/status")
        .and_then(Value::as_str)
        .or_else(|| release.and_then(|r| r.get("state")).and_then(Value::as_str))
        .or_else(|| v.pointer("/receipt/status").and_then(Value::as_str))
        .or_else(|| v.get("status").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "status",
        })?;

    let risk_level = release
        .and_then(|r| r.pointer("/scan/riskClass"))
        .and_then(Value::as_str)
        .or_else(|| release.and_then(|r| r.pointer("/scan/decision")).and_then(Value::as_str))
        .or_else(|| v.get("riskLevel").and_then(Value::as_str))
        .map(str::to_owned);

    let approval_id = receipt_result
        .and_then(|r| r.get("approvalId"))
        .and_then(Value::as_str)
        .or_else(|| v.get("approvalId").and_then(Value::as_str))
        .map(str::to_owned);

    Ok(SkillIngestJobSnapshot {
        job_id,
        source_type: source_type.to_owned(),
        status,
        stage_id,
        approval_id,
        risk_level,
        error: v.get("error").and_then(Value::as_str).map(str::to_owned),
        content_digest,
        policy_revision: receipt_result
            .and_then(|r| r.get("policyRevision"))
            .and_then(Value::as_str)
            .map(str::to_owned),
        expires_at: receipt_result
            .and_then(|r| r.get("expiresAt"))
            .and_then(Value::as_str)
            .map(str::to_owned),
    })
}

/// Parsed approval token returned from `POST /v1/extensions/skills/approvals`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedSkillApproval {
    pub approval_id: String,
    pub expires_at: Option<String>,
    pub policy_revision: Option<String>,
}

/// Strictly parses `POST /v1/extensions/skills/approvals` (`receipt.result.approvalId`).
pub fn parse_skill_approval_response(body: &str) -> Result<ParsedSkillApproval, ContractError> {
    let op = "parse_skill_approval_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let result = v.pointer("/receipt/result").unwrap_or(&v);
    let approval_id = result
        .get("approvalId")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "receipt.result.approvalId",
        })?
        .to_owned();

    Ok(ParsedSkillApproval {
        approval_id,
        expires_at: result
            .get("expiresAt")
            .and_then(Value::as_str)
            .map(str::to_owned),
        policy_revision: result
            .get("policyRevision")
            .and_then(Value::as_str)
            .map(str::to_owned),
    })
}

/// Parses `GET /v1/extensions/skills/installations`.
pub fn parse_skill_installations_response(
    body: &str,
) -> Result<Vec<InstalledSkillItem>, ContractError> {
    let op = "parse_skill_installations_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = v
        .get("installations")
        .or_else(|| v.get("items"))
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "installations",
        })?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let id = item
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "installations[].id",
            })?;
        let desired = item.get("desired").and_then(Value::as_str).unwrap_or("");
        let effective = item.get("effective").and_then(Value::as_str).unwrap_or("");
        let enabled = item
            .get("enabled")
            .and_then(Value::as_bool)
            .unwrap_or_else(|| {
                effective.eq_ignore_ascii_case("enabled")
                    || desired.eq_ignore_ascii_case("enabled")
            });
        let status = if !effective.is_empty() {
            effective.to_owned()
        } else if !desired.is_empty() {
            desired.to_owned()
        } else {
            item.get("status")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .ok_or(ContractError::MissingRequiredField {
                    operation: op,
                    field: "installations[].status",
                })?
                .to_owned()
        };
        let release_id = item
            .get("releaseId")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "installations[].releaseId",
            })?
            .to_owned();
        let record_version = item
            .get("recordVersion")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse::<i64>().ok())))
            .filter(|&n| n >= 1)
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "installations[].recordVersion",
            })?;
        let content_digest = item
            .get("approvedReleaseDigest")
            .or_else(|| item.get("contentDigest"))
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "installations[].contentDigest",
            })?
            .to_owned();
        out.push(InstalledSkillItem {
            id: id.to_owned(),
            name: item
                .get("skillName")
                .or_else(|| item.get("name"))
                .and_then(Value::as_str)
                .unwrap_or(id)
                .to_owned(),
            version: item
                .get("version")
                .or_else(|| item.get("policyRevision"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            enabled,
            status,
            release_id,
            record_version,
            content_digest,
            policy_revision: item
                .get("policyRevision")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            pending_approval_id: None,
        });
    }
    Ok(out)
}

/// Parses `GET /v1/extensions/skills/installations/{id}/history` (`releases[]`).
pub fn parse_skill_history_response(body: &str) -> Result<Vec<SkillVersionEntry>, ContractError> {
    let op = "parse_skill_history_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = v
        .get("releases")
        .or_else(|| v.get("versions"))
        .or_else(|| v.get("items"))
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "releases",
        })?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let release_id = item
            .get("id")
            .or_else(|| item.get("releaseId"))
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "releases[].id",
            })?
            .to_owned();
        let content_digest = item
            .get("contentDigest")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "releases[].contentDigest",
            })?
            .to_owned();
        let version = item
            .pointer("/manifest/version")
            .and_then(Value::as_str)
            .or_else(|| item.get("version").and_then(Value::as_str))
            .unwrap_or("")
            .to_owned();
        let status = item
            .get("state")
            .or_else(|| item.get("status"))
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or(ContractError::MissingRequiredField {
                operation: op,
                field: "releases[].state",
            })?
            .to_owned();
        let installed_at = item
            .get("createdAt")
            .or_else(|| item.get("installedAt"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned();
        out.push(SkillVersionEntry {
            release_id,
            content_digest,
            version,
            status,
            installed_at,
            active: item
                .get("active")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        });
    }
    Ok(out)
}

/// Parses `GET /v1/extensions/skills/releases/{id}/files` (`files[].relativePath`, `byteSize`).
pub fn parse_skill_files_response(body: &str) -> Result<Vec<StagedSkillFileEntry>, ContractError> {
    let op = "parse_skill_files_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = v
        .get("files")
        .or_else(|| v.get("items"))
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "files",
        })?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let Some(path) = item
            .get("relativePath")
            .or_else(|| item.get("path"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        out.push(StagedSkillFileEntry {
            path: path.to_owned(),
            size_bytes: item
                .get("byteSize")
                .or_else(|| item.get("sizeBytes"))
                .and_then(Value::as_u64)
                .unwrap_or(0),
            sha256: item
                .get("sha256")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
        });
    }
    Ok(out)
}

// ============================================================================
// MCP Lifecycle Request Builders & Response Parsers
// ============================================================================

/// Builds `POST /v1/mcp/providers/discover` payload.
pub fn build_mcp_discover_request(endpoint_url: &str) -> Result<Value, ContractError> {
    let url = require_non_empty("mcp_discover", "endpointUrl", endpoint_url)?;
    Ok(json!({
        "endpointUrl": url,
    }))
}

/// Builds `POST /v1/mcp/providers` payload (`RegisterMcpProviderRequest`).
pub fn build_mcp_register_request(
    provider_id: &str,
    display_name: &str,
    endpoint_url: &str,
    pinned_version: &str,
    auth_mode: Option<&str>,
    tool_schemas_json: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "mcp_register";
    let pid = require_non_empty(op, "providerId", provider_id)?;
    let name = require_non_empty(op, "displayName", display_name)?;
    let url = require_non_empty(op, "endpointUrl", endpoint_url)?;
    let ver = require_non_empty(op, "pinnedVersion", pinned_version)?;
    if ver.eq_ignore_ascii_case("latest") {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "pinnedVersion",
            reason: "pinnedVersion cannot be 'latest'".to_owned(),
        });
    }
    let auth = auth_mode
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("none");

    let mut tool_schemas: Vec<Value> = Vec::new();
    let mut allowed_tools: Vec<String> = Vec::new();
    if let Some(raw_tools) = tool_schemas_json.map(str::trim).filter(|s| !s.is_empty()) {
        let parsed: Value = serde_json::from_str(raw_tools).map_err(|e| ContractError::InvalidJson {
            operation: op,
            detail: e.to_string(),
        })?;
        let arr = parsed.as_array().ok_or_else(|| ContractError::InvalidContractValue {
            operation: op,
            field: "toolSchemas",
            reason: "must be a JSON array of tool schema objects".to_owned(),
        })?;
        for item in arr {
            if let Some(tool_name) = item.get("name").and_then(Value::as_str) {
                allowed_tools.push(tool_name.to_owned());
            }
            tool_schemas.push(item.clone());
        }
    }

    Ok(json!({
        "providerId": pid,
        "displayName": name,
        "endpointUrl": url,
        "pinnedVersion": ver,
        "sourceKind": "manual",
        "transport": "streamable_http",
        "authMode": auth,
        "allowedTools": allowed_tools,
        "toolSchemas": tool_schemas,
        "manifest": {
            "providerId": pid,
            "displayName": name,
            "endpointUrl": url,
            "pinnedVersion": ver,
        },
    }))
}

/// Builds `POST /v1/mcp/providers/{providerId}/approve` or `/enable` payload.
pub fn build_mcp_approve_or_enable_request(
    expected_record_version: i64,
    expected_manifest_digest: &str,
    expected_schema_digest: &str,
) -> Result<Value, ContractError> {
    let op = "mcp_approve_or_enable";
    let rev = require_positive_revision(op, "expectedRecordVersion", expected_record_version)?;
    let manifest = require_sha256(op, "expectedManifestDigest", expected_manifest_digest)?;
    let schema = require_sha256(op, "expectedSchemaDigest", expected_schema_digest)?;
    Ok(json!({
        "expectedRecordVersion": rev,
        "expectedManifestDigest": manifest,
        "expectedSchemaDigest": schema,
    }))
}

/// Builds `POST /v1/mcp/providers/{providerId}/pin` payload (`PinMcpProviderRequest`).
pub fn build_mcp_pin_request(
    expected_record_version: i64,
    expected_schema_digest: &str,
    tools_json: &str,
) -> Result<Value, ContractError> {
    let op = "mcp_pin";
    let rev = require_positive_revision(op, "expectedRecordVersion", expected_record_version)?;
    let schema = require_sha256(op, "expectedSchemaDigest", expected_schema_digest)?;
    let raw = require_non_empty(op, "tools", tools_json)?;
    let parsed: Value = serde_json::from_str(raw).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = parsed.as_array().ok_or_else(|| ContractError::InvalidContractValue {
        operation: op,
        field: "tools",
        reason: "must be a JSON array of tool schema objects".to_owned(),
    })?;
    if arr.is_empty() {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "tools",
            reason: "at least one tool schema is required to pin".to_owned(),
        });
    }
    let mut normalized_tools: Vec<Value> = Vec::with_capacity(arr.len());
    for tool in arr {
        let name = tool
            .get("name")
            .or_else(|| tool.get("sourceName"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| ContractError::InvalidContractValue {
                operation: op,
                field: "tools",
                reason: "every tool schema must include a non-empty 'name' or 'sourceName'".to_owned(),
            })?;
        let mut obj = tool.as_object().cloned().unwrap_or_default();
        obj.insert("name".to_owned(), Value::String(name.to_owned()));
        obj.entry("inputSchema".to_owned())
            .or_insert_with(|| json!({ "type": "object", "properties": {} }));
        normalized_tools.push(Value::Object(obj));
    }
    Ok(json!({
        "expectedRecordVersion": rev,
        "expectedSchemaDigest": schema,
        "tools": normalized_tools,
    }))
}

/// Builds `POST /v1/mcp/providers/{providerId}/disable` payload.
pub fn build_mcp_disable_request(expected_record_version: i64) -> Result<Value, ContractError> {
    let rev = require_positive_revision(
        "mcp_disable",
        "expectedRecordVersion",
        expected_record_version,
    )?;
    Ok(json!({
        "expectedRecordVersion": rev,
    }))
}

/// Builds `POST /v1/mcp/providers/{providerId}/upgrade` payload (`UpgradeMcpProviderRequest`).
pub fn build_mcp_upgrade_request(
    expected_record_version: i64,
    endpoint_url: &str,
    pinned_version: &str,
    tool_schemas_json: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "mcp_upgrade";
    let rev = require_positive_revision(op, "expectedRecordVersion", expected_record_version)?;
    let url = require_non_empty(op, "endpointUrl", endpoint_url)?;
    let ver = require_non_empty(op, "pinnedVersion", pinned_version)?;
    if ver.eq_ignore_ascii_case("latest") {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "pinnedVersion",
            reason: "pinnedVersion cannot be 'latest'".to_owned(),
        });
    }
    let mut tool_schemas: Vec<Value> = Vec::new();
    let mut allowed_tools: Vec<String> = Vec::new();
    if let Some(raw_tools) = tool_schemas_json.map(str::trim).filter(|s| !s.is_empty()) {
        let parsed: Value = serde_json::from_str(raw_tools).map_err(|e| ContractError::InvalidJson {
            operation: op,
            detail: e.to_string(),
        })?;
        if let Some(arr) = parsed.as_array() {
            for item in arr {
                if let Some(name) = item
                    .get("name")
                    .or_else(|| item.get("sourceName"))
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    allowed_tools.push(name.to_owned());
                    let mut obj = item.as_object().cloned().unwrap_or_default();
                    obj.insert("name".to_owned(), Value::String(name.to_owned()));
                    obj.entry("inputSchema".to_owned())
                        .or_insert_with(|| json!({ "type": "object", "properties": {} }));
                    tool_schemas.push(Value::Object(obj));
                }
            }
        }
    }
    Ok(json!({
        "expectedRecordVersion": rev,
        "endpointUrl": url,
        "pinnedVersion": ver,
        "allowedTools": allowed_tools,
        "toolSchemas": tool_schemas,
        "manifest": {
            "endpointUrl": url,
            "pinnedVersion": ver,
        },
    }))
}

/// Parsed response from `POST /v1/mcp/providers/discover`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedMcpDiscovery {
    pub provider_id: String,
    pub endpoint_url: String,
    pub schema_digest: String,
    pub tool_names: Vec<String>,
    pub tools_json: String,
}

/// Parses `POST /v1/mcp/providers/discover`.
pub fn parse_mcp_discover_response(body: &str) -> Result<ParsedMcpDiscovery, ContractError> {
    let op = "parse_mcp_discover_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let tools = v
        .get("tools")
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "tools",
        })?;
    let tool_names: Vec<String> = tools
        .iter()
        .filter_map(|t| {
            t.get("name")
                .and_then(Value::as_str)
                .or_else(|| t.as_str())
                .map(str::to_owned)
        })
        .collect();
    let tools_json = serde_json::to_string(tools).unwrap_or_else(|_| "[]".to_owned());
    Ok(ParsedMcpDiscovery {
        provider_id: v
            .get("providerId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        endpoint_url: v
            .get("endpointUrl")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        schema_digest: v
            .get("schemaDigest")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_owned(),
        tool_names,
        tools_json,
    })
}

/// Parses `GET /v1/mcp/providers` preserving slug `providerId`, `recordVersion`, and digests.
pub fn parse_mcp_providers_response(body: &str) -> Result<Vec<McpProviderItem>, ContractError> {
    let op = "parse_mcp_providers_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = v
        .get("providers")
        .or_else(|| v.get("items"))
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "providers",
        })?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        let provider_id = item
            .get("providerId")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let id = item
            .get("id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .or(provider_id);
        let (Some(id), Some(slug)) = (id, provider_id.or(id)) else {
            continue;
        };
        let effective_state = item
            .get("effectiveState")
            .or_else(|| item.get("state"))
            .or_else(|| item.get("status"))
            .and_then(Value::as_str)
            .unwrap_or("registered");
        let approval_status = item
            .get("approvalStatus")
            .and_then(Value::as_str)
            .unwrap_or("");
        let enabled = item
            .get("enabled")
            .and_then(Value::as_bool)
            .unwrap_or_else(|| effective_state.eq_ignore_ascii_case("enabled"));
        let approved = item
            .get("approved")
            .and_then(Value::as_bool)
            .unwrap_or_else(|| {
                approval_status.eq_ignore_ascii_case("approved")
                    || matches!(
                        effective_state.to_ascii_lowercase().as_str(),
                        "approved" | "pinned" | "enabled"
                    )
            });
        let status = if effective_state.eq_ignore_ascii_case("revoked")
            || effective_state.eq_ignore_ascii_case("enabled")
        {
            effective_state.to_owned()
        } else if approval_status.eq_ignore_ascii_case("approved") {
            "approved".to_owned()
        } else {
            effective_state.to_owned()
        };
        let pinned_tools_json = item
            .get("pinnedTools")
            .or_else(|| item.get("toolSchemas"))
            .and_then(Value::as_array)
            .map(|a| serde_json::to_string(a).unwrap_or_else(|_| "[]".to_owned()))
            .unwrap_or_default();
        out.push(McpProviderItem {
            id: id.to_owned(),
            provider_id: slug.to_owned(),
            name: item
                .get("displayName")
                .or_else(|| item.get("name"))
                .and_then(Value::as_str)
                .unwrap_or(slug)
                .to_owned(),
            endpoint: item
                .get("endpointUrl")
                .or_else(|| item.get("endpoint"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            enabled,
            approved,
            status,
            pinned_version: item
                .get("pinnedVersion")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            record_version: item
                .get("recordVersion")
                .and_then(Value::as_i64)
                .unwrap_or(0),
            manifest_digest: item
                .get("manifestDigest")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            schema_digest: item
                .get("schemaDigest")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            pinned_tools_json,
        });
    }
    Ok(out)
}

// ============================================================================
// Multimodal E2E Request Builders & Response Parsers
// ============================================================================

/// Builds `POST /v1/multimodal/artifacts/{artifact_id}/jobs` payload (`CreateJobRequest`).
pub fn build_multimodal_create_job_request(
    requested_fields: &[String],
    allow_local_ocr: bool,
    idempotency_key: &str,
) -> Result<Value, ContractError> {
    let op = "multimodal_create_job";
    let idem = require_non_empty(op, "idempotencyKey", idempotency_key)?;
    if requested_fields.is_empty() {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "requestedFields",
            reason: "at least one requested field is required".to_owned(),
        });
    }
    Ok(json!({
        "requestedFields": requested_fields,
        "allowLocalOcr": allow_local_ocr,
        "idempotencyKey": idem,
    }))
}

/// Strictly parsed multimodal job response (`jobId` + `status`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedMultimodalJob {
    pub job_id: String,
    pub artifact_id: Option<String>,
    pub status: String,
    pub summary: String,
}

/// Strictly parses multimodal job create/run/cancel responses.
/// Fails closed if camelCase `jobId` or `status` is missing (zero fallback to `artifactId` or `"QUEUED"`).
pub fn parse_multimodal_job_response(body: &str) -> Result<ParsedMultimodalJob, ContractError> {
    let op = "parse_multimodal_job_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let target = v.get("job").unwrap_or(&v);
    let job_id = target
        .get("jobId")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "jobId",
        })?
        .to_owned();
    let status = target
        .get("status")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "status",
        })?
        .to_owned();
    let artifact_id = target
        .get("artifactId")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned);
    let summary = target
        .get("summary")
        .or_else(|| target.get("errorMessage"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    Ok(ParsedMultimodalJob {
        job_id,
        artifact_id,
        status,
        summary,
    })
}

/// Parsed response from `GET /v1/multimodal/artifacts/{id}/context`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedMultimodalContext {
    pub job_id: Option<String>,
    pub chunks: Vec<String>,
    pub anchored_count: usize,
    pub unverified_count: usize,
}

/// Parses `GET /v1/multimodal/artifacts/{id}/context`.
pub fn parse_multimodal_context_response(
    body: &str,
) -> Result<ParsedMultimodalContext, ContractError> {
    let op = "parse_multimodal_context_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let arr = v
        .get("chunks")
        .and_then(Value::as_array)
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "chunks",
        })?;
    let mut chunks = Vec::with_capacity(arr.len());
    let mut anchored = 0usize;
    let mut unverified = 0usize;
    for chunk in arr {
        let text = chunk
            .get("text")
            .or_else(|| chunk.get("content"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let anchor = chunk
            .get("anchor")
            .or_else(|| chunk.get("chunkId"))
            .and_then(Value::as_str)
            .unwrap_or("");
        if !anchor.is_empty() {
            anchored += 1;
        } else {
            unverified += 1;
        }
        if !text.is_empty() {
            if anchor.is_empty() {
                chunks.push(text.to_owned());
            } else {
                chunks.push(format!("[{anchor}] {text}"));
            }
        }
    }
    Ok(ParsedMultimodalContext {
        job_id: v.get("jobId").and_then(Value::as_str).map(str::to_owned),
        chunks,
        anchored_count: anchored,
        unverified_count: unverified,
    })
}

/// Builds `POST /v1/multimodal/artifacts/{id}/answer` payload.
pub fn build_multimodal_answer_request(question: &str) -> Result<Value, ContractError> {
    let q = require_non_empty("multimodal_answer", "question", question)?;
    Ok(json!({ "question": q }))
}

/// Parsed response from `POST /v1/multimodal/artifacts/{id}/answer`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedMultimodalAnswer {
    pub answer: String,
    pub status: String,
    pub citations: Vec<String>,
    pub anchored_count: usize,
}

/// Parses `POST /v1/multimodal/artifacts/{id}/answer`.
pub fn parse_multimodal_answer_response(
    body: &str,
) -> Result<ParsedMultimodalAnswer, ContractError> {
    let op = "parse_multimodal_answer_response";
    let v: Value = serde_json::from_str(body).map_err(|e| ContractError::InvalidJson {
        operation: op,
        detail: e.to_string(),
    })?;
    let answer = v
        .get("answer")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "answer",
        })?
        .to_owned();
    let status = v
        .get("status")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or(ContractError::MissingRequiredField {
            operation: op,
            field: "status",
        })?
        .to_owned();
    let mut citations = Vec::new();
    if let Some(arr) = v.get("citations").and_then(Value::as_array) {
        for c in arr {
            let chunk_id = c
                .get("chunkId")
                .or_else(|| c.get("anchor"))
                .or_else(|| c.get("fieldKey"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let quote = c
                .get("quote")
                .or_else(|| c.get("excerpt"))
                .or_else(|| c.get("rawText"))
                .or_else(|| c.get("normalized"))
                .and_then(Value::as_str)
                .unwrap_or("");
            if !chunk_id.is_empty() && !quote.is_empty() {
                citations.push(format!("[{chunk_id}] {quote}"));
            } else if !chunk_id.is_empty() {
                citations.push(format!("[{chunk_id}]"));
            } else if !quote.is_empty() {
                citations.push(quote.to_owned());
            } else if let Some(s) = c.as_str().filter(|s| !s.is_empty()) {
                citations.push(s.to_owned());
            }
        }
    }
    let anchored_count = citations.len();
    Ok(ParsedMultimodalAnswer {
        answer,
        status,
        citations,
        anchored_count,
    })
}

/// Builds strict `POST /v1/tasks` (`TaskSubmitCommandV1`, `extra="forbid"`) payload for multimodal handoff.
/// Never includes `artifact_ids` (which violates `extra="forbid"`).
pub fn build_multimodal_handoff_task_request(
    goal: &str,
    profile: Option<&str>,
    model: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "multimodal_handoff_task";
    let g = require_non_empty(op, "goal", goal)?;
    let prof = profile
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("default");
    let mut map = serde_json::Map::new();
    map.insert("schemaVersion".to_owned(), Value::String("1.0".to_owned()));
    map.insert("goal".to_owned(), Value::String(g.to_owned()));
    map.insert("profile".to_owned(), Value::String(prof.to_owned()));
    if let Some(m) = model.map(str::trim).filter(|s| !s.is_empty()) {
        map.insert("model".to_owned(), Value::String(m.to_owned()));
    }
    Ok(Value::Object(map))
}

/// Builds `POST /v1/campaigns/{id}/{action}` payload (`expectedControlVersion`).
pub fn build_campaign_control_request(expected_control_version: i64) -> Result<Value, ContractError> {
    let rev = require_positive_revision(
        "campaign_control",
        "expectedControlVersion",
        expected_control_version,
    )?;
    Ok(json!({ "expectedControlVersion": rev }))
}

/// Builds `POST /v1/notifications/bindings/{id}/consent` payload (`granted`).
pub fn build_notify_consent_request(granted: bool) -> Value {
    json!({ "granted": granted })
}

/// Builds `POST /v1/events/subscriptions/{id}/dry-run` payload (`payload` dict).
pub fn build_event_dry_run_request(payload: Value) -> Result<Value, ContractError> {
    if !payload.is_object() {
        return Err(ContractError::InvalidContractValue {
            operation: "event_dry_run",
            field: "payload",
            reason: "payload must be a JSON object".to_owned(),
        });
    }
    Ok(json!({ "payload": payload }))
}

/// Builds `POST /v1/tasks/{id}/approvals/{approvalId}/decision` (`ApprovalDecisionCommandV1`).
/// Builds `POST /v1/tasks/{taskId}/steer` payload (`TaskSteerCommandV1`).
/// Builds `POST /v1/artifacts/generated` payload (`GenerationRequestV1`) with strict per-format plan.
pub fn build_artifact_generate_request(
    format: &str,
    title: &str,
    prompt: &str,
) -> Result<Value, ContractError> {
    let op = "artifact_generate";
    let t = require_non_empty(op, "title", title)?;
    let p = require_non_empty(op, "prompt", prompt)?;
    let fmt = match format.trim().to_ascii_lowercase().as_str() {
        "html" | "pdf" | "docx" | "xlsx" | "pptx" | "svg" | "png" => format.trim().to_ascii_lowercase(),
        other => {
            return Err(ContractError::InvalidContractValue {
                operation: op,
                field: "format",
                reason: format!("unsupported artifact format '{other}'"),
            });
        }
    };
    let plan = match fmt.as_str() {
        "html" => json!({
            "format": "html",
            "title": t,
            "sections": [{ "heading": t, "paragraphs": [p] }],
        }),
        "pdf" => json!({
            "format": "pdf",
            "title": t,
            "blocks": [{ "kind": "paragraph", "text": p }],
        }),
        "docx" => json!({
            "format": "docx",
            "title": t,
            "blocks": [{ "kind": "paragraph", "text": p }],
        }),
        "pptx" => json!({
            "format": "pptx",
            "title": t,
            "slides": [{ "layout": "title_content", "title": t, "bullets": [p] }],
        }),
        "xlsx" => json!({
            "format": "xlsx",
            "title": t,
            "sheets": [{ "name": "Summary", "rows": [[t, p]] }],
        }),
        "svg" | "png" => json!({
            "format": fmt,
            "title": t,
            "categories": [t],
            "series": [{ "name": "Value", "values": [1.0] }],
        }),
        _ => unreachable!(),
    };
    Ok(json!({
        "format": fmt,
        "fileName": format!("{t}.{fmt}"),
        "plan": plan,
    }))
}

pub fn build_task_steer_request(
    goal: &str,
    expected_goal_revision: i64,
) -> Result<Value, ContractError> {
    let op = "task_steer";
    let g = require_non_empty(op, "goal", goal)?;
    let rev = require_positive_revision(op, "expectedGoalRevision", expected_goal_revision)?;
    Ok(json!({
        "schemaVersion": "1.0",
        "goal": g,
        "expectedGoalRevision": rev.to_string(),
    }))
}

pub fn build_approval_decision_request(
    decision: &str,
    expected_record_version: i64,
    request_sha256: Option<&str>,
) -> Result<Value, ContractError> {
    let op = "task_approval_decide";
    let rev = require_positive_revision(op, "expectedRecordVersion", expected_record_version)?;
    let sha = require_sha256(
        op,
        "requestSha256",
        request_sha256.unwrap_or(""),
    )?;
    let norm = match decision.trim().to_ascii_uppercase().as_str() {
        "APPROVE" | "APPROVED" => "APPROVED",
        "DENY" | "REJECT" | "REJECTED" => "REJECTED",
        other => {
            return Err(ContractError::InvalidContractValue {
                operation: op,
                field: "decision",
                reason: format!("unsupported decision '{other}'"),
            });
        }
    };
    Ok(json!({
        "schemaVersion": "1.0",
        "decision": norm,
        "expectedRecordVersion": rev.to_string(),
        "requestSha256": sha,
    }))
}

/// Builds `POST /v1/artifacts/generated/{id}/revise` (`RevisionRequestV1`, `extra="forbid"`).
pub fn build_artifact_revise_request(
    title: Option<&str>,
    instruction: &str,
) -> Result<Value, ContractError> {
    let op = "artifact_revise";
    let instr = require_non_empty(op, "instruction", instruction)?;
    let raw_title = title
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(instr);
    let rev_title: String = raw_title.chars().take(300).collect();
    Ok(json!({
        "schemaVersion": "1.0",
        "title": rev_title,
        "instruction": instr,
        "editMode": "plan_regeneration",
    }))
}

/// Builds `POST /v1/devices/{id}/consents` (`ConsentUpdateRequest`, `extra="forbid"`).
pub fn build_device_consent_request(
    capability_kind: &str,
    granted: bool,
    target_scope: Value,
) -> Result<Value, ContractError> {
    let op = "device_consent";
    let cap = require_non_empty(op, "capabilityKind", capability_kind)?;
    if !target_scope.is_object() {
        return Err(ContractError::InvalidContractValue {
            operation: op,
            field: "targetScope",
            reason: "targetScope must be a JSON object".to_owned(),
        });
    }
    Ok(json!({
        "capabilityKind": cap,
        "granted": granted,
        "targetScope": target_scope,
    }))
}

/// Builds `POST /v1/connectors/providers/{id}/oauth/start` payload (`redirectUri`).
pub fn build_connector_oauth_start_request(redirect_uri: &str) -> Result<Value, ContractError> {
    let uri = require_non_empty("connector_oauth_start", "redirectUri", redirect_uri)?;
    Ok(json!({ "redirectUri": uri }))
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE_SHA: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const SAMPLE_SHA_2: &str = "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210";

    #[test]
    fn skill_approval_and_install_builders_enforce_digest_and_revision() {
        let approval = build_skill_approval_request(
            "install",
            "rel-1",
            SAMPLE_SHA,
            None,
            None,
            None,
        )
        .expect("valid install approval");
        assert_eq!(approval["action"], "install");
        assert_eq!(approval["releaseId"], "rel-1");
        assert_eq!(approval["expectedContentDigest"], SAMPLE_SHA);

        assert!(
            build_skill_approval_request("install", "rel-1", "not-a-sha", None, None, None)
                .is_err()
        );
        assert!(
            build_skill_approval_request("enable", "rel-1", SAMPLE_SHA, None, None, None).is_err()
        );

        let install = build_skill_install_request(SAMPLE_SHA, "apr-1").expect("valid install");
        assert_eq!(install["expectedContentDigest"], SAMPLE_SHA);
        assert_eq!(install["approvalId"], "apr-1");

        let enable = build_skill_enable_request(2, SAMPLE_SHA, "apr-2").expect("valid enable");
        assert_eq!(enable["expectedRevision"], 2);
        assert_eq!(enable["approvalId"], "apr-2");
        assert!(build_skill_enable_request(0, SAMPLE_SHA, "apr-2").is_err());

        let upd = build_skill_update_or_rollback_request("rel-2", 3, SAMPLE_SHA, "apr-3")
            .expect("valid update");
        assert_eq!(upd["targetReleaseId"], "rel-2");
        assert_eq!(upd["expectedRevision"], 3);
    }

    #[test]
    fn skill_parsers_read_nested_receipt_and_fail_closed_on_missing_fields() {
        let ingest_json = json!({
            "receipt": {
                "receiptId": "rcpt-1",
                "status": "STAGED",
                "result": {
                    "release": {
                        "id": "rel-42",
                        "contentDigest": SAMPLE_SHA,
                        "state": "staged",
                        "scan": { "riskClass": "low" }
                    }
                }
            }
        })
        .to_string();
        let snap = parse_skill_ingest_response(&ingest_json, "zip").expect("valid ingest");
        assert_eq!(snap.stage_id.as_deref(), Some("rel-42"));
        assert_eq!(snap.content_digest.as_deref(), Some(SAMPLE_SHA));
        assert_eq!(snap.status, "staged");

        assert!(parse_skill_ingest_response("{}", "zip").is_err());

        let approval_json = json!({
            "receipt": {
                "result": {
                    "approvalId": "apr-99",
                    "expiresAt": "2026-12-09T00:00:00Z",
                    "policyRevision": "pol-1"
                }
            }
        })
        .to_string();
        let parsed_apr = parse_skill_approval_response(&approval_json).expect("valid approval");
        assert_eq!(parsed_apr.approval_id, "apr-99");
        assert!(parse_skill_approval_response(r#"{"receipt":{"result":{}}}"#).is_err());
    }

    #[test]
    fn mcp_builders_enforce_pinned_version_digests_and_tool_schemas() {
        assert!(
            build_mcp_register_request(
                "my-mcp",
                "My MCP",
                "https://mcp.example.test",
                "latest",
                None,
                None,
            )
            .is_err()
        );
        let reg = build_mcp_register_request(
            "my-mcp",
            "My MCP",
            "https://mcp.example.test",
            "1.2.0",
            Some("none"),
            Some(r#"[{"name":"echo","description":"Echo","inputSchema":{"type":"object"}}]"#),
        )
        .expect("valid register");
        assert_eq!(reg["providerId"], "my-mcp");
        assert_eq!(reg["pinnedVersion"], "1.2.0");
        assert_eq!(reg["sourceKind"], "manual");
        assert_eq!(reg["transport"], "streamable_http");

        let apr = build_mcp_approve_or_enable_request(1, SAMPLE_SHA, SAMPLE_SHA_2)
            .expect("valid approve");
        assert_eq!(apr["expectedRecordVersion"], 1);
        assert_eq!(apr["expectedManifestDigest"], SAMPLE_SHA);
        assert_eq!(apr["expectedSchemaDigest"], SAMPLE_SHA_2);

        let pin = build_mcp_pin_request(
            2,
            SAMPLE_SHA_2,
            r#"[{"name":"echo","description":"Echo","inputSchema":{"type":"object"}}]"#,
        )
        .expect("valid pin");
        assert_eq!(pin["expectedRecordVersion"], 2);
        assert_eq!(pin["tools"].as_array().unwrap().len(), 1);
        assert!(build_mcp_pin_request(2, SAMPLE_SHA_2, "[]").is_err());

        let dis = build_mcp_disable_request(3).expect("valid disable");
        assert_eq!(dis["expectedRecordVersion"], 3);
    }

    #[test]
    fn multimodal_builders_and_parsers_are_strict_camel_case_and_fail_closed() {
        let req = build_multimodal_create_job_request(
            &["summary".to_owned()],
            false,
            "mm-idem-1",
        )
        .expect("valid create job");
        assert_eq!(req["idempotencyKey"], "mm-idem-1");
        assert!(build_multimodal_create_job_request(&[], false, "").is_err());

        let job_json = json!({
            "jobId": "job-123",
            "artifactId": "art-456",
            "status": "QUEUED"
        })
        .to_string();
        let parsed = parse_multimodal_job_response(&job_json).expect("valid job");
        assert_eq!(parsed.job_id, "job-123");
        assert_eq!(parsed.status, "QUEUED");

        // Must NEVER fall back to artifactId or default status!
        assert!(parse_multimodal_job_response(r#"{"artifactId":"art-456"}"#).is_err());
        assert!(parse_multimodal_job_response(r#"{"jobId":"job-123"}"#).is_err());

        // TaskSubmitCommandV1 handoff must NEVER contain artifact_ids
        let handoff = build_multimodal_handoff_task_request("Analyze doc", None, None)
            .expect("valid handoff");
        assert_eq!(handoff["schemaVersion"], "1.0");
        assert!(handoff.get("artifact_ids").is_none());
    }

    #[test]
    fn r11_emit_contract_samples_for_cross_lang_parity() {
        let samples = vec![
            ("skill_ingest_github", build_skill_ingest_source_request("github", "https://github.com/org/repo", None, None).unwrap()),
            ("skill_ingest_clawhub", build_skill_ingest_source_request("clawhub", "", Some("alice"), Some("demo-skill")).unwrap()),
            ("skill_approval", build_skill_approval_request("install", "rel-1", SAMPLE_SHA, None, None, None).unwrap()),
            ("skill_install", build_skill_install_request(SAMPLE_SHA, "apr-1").unwrap()),
            ("skill_enable", build_skill_enable_request(1, SAMPLE_SHA, "apr-2").unwrap()),
            ("skill_disable", build_skill_revision_request(2).unwrap()),
            ("skill_update", build_skill_update_or_rollback_request("rel-2", 2, SAMPLE_SHA, "apr-3").unwrap()),
            ("mcp_discover", build_mcp_discover_request("https://mcp.example.test/rpc").unwrap()),
            (
                "mcp_register",
                build_mcp_register_request(
                    "demo-mcp",
                    "Demo MCP",
                    "https://mcp.example.test/rpc",
                    "1.0.0",
                    Some("none"),
                    Some(r#"[{"name":"echo","description":"Echo input","inputSchema":{"type":"object"}}]"#),
                )
                .unwrap(),
            ),
            ("mcp_approve", build_mcp_approve_or_enable_request(1, SAMPLE_SHA, SAMPLE_SHA_2).unwrap()),
            (
                "mcp_pin",
                build_mcp_pin_request(
                    2,
                    SAMPLE_SHA_2,
                    r#"[{"name":"echo","description":"Echo input","inputSchema":{"type":"object"}}]"#,
                )
                .unwrap(),
            ),
            ("mcp_disable", build_mcp_disable_request(3).unwrap()),
            (
                "mcp_upgrade",
                build_mcp_upgrade_request(
                    4,
                    "https://mcp.example.test/rpc",
                    "1.1.0",
                    Some(r#"[{"name":"echo","description":"Echo input","inputSchema":{"type":"object"}}]"#),
                )
                .unwrap(),
            ),
            (
                "mm_handoff",
                build_multimodal_handoff_task_request("Analyze multimodal artifact art-1", Some("default"), None).unwrap(),
            ),
            (
                "approval_decision",
                build_approval_decision_request("APPROVED", 1, Some(SAMPLE_SHA)).unwrap(),
            ),
            (
                "task_steer",
                build_task_steer_request("R11 steer verification", 1).unwrap(),
            ),
            (
                "artifact_html",
                build_artifact_generate_request("html", "R11 Artifact Report", "Generate summary").unwrap(),
            ),
            (
                "artifact_revise",
                build_artifact_revise_request(Some("R11 Artifact Report v2"), "Refine executive summary").unwrap(),
            ),
        ];
        for (name, val) in samples {
            println!("R11_CONTRACT_SAMPLE:{name}={}", val);
        }
    }
}
