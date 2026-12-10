# Architecture — X Connector 2.0 (Dual Provider Integration)

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Branch**: `integration/x-connector-v2`
- **Schema Compatibility**: `APP_SCHEMA_VERSION = 62` (zero new DB migrations; reuses `0035`, `0038`, `0042`, `0045` tables)

## 1. Layered Architecture

```
Agent Runtime / Deep Research / Event Ingestion / Scheduler / Rust-first UI API
                                    │
                                    ▼
              XProviderRouter + XProviderRegistry (R1)
      ┌─────────────────────────────┼─────────────────────────────┐
      │ Policy & RunFence Gate      │ Capability Circuit Breaker  │ Per-Tenant Rate Budget
      └─────────────────────────────┼─────────────────────────────┘
          │                         │                         │
          ▼                         ▼                         ▼
   TwiForkProvider (R2)     TwscrapeProvider (R3)     OfficialXApiV2Provider (R1)
   twifork==2.5.0           twscrape==0.21.1          Existing XResearchReadonlyAdapter
   (Standard + Gated Write) (Deep Research / Async)   (OAuth2 Backward Compat)
          │                         │                         │
          └────────────┬────────────┘                         │
                       ▼                                      ▼
        XAccountLifecycleManager (R4)              ForwardProxyConnectorTransport
     Human Browser Handoff -> Vault AES-256-GCM               │
     Provider-Scoped Leases + Single-Flight ct0               │
                       │                                      │
                       ▼                                      ▼
            SentinelHttpxTransport / Sentinel Egress Proxy (Zero Bypass)
```

## 2. Core Design Invariants

1. **Strict Adapter Isolation**: `twikit` (TwiFork) and `twscrape` types, exceptions, cookie jars, and cursors never escape `x_v2/twifork_adapter.py` and `x_v2/twscrape_adapter.py`. Agent Runtime, Deep Research, Event Ingestion, and UI consume only canonical `XPostObservation`, `XUserProfile`, `XTrendItem`, `XQueryResult`, `XConnectionStatus`, and `XProviderError`.
2. **Decimal String IDs**: All `post_id`, `author_user_id`, `conversation_id`, and `referenced_posts[*].post_id` are validated decimal strings (`^[1-9][0-9]{0,20}$`), preventing IEEE-754 53-bit truncation.
3. **No Fabricated Values**: Missing timestamps, text, or metrics remain `None` and are recorded in `missing_fields`.
4. **Fail-Closed Policy & No-Bypass Failover**:
   - Unofficial providers (`twifork`, `twscrape`) require `written_permission_attested=True`, `user_consent_attested=True`, and explicit scope (`read_scope_granted` or `write_scope_granted`).
   - `403`, `429`, `BLOCKED_POLICY`, `LOGIN_REQUIRED`, `NEEDS_REAUTH`, `AUTH_EXPIRED`, `CHALLENGE_OR_CAPTCHA`, `ACCOUNT_SUSPENDED`, `ACCOUNT_LOCKED`, `SENTINEL_DENIED`, `STALE_RUN_FENCE`, and ALL write operations **never** fail over to another provider.
5. **Sentinel Egress Enforcement**:
   - Every outbound request traverses `SentinelHttpxTransport` (enforcing HTTPS-only, strict X host allowlist, raw-IP block, Sentinel permit verification, redirect target re-validation, response byte cap, and secret-header stripping for `.twimg.com` CDNs).
   - `twscrape` runs with `TWS_TELEMETRY=0`, `DO_NOT_TRACK=1`, `_write_dump` neutralized, `debug=False`, and `InMemorySingleAccountPool` (zero SQLite disk writes, zero account rotation, zero cross-tenant sharing).
6. **Controlled Writes (R7)**:
   - Default disabled (`enable_write_capabilities=False`).
   - Requires Read/Write scope separation, explicit Preview, Approval hash binding (`sha256` of canonical write payload), Approval expiry, Idempotency key, Effect Ledger, Receipt, and `UNKNOWN` reconciliation without automatic resend.
7. **Autonomous Polling vs. Streaming (R6)**:
   - Explicit transports `x_twifork_poll` and `x_twscrape_poll` with stable numeric `author_user_id`, persisted `CursorState`, `(tenant, subscription_id, generation, provider, event_kind, post_id)` deduplication, RunFence checks, and gap recording.
   - `x_filtered_stream` is explicitly rejected with `UNSUPPORTED_TRANSPORT`.
