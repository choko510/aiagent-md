"""Single Typesafe request over the existing Sentinel forward proxy.

This internal building block is not registered with ToolGateway or a Cell. A
durable approval/budget authority and the Credential Broker must be supplied by
trusted configuration; neither has a permissive fallback. The ntlint ToolSpec
currently has no egress destination, so the real Sentinel refuses this path.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from aiagent_connectors.contracts import ConnectorScope, CredentialAccessError
from aiagent_connectors.credentials import CredentialBrokerPort
from aiagent_core import config
from aiagent_core.control import Claim
from aiagent_core.egress_http import ForwardProxyError, send_via_forward_proxy
from aiagent_development.ntlint_disclosure import disclosure_request_sha256, public_disclosure
from aiagent_domain import canonical_json
from aiagent_mcp_adapter.config import ProviderConfig
from aiagent_mcp_adapter.credentials import CredentialBroker
from aiagent_mcp_adapter.schema_validation import loads_strict
from aiagent_mcp_adapter.transport import Credential

from .executors import Destination

_HOST = "api.typesafe.ai"
_PATH = "/v1/systemone"
_MAX_BODY = 1_048_576
_QUESTION_ID = re.compile(r"q[0-9]{4}\Z")
_LINES = re.compile(r"[1-9][0-9]{0,7}(?:-[1-9][0-9]{0,7})?\Z")
_FACTS = frozenset(
    {
        "assertions",
        "interactionAssertions",
        "trivialAssertions",
        "snapshots",
        "doubles",
        "sleeps",
        "io",
        "nondeterminism",
        "hooks",
        "skip",
        "nestedAssertions",
        "awaits",
        "duplicateName",
    }
)


class NtlintProviderDenied(RuntimeError):
    """Fixed message: no source, credentials or Provider body appears in errors."""


class NtlintProviderUnknown(RuntimeError):
    """The request may have been sent or its durable settlement is unknown."""


class NtlintAuthorityDenied(RuntimeError):
    """The authority definitively rejected reservation before creating it."""


@dataclass(frozen=True, slots=True)
class NtlintWireRequest:
    body: bytes = field(repr=False)
    sha256: str
    question_ids: tuple[str, ...]


class NtlintSendAuthority(Protocol):
    """Existing-owner authority adapter, not implemented or configured here.

    reserve must atomically revalidate the canonical owner approval, exact
    disclosure hash, current Run/lease/snapshot and deadline, and durably
    reserve a provider-guaranteed token and cost upper bound. It must reject
    duplicate or unresolved body digests for the same intent across restarts.
    It must authenticate the originating Cell and prove the request body stays
    inside the approved source scope; validating JSON shape is not that proof.
    The body is confidential and must not be logged or persisted as plaintext.
    mark_sending fences the request before any bytes may leave; settle records
    the outcome without releasing uncertain spend or downgrading a terminal
    settlement. Estimates are not a valid
    hard upper bound. A confirmed settlement must validate the resolved model
    and rate against the reserved bound. No concrete Authority is provided by
    this module.
    """

    async def reserve(self, claim: Claim, intent_id: str, request_sha: str, request: NtlintWireRequest) -> str: ...
    async def mark_sending(self, reservation_id: str) -> None: ...
    async def settle(
        self,
        reservation_id: str,
        outcome: Literal["NOT_SENT", "UNKNOWN", "CONFIRMED"],
        input_tokens: int | None,
        model: str | None,
    ) -> None: ...


class SentinelPort(Protocol):
    def authorize(self, claim: Claim, intent_id: str, destination: Destination) -> str: ...


class NtlintCredentialResolver:
    """Use the existing Credential Broker without exposing its secret to a Cell.

    ProviderConfig supplies the broker's owner-scoped credential binding only;
    this adapter does not treat the Typesafe endpoint as an MCP server.
    The deployed default broker refuses authenticated credentials until wired.
    """

    def __init__(self, broker: CredentialBroker, provider: ProviderConfig) -> None:
        if (
            not provider.enabled
            or provider.auth_mode != "bearer"
            or provider.endpoint != f"https://{_HOST}{_PATH}"
            or not provider.credential_binding_ref
            or provider.allow_loopback_for_tests
            or type(provider.credential_version) is not int
        ):
            raise ValueError("ntlint credential binding unavailable")
        self._broker, self._provider = broker, provider

    async def __call__(self, claim: Claim) -> Credential | None:
        if (claim.tenant_id, claim.owner_user_id) != (self._provider.tenant_id, self._provider.owner_user_id):
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_SCOPE")
        try:
            credential = await self._broker.resolve(self._provider, run_id=claim.run_id)
        except Exception:
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE") from None
        if (
            not isinstance(credential, Credential)
            or type(credential.version) is not int
            or credential.version != self._provider.credential_version
        ):
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE")
        return credential


class ConnectorNtlintCredentialResolver:
    """Resolve a vaulted Typesafe key through the existing connector broker.

    The opaque ref and workspace scope come from trusted server configuration,
    never from Cell/LLM arguments. No secret is returned to the Cell.
    """

    def __init__(
        self,
        broker: CredentialBrokerPort,
        *,
        scope: ConnectorScope,
        resolve_scope: Callable[[Claim], ConnectorScope],
        credential_ref: str,
        expected_secret_version: int,
        provider_id: str = "typesafe-jev",
    ) -> None:
        if (
            not isinstance(credential_ref, str)
            or not credential_ref
            or len(credential_ref) > 128
            or not callable(resolve_scope)
            or type(expected_secret_version) is not int
            or expected_secret_version < 1
            or provider_id != "typesafe-jev"
        ):
            raise ValueError("ntlint connector credential binding unavailable")
        self._broker, self._scope, self._resolve_scope = broker, scope, resolve_scope
        self._ref, self._version, self._provider = credential_ref, expected_secret_version, provider_id

    async def __call__(self, claim: Claim) -> Credential | None:
        if (claim.tenant_id, claim.owner_user_id) != (self._scope.tenant_id, self._scope.owner_user_id):
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_SCOPE")
        try:
            current_scope = await asyncio.to_thread(self._resolve_scope, claim)
        except Exception:
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_SCOPE") from None
        if not isinstance(current_scope, ConnectorScope) or current_scope != self._scope:
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_SCOPE")
        try:
            headers, version = await self._broker.build_auth_headers(
                self._scope,
                self._ref,
                provider_id=self._provider,
                bound_origin=f"https://{_HOST}",
                required_scope="ntlint:scan",
                credential_type="api_key",
            )
        except CredentialAccessError:
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE") from None
        except Exception:
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE") from None
        value = headers.get("Authorization") if isinstance(headers, dict) else None
        if (
            type(version) is not int
            or version != self._version
            or not isinstance(value, str)
            or not value.startswith("Bearer ")
            or not value[7:]
            or len(value) > 4096
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in value[7:])
        ):
            raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE")
        return Credential("Authorization", value[7:], version=version)


def parse_ntlint_wire_request(body: bytes, *, arm: str) -> NtlintWireRequest:
    """Validate the pinned upstream request shape; never interpret its source text."""
    try:
        if not isinstance(body, bytes) or not 1 <= len(body) <= _MAX_BODY or arm not in ("bare", "file"):
            raise ValueError
        obj = loads_strict(body, max_bytes=_MAX_BODY, max_depth=16, max_nodes=10000)
        if not isinstance(obj, dict) or set(obj) != {"model", "state", "questions"} or obj["model"] != "jev-latest":
            raise ValueError
        # The pinned 0.1.1 CLI currently sends an empty state for both arms.
        # Reject a Cell-supplied state string; all disclosed code must remain in
        # the bounded per-question fields that the approved file scope covers.
        if not isinstance(obj["state"], str) or obj["state"] != "":
            raise ValueError
        questions = obj["questions"]
        if not isinstance(questions, dict) or not 1 <= len(questions) <= 64:
            raise ValueError
        for key, question in questions.items():
            if not isinstance(key, str) or _QUESTION_ID.fullmatch(key) is None or not isinstance(question, dict):
                raise ValueError
            if set(question) != {"type", "instructions", "criteria"} or question["type"] != "noul":
                raise ValueError
            instructions, criteria = question["instructions"], question["criteria"]
            required = {"task", "statement", "subject", "test", "lines", "facts", "code"}
            if (
                not isinstance(instructions, dict)
                or not required <= set(instructions)
                or set(instructions) - required - {"also"}
                or instructions["subject"] != key
                or not isinstance(instructions["lines"], str)
                or _LINES.fullmatch(instructions["lines"]) is None
                or any(not isinstance(instructions.get(k), str) for k in required - {"facts"})
                or ("also" in instructions and not isinstance(instructions["also"], str))
                or not isinstance(instructions["facts"], dict)
                or set(instructions["facts"]) - _FACTS
                or not isinstance(criteria, dict)
                or set(criteria) != {"true", "false"}
                or any(not isinstance(value, str) for value in criteria.values())
            ):
                raise ValueError
            facts = instructions["facts"]
            for name, value in facts.items():
                if name in ("nestedAssertions", "duplicateName"):
                    if type(value) is not bool:
                        raise ValueError
                elif name == "skip":
                    if value is not None and not isinstance(value, str):
                        raise ValueError
                elif type(value) is not int or not 0 <= value <= 10_000_000:
                    raise ValueError
        return NtlintWireRequest(body, hashlib.sha256(body).hexdigest(), tuple(questions))
    except Exception:
        raise NtlintProviderDenied("NTLINT_REQUEST_INVALID") from None


def _validated_response(raw: str, request: NtlintWireRequest) -> tuple[str, int, str]:
    try:
        obj = loads_strict(raw, max_bytes=_MAX_BODY, max_depth=16, max_nodes=10000)
        if (
            not isinstance(obj, dict)
            or not isinstance(obj.get("answers"), dict)
            or not isinstance(obj.get("usage"), dict)
        ):
            raise ValueError
        answers, usage = obj["answers"], obj["usage"]
        model = obj.get("model")
        if not isinstance(model, str) or re.fullmatch(r"[a-z0-9][a-z0-9._:-]{0,99}", model) is None:
            raise ValueError
        if set(answers) != set(request.question_ids):
            raise ValueError
        clean: dict[str, object] = {}
        for key, answer in answers.items():
            if not isinstance(answer, dict) or set(answer) != {"type", "noul"} or answer["type"] != "noul":
                raise ValueError
            value = answer["noul"]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                raise ValueError
            clean[key] = {"type": "noul", "noul": value}
        tokens = usage.get("input_tokens")
        output = usage.get("output_tokens", 0)
        if (
            type(tokens) is not int
            or not 1 <= tokens <= 10_000_000
            or type(output) is not int
            or not 0 <= output <= 10_000_000
        ):
            raise ValueError
        return (
            canonical_json({"answers": clean, "usage": {"input_tokens": tokens, "output_tokens": output}}),
            tokens,
            model,
        )
    except Exception:
        raise NtlintProviderUnknown("NTLINT_RESPONSE_INVALID") from None


class NtlintTypesafeSender:
    """One request, one Sentinel permit, no retries or raw response forwarding."""

    def __init__(
        self,
        *,
        proxy_url: str,
        sentinel: SentinelPort,
        authority: NtlintSendAuthority,
        resolve_credential: Callable[[Claim], Awaitable[Credential | None]],
        timeout_s: float = 15.0,
    ) -> None:
        if (
            config.profile() == "production"
            or not proxy_url
            or sentinel is None
            or authority is None
            or not callable(resolve_credential)
            or not 0 < timeout_s <= 30
        ):
            raise ValueError("ntlint Provider transport unavailable")
        self._proxy, self._sentinel, self._authority = proxy_url, sentinel, authority
        self._resolve, self._timeout = resolve_credential, timeout_s

    async def send(self, claim: Claim, intent_id: str, arguments: dict[str, Any], request_sha: str, body: bytes) -> str:
        """Return a sanitized response only after the authority settles this send."""
        started = time.monotonic()
        if public_disclosure(arguments) is None:
            raise NtlintProviderDenied("NTLINT_DISCLOSURE_INVALID")
        arguments = deepcopy(arguments)
        if public_disclosure(arguments) is None or disclosure_request_sha256(arguments) != request_sha:
            raise NtlintProviderDenied("NTLINT_DISCLOSURE_INVALID")
        request = parse_ntlint_wire_request(body, arm=arguments["arm"])
        remaining = min(self._timeout, arguments["wallMs"] / 1000) - (time.monotonic() - started)
        if remaining <= 0:
            raise NtlintProviderDenied("NTLINT_DEADLINE")
        try:
            async with asyncio.timeout(remaining):
                return await self._send_reserved(claim, intent_id, arguments, request_sha, request)
        except TimeoutError:
            raise NtlintProviderUnknown("NTLINT_DEADLINE_UNKNOWN") from None

    async def _send_reserved(
        self, claim: Claim, intent_id: str, arguments: dict[str, Any], request_sha: str, request: NtlintWireRequest
    ) -> str:
        try:
            reservation = await self._authority.reserve(claim, intent_id, request_sha, request)
        except NtlintAuthorityDenied:
            raise NtlintProviderDenied("NTLINT_AUTHORITY_DENIED") from None
        except Exception:
            raise NtlintProviderUnknown("NTLINT_RESERVATION_UNKNOWN") from None
        if not isinstance(reservation, str) or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", reservation) is None:
            raise NtlintProviderUnknown("NTLINT_RESERVATION_UNKNOWN")
        sending = False
        try:
            credential = await self._resolve(claim)
            if (
                not isinstance(credential, Credential)
                or not isinstance(credential.header_name, str)
                or credential.header_name.lower() != "authorization"
                or not isinstance(credential.value, str)
                or not credential.value
                or len(credential.value) > 4096
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in credential.value)
            ):
                raise NtlintProviderDenied("NTLINT_CREDENTIAL_UNAVAILABLE")
            destination = Destination("https", _HOST, 443, "POST", target_path=_PATH, body_sha256=request.sha256)
            permit = await asyncio.to_thread(self._sentinel.authorize, claim, intent_id, destination)
            if not isinstance(permit, str) or re.fullmatch(r"[A-Za-z0-9._-]{1,512}", permit) is None:
                raise NtlintProviderDenied("NTLINT_EGRESS_DENIED")
            # If cancellation races the durable transition, conservatively
            # retain UNKNOWN rather than freeing a possibly active reservation.
            sending = True
            await self._authority.mark_sending(reservation)
            status, _, raw = await send_via_forward_proxy(
                self._proxy,
                identity="tool_gateway",
                permit=permit,
                method="POST",
                target_url=f"https://{_HOST}{_PATH}",
                host_header=_HOST,
                headers={"authorization": f"Bearer {credential.value}", "content-type": "application/json"},
                body=request.body,
                timeout_s=self._timeout,
                max_response_bytes=_MAX_BODY,
            )
            if status != 200:
                raise NtlintProviderUnknown("NTLINT_PROVIDER_RESPONSE_UNKNOWN")
            response, tokens, model = _validated_response(raw, request)
            if tokens > arguments["maxInputTokens"]:
                raise NtlintProviderUnknown("NTLINT_USAGE_EXCEEDED")
            await self._authority.settle(reservation, "CONFIRMED", tokens, model)
            return response
        except asyncio.CancelledError:
            try:
                await asyncio.wait_for(
                    asyncio.shield(
                        self._authority.settle(reservation, "UNKNOWN" if sending else "NOT_SENT", None, None)
                    ),
                    timeout=5,
                )
            except Exception:
                raise NtlintProviderUnknown("NTLINT_SETTLEMENT_UNKNOWN") from None
            raise
        except Exception as exc:
            post_send = sending and not (isinstance(exc, ForwardProxyError) and not exc.post_send)
            try:
                await self._authority.settle(reservation, "UNKNOWN" if post_send else "NOT_SENT", None, None)
            except Exception:
                raise NtlintProviderUnknown("NTLINT_SETTLEMENT_UNKNOWN") from None
            if post_send:
                raise NtlintProviderUnknown("NTLINT_SEND_UNKNOWN") from None
            raise NtlintProviderDenied("NTLINT_SEND_DENIED") from None
