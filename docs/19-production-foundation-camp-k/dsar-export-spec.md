# DSAR Streaming Export Specification & Verification (`SPEC-GAP-0105`, R10)

- **Branch**: `integration/privacy-lifecycle-k2`
- **Commit**: `00a71063e6eefc77ee64a6b0a2c6608f312dcfc4`
- **Core Implementation**: `backend/packages/core/src/aiagent_core/privacy.py` (`PrivacyService.create_dsar_export`, `_scrub_secrets`, `_iter_cursor`)
- **HTTP Route**: `POST /v1/privacy/dsar/export` (`backend/packages/api/src/aiagent_api/privacy_routes.py:132-149`)
- **Live PG Verification**: `backend/tests/test_k2_privacy_lifecycle.py::test_dsar_export_streams_real_pg_records_scrubs_secrets_and_isolates_tenants` (**PASS**)

## 1. Endpoint & Scope Contract

- **Request**: `POST /v1/privacy/dsar/export` (requires authenticated `auth_scope`; unauthenticated calls return `401`).
  - Body (`_SubjectRequest`, optional): `subjectType` (`"user"` | `"workspace"` | `"tenant"`, default `"user"`), `subjectId` (UUID, defaults to authenticated caller's `user_id` / `workspace_id` / `tenant_id`).
  - `tenant_id` and `actor_id` are derived strictly from `auth_scope` (any client-supplied `tenantId` is ignored via `extra="ignore"`).
  - For `subjectType="tenant"`, `subjectId` must equal `scope.tenant_id` (`TENANT_SUBJECT_MISMATCH` -> `400`).
- **Response (`200 OK`)**:
  - `jobId`: UUIDv7 of the durable `agent.privacy_jobs` row (`kind='dsar_export'`, `status='completed'`).
  - `job`: serialized `agent.privacy_jobs` record.
  - `receipt`: durable receipt (`jobId`, `kind`, `tenantId`, `subjectType`, `subjectId`, `actorId`, `recordCounts`, `totalRecords`, `bundleSha256`, `exportedAt`).
  - `bundle`: export payload (`exportVersion: "1.0"`, `jobId`, `tenantId`, `subjectType`, `subjectId`, `generatedAt`, `recordCounts`, `records`).
  - `bundleSha256`: canonical JSON SHA-256 hex digest of `bundle`.

## 2. Exported Store Coverage & Streaming Architecture

All queries execute inside `self._db.tx(tenant=tid)` (which sets PostgreSQL session `aiagent.tenant_id` for RLS) and stream rows in bounded 200-row chunks via `_iter_cursor(..., fetch_size=200)`:

| Bundle Key | Source Table | RLS Context | Notes |
|---|---|---|---|
| `workspaces` | `agent.workspaces` | `aiagent.tenant_id` | Subject ownership metadata |
| `tasks` | `agent.tasks` | `aiagent.tenant_id` | Task lifecycle records |
| `task_goal_revisions` | `agent.task_goal_revisions` | `aiagent.tenant_id` | Linked to subject's `task_ids` |
| `runs` | `agent.runs` | `aiagent.tenant_id` | Execution runs & usage counters |
| `messages` | `agent.ui_messages` | `aiagent.tenant_id` + `aiagent.owner_user_id` | Scoped per resolved owner user |
| `notes` | `agent.ui_notes` | `aiagent.tenant_id` + `aiagent.owner_user_id` | Scoped per resolved owner user |
| `domain_events` | `agent.domain_events` | `aiagent.tenant_id` | Ordered by `delivery_offset ASC` |
| `web_extraction_artifacts` | `agent.web_extraction_artifacts` | `aiagent.tenant_id` | Metadata only; raw `content_bytes` omitted |
| `generated_artifacts` | `agent.generated_artifacts` | `aiagent.tenant_id` | Artifact metadata; binary blobs omitted |
| `mmi_artifacts` | `agent.mmi_artifacts` | `aiagent.tenant_id` | Upload metadata; binary blobs omitted |
| `memory_records` | `agent.memory_records` | `memory_tenant`, `memory_owner`, `memory_task` | Scoped per subject task |
| `audit_records` | `agent.audit_records` | `aiagent.tenant_id` | Redacted audit entries |
| `legal_holds` | `agent.privacy_legal_holds` | `aiagent.tenant_id` | Subject and tenant holds |
| `privacy_jobs` | `agent.privacy_jobs` | `aiagent.tenant_id` | Prior jobs; `confirm_token_sha256` never selected |

## 3. Secret Scrubbing Rules

Every exported record passes recursively through `_scrub_secrets()` (`privacy.py:351-438`):
- **Key-name redaction (18 substrings)**: `password`, `passwd`, `secret`, `token`, `api_key`, `apikey`, `access_key`, `private_key`, `authorization`, `cookie`, `credential`, `bearer`, `jwt`, `session_key`, `hmac`, `passphrase`, `csrf` -> replaced with `"[REDACTED]"`.
- **Pattern redaction (10 regexes)**: PEM private keys, `aiag_*` platform tokens, `sk-*` API keys, GitHub tokens (`ghp_/gho_/ghu_/ghs_/ghr_/github_pat_`), AWS `AKIA*` keys, JWTs (`eyJ...`), `Bearer <token>`, `postgres(ql)://user:PASS@`, and inline `key=value` / `key: value` secret assignments.
- **Binary values**: `bytes`/`bytearray`/`memoryview` always replaced with `"[REDACTED]"`.

## 4. Independent Review Notes

- **Verified PASS**: Live PG test confirms secret redaction (`sk-*`, `aiag_*`, `password=*`, `postgresql://` creds) and zero cross-tenant leakage between Tenant A and Tenant B.
- **Pending K2 Review Findings**:
  - `K2-REV-001` (P1): Rust `DsarExportResponse` DTO expects top-level `status`, `subjectType`, and `subjectId`, which are nested under `job` in the FastAPI response.
  - `K2-REV-002` (P1): `POST /v1/privacy/dsar/export` must restrict non-admin callers to self-service (`subjectType="user"` and `subjectId == scope.user_id`) and require admin/compliance role for other users, workspaces, or tenant-wide exports.
