# Agent Tools, Deep Research & Autonomous Monitoring Integration (X-P05, X-P06, X-P07)

- **Agent Tools (`X-P05`)**: 8 read-only `x.*` operations exposed via `TOOLS['connector_invoke_readonly']` (`providerId='x_v2'`) and executed via `ConnectorToolExecutor._execute_x_v2`.
- **Deep Research (`X-P06`)**: `XDeepResearchPipeline` integrated into `IntelligenceToolExecutor` (`action='x_deep_research'`) and `POST /v1/intelligence/x-research`, recording `SourceRecord` entries with `trust_boundary='UNTRUSTED_EXTERNAL_DATA'`.
- **Monitoring (`X-P07`)**: CRUD routes in `x_connector_routes.py` + `EventWorkerSupervisor` polling loop.
