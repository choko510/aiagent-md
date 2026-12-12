# R17-02: Privacy Shared Storage & Production Composition

**Status:** Implemented & Verified (Live PG15 + Compose Parity)  
**Branch:** `integration/privacy-lifecycle-k2`

## Objective

Eliminate container-local `/tmp` fallback for DSAR export artifacts and privacy blobs in production by introducing a single canonical shared storage resolver, mounting a persistent non-root shared named volume identically into both `api` and `runtime` (worker) containers, failing closed when production storage is unset or ephemeral, and automatically garbage-collecting expired DSAR export artifacts with strict path-traversal containment.

## Architecture & Implementation

### 1. Canonical Shared Storage Resolver & Expired DSAR Artifact GC
- **File:** `backend/packages/core/src/aiagent_core/privacy_storage.py`
- **`resolve_privacy_storage_root(env=None, *, profile=None, fallback_blob_root=None, strict=False) -> Path | None`**
  - Canonical environment precedence:
    1. `AIAGENT_PRIVACY_STORAGE_DIR`
    2. `AIAGENT_MULTIMODAL_BLOB_DIR`
    3. `AIAGENT_BLOB_DIR`
    4. `AIAGENT_PRIVACY_BLOB_ROOT` (legacy compatibility)
    5. `AIAGENT_MMI_BLOB_ROOT` (legacy compatibility)
    6. `fallback_blob_root`
  - **Production fail-closed invariant:** When `profile == "production"`, never falls back to `/tmp`, `/var/tmp`, `/dev/shm`, or `tempfile.gettempdir()`. Unset or ephemeral temp paths return `None` (or raise `PrivacyStorageUnconfiguredError` when `strict=True` / via `require_privacy_storage_root()`).
- **`gc_expired_privacy_exports(db, storage_root, *, now=None, max_jobs_per_tenant=200) -> dict[str, int]`**
  - Discovers tenant IDs from `<storage_root>/_privacy_exports/<tenant_id>` and `agent.tenants`, opening per-tenant `FORCE ROW LEVEL SECURITY` transactions (`db.tx(tenant=tid)`), compatible with least-privilege `aiagent_runtime`.
  - Queries expired `dsar_export` jobs (`artifact_expires_at <= now AND artifact_path IS NOT NULL`) with `FOR UPDATE SKIP LOCKED`.
  - Enforces strict path-traversal and symlink-escape containment inside `<storage_root>/_privacy_exports/<tenant_id>/`.
  - Safely unlinks expired files, clears `artifact_path`, and records `artifactGarbageCollectedAt` / `artifactGcRemovedFile` in `receipt_json` while keeping `status = 'completed'` and `artifact_expires_at` intact so subsequent downloads return HTTP `410 DSAR_ARTIFACT_EXPIRED`.
  - Never deletes active/unexpired artifacts.

### 2. API & Worker Wiring
- **`backend/packages/api/src/aiagent_api/app.py`**
  - `create_app()` resolves `privacy_storage_root = resolve_privacy_storage_root(profile=config.profile(), fallback_blob_root=multimodal_blob_root)` and passes it to `build_privacy_router(..., blob_root=privacy_storage_root)`.
  - Exposes `app.state.privacy_storage_root`.
  - When `profile == "production"` and `privacy_storage_root is None`, installs a fail-closed guard returning HTTP `503 PRIVACY_STORAGE_UNCONFIGURED` for `/v1/privacy/dsar*` and `/v1/privacy/erasure*` requests.
- **`backend/packages/runtime/src/aiagent_runtime/worker.py`**
  - `RuntimeWorker.__init__()` resolves `self._privacy_blob_root` via `resolve_privacy_storage_root()` (exposed as `worker.privacy_storage_root`), ensuring identical path resolution with `api`.
  - `RuntimeWorker.run_scheduled_privacy_maintenance()` fails closed with `PrivacyStorageUnconfiguredError` in `production` if unset or pointing to ephemeral temp space, executes `PrivacyService.run_scheduled_maintenance(...)`, and invokes `gc_expired_privacy_exports(self.db, effective_root, now=now)`, returning `expiredArtifactsDeleted` and `expiredJobsCollected` in the maintenance summary.

