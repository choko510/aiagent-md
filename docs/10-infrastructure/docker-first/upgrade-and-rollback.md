# Upgrade & Rollback Guide (D5-E)

- **Policy**: Unattended automatic updates are **NEVER** enabled by default. Image rollback and DB schema rollback are strictly separated.

## 1. Safe Upgrade Procedure

1. **Pre-flight & Platform Check**:
   ```bash
   deploy/scripts/aiagent-ops platform-doctor --json
   deploy/scripts/aiagent-ops update --dsn-file deploy/compose/secrets/migrate_dsn --dry-run --json
   ```
2. **Mandatory Pre-Upgrade Backup** (PostgreSQL + Artifacts + Memory Tombstones):
   ```bash
   deploy/scripts/aiagent-ops backup --dsn-file deploy/compose/secrets/migrate_dsn --out-dir ./backups/pre-upgrade-$(date +%Y%m%d)
   ```
3. **Graceful Drain & Image Digest Pull**:
   ```bash
   deploy/scripts/aiagent-ops stop --project aiagent --drain-seconds 30
   TAG=<new-version-or-sha> docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.standard-4g.yaml pull
   ```
4. **Forward-Only Schema Migration & Start**:
   ```bash
   TAG=<new-version-or-sha> docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.standard-4g.yaml up -d
   deploy/scripts/aiagent-ops docker-attest --project aiagent --out deploy/compose/isolation.json
   curl -sf http://127.0.0.1:8080/readyz
   ```

## 2. Rollback & Forward-Only Migration Failure Recovery

- **Case A — Image-only upgrade (no schema version bump)**: Stop the stack, revert `TAG=<previous-digest>`, run `docker compose up -d`, and re-run `docker-attest`.
- **Case B — Forward-only DB migration already applied**: **DO NOT blindly downgrade the application image against a newer schema.** `aiagent_core.migrate.check_compatible()` fails closed to prevent silent data corruption. Instead:
  1. Stop all application services (`deploy/scripts/aiagent-ops stop`).
  2. Restore the pre-upgrade backup into a clean target database using `deploy/scripts/aiagent-ops restore --ack-isolated-target` (which bumps `RestoreIncarnationFence` so stale workers cannot duplicate side effects).
  3. Start the previous image `TAG=<previous-digest>` against the restored database and run `quarantine-restore` / `adopt-runs`.
