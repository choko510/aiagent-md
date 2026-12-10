# Internal Integration Gates & External Verification Gates (R17)

## Internal Integration Gate (1 Remaining)
1. **PR #168 (`client-ui-rs/`) Unmerged on `main`**: Backend `GET /v1/connectors/x/ui-ir/settings` (`canonicalSurface`) is live-validated against PR #168 latest HEAD (`33347901`) via `cargo test` across `client-ui-model` / `client-view-model` / `client-app-web` (**110/110 PASS**), but static `/v1/connectors/x/*` screen wiring inside `client-ui-rs/` (`console.rs:675`) awaits PR #168 merge so PR #172 does not modify PR #168.

*(Closed in R17: 3-Reviewer Independent Review is **PASS — 0 P0 / 0 P1** across Reviewer A (Sentinel/Credential/Auth), Reviewer B (RunFence/Persistence/Distributed State), and Reviewer C (Product Reachability/Browser/UI/Regression); GitHub Actions CI is **11/11 PASS** on Final Code HEAD `52cc8b1d`.)*

## External Verification Gates (Intentionally Not Executed in Offline CI)
1. Formal written authorization from X Corp for unofficial providers (`twifork`, `twscrape`).
2. Live X Human Browser Handoff & cookie refresh against `x.com`.
3. Live Sentinel Forward Proxy egress soak test against `api.x.com` / `x.com`.
4. Live rate-limit, 429 backoff, and upstream GraphQL drift monitoring.