### 3. Production Compose & Container Image Wiring
- **`deploy/compose/compose.yaml`**
  - Declares top-level named volume `privacy_storage` (`${AIAGENT_PRIVACY_STORAGE_VOLUME:-aiagent-privacy-storage}`).
  - Mounts `privacy_storage:/var/lib/aiagent/privacy-storage` (`rw`) identically into BOTH `api` and `runtime` services (both running non-root `user: "10001:10001"` with `read_only: true`).
  - Configures identical environment variables on BOTH `api` and `runtime`:
    - `AIAGENT_PRIVACY_STORAGE_DIR: /var/lib/aiagent/privacy-storage`
    - `AIAGENT_BLOB_DIR: /var/lib/aiagent/privacy-storage`
- **`deploy/compose/compose.dev.yaml` & `deploy/compose/compose.kvm-legacy.yaml`**
  - Preserve `privacy_storage:/var/lib/aiagent/privacy-storage` parity across both `api` and `runtime`.
- **`deploy/docker/Dockerfile`**
  - Pre-creates `/var/lib/aiagent/privacy-storage` with `install -d -o 10001 -g 10001 -m 0750` so Docker named-volume initialization is writable by UID/GID `10001:10001`.
- **`backend/tools/docker_prod_e2e.py`**
  - Isolates `AIAGENT_PRIVACY_STORAGE_VOLUME` per E2E project (`{project}-privacy-storage`).
  - Step 16 queues an async DSAR export via API, triggers `runtime` worker maintenance into the shared volume, and verifies cross-container API download + SHA-256 + gzip JSONL header.
  - Step 19 (after Step 17 `docker compose stop` + Step 18 `docker compose up -d --wait`) re-downloads the byte-identical DSAR artifact, advances `artifact_expires_at` in PostgreSQL, triggers `runtime` expired-artifact GC, and verifies subsequent download returns HTTP `410`.

## Verification Results

1. **R17-02 Unit, Live PG15 Cross-Process E2E & Compose Parity Suite**
   - Command: `AIAGENT_TEST_PG_URL="postgresql://postgres@127.0.0.1:55432/aiagent_test" /tmp/aiagent-venv/bin/pytest -q backend/tests/test_r17_privacy_compose_e2e.py`
   - Result: **13 passed**
   - Covered:
     - Canonical precedence (`AIAGENT_PRIVACY_STORAGE_DIR` > `AIAGENT_MULTIMODAL_BLOB_DIR` > `AIAGENT_BLOB_DIR` > `fallback_blob_root`)
     - Production fail-closed rejection of unset, empty, `/tmp`, `/tmp/*`, `tempfile.gettempdir()`, `/var/tmp`, `/dev/shm`
     - Production fail-closed HTTP `503` on `create_app()` and `PrivacyStorageUnconfiguredError` on `RuntimeWorker`
     - Live PG15 least-privilege (`api` + `runtime` FORCE RLS) cross-process flow: API queue -> Worker write -> API download -> simulated API+Worker restart -> byte-identical re-download -> unexpired artifact protection -> expired GC unlink + idempotency + HTTP `410`
     - Path-traversal & symlink escape protection in `gc_expired_privacy_exports()`
     - Compose YAML (`compose.yaml`, `compose.dev.yaml`, `compose.kvm-legacy.yaml`) & `Dockerfile` parity
2. **Existing Harness Regression Check**
   - Command: `/tmp/aiagent-venv/bin/pytest -q backend/tests/test_docker_prod_e2e_harness.py`
   - Result: **14 passed**
3. **Lint & Format Checks**
   - `ruff check . ../deploy/kvm`: **All checks passed**
   - `ruff format --check` on all R17-02 owned files: **Passed**
