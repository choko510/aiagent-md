# R0 Upstream Comparison — TwiFork vs. twscrape vs. Official X API

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Audit Date**: `2026-12-10`

## 1. Upstream Snapshot (Code-Verified)

| Dimension | TwiFork (`PawiX25/twifork`) | twscrape (`vladkens/twscrape`) | Official X API v2 (`XResearchReadonlyAdapter`) |
|---|---|---|---|
| Pinned Package Version | `twifork==2.5.0` (import `twikit`) | `twscrape==0.21.1` (import `twscrape`) | Built-in (`aiagent_connectors.adapters`) |
| Upstream Release Tag / SHA | `version2.5.0` @ `fca7cc4fe37a6058405057862c42e510e3f8d3bb` (2026-12-03) | `v0.21.1` @ `840a475944e19d3bfccff1d4a5ec0e3a723b0c61` (2026-11-23; `main` @ `1a9ef72`) | Repo `main` @ `9bf0036d` |
| License | MIT (`Copyright (c) 2024 d60`) | MIT (`Copyright 2023 vladkens`) | First-party (`aiagent-md`) |
| Python 3.13.18 Support | Verified PASS (pure-Python wheel) | Verified PASS (pure-Python wheel; native `curl-cffi` dep) | Verified PASS |
| Primary Product Role | Standard interactive provider (search, post, user, timeline, optional gated writes) | Research-specialized optional provider (async streaming, multi-page Deep Research, replies/threads) | Backward-compatible optional official API provider |
| Auth Mechanism | Cookie session (`auth_token`, `ct0`); `Client.login()` retired (code `366`) | Cookie session (`auth_token`, `ct0`) via in-memory single-account pool; password login excluded | OAuth 2.0 Bearer (`tweet.read`, `users.read`) |
| Default HTTP Engine | `httpx.AsyncClient` (`impersonate=None`) | `curl_cffi.requests.AsyncSession` (fallback `httpx.AsyncClient`) | `ForwardProxyConnectorTransport` (`AIAGENT_EGRESS_PROXY`) |
| Sentinel Egress Boundary | Native `Client(transport=sentinel_transport)` (covers GraphQL + `x-client-transaction-id` handshake) | Custom `SentinelTwscrapeHttpClient` + `xclid` factory override (in-process Sentinel) OR Sentinel forward proxy (`proxy=`) | Existing `ForwardProxyConnectorTransport` + per-hop Sentinel permits |
| Local Disk Persistence | Opt-in (`save_cookies`/`load_cookies`) — disabled in product code | Default `accounts.db` SQLite + `/tmp/twscrape/` parse dumps — both bypassed/disabled in product code | Vault-encrypted PostgreSQL (`agent.connector_credentials`) |
| Account Rotation / Evasion | None built-in (`captcha_solver=None`, `impersonate=None` enforced) | Built-in `AccountsPool` rotation on 429/403/lockout — **strictly disabled** via `InMemorySingleAccountPool` fail-closed | None |
| ID Representation | `str` (`Tweet.id`, `User.id`) | `int` primary + `id_str` shadow (`Tweet.id_str`, `User.id_str`) — Adapter normalizes strictly to decimal `str` | `str` |
| Write Capabilities | Broad (`create_tweet`, `delete_tweet`, `favorite_tweet`, `retweet`, `bookmark_tweet`, `follow_user`, `send_dm`) — **default disabled**, gated by Write Scope + Approval + Effect Ledger | Read-only (zero write endpoints) | Read-only (`search_recent`) |

## 2. Features Explicitly Excluded from Product Paths

### TwiFork (`twifork==2.5.0`)
1. `Client.login()` / `_ui_metrics()` (`Js2Py-3.13` remote JS execution; retired by X code `366`).
2. `captcha_solver` / `Capsolver` / `Client.unlock()` (third-party CAPTCHA bypass via sync `httpx.post`).
3. `impersonate=` / `twifork[impersonate]` (`curl_cffi` TLS spoofing that bypasses `httpx.AsyncBaseTransport`).
4. `client.proxy = ...` setter (overwrites `self.http._mounts` and bypasses custom transport).
5. `save_cookies()` / `load_cookies()` (plaintext JSON disk files).
6. `Client.spaces` / `twifork[spaces]` (spawns uninjected `httpx.AsyncClient` + WebRTC).

### twscrape (`twscrape==0.21.1`)
1. Default file-backed `AccountsPool("accounts.db")` (plaintext SQLite cookies + module-level `_lock` loop bug #182).
2. Multi-account rotation / wait-sleep loops on 429/403/suspended/restricted in `QueueClient.req()`.
3. `twscrape/telemetry.py` PostHog calls (`TWS_TELEMETRY=0` and `DO_NOT_TRACK=1` forced unconditionally).
4. `twscrape.models._write_dump()` raw JSON dumps to `/tmp/twscrape/` (neutralized to logging-only no-op).
5. `debug=True` raw HTTP response dumps to `/tmp/twscrape-*`.
6. `twscrape/login.py` / `twscrape/imap.py` unattended password/IMAP login flows.
