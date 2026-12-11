# R11-05 Capability, Consent & PostgreSQL Schema Parity Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Database Migration**:
  - Added forward-only migration `backend/migrations/0067_device_consents_workspace_read_native.{up,down}.sql` (existing migrations `0001`–`0066` untouched).
  - Expanded `agent.device_consents` capability CHECK constraint to all 11 canonical capabilities including `workspace_read_native`, and granted minimal column-level `GRANT UPDATE (updated_at) ON agent.device_consents TO aiagent_tool_gateway` required for `SELECT ... FOR SHARE`.
  - Bumped `APP_SCHEMA_VERSION = 67` in `backend/packages/core/src/aiagent_core/migrate.py`.
- **Rust Device Permissions**: Added `desktop_input` to `DevicePermissions` and synchronized with capability advertisement.
- **Verification**:
  - Real PostgreSQL 15 pytest suite (`test_r11_device_consents_pg.py`, `test_db_migrations.py`, `test_combined_surface.py`, `test_combined_pg.py`, `test_device_native_exec_integration.py`): **34 passed, 0 failed, 0 skipped**.
  - CI `linux-core` (`48729441126`) and `windows-device-e2e` (`48729441126`): **PASS**.
