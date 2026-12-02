"""Canonical one-shot source channel fence; no Provider or egress is enabled."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from aiagent_core import control
from aiagent_domain import uuid7
from aiagent_gateways.execution_artifacts import ExecutionArtifactError
from aiagent_gateways.execution_capture_proof import HmacCaptureVerifier
from aiagent_gateways.execution_lifecycle import ExecutionLifecycle
from psycopg.errors import InsufficientPrivilege
from test_verified_workspace_pg import prepared_execution_fixture
from test_verified_workspace_pg import verified_setup as _verified_setup  # noqa: F401

pytestmark = pytest.mark.pg


def test_channel_consumption_is_scoped_expiring_and_one_shot(dbs, request):
    setup = request.getfixturevalue("_verified_setup")
    _, _, manifest, _, receipt, _, _ = setup

    def check(claim, prepared, _snapshot, _parent):
        db = dbs["tool_gateway"]
        lifecycle = ExecutionLifecycle(db, claim, HmacCaptureVerifier(db, b"c" * 32))
        ticket = lifecycle.issue_source_session(prepared, manifest, receipt, b"t" * 32, deadline=time.monotonic() + 10)
        session = ticket["payload"]["session"]

        with pytest.raises(InsufficientPrivilege), db.tx(tenant=claim.tenant_id) as connection:
            connection.execute(
                "UPDATE agent.execution_source_sessions SET ntlint_channel_consumed_at=NULL WHERE session_id=%s",
                (session,),
            )
        with pytest.raises(InsufficientPrivilege), dbs["runtime"].tx(tenant=claim.tenant_id) as connection:
            connection.execute(
                "SELECT agent.ntlint_consume_source_channel(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (*lifecycle._scope(_snapshot.workspace_id, prepared.id), prepared.binding_sha256, session),
            )

        def consume(session_id=session):
            lifecycle.consume_ntlint_channel(prepared, session_id, deadline=time.monotonic() + 10)

        with pytest.raises(ExecutionArtifactError, match="NTLINT_CHANNEL_UNAVAILABLE"):
            consume(uuid7())
        wrong_owner = ExecutionLifecycle(db, replace(claim, owner_user_id=uuid7()), HmacCaptureVerifier(db, b"c" * 32))
        with pytest.raises(control.ControlError):
            wrong_owner.consume_ntlint_channel(prepared, session, deadline=time.monotonic() + 10)
        stale_lease = ExecutionLifecycle(
            db, replace(claim, lease_epoch=claim.lease_epoch + 1), HmacCaptureVerifier(db, b"c" * 32)
        )
        with pytest.raises(control.ControlError):
            stale_lease.consume_ntlint_channel(prepared, session, deadline=time.monotonic() + 10)
        with pytest.raises(ExecutionArtifactError, match="NTLINT_CHANNEL_UNAVAILABLE"):
            lifecycle.consume_ntlint_channel(
                replace(prepared, binding_sha256="f" * 64), session, deadline=time.monotonic() + 10
            )
        dbs["owner"].one(
            "UPDATE agent.runs SET cancel_requested=true WHERE tenant_id=%s AND id=%s RETURNING id",
            (claim.tenant_id, claim.run_id),
        )
        with pytest.raises((control.ControlError, ExecutionArtifactError)):
            consume()
        dbs["owner"].one(
            "UPDATE agent.runs SET cancel_requested=false WHERE tenant_id=%s AND id=%s RETURNING id",
            (claim.tenant_id, claim.run_id),
        )

        dbs["owner"].one(
            "UPDATE agent.execution_source_sessions SET expires_at=%s WHERE tenant_id=%s AND execution_id=%s RETURNING session_id",
            (datetime.now(UTC) - timedelta(seconds=1), claim.tenant_id, prepared.id),
        )
        with pytest.raises(ExecutionArtifactError, match="NTLINT_CHANNEL_UNAVAILABLE"):
            consume()
        dbs["owner"].one(
            "UPDATE agent.execution_source_sessions SET expires_at=%s WHERE tenant_id=%s AND execution_id=%s RETURNING session_id",
            (datetime.now(UTC) + timedelta(seconds=30), claim.tenant_id, prepared.id),
        )

        def attempt():
            try:
                consume()
                return "consumed"
            except ExecutionArtifactError:
                return "denied"

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(lambda _: attempt(), range(2))) == ["consumed", "denied"]
        with pytest.raises(ExecutionArtifactError, match="NTLINT_CHANNEL_UNAVAILABLE"):
            consume()

    prepared_execution_fixture(dbs, setup, on_prepared=check)
