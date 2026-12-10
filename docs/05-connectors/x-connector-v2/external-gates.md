# Internal Integration Gates & External Verification Gates (R16)

## Internal Integration Gate (1 Remaining)
1. **PR #168 (`client-ui-rs/`) Unmerged on `main`**: Backend `GET /v1/connectors/x/ui-ir/settings` (`canonicalSurface`) is live-validated against PR #168 `client-ui-model` (`cargo test -p client-ui-model`: 10/10 PASS), but native Rust desktop/mobile screen wiring inside `client-ui-rs/` awaits PR #168 merge so PR #172 does not modify PR #168.

*(Closed in R16: Wave E 3-Perspective Independent Review is now **PASS — 0 P0 / 0 P1** across Architecture & Product Reachability, Security & Trust Boundaries, and Durability & Fault Tolerance; GitHub Actions CI is **11/11 PASS** on Final Code HEAD `9855dfb8`.)*

## External Verification Gates (Intentionally Not Executed in Offline CI)
1. Formal written authorization from X Corp for unofficial providers (`twifork`, `twscrape`).
2. Live X Human Browser Handoff & cookie refresh against `x.com`.
3. Live Sentinel Forward Proxy egress soak test against `api.x.com` / `x.com`.
4. Live rate-limit, 429 backoff, and upstream GraphQL drift monitoring.
