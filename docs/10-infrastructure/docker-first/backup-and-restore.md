# Backup & Restore Guide (D5-F)

## 1. What Must Be Backed Up

| Asset | Storage Location | Backup Rule |
| --- | --- | --- |
| PostgreSQL (`aiagent` DB: tasks, runs, approvals, Mem0 vectors, automations, goals, settings) | Docker volume `pgdata` | `aiagent-ops backup` (`pg_dump` custom or logical format with SHA-256 manifest) |
| Memory Tombstones | External volume `aiagent-memory-tombstones` | **Backed up independently of PG PITR** — never roll tombstones backward to resurrect deleted memories |
| Artifacts & Workspace Metadata | Configured artifact dirs (`--artifact-dir`) | Included in manifest-verified `aiagent-ops backup` |
| Secrets & Encryption Keys (`context_artifact_keys`, `browser_storage_keys`, `memory_tombstone_hmac_key`) | `deploy/compose/secrets/` | Back up encrypted offline with `0400`/`0440` permissions; never commit or log in plaintext |

## 2. Backup Command

```bash
deploy/scripts/aiagent-ops backup \
  --dsn-file deploy/compose/secrets/migrate_dsn \
  --out-dir ./backups/aiagent-$(date +%Y%m%d-%H%M%S)
```

## 3. Quarantined Restore & Double-Execution Prevention

Restoring from a backup NEVER automatically resumes in-flight side effects:

```bash
# 1. Restore into an isolated target database (verifies manifest SHA-256)
deploy/scripts/aiagent-ops restore \
  --backup-dir ./backups/aiagent-<timestamp> \
  --target-dsn-file deploy/compose/secrets/migrate_dsn \
  --ack-isolated-target

# 2. Quarantine restored runs & bump RestoreIncarnationFence (blocks stale pre-restore workers & UNKNOWN effects)
deploy/scripts/aiagent-ops quarantine-restore --dsn-file deploy/compose/secrets/migrate_dsn

# 3. After operator review of UNKNOWN/pending effects, explicitly adopt safe runs
deploy/scripts/aiagent-ops adopt-runs --dsn-file deploy/compose/secrets/migrate_dsn
```
