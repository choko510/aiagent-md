# Internal Integration Gates & External Verification Gates

## Internal Integration Gates
1. **PR #168 (`client-ui-rs/`) Unmerged on `main`**: Backend `GET /v1/connectors/x/ui-ir/settings` (`canonicalSurface`) is ready and schema-aligned, but Rust desktop/mobile screen rendering integration awaits PR #168 merge.
2. **Wave E 3-Perspective Independent Reviewer Sign-off**: Automated tests (112/112, including real PostgreSQL 15.20) and static checks (`ruff`, `mypy`) pass on the final R11–R15 code, but independent 3-reviewer sign-off on the final commit should be completed before moving PR #172 out of Draft.

## External Verification Gates (Not Executed in CI)
1. Formal written authorization from X Corp for unofficial providers (`twifork`, `twscrape`).
2. Live X Human Browser Handoff & cookie refresh against `x.com`.
3. Live Sentinel Forward Proxy egress soak test against `api.x.com` / `x.com`.
4. Live rate-limit, 429 backoff, and upstream GraphQL drift monitoring.
