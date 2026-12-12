# CAMP-K Schema & Release Train (`R0-04`)

## 1. Current `main` Schema Baseline (`93d55bbb`)

- **`APP_SCHEMA_VERSION`**: `70` (`backend/packages/core/src/aiagent_core/migrate.py:27`)
- **`APP_MIN_READER` / `APP_MIN_WRITER`**: `5` / `5` (`migrate.py:28-29`)
- **Contiguity Invariant**: `migrate.py:85-87` enforces `versions == list(range(1, len(out) + 1))` and raises `MigrationError("migration versions must be contiguous from 0001")` on any gap. **Never commit a skipped or pre-reserved migration number.**

### Migrations Merged Since `64cc9948` (`0066` -> `0070`)

| Version | Migration Name | Source PR | Summary |
|---|---|---|---|
| `0067` | `0067_r17_x_connector_sentinel_authority` | PR `#172` | Widens `connector_control_nonces.operation` (`x_connector_runtime`), adds Sentinel metadata-only RLS/grants, and `browser_session_provision_handoff` RPC. |
| `0068` | `0068_device_consents_workspace_read_native` | PR `#173` | Widens `agent.device_consents.capability_kind` check constraint to allow `workspace_read_native`. |
| `0069` | `0069_mmi_artifacts_audio_video_formats` | PR `#175` | Widens `agent.mmi_artifacts.detected_format` check constraint for isolated ASR audio/video formats (`wav`, `mp3`, `m4a`, `flac`, `ogg`, `webm`, `mp4`, `mkv`, `mov`). |
| `0070` | `0070_device_gateway_pairing_rls` | PR `#177` | Adds `wss_consumed_at` replay fence and tenant-scoped RLS/column-scoped grants on `agent.device_pairing_requests`. |

## 2. CAMP-K Two-Phase Release Train

### Phase K1 (`integration/production-foundation-k1`) — **0 DB Migrations**
- **Schema Version**: Stays at `APP_SCHEMA_VERSION = 70` (zero DDL changes, zero migration files added).
- **Scope**: 11 of 12 frozen findings across `K-WS1`..`K-WS6`:
  - `K-WS1`: `SPEC-GAP-0107` (P0 `AIAGENT_FAULT` production isolation)
  - `K-WS2`: `SPEC-GAP-0115` (unified `aiagent_core` Production Capability Gate framework, no blanket unlock), `SPEC-GAP-0108` (all fail-open `AIAGENT_PROFILE` defaults including `device_gates.py:418` + `watch_runner.py:369`), `SPEC-GAP-0109` (auth on 3 `/capabilities` endpoints)
  - `K-WS3`: `SPEC-GAP-0106` (`ResourceGovernor.admit()` pressure refresh + `HostResourceGovernor` cleanup)
  - `K-WS4`: `SPEC-GAP-0007`, `SPEC-GAP-0104` (OTel tracing, Prometheus `/metrics`, dead `ObservabilityCostTracer` cleanup)
  - `K-WS5`: `SPEC-GAP-0103` (fail-closed missing model pricing under micro-USD caps + explicit `cost_status`)
  - `K-WS6`: `SPEC-GAP-0110` (signed/encrypted backup bundles), `SPEC-GAP-0111` (compose/secrets/egress/runbook alignment), `SPEC-GAP-0112` (`OutboxRelay` terminal `RESTORE_STALE` retirement — implemented via `claim_batch()` exclusion or existing column semantics without DDL)
- **Merge Readiness**: Can merge to `main` independently of any concurrent DDL campaigns.

### Phase K2 (`integration/production-foundation-k2`) — **Candidate Migration `0071`**
- **Scope**: `K-WS7` / `SPEC-GAP-0105` (DSAR export jobs, durable multi-store erasure manifests, bounded legal holds, global retention GC state).
- **Schema Rule**:
  1. Author DDL as candidate `0071_camp_k_privacy_dsar_legal_hold.{up,down}.sql` against current `main` (`APP_SCHEMA_VERSION = 70 -> 71`).
  2. Before opening/merging the K2 PR, **rebase onto latest `main`**, confirm the highest existing migration number `N`, renumber K2's migration to `N + 1` (and set `APP_SCHEMA_VERSION = N + 1`) if another campaign merged first, and re-run real PostgreSQL `migrate up / check / down` + RLS least-privilege tests.
  3. Zero semantic table overlap with `0067..0070` or active client/connector/ASR tables.
