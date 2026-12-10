# PostgreSQL 15.20 Durability, Leasing & Recovery (X-P07, X-P08, X-P09)

- Verified against real PostgreSQL 15.20 with all 62 UP migrations (`APP_SCHEMA_VERSION=62`) and zero schema collisions with PR #168 (`0063`–`0065`) or PR #171 (`0066`).
- `PostgresXMonitorStore` persists subscriptions, cursors, 4-thread concurrent lease contention (1 winner / 3 losers), lease expiry takeover, and single-transaction `agent.tasks` + `agent.outbox_messages` + `agent.event_dispatch_receipts` (SHA-256 `idempotency_key`) dispatch.
- Wired into `EventWorkerSupervisor` (`_poll_x_monitors_for_tenant`) with stop generation fencing.
