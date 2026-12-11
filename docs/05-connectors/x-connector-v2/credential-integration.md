# Durable Credential Broker & Browser Handoff Integration (X-P02, X-P08)

- `PostgresXCredentialBrokerAdapter` delegates credential persistence exclusively to `PostgresConnectorStore` (`agent.connector_credential_refs` `session_ref` + `agent.connector_connections`) with AES-256-GCM encryption, optimistic CAS rotation (`expected_version`), and atomic revocation.
- `resolve_x_vault_crypto()` fails closed (`BLOCKED_POLICY`) in `production` when `AIAGENT_CONNECTOR_KEYS` / `AIAGENT_CONNECTOR_KEY` is unset.
- `PostgresBrowserHandoffBridge` integrates directly with `agent.browser_sessions` and `agent.browser_session_takeover_start/end`, decrypts AEAD `browser-storage-v1` payloads, extracts X cookies, and wipes `storage_state_ciphertext` immediately.
