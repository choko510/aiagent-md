# R11-04 Account Identity, Origin Binding & Isolation Verification

- **Verified Code HEAD**: `d7c8fb7c93ad24ade8edbe2b8e6579a3428c8e8b`
- **Identity Contract**:
  - Desktop UI passes authoritative `payload.user_id` (never `auth_label` or `"default"` sentinel; `resolved_ipc_account_scope()` normalizes unset/`"default"` to `""`).
  - Device Service binds `IpcIdentityBinding` on handshake and uses kernel token SID (`aiagent_device_core::security::current_user_sid()`, no `USERNAME` env var).
  - Origin matching (`origins_match_server_and_gateway`) enforces canonical `https://` <-> `wss://` correspondence and rejects scheme downgrades.
  - Unauthenticated UI fails closed whenever the Agent holds a registered identity.
  - `purge_on_logout()` tears down the worker and clears all cached agent state; account switches dispatch `SwitchAccountScope`.
  - `StartPairing` returns structured `verification_code` in `CommandAck::PairingStarted` and propagates `persist_control()?` fail-closed.
- **Verification**: `r11_04_identity_binding_and_handshake_scope_verification`, `r11_resolved_ipc_account_scope_never_falls_back_to_default_sentinel`, `r11_unauthenticated_ui_fails_closed_when_agent_has_registered_identity`, `r11_purge_on_logout_and_account_switch_clear_cached_agent_state`, `r11_verified_origin_matching_handles_https_wss_and_rejects_downgrades`, `r11_pairing_started_verification_code_and_snapshot_hydration_round_trip` — **PASS**.
