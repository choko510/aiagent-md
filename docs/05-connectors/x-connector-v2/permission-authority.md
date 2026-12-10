# Trusted Admin Permission Authority (X-P03)

`XPermissionAuthority` backed by `PostgresXPermissionStore` (`agent.connector_connections`) and `verify_tenant_admin()` replaces all caller-supplied `written_permission_attested` booleans.

- Enforced inside `XProviderRouter._assert_policy_gates()`, `XAccountLifecycleManager.begin_handoff()`, and admin-only routes (`POST /v1/connectors/x/permissions`, `POST /v1/connectors/x/permissions/{provider_id}/revoke`).
- `ConnectorToolExecutor`, `IntelligenceToolExecutor`, and `POST /v1/intelligence/x-research` ignore caller-supplied `written_permission_attested` booleans and default to `False`.
- Verified on real PostgreSQL 15.20 for admin verification, non-admin rejection, restart persistence, cross-tenant RLS isolation, and immediate revocation.
