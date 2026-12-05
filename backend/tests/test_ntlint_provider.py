"""Single-send adapter tests; all approvals, credentials and proxy are synthetic."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace

import pytest
from aiagent_connectors.contracts import ConnectorScope
from aiagent_core.control import Claim
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import ProjectionFile, ProjectionManifest
from aiagent_development.contracts import ProjectScope
from aiagent_development.ntlint_disclosure import disclosure_request, disclosure_request_sha256
from aiagent_development.ntlint_scan_recipe import ntlint_scan_recipe
from aiagent_gateways.ntlint_provider import (
    ConnectorNtlintCredentialResolver,
    NtlintAuthorityDenied,
    NtlintCredentialResolver,
    NtlintProviderDenied,
    NtlintProviderUnknown,
    NtlintTypesafeSender,
    parse_ntlint_wire_request,
)
from aiagent_mcp_adapter.config import ProviderConfig
from aiagent_mcp_adapter.credentials import RefusingCredentialBroker, StaticCredentialBroker
from aiagent_mcp_adapter.transport import Credential


def setup_request():
    claim = Claim("tenant", "owner", "task", "run", 1, 1, "worker", 1)
    scope = ProjectScope("tenant", "owner", "project", "workspace", "example/repo", "feat/a", "a" * 40, "1")
    manifest = ProjectionManifest(
        Identity("tenant", "owner", "binding", "1", "b" * 40),
        "c" * 40,
        (ProjectionFile("tests/test_a.py", "d" * 40, "e" * 64, 20),),
        20,
        Coverage.PARTIAL,
        (),
        "ntlint-selected-v1",
    )
    args = disclosure_request(
        scope,
        manifest,
        ntlint_scan_recipe(manifest, ("tests/test_a.py",), arm="bare"),
        snapshot_id="snapshot",
        max_input_tokens=1000,
        max_cost_micro_usd=2500,
        wall_ms=30000,
        toolchain_sha256="f" * 64,
        image_digest="sha256:" + "1" * 64,
    )
    question = {
        "type": "noul",
        "instructions": {
            "task": "judge",
            "statement": "claim",
            "subject": "q0000",
            "test": "test_a",
            "lines": "1-2",
            "facts": {"assertions": 1, "skip": None, "nestedAssertions": False},
            "code": "synthetic private source",
        },
        "criteria": {"true": "yes", "false": "no"},
    }
    body = json.dumps({"model": "jev-latest", "state": "", "questions": {"q0000": question}}).encode()
    return claim, args, disclosure_request_sha256(args), body


class FixtureAuthority:
    """Fake only: not a canonical approval, ledger or budget implementation."""

    def __init__(self, claim, request_sha, *, deny=False, intent_id="intent"):
        self.claim, self.request_sha, self.deny, self.intent_id = claim, request_sha, deny, intent_id
        self.used = False
        self.events = []

    async def reserve(self, claim, intent_id, request_sha, request):
        if (
            self.deny
            or self.used
            or claim != self.claim
            or intent_id != self.intent_id
            or request_sha != self.request_sha
        ):
            raise NtlintAuthorityDenied("fixture denied")
        self.used = True
        self.events.append(("reserve", request.sha256, len(request.body)))
        return "reservation"

    async def mark_sending(self, reservation_id):
        assert reservation_id == "reservation"
        self.events.append(("sending",))

    async def settle(self, reservation_id, outcome, input_tokens, model):
        assert reservation_id == "reservation"
        self.events.append((outcome, input_tokens, model))


class FixtureSentinel:
    def __init__(self, *, deny=False):
        self.deny = deny
        self.destinations = []

    def authorize(self, claim, intent_id, destination):
        if self.deny:
            raise ValueError("fixture deny")
        self.destinations.append(destination)
        return "fixture.permit"


async def credential(_claim):
    return Credential("Authorization", "synthetic-key")


@pytest.mark.asyncio
async def test_existing_credential_broker_binding_and_refusing_default(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    claim, _, _, _ = setup_request()
    provider = ProviderConfig(
        provider_id="typesafe",
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        display_name="fixture",
        endpoint="https://api.typesafe.ai/v1/systemone",
        enabled=True,
        auth_mode="bearer",
        credential_binding_ref="fixture-binding",
        credential_version=1,
    )
    resolver = NtlintCredentialResolver(
        StaticCredentialBroker({"typesafe": Credential("Authorization", "synthetic-key", version=1)}), provider
    )
    result = await resolver(claim)
    assert result is not None and result.version == 1 and "synthetic-key" not in repr(result)
    with pytest.raises(NtlintProviderDenied):
        await resolver(replace(claim, owner_user_id="other"))
    with pytest.raises(NtlintProviderDenied):
        await NtlintCredentialResolver(RefusingCredentialBroker(), provider)(claim)


@pytest.mark.asyncio
async def test_connector_credential_broker_binding_is_owner_origin_scope_and_version_bound():
    claim, _, _, _ = setup_request()
    scope = ConnectorScope(claim.tenant_id, claim.owner_user_id, "workspace")
    calls = []

    class Broker:
        async def build_auth_headers(self, scope, credential_ref, **kwargs):
            calls.append((scope, credential_ref, kwargs))
            return {"Authorization": "Bearer connector-secret"}, 7

    resolver = ConnectorNtlintCredentialResolver(
        Broker(),
        scope=scope,
        resolve_scope=lambda _claim: scope,
        credential_ref="opaque-credential-ref",
        expected_secret_version=7,
    )
    credential = await resolver(claim)
    assert credential == Credential("Authorization", "connector-secret", version=7)
    assert calls[0][1] == "opaque-credential-ref"
    assert calls[0][2] == {
        "provider_id": "typesafe-jev",
        "bound_origin": "https://api.typesafe.ai",
        "required_scope": "ntlint:scan",
        "credential_type": "api_key",
    }
    with pytest.raises(NtlintProviderDenied, match="CREDENTIAL_SCOPE"):
        await resolver(replace(claim, owner_user_id="other"))

    other_workspace = ConnectorNtlintCredentialResolver(
        Broker(),
        scope=scope,
        resolve_scope=lambda _claim: ConnectorScope(claim.tenant_id, claim.owner_user_id, "another-workspace"),
        credential_ref="opaque-credential-ref",
        expected_secret_version=7,
    )
    with pytest.raises(NtlintProviderDenied, match="CREDENTIAL_SCOPE"):
        await other_workspace(claim)

    class WrongVersion(Broker):
        async def build_auth_headers(self, scope, credential_ref, **kwargs):
            return {"Authorization": "Bearer connector-secret"}, 8

    stale = ConnectorNtlintCredentialResolver(
        WrongVersion(),
        scope=scope,
        resolve_scope=lambda _claim: scope,
        credential_ref="opaque-credential-ref",
        expected_secret_version=7,
    )
    with pytest.raises(NtlintProviderDenied, match="CREDENTIAL_UNAVAILABLE"):
        await stale(claim)


async def start_proxy(*, reset=False, status=200, tokens=10, model="jev-fixture-v1"):
    seen = []

    async def serve(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        body = await reader.readexactly(int(headers["Content-Length"]))
        seen.append((lines[0], headers, body))
        if not reset:
            question_ids = json.loads(body)["questions"]
            payload = json.dumps(
                {
                    "answers": {key: {"type": "noul", "noul": 0.8} for key in question_ids},
                    "usage": {"input_tokens": tokens, "output_tokens": 0},
                    "model": model,
                    "ignored": "do-not-return",
                }
            ).encode()
            writer.write(
                f"HTTP/1.1 {status} OK\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
                + payload
            )
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, f"http://127.0.0.1:{port}", seen


def test_wire_validation_rejects_bare_state_duplicates_and_unknown_fields():
    _, _, _, body = setup_request()
    assert parse_ntlint_wire_request(body, arm="bare").sha256 == hashlib.sha256(body).hexdigest()
    obj = json.loads(body)
    for altered in ({**obj, "state": "private"}, {**obj, "assets": {}}, {**obj, "model": "other"}):
        with pytest.raises(NtlintProviderDenied):
            parse_ntlint_wire_request(json.dumps(altered).encode(), arm="bare")
    with pytest.raises(NtlintProviderDenied):
        parse_ntlint_wire_request(json.dumps({**obj, "state": "private"}).encode(), arm="file")
    with pytest.raises(NtlintProviderDenied):
        parse_ntlint_wire_request(b'{"model":"jev-latest","model":"evil"}', arm="bare")


def test_production_sender_is_unavailable(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    claim, _, digest, _ = setup_request()
    with pytest.raises(ValueError, match="unavailable"):
        NtlintTypesafeSender(
            proxy_url="http://127.0.0.1:1",
            sentinel=FixtureSentinel(),
            authority=FixtureAuthority(claim, digest),
            resolve_credential=credential,
        )


@pytest.mark.asyncio
async def test_one_send_uses_fixed_destination_and_returns_only_sanitized_response(monkeypatch):
    monkeypatch.setenv("AIAGENT_PROFILE", "test")
    claim, args, digest, body = setup_request()
    authority, sentinel = FixtureAuthority(claim, digest), FixtureSentinel()
    provider = ProviderConfig(
        provider_id="typesafe",
        tenant_id=claim.tenant_id,
        owner_user_id=claim.owner_user_id,
        display_name="fixture",
        endpoint="https://api.typesafe.ai/v1/systemone",
        enabled=True,
        auth_mode="bearer",
        credential_binding_ref="fixture-binding",
        credential_version=1,
    )
    resolver = NtlintCredentialResolver(
        StaticCredentialBroker({"typesafe": Credential("Authorization", "synthetic-key", version=1)}), provider
    )
    server, proxy, seen = await start_proxy()
    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy, sentinel=sentinel, authority=authority, resolve_credential=resolver
        )
        response = await sender.send(claim, "intent", args, digest, body)
        assert json.loads(response) == {
            "answers": {"q0000": {"type": "noul", "noul": 0.8}},
            "usage": {"input_tokens": 10, "output_tokens": 0},
        }
        assert (
            "do-not-return" not in response
            and "synthetic-key" not in response
            and "synthetic private source" not in response
        )
        assert len(seen) == 1 and seen[0][0] == "POST https://api.typesafe.ai/v1/systemone HTTP/1.1"
        assert seen[0][1]["authorization"] == "Bearer synthetic-key" and seen[0][2] == body
        assert sentinel.destinations[0].body_sha256 == hashlib.sha256(body).hexdigest()
        assert authority.events[-1] == ("CONFIRMED", 10, "jev-fixture-v1")
        with pytest.raises(NtlintProviderDenied):
            await sender.send(claim, "intent", args, digest, body)
        assert len(seen) == 1
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_authority_can_reject_out_of_scope_body_before_credentials_or_egress():
    claim, args, digest, body = setup_request()

    class ScopeAuthority(FixtureAuthority):
        async def reserve(self, claim, intent_id, request_sha, request):
            assert request.body == body
            assert request.sha256 == hashlib.sha256(body).hexdigest()
            assert "synthetic private source" not in repr(request)
            raise NtlintAuthorityDenied("source outside approved scope")

    async def forbidden_credential(_claim):
        pytest.fail("credential must not be resolved before scope authorization")

    sentinel = FixtureSentinel()
    server, proxy, seen = await start_proxy()
    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy,
            sentinel=sentinel,
            authority=ScopeAuthority(claim, digest),
            resolve_credential=forbidden_credential,
        )
        with pytest.raises(NtlintProviderDenied, match="NTLINT_AUTHORITY_DENIED"):
            await sender.send(claim, "intent", args, digest, body)
        assert not seen and not sentinel.destinations
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["authority", "owner", "sentinel", "credential", "hash"])
async def test_denial_never_contacts_proxy(mode):
    claim, args, digest, body = setup_request()
    authority, sentinel = (
        FixtureAuthority(claim, digest, deny=mode == "authority"),
        FixtureSentinel(deny=mode == "sentinel"),
    )
    server, proxy, seen = await start_proxy()
    try:

        async def missing_credential(_claim):
            return None

        sender = NtlintTypesafeSender(
            proxy_url=proxy,
            sentinel=sentinel,
            authority=authority,
            resolve_credential=missing_credential if mode == "credential" else credential,
        )
        with pytest.raises(NtlintProviderDenied):
            await sender.send(
                replace(claim, owner_user_id="other") if mode == "owner" else claim,
                "intent",
                args,
                "0" * 64 if mode == "hash" else digest,
                body,
            )
        assert not seen
        if mode in ("sentinel", "credential"):
            assert authority.events[-1] == ("NOT_SENT", None, None)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_cancellation_during_sending_fence_keeps_unknown_reservation():
    claim, args, digest, body = setup_request()
    entered = asyncio.Event()

    class BlockingAuthority(FixtureAuthority):
        async def mark_sending(self, reservation_id):
            entered.set()
            await asyncio.Event().wait()

    authority, sentinel = BlockingAuthority(claim, digest), FixtureSentinel()
    server, proxy, seen = await start_proxy()
    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy, sentinel=sentinel, authority=authority, resolve_credential=credential
        )
        task = asyncio.create_task(sender.send(claim, "intent", args, digest, body))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not seen and authority.events[-1] == ("UNKNOWN", None, None)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_wall_deadline_covers_credential_resolution():
    claim, args, _, body = setup_request()
    args = {**args, "wallMs": 25}
    digest = disclosure_request_sha256(args)
    authority, sentinel = FixtureAuthority(claim, digest), FixtureSentinel()
    server, proxy, seen = await start_proxy()

    async def slow_credential(_claim):
        await asyncio.Event().wait()
        return None

    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy, sentinel=sentinel, authority=authority, resolve_credential=slow_credential
        )
        with pytest.raises(NtlintProviderUnknown, match="DEADLINE"):
            await sender.send(claim, "intent", args, digest, body)
        assert not seen and authority.events[-1] == ("NOT_SENT", None, None)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_lost_reservation_ack_is_unknown_and_never_sends():
    claim, args, digest, body = setup_request()

    class LostAckAuthority(FixtureAuthority):
        async def reserve(self, *arguments):
            await super().reserve(*arguments)
            raise RuntimeError("synthetic lost acknowledgement")

    authority, sentinel = LostAckAuthority(claim, digest), FixtureSentinel()
    server, proxy, seen = await start_proxy()
    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy, sentinel=sentinel, authority=authority, resolve_credential=credential
        )
        with pytest.raises(NtlintProviderUnknown, match="RESERVATION"):
            await sender.send(claim, "intent", args, digest, body)
        assert authority.used and not seen and not sentinel.destinations
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["reset", "status", "usage", "zero", "model"])
async def test_uncertain_or_over_budget_result_is_not_retried(mode):
    claim, args, digest, body = setup_request()
    authority, sentinel = FixtureAuthority(claim, digest), FixtureSentinel()
    server, proxy, seen = await start_proxy(
        reset=mode == "reset",
        status=500 if mode == "status" else 200,
        tokens=1001 if mode == "usage" else 0 if mode == "zero" else 10,
        model=None if mode == "model" else "jev-fixture-v1",
    )
    try:
        sender = NtlintTypesafeSender(
            proxy_url=proxy, sentinel=sentinel, authority=authority, resolve_credential=credential
        )
        with pytest.raises(NtlintProviderUnknown):
            await sender.send(claim, "intent", args, digest, body)
        assert len(seen) == 1 and authority.events[-1] == ("UNKNOWN", None, None)
        with pytest.raises(NtlintProviderDenied):
            await sender.send(claim, "intent", args, digest, body)
        assert len(seen) == 1
    finally:
        server.close()
        await server.wait_closed()
