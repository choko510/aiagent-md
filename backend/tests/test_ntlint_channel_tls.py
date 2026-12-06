"""Mutual TLS is required before ntlint channel frames are exchanged."""

from __future__ import annotations

import asyncio
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta

import pytest
from aiagent_sandbox.ntlint_channel import (
    NtlintChannelClient,
    NtlintChannelError,
    require_ntlint_tls,
    serve_ntlint_channel,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from test_ntlint_channel import context


def _tls_contexts(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    server = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server.load_cert_chain(cert_file, key_file)
    server.load_verify_locations(cert_file)
    server.verify_mode = ssl.CERT_REQUIRED
    client = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(cert_file))
    client.load_cert_chain(cert_file, key_file)
    return server, client


@pytest.mark.asyncio
async def test_mutual_tls_channel_and_hostname_verification(tmp_path):
    server_tls, client_tls = _tls_contexts(tmp_path)
    ctx = context()
    revoked, seen, tasks = asyncio.Event(), [], []
    deadline = time.monotonic() + 15

    async def consume(_session):
        return None

    async def send(body):
        seen.append(body)
        return "{}"

    async def handle(reader, writer):
        require_ntlint_tls(writer, server_side=True)
        await serve_ntlint_channel(
            reader, writer, ctx, consume=consume, send=send, active=lambda: True, revoked=revoked, deadline=deadline
        )

    def connected(reader, writer):
        task = asyncio.create_task(handle(reader, writer))
        tasks.append(task)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, ssl=server_tls)
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client_tls, server_hostname="localhost")
        client = NtlintChannelClient(reader, writer, ctx, active=lambda: True, revoked=revoked, deadline=deadline)
        assert await client.send(b"private source") == "{}"
        await client.close()
        assert seen == [b"private source"]
        client_tls.check_hostname = False
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=client_tls, server_hostname="localhost")
        with pytest.raises(NtlintChannelError, match="TLS_REQUIRED"):
            NtlintChannelClient(reader, writer, ctx, active=lambda: True, revoked=revoked, deadline=deadline)
        writer.close()
        await writer.wait_closed()
        client_tls.check_hostname = True
        with pytest.raises(ssl.SSLCertVerificationError):
            await asyncio.open_connection("127.0.0.1", port, ssl=client_tls, server_hostname="wrong.invalid")
    finally:
        server.close()
        await server.wait_closed()
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_plaintext_is_denied_outside_explicit_test_fixture(monkeypatch):
    left, right = socket.socketpair()
    left.setblocking(False)
    right.setblocking(False)
    (_, writer), (_, peer) = await asyncio.open_connection(sock=left), await asyncio.open_connection(sock=right)
    try:
        monkeypatch.setenv("AIAGENT_PROFILE", "production")
        monkeypatch.setenv("AIAGENT_NTLINT_BRIDGE_FIXTURE", "1")
        with pytest.raises(NtlintChannelError, match="TLS_REQUIRED"):
            require_ntlint_tls(writer, server_side=False, allow_plaintext_fixture=True)
        monkeypatch.setenv("AIAGENT_PROFILE", "test")
        with pytest.raises(NtlintChannelError, match="TLS_REQUIRED"):
            require_ntlint_tls(writer, server_side=False)
        require_ntlint_tls(writer, server_side=False, allow_plaintext_fixture=True)
    finally:
        writer.close()
        peer.close()
        await writer.wait_closed()
        await peer.wait_closed()
