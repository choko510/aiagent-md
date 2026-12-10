# Approval & Effect Ledger Integration (X-P09)

- `PostgresXApprovalEffectBridge` and `PostgresXEffectLedger` integrate controlled X writes with `agent.tool_intents`, `agent.approval_records`, `agent.tool_attempts`, and `agent.side_effect_records`.
- Verified on PostgreSQL 15.20: forged approval rejection, 4-thread concurrent approval race (1 winner), `UNKNOWN` outcome persistence across restart, and `RECONCILED_SENT` -> `COMMITTED` reconciliation.
