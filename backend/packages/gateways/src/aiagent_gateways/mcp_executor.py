"""Executor behind the existing Tool Gateway.

The Gateway owns admission, approval, the attempt row and the side-effect ledger. This executor receives
only already-admitted arguments plus the Sentinel permit it issued for the exact destination. It re-checks
the immutable ToolRef, the pinned schema digest and the argument digest, performs one MCP call, and maps
every ambiguity to `ExecutorUnknown` so the Gateway records UNKNOWN and never auto-retries.

`destination_for_tool` cannot work with the current Gateway call order (destination is resolved before the
admitted identity is placed in `executor.context`). Use `destination_for_entry` from an integration layer
that resolves the tenant-scoped entry first; see docs/03-tools/mcp-adapter-implementation.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from aiagent_mcp_adapter.canonical import digest
from aiagent_mcp_adapter.config import AdapterLimits, ProviderConfig, adapter_enabled
from aiagent_mcp_adapter.contracts import (
    CallBinding,
    CallRequest,
    NormalizedResult,
    RegistrySnapshot,
    ToolEntry,
    ToolRef,
)
from aiagent_mcp_adapter.credentials import RefusingCredentialBroker
from aiagent_mcp_adapter.egress import EgressTarget, ForwardProxyEgress
from aiagent_mcp_adapter.errors import ErrorCode, McpError
from aiagent_mcp_adapter.normalization import normalize_result, result_fingerprint
from aiagent_mcp_adapter.registry_snapshot import SnapshotKey, SnapshotStore, ref_from_entry
from aiagent_mcp_adapter.schema_validation import clone_arguments, compile_schema, validate_arguments
from aiagent_mcp_adapter.sdk_transport import SdkStreamableHttpTransport
from aiagent_mcp_adapter.session_manager import SessionManager
from aiagent_mcp_adapter.telemetry import InMemoryTelemetry, TelemetrySink

from .executors import Destination, ExecutorFailed, ExecutorUnknown

WriteEffectVerifier = Callable[[ToolEntry, NormalizedResult], bool]


@dataclass(frozen=True)
class McpCallContext:
    effect_key: str
    tool_ref: ToolRef
    run_id: str
    intent_id: str
    arguments_digest: str
    entry: ToolEntry | None = None
    admission: Any | None = None
    deadline_epoch_s: float | None = None


@dataclass
class McpToolExecutor:
    store: SnapshotStore
    sessions: SessionManager
    providers: dict[str, ProviderConfig]
    limits: AdapterLimits
    telemetry: TelemetrySink
    authority: Any = None
    allow_write_tools: bool = True
    write_effect_verifier: WriteEffectVerifier | None = None
    context: dict[str, McpCallContext] = field(default_factory=dict)

    def destination(self) -> Destination | None:
        return None

    def destination_for_tool(self, tool: str, args: dict[str, Any], **_: Any) -> Destination:
        raise ExecutorFailed("mcp_destination_requires_admitted_identity")

    def destination_for_entry(self, entry: ToolEntry) -> Destination:
        provider = self._provider(entry.provider_id)
        origin = provider.endpoint_origin
        return Destination(origin.scheme, origin.host, origin.port, "POST")

    async def prepare(
        self,
        *,
        effect_key: str,
        snapshot: RegistrySnapshot,
        entry: ToolEntry,
        run_id: str,
        intent_id: str,
        arguments_digest: str,
        admission: Any | None = None,
        deadline_epoch_s: float | None = None,
    ) -> McpCallContext:
        key = (snapshot.tenant_id, snapshot.owner_user_id, snapshot.provider_id)
        if (entry.tenant_id, entry.owner_user_id, entry.provider_id) != key:
            raise ExecutorFailed("mcp_scope_mismatch")
        try:
            pinned = snapshot.entry_by_tool_id(entry.tool_id)
        except McpError as exc:
            raise ExecutorFailed(f"{exc.code}:{exc.detail}") from exc
        if pinned != entry:
            raise ExecutorFailed("mcp_entry_not_in_snapshot")
        try:
            provider = self._provider(entry.provider_id)
        except McpError as exc:
            raise ExecutorFailed(f"{exc.code}:{exc.detail}") from exc
        if entry.source_name not in provider.allowed_tools:
            raise ExecutorFailed("mcp_tool_not_allowlisted")
        if entry.risk_class != "read" and not self.allow_write_tools:
            raise ExecutorFailed("mcp_write_tools_disabled")
        if provider.tenant_id != entry.tenant_id or provider.owner_user_id != entry.owner_user_id:
            raise ExecutorFailed("mcp_provider_scope_mismatch")
        if provider.policy_revision != entry.policy_revision:
            raise ExecutorFailed("mcp_policy_revision_changed")
        if provider.credential_version != entry.credential_version:
            raise ExecutorFailed("mcp_credential_version_changed")
        if snapshot.endpoint_fingerprint != provider.endpoint_fingerprint:
            raise ExecutorFailed("mcp_endpoint_fingerprint_changed")
        if self.authority is not None and admission is not None:
            await asyncio.to_thread(self.authority.pin_run, admission, snapshot)
        else:
            await self.store.pin_run(snapshot, run_id=run_id)
        ctx = McpCallContext(
            effect_key=effect_key,
            tool_ref=ref_from_entry(entry),
            run_id=run_id,
            intent_id=intent_id,
            arguments_digest=arguments_digest,
            entry=entry,
            admission=admission,
            deadline_epoch_s=deadline_epoch_s,
        )
        self.context[effect_key] = ctx
        return ctx

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        ctx = self.context.pop(effect_key, None)
        if ctx is None:
            raise ExecutorFailed("mcp_binding_missing")
        if not permit:
            raise ExecutorFailed("mcp_permit_missing")
        try:
            now_s = time.time()
            local_deadline = now_s + self.limits.call_timeout_s
            deadline_epoch_s = (
                min(ctx.deadline_epoch_s, local_deadline) if ctx.deadline_epoch_s is not None else local_deadline
            )
            if now_s >= deadline_epoch_s:
                raise McpError(ErrorCode.BUDGET_EXCEEDED, "call_deadline_exceeded")
            entry = self._resolve_pinned(ctx)
            provider = self._provider(entry.provider_id)
            self._validate_current(provider, entry, ctx)
            # Copy before any await: the caller's dict is untrusted mutable input, and the digest
            # must cover exactly the values that reach the wire.
            copied = clone_arguments(args, max_bytes=self.limits.max_request_bytes)
            if digest(copied) != ctx.arguments_digest:
                raise McpError(ErrorCode.BINDING_MISMATCH, "arguments_digest_mismatch")
            compiled = compile_schema(entry.input_schema, self.limits, where="input")
            if compiled.digest != entry.input_digest:
                raise McpError(ErrorCode.SCHEMA_INVALID, "pinned_input_digest_mismatch")
            validate_arguments(compiled, copied)
            binding = CallBinding(
                tool_ref=ctx.tool_ref,
                run_id=ctx.run_id,
                intent_id=ctx.intent_id,
                permit=permit,
                arguments_digest=digest(copied),
                risk_class=entry.risk_class,
                deadline_epoch_s=deadline_epoch_s,
            )
            request = CallRequest(binding=binding, arguments=copied)
            request.check_arguments_digest()
        except McpError as exc:
            raise ExecutorFailed(f"{exc.code}:{exc.detail}") from exc

        async def before_effect_send() -> None:
            # Re-validate the exact values at the send boundary, then fence revocation/TTL/revisions.
            # This is the last adapter-controlled check before the single effect POST.
            validate_arguments(compiled, copied)
            await self._before_effect_send(ctx, deadline_epoch_s)

        async def on_list_changed() -> None:
            # A notification invalidates every pin for this provider. The run must refresh its
            # snapshot; continuing on an old ref is strictly forbidden.
            key = SnapshotKey(provider.tenant_id, provider.owner_user_id, provider.provider_id)
            if self.authority is not None:
                await asyncio.to_thread(self.authority.invalidate_pins, key)
            await self.store.invalidate_pins(key)
            self.telemetry.emit("mcp.tools.list_changed", {"provider_id": provider.provider_id})

        try:
            async with self.sessions.call_slot(
                provider.provider_id,
                deadline_epoch_s=deadline_epoch_s,
            ):
                async with self.sessions.session(
                    provider,
                    on_list_changed=on_list_changed,
                    run_id=ctx.run_id,
                    permit=permit,
                    effect_tool=entry.source_name,
                    effect_arguments_digest=ctx.arguments_digest,
                    before_effect_send=before_effect_send,
                    before_open=lambda: self._before_effect_send(ctx, deadline_epoch_s),
                    expected_credential_version=entry.credential_version,
                    deadline_epoch_s=deadline_epoch_s,
                ) as session:
                    remaining = max(0.001, deadline_epoch_s - time.time())
                    raw = await session.call_tool(entry.source_name, copied, timeout_s=remaining)
            result = normalize_result(
                raw,
                entry=entry,
                limits=self.limits,
                output_schema=entry.output_schema,
            )
            settlement = self._settlement_error(entry, result)
            if settlement is not None:
                raise settlement
        except McpError as exc:
            self.telemetry.emit(
                "mcp.call.failed",
                {
                    "provider_id": provider.provider_id,
                    "alias": entry.alias,
                    "error_code": str(exc.code),
                    "retryable": exc.retryable,
                    "effect_uncertain": exc.effect_uncertain,
                },
            )
            if entry.risk_class != "read" and (exc.effect_uncertain or exc.code in _CALL_UNCERTAIN_CODES):
                raise ExecutorUnknown(f"{exc.code}:{exc.detail}") from exc
            raise ExecutorFailed(f"{exc.code}:{exc.detail}") from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.telemetry.emit(
                "mcp.call.failed",
                {"provider_id": provider.provider_id, "alias": entry.alias, "error_code": "unclassified"},
            )
            raise ExecutorUnknown("mcp_unclassified_failure") from exc

        payload = self._payload(entry, result)
        self.telemetry.emit(
            "mcp.call.completed",
            {
                "provider_id": provider.provider_id,
                "alias": entry.alias,
                "status": result.status,
                "effect_uncertain": False,
            },
        )
        return payload

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        # MCP has no generic receipt lookup; guessing would be an unsafe retry. Operators reconcile via
        # server-specific evidence recorded outside this adapter.
        return None

    def _resolve_pinned(self, ctx: McpCallContext) -> ToolEntry:
        if self.authority is not None and ctx.admission is not None:
            return cast(ToolEntry, self.authority.resolve_pinned(ctx.admission, ctx.tool_ref))
        return self.store.resolve_pinned(ctx.run_id, ctx.tool_ref)

    def _pinned_endpoint(self, ctx: McpCallContext) -> str:
        if self.authority is not None and ctx.admission is not None:
            pinned = cast(ToolEntry, self.authority.resolve_pinned(ctx.admission, ctx.tool_ref))
            state = self.authority.provider_state(
                SnapshotKey(pinned.tenant_id, pinned.owner_user_id, pinned.provider_id)
            )
            return str(state["endpoint_fingerprint"])
        return self.store.pinned_endpoint_fingerprint(ctx.run_id, ctx.tool_ref)

    def _provider(self, provider_id: str) -> ProviderConfig:
        provider = self.providers.get(provider_id)
        if provider is None:
            raise ExecutorFailed("mcp_provider_unknown")
        return provider

    async def _before_effect_send(self, ctx: McpCallContext, deadline_epoch_s: float) -> None:
        """Fence the exact tools/call send against revocation, TTL, policy and endpoint changes."""
        if time.time() >= deadline_epoch_s:
            raise McpError(ErrorCode.BUDGET_EXCEEDED, "call_deadline_exceeded")
        entry = self._resolve_pinned(ctx)
        provider = self._provider(entry.provider_id)
        if self.sessions.is_revoked(provider.provider_id):
            raise McpError(ErrorCode.POLICY_DENIED, "provider_revoked")
        self._validate_current(provider, entry, ctx)

    def _validate_current(self, provider: ProviderConfig, entry: ToolEntry, ctx: McpCallContext) -> None:
        if provider.tenant_id != entry.tenant_id or provider.owner_user_id != entry.owner_user_id:
            raise McpError(ErrorCode.BINDING_MISMATCH, "provider_scope_mismatch")
        if not provider.enabled:
            raise McpError(ErrorCode.ADAPTER_DISABLED, "provider_disabled")
        if entry.risk_class != "read" and not self.allow_write_tools:
            raise McpError(ErrorCode.POLICY_DENIED, "write_tools_disabled")
        if entry.source_name not in provider.allowed_tools:
            raise McpError(ErrorCode.POLICY_DENIED, "tool_not_allowlisted")
        if provider.policy_revision != entry.policy_revision:
            raise McpError(ErrorCode.POLICY_DENIED, "policy_revision_changed")
        if provider.credential_version != entry.credential_version:
            raise McpError(ErrorCode.CREDENTIAL_STALE, "credential_version_changed")
        pinned_endpoint = self._pinned_endpoint(ctx)
        if pinned_endpoint != provider.endpoint_fingerprint:
            raise McpError(ErrorCode.BINDING_MISMATCH, "endpoint_fingerprint_changed")

    def _settlement_error(self, entry: ToolEntry, result: NormalizedResult) -> McpError | None:
        if result.status == "OK" and not result.truncated:
            if entry.risk_class == "read":
                return None
            # An unverified structuredContent payload (e.g. {"success": false} or arbitrary receipt)
            # proves protocol delivery only, never external effect completion.
            if self.write_effect_verifier is not None and self.write_effect_verifier(entry, result):
                return None
            return McpError(ErrorCode.EFFECT_UNCERTAIN, "unverified_write_effect", effect_uncertain=True)
        if entry.risk_class == "read":
            return McpError(
                ErrorCode.TOOL_ERROR if result.status == "TOOL_ERROR" else ErrorCode.RESULT_UNSUPPORTED,
                f"read_result_{result.status.lower()}",
            )
        return McpError(
            ErrorCode.EFFECT_UNCERTAIN,
            f"write_result_{result.status.lower()}",
            effect_uncertain=True,
        )

    def _payload(self, entry: ToolEntry, result: NormalizedResult) -> dict[str, Any]:
        return {
            "mcp": {
                "alias": entry.alias,
                "tool_id": entry.tool_id,
                "status": result.status,
                "text": result.text,
                "structured": result.structured,
                "blocks": [b.model_dump(mode="json", exclude_none=True) for b in result.blocks],
                "truncated": result.truncated,
                "notes": list(result.notes),
            },
            "result_digest": result_fingerprint(result),
        }


_CALL_UNCERTAIN_CODES = frozenset({ErrorCode.RESULT_TRUNCATED, ErrorCode.OUTPUT_SCHEMA_MISMATCH})


class SentinelControlPermitIssuer:
    """Issues short-lived Sentinel permits exclusively for non-effect MCP session control traffic."""

    def __init__(self, sentinel: Any, providers: dict[str, ProviderConfig]) -> None:
        self._sentinel = sentinel
        self._providers = providers

    async def issue(self, *, provider_id: str, tenant_id: str, target: EgressTarget, purpose: str) -> str:
        provider = self._providers.get(provider_id)
        if provider is None or provider.tenant_id != tenant_id:
            raise McpError(ErrorCode.BINDING_MISMATCH, "control_provider_mismatch")
        method = "GET" if purpose == "mcp_stream" else ("DELETE" if purpose == "mcp_close" else "POST")
        return str(
            await asyncio.to_thread(
                self._sentinel.authorize_mcp_control,
                tenant_id,
                provider.owner_user_id,
                provider_id,
                target.scheme,
                target.host,
                target.port,
                method,
                purpose,
            )
        )


def mcp_from_env(db: Any, sentinel: Any = None) -> McpToolExecutor | None:
    """Build the fail-closed read-only MCP executor when `AIAGENT_MCP_ENABLED=1`."""
    from aiagent_core import config

    from .mcp_authority import PostgresMcpAuthority

    if os.environ.get("AIAGENT_MCP_ENABLED", "").strip() != "1":
        return None
    if not adapter_enabled():
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires MCP_ADAPTER_ENABLED=1")
    if db is None:
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires Postgres database connection")
    if sentinel is None:
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires Sentinel authority")
    proxy_url = os.environ.get("AIAGENT_EGRESS_PROXY", "").strip()
    if not proxy_url:
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires AIAGENT_EGRESS_PROXY")

    authority = PostgresMcpAuthority(db, require_core_run=True)
    if not authority.schema_ready():
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires applied 0030_mcp_authority migration")

    raw_providers = os.environ.get("AIAGENT_MCP_PROVIDERS_JSON", "").strip()
    if not raw_providers:
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires AIAGENT_MCP_PROVIDERS_JSON")
    try:
        parsed = json.loads(raw_providers)
    except json.JSONDecodeError as exc:
        raise config.ConfigError(f"invalid AIAGENT_MCP_PROVIDERS_JSON: {exc}") from exc

    items: list[dict[str, Any]]
    if isinstance(parsed, dict):
        items = []
        for k, v in parsed.items():
            if not isinstance(v, dict):
                raise config.ConfigError("AIAGENT_MCP_PROVIDERS_JSON entries must be objects")
            if "provider_id" in v and str(v["provider_id"]) != str(k):
                raise config.ConfigError(f"AIAGENT_MCP_PROVIDERS_JSON key {k!r} mismatches provider_id")
            items.append({"provider_id": str(k), **v})
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise config.ConfigError("AIAGENT_MCP_PROVIDERS_JSON must be a JSON list or object")

    providers: dict[str, ProviderConfig] = {}
    for item in items:
        if not isinstance(item, dict):
            raise config.ConfigError("AIAGENT_MCP_PROVIDERS_JSON entries must be objects")
        cfg = ProviderConfig(**item)
        if cfg.provider_id in providers:
            raise config.ConfigError(f"duplicate MCP provider_id: {cfg.provider_id}")
        if config.profile() == "production" and cfg.allow_loopback_for_tests:
            raise config.ConfigError("mcp_loopback_forbidden_in_production")
        providers[cfg.provider_id] = cfg
    if not providers:
        raise config.ConfigError("AIAGENT_MCP_ENABLED=1 requires at least one configured MCP provider")

    limits = AdapterLimits()
    control_issuer = SentinelControlPermitIssuer(sentinel, providers)
    allowed_origins = frozenset(p.endpoint_origin.origin for p in providers.values())
    allow_loopback = config.profile() != "production" and any(p.allow_loopback_for_tests for p in providers.values())
    egress = ForwardProxyEgress(
        proxy_url,
        permit_issuer=control_issuer,
        allowed_origins=allowed_origins,
        allow_loopback=allow_loopback,
        connect_timeout_s=limits.connect_timeout_s,
    )
    transport = SdkStreamableHttpTransport(egress, permit_issuer=control_issuer)
    sessions = SessionManager(transport, RefusingCredentialBroker(), limits)
    return McpToolExecutor(
        store=SnapshotStore(limits),
        sessions=sessions,
        providers=providers,
        limits=limits,
        telemetry=InMemoryTelemetry(),
        authority=authority,
        allow_write_tools=False,
        write_effect_verifier=None,
    )
