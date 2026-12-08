# Migration Guide: Legacy KVM 2-VM to Docker-first (D5-G)

**Safety Rule**: Do **NOT** delete or destroy the existing Legacy KVM VMs (`trusted-control-vm`, `untrusted-execution-vm`) until the Docker-first environment is verified end-to-end.

## Step-by-Step Cutover

1. **Drain & Stop Legacy KVM Services** (inside Trusted Control VM):
   ```bash
   deploy/scripts/aiagent-ops stop --project aiagent --drain-seconds 60
   ```
2. **Create Verified Backup & Record Schema Version**:
   ```bash
   deploy/scripts/aiagent-ops status --json > legacy-kvm-status.json
   deploy/scripts/aiagent-ops backup --dsn-file deploy/compose/secrets/migrate_dsn --out-dir ./kvm-migration-backup
   ```
   Copy `./kvm-migration-backup`, `deploy/compose/secrets/` (preserving `context_artifact_keys`, `browser_storage_keys`, `notification_secret_keys`, `memory_tombstone_hmac_key`), and the `memory_tombstones` log to the Docker host over encrypted transport (`scp`/`rsync` over SSH).
3. **Initialize Docker-first Host**:
   ```bash
   deploy/scripts/aiagent-ops platform-doctor --json
   sh deploy/scripts/install.sh --profile standard-4g --no-start
   ```
4. **Restore Database & Quarantine**:
   Start PostgreSQL only (`docker compose -f deploy/compose/compose.yaml up -d postgres`), then run:
   ```bash
   deploy/scripts/aiagent-ops restore --backup-dir ./kvm-migration-backup --target-dsn-file deploy/compose/secrets/migrate_dsn --ack-isolated-target
   deploy/scripts/aiagent-ops quarantine-restore --dsn-file deploy/compose/secrets/migrate_dsn
   ```
5. **Start Docker-first Stack & Verify Isolation**:
   ```bash
   docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.standard-4g.yaml up -d
   sudo nft -f deploy/nftables/docker-egress-host.nft
   deploy/scripts/aiagent-ops docker-attest --project aiagent --out deploy/compose/isolation.json
   ```
6. **Verify User Data, Memory, Automations & Pending Tasks**, then resume:
   ```bash
   curl -sf http://127.0.0.1:8080/readyz
   deploy/scripts/aiagent-ops adopt-runs --dsn-file deploy/compose/secrets/migrate_dsn
   ```
7. **Decommission Legacy KVM** only after 24–72 hours of healthy Docker-first operation.
