# Production Composition Root Closure (X-P01)

`build_x_connector_bundle()` in `backend/packages/connectors/src/aiagent_connectors/x_v2/composition.py` is the single production Composition Root wired into `backend/packages/api/src/aiagent_api/app.py`.

- Registers all 3 real providers: `twifork` (default enabled), `twscrape` (optional research, default disabled), and `official_x_api` (default enabled, wired to `ForwardProxyConnectorTransport`).
- Separates `registered` vs `available` vs `missing_dependencies` via `XConnectorRuntimeBundle.diagnostics()`.
- Shares the same registry, router, permission authority, credential broker, monitor service, and write controller across API routes, Tool Gateway, Intelligence Deep Research, and `EventWorkerSupervisor`.
