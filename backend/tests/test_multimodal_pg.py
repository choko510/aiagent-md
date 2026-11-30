"""PostgreSQL store integration: RLS, owner isolation, idempotency, lease CAS."""

from __future__ import annotations

import hashlib
import threading
import time
import uuid

import pytest
from aiagent_core import admin
from aiagent_multimodal.errors import MmiError
from aiagent_multimodal.store import PostgresStore, Principal, UploadSession


def _principal(tenant: dict[str, str]) -> Principal:
    return Principal(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])


def _upload(store: PostgresStore, principal: Principal, *, key: str = "u1") -> str:
    upload_id = str(uuid.uuid4())
    return store.create_upload(
        principal,
        upload_id=upload_id,
        original_filename="x.csv",
        declared_media_type="text/csv",
        expected_bytes=4,
        content_sha256=hashlib.sha256(b"a,b\n").hexdigest(),
        idempotency_key=key,
        expires_at="2030-01-01T00:00:00Z",
    ).id


def test_postgres_roundtrip_and_owner_isolation(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal)
    assert store.get_upload(principal, upload_id) is not None
    store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    artifact_id = str(uuid.uuid4())
    artifact = store.complete_upload(
        principal,
        upload_id=upload_id,
        artifact_id=artifact_id,
        detected_format="csv",
        storage_key=f"{principal.tenant_id}/{artifact_id}.bin",
        content_sha256=hashlib.sha256(b"a,b\n").hexdigest(),
        byte_length=4,
        expires_at="2030-01-01T00:00:00Z",
    )
    assert artifact.quarantine_state == "quarantined"
    admitted = store.admit_artifact(principal, artifact_id)
    assert admitted.quarantine_state == "admitted"

    other_user = admin.add_user(pg.owner, tenant["tenantId"])
    other = Principal(other_user["tenantId"], other_user["userId"], other_user["workspaceId"])
    assert store.get_artifact(other, artifact_id) is None
    with pytest.raises(MmiError):
        store.admit_artifact(other, artifact_id)

    job_id = str(uuid.uuid4())
    job = store.create_job(
        principal,
        job_id=job_id,
        artifact_id=artifact_id,
        parse_key="b" * 64,
        request_sha256="c" * 64,
        request={
            "version": "1.0",
            "sourceArtifactId": artifact_id,
            "source": {"kind": "user_upload", "acquiredAt": "2026-01-01T00:00:00Z"},
            "requestedFields": ["amount"],
            "preferredLocale": None,
            "allowLocalOcr": False,
            "allowExternalVision": False,
            "idempotencyKey": "r",
            "deadlineAt": "2030-01-01T00:00:00Z",
        },
        expires_at="2030-01-01T00:00:00Z",
    )
    assert job.status == "queued"
    claimed = store.claim_job(principal, job_id, lease_owner="worker-a", lease_seconds=60)
    assert claimed.lease_epoch == 1
    assert (
        store.finish_job(
            principal,
            job_id,
            lease_owner="worker-b",
            lease_epoch=claimed.lease_epoch,
            outcome={},
            document=None,
            error_code=None,
        )
        is False
    )
    assert (
        store.finish_job(
            principal,
            job_id,
            lease_owner="worker-a",
            lease_epoch=claimed.lease_epoch,
            outcome={"version": "1.0"},
            document={"sourceArtifactId": artifact_id},
            error_code=None,
        )
        is True
    )
    latest = store.latest_job(principal, artifact_id)
    assert latest is not None and latest.status == "succeeded"
    assert latest.document == {"sourceArtifactId": artifact_id}


def test_postgres_idempotent_upload_replay(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    first = _upload(store, principal, key="same")
    second = _upload(store, principal, key="same")
    assert first == second
    assert store.get_upload(principal, first) is not None


def _admitted_artifact(store: PostgresStore, principal: Principal, *, key: str) -> str:
    upload_id = _upload(store, principal, key=key)
    store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    artifact_id = str(uuid.uuid4())
    store.complete_upload(
        principal,
        upload_id=upload_id,
        artifact_id=artifact_id,
        detected_format="csv",
        storage_key=f"{principal.tenant_id}/{artifact_id}.bin",
        content_sha256=hashlib.sha256(b"a,b\n").hexdigest(),
        byte_length=4,
        expires_at="2030-01-01T00:00:00Z",
    )
    return store.admit_artifact(principal, artifact_id).id


def _queued_job(store: PostgresStore, principal: Principal, artifact_id: str, *, key: str) -> str:
    job_id = str(uuid.uuid4())
    store.create_job(
        principal,
        job_id=job_id,
        artifact_id=artifact_id,
        parse_key=key,
        request_sha256="c" * 64,
        request={"version": "1.0"},
        expires_at="2030-01-01T00:00:00Z",
    )
    return job_id


def test_postgres_chunk_replay_and_conflict(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal, key="chunks")
    first = store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    assert first.received_bytes == 4 and first.chunk_count == 1
    replay = store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    assert replay.received_bytes == 4 and replay.chunk_count == 1
    assert store.get_chunk(principal, upload_id, 0) == (4, "a" * 64)
    with pytest.raises(MmiError) as conflict:
        store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="b" * 64)
    assert conflict.value.code == "CHUNK_CONFLICT"
    assert store.get_upload(principal, upload_id).received_bytes == 4


def test_postgres_chunk_transaction_serializes_writers(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal, key="lock")
    entered = threading.Event()
    failure: list[BaseException] = []

    def second_writer() -> None:
        entered.set()
        try:
            with store.chunk_transaction(principal, upload_id, 0) as chunk:
                chunk.append(byte_length=4, chunk_sha256="a" * 64)
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            failure.append(exc)

    with store.chunk_transaction(principal, upload_id, 0) as chunk:
        assert chunk.get() is None
        writer = threading.Thread(target=second_writer)
        writer.start()
        assert entered.wait(2)
        time.sleep(0.2)
        assert writer.is_alive()
        assert store.get_chunk(principal, upload_id, 0) is None
    writer.join(5)
    assert not writer.is_alive()
    assert failure == []
    assert store.get_chunk(principal, upload_id, 0) == (4, "a" * 64)


def test_postgres_direct_append_cannot_bypass_chunk_lock(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal, key="direct-lock")
    entered = threading.Event()
    outcome: list[BaseException | UploadSession] = []

    def writer() -> None:
        entered.set()
        try:
            outcome.append(
                store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            outcome.append(exc)

    with store.chunk_transaction(principal, upload_id, 0) as chunk:
        assert chunk.get() is None
        thread = threading.Thread(target=writer)
        thread.start()
        assert entered.wait(2)
        time.sleep(0.2)
        assert thread.is_alive()
    thread.join(5)
    assert not thread.is_alive()
    assert not isinstance(outcome[0], BaseException), outcome
    assert store.get_chunk(principal, upload_id, 0) == (4, "a" * 64)


def test_postgres_lock_timeout_is_a_typed_retryable_error(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal, key="timeout")
    with store.chunk_transaction(principal, upload_id, 0):
        with pytest.raises(MmiError) as timeout:
            store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    assert timeout.value.code == "STALE_LEASE"
    assert timeout.value.retryable is True
    assert timeout.value.http_status == 503


def test_postgres_complete_upload_is_cross_process_fenced(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    upload_id = _upload(store, principal, key="finalize")
    store.append_chunk(principal, upload_id=upload_id, index=0, byte_length=4, chunk_sha256="a" * 64)
    entered = threading.Event()
    outcome: list[BaseException | str] = []

    def finalize() -> None:
        entered.set()
        artifact_id = str(uuid.uuid4())
        try:
            artifact = store.complete_upload(
                principal,
                upload_id=upload_id,
                artifact_id=artifact_id,
                detected_format="csv",
                storage_key=f"{principal.tenant_id}/{artifact_id}.bin",
                content_sha256=hashlib.sha256(b"a,b\n").hexdigest(),
                byte_length=4,
                expires_at="2030-01-01T00:00:00Z",
            )
            outcome.append(artifact.id)
        except BaseException as exc:  # pragma: no cover - asserted below
            outcome.append(exc)

    with store.db.tx(principal.tenant_id) as c:
        c.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"finalize:{principal.tenant_id}:{upload_id}",),
        )
        writer = threading.Thread(target=finalize)
        writer.start()
        assert entered.wait(2)
        time.sleep(0.2)
        assert writer.is_alive()
    writer.join(5)
    assert not writer.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], str)


def test_postgres_expired_lease_and_revocation_fence(pg, tenant) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    artifact_id = _admitted_artifact(store, principal, key="lease")
    job_id = _queued_job(store, principal, artifact_id, key="d" * 64)
    claimed = store.claim_job(principal, job_id, lease_owner="worker-a", lease_seconds=60)
    assert claimed.lease_epoch == 1
    with store.db.tx(principal.tenant_id) as c:
        c.execute(
            "UPDATE agent.mmi_parse_jobs SET lease_expires_at=now()-interval '1 second' WHERE tenant_id=%s AND id=%s",
            (principal.tenant_id, job_id),
        )
    assert (
        store.finish_job(
            principal,
            job_id,
            lease_owner="worker-a",
            lease_epoch=claimed.lease_epoch,
            outcome={"status": "complete"},
            document={"sourceArtifactId": artifact_id},
            error_code=None,
        )
        is False
    )
    reclaimed = store.claim_job(principal, job_id, lease_owner="worker-b", lease_seconds=60)
    assert reclaimed.lease_epoch == 2
    store.revoke_artifact(principal, artifact_id)
    assert (
        store.finish_job(
            principal,
            job_id,
            lease_owner="worker-b",
            lease_epoch=reclaimed.lease_epoch,
            outcome={"status": "complete"},
            document={"sourceArtifactId": artifact_id},
            error_code=None,
        )
        is False
    )
    after = store.get_job(principal, job_id)
    assert after is not None
    assert after.status == "cancelled"
    assert after.outcome is None and after.document is None
    assert store.get_artifact(principal, artifact_id).quarantine_state == "revoked"


def test_postgres_active_scope_blocks_upload_and_reads(pg, tenant, dbs) -> None:
    store = PostgresStore(pg.db("api", max_size=4))
    principal = _principal(tenant)
    artifact_id = _admitted_artifact(store, principal, key="scope-test")
    with dbs["owner"].tx() as c:
        c.execute(
            "UPDATE agent.workspaces SET disabled_at=now() WHERE tenant_id=%s AND id=%s",
            (principal.tenant_id, principal.workspace_id),
        )
    with pytest.raises(MmiError) as up_exc:
        _upload(store, principal, key="blocked-after-disable")
    assert up_exc.value.code == "POLICY_DENIED"
    assert store.get_artifact(principal, artifact_id) is None


def test_multimodal_tool_gateway_and_model_gateway_e2e(pg, tenant, dbs, tmp_path) -> None:
    import asyncio

    from aiagent_core import commands, control
    from aiagent_core.commands import Scope
    from aiagent_gateways.model_gateway import ModelGateway, Route, SealedModelRequest
    from aiagent_gateways.multimodal_executor import MultimodalToolExecutor
    from aiagent_gateways.providers import FakeModelProvider
    from aiagent_gateways.tool_gateway import ToolGateway
    from aiagent_multimodal.blobstore import QuarantineBlobStore
    from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
    from aiagent_multimodal.limits import MmiLimits
    from aiagent_multimodal.pipeline import InProcessParserExecutor
    from aiagent_multimodal.service import MultimodalService

    csv_bytes = "item,price\napple,\u00a5100\n".encode()
    digest = hashlib.sha256(csv_bytes).hexdigest()
    limits = MmiLimits()
    svc = MultimodalService(
        store=PostgresStore(dbs["api"]),
        blobs=QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes),
        executor=InProcessParserExecutor(),
        limits=limits,
    )
    principal = _principal(tenant)
    up = svc.begin_upload(
        principal,
        original_filename="price.csv",
        declared_media_type="text/csv",
        expected_bytes=len(csv_bytes),
        content_sha256=digest,
        idempotency_key="gw-e2e",
    )
    svc.put_chunk(principal, up["uploadId"], 0, csv_bytes, digest)
    art = svc.complete_upload(principal, up["uploadId"])
    artifact_id = str(art["artifactId"])
    job = svc.start_parse(
        principal,
        artifact_id,
        request=MmiRequestV1(
            source_artifact_id=artifact_id,
            source=MmiSource(kind="user_upload", acquired_at="2026-01-01T00:00:00Z"),
            requested_fields=("amount",),
            idempotency_key="gw-parse",
            deadline_at="2030-01-01T00:00:00Z",
        ),
        idempotency_key="gw-parse",
    )
    svc.run_job(principal, job.id)

    ids = commands.submit_task(
        dbs["api"],
        Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]),
        "Read the uploaded CSV price list.",
    )
    claim = control.claim_run(dbs["runtime"], tenant["tenantId"], ids["runId"], "w-mmi")

    mmi_exec = MultimodalToolExecutor(dbs["tool_gateway"])
    listed = mmi_exec.list_run_artifacts(claim)
    assert any(item["artifactId"] == artifact_id for item in listed)

    mg = ModelGateway(
        dbs["model_gateway"],
        {"fake": FakeModelProvider()},
        {"fake-gateway": [Route("fake", "f")]},
    )
    main_req = SealedModelRequest.from_wire(
        {
            "claim": claim.to_wire(),
            "stream": "main",
            "system": "s",
            "model": "fake-gateway",
            "messages": [{"kind": "user", "content": "What is the apple price?"}],
            "tools": ["search", "send_message", "ingest_file_readonly"],
        }
    )
    res = asyncio.run(mg.complete(main_req))
    assert res["message"]["kind"] == "assistant"

    sub_req = SealedModelRequest.from_wire(
        {
            "claim": claim.to_wire(),
            "stream": "subagent:researcher",
            "system": "s",
            "model": "fake-gateway",
            "messages": [{"kind": "user", "content": "Delegate read"}],
            "tools": ["search", "ingest_file_readonly"],
        }
    )
    with pytest.raises(Exception, match="TOOL_SURFACE"):
        asyncio.run(mg.complete(sub_req))

    tg = ToolGateway(dbs["tool_gateway"], {"multimodal": mmi_exec})
    call_id = "mmi_call_1"
    args = {"artifactId": artifact_id, "question": "What is the price of apple?"}
    with dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": call_id, "name": "ingest_file_readonly", "args": args}],
            },
            writer="model_gateway",
            stream="main",
        )
    out = asyncio.run(tg.submit(claim, call_id, "ingest_file_readonly", args))
    assert out["status"] == "DONE", out
    assert out["result"]["untrustedData"] is True
    assert out["result"]["artifactId"] == artifact_id
    assert out["result"]["grounded"]["status"] in ("confirmed", "conditional")
    assert out["result"]["grounded"]["citations"]

    svc.revoke_artifact(principal, artifact_id)
    revoked_call_id = "mmi_call_after_revoke"
    with dbs["model_gateway"].tx() as c:
        control.append_head(
            c,
            claim,
            "assistant",
            {
                "kind": "assistant",
                "content": "",
                "tool_calls": [{"id": revoked_call_id, "name": "ingest_file_readonly", "args": args}],
            },
            writer="model_gateway",
            stream="main",
        )
    denied = asyncio.run(tg.submit(claim, revoked_call_id, "ingest_file_readonly", args))
    assert denied["status"] == "FAILED"
    with pytest.raises(Exception, match="TOOL_SURFACE"):
        asyncio.run(mg.complete(main_req))


def test_mmi_j03_j05_j06_production_gate_atomic_owner_quota_and_post_read_fence(
    pg, dbs, tenant, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import hashlib

    from aiagent_core import commands, control
    from aiagent_core.commands import Scope
    from aiagent_gateways.executors import ExecutorFailed
    from aiagent_gateways.executors import from_env as executors_from_env
    from aiagent_gateways.multimodal_executor import MultimodalToolExecutor
    from aiagent_multimodal.blobstore import QuarantineBlobStore
    from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
    from aiagent_multimodal.limits import MmiLimits, mmi_availability_decision
    from aiagent_multimodal.pipeline import InProcessParserExecutor
    from aiagent_multimodal.service import MultimodalService

    # MMI-J03: shared decision closes API & Gateways uniformly in production.
    assert mmi_availability_decision(profile="production") == (False, "MMI_PRODUCTION_DISABLED")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    assert "multimodal" not in executors_from_env(db=dbs["tool_gateway"])
    monkeypatch.setenv("AIAGENT_PROFILE", "test")

    # MMI-J05: Owner parallel quota is enforced atomically in PG across workspaces.
    store = PostgresStore(dbs["api"])
    limits = MmiLimits().tightened(max_parallel_per_owner=1)
    blobs = QuarantineBlobStore(tmp_path / "mmi-j05", max_file_bytes=limits.max_file_bytes)
    svc = MultimodalService(store=store, blobs=blobs, executor=InProcessParserExecutor(), limits=limits)
    ws1 = Principal(tenant["tenantId"], tenant["userId"], tenant["workspaceId"])
    with dbs["owner"].tx(tenant["tenantId"]) as c:
        row = c.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s,%s,%s) RETURNING id",
            (tenant["tenantId"], str(uuid.uuid4()), tenant["userId"]),
        ).fetchone()
        assert row is not None
        ws2_id = str(row["id"])
    ws2 = Principal(tenant["tenantId"], tenant["userId"], ws2_id)
    csv_bytes = b"item,price\napple,100\n"
    sha = hashlib.sha256(csv_bytes).hexdigest()
    up1 = svc.begin_upload(
        ws1,
        original_filename="a1.csv",
        declared_media_type="text/csv",
        expected_bytes=len(csv_bytes),
        content_sha256=sha,
        idempotency_key="j05-a1",
    )
    svc.put_chunk(ws1, up1["uploadId"], 0, csv_bytes, sha)
    art1 = svc.complete_upload(ws1, up1["uploadId"])["artifactId"]
    up2 = svc.begin_upload(
        ws2,
        original_filename="a2.csv",
        declared_media_type="text/csv",
        expected_bytes=len(csv_bytes),
        content_sha256=sha,
        idempotency_key="j05-a2",
    )
    svc.put_chunk(ws2, up2["uploadId"], 0, csv_bytes, sha)
    art2 = svc.complete_upload(ws2, up2["uploadId"])["artifactId"]
    req1 = MmiRequestV1(
        source_artifact_id=art1,
        source=MmiSource(kind="user_upload", acquired_at="2026-01-01T00:00:00Z"),
        requested_fields=("amount",),
        idempotency_key="j05-r1",
        deadline_at="2099-01-01T00:00:00Z",
    )
    req2 = MmiRequestV1(
        source_artifact_id=art2,
        source=MmiSource(kind="user_upload", acquired_at="2026-01-01T00:00:00Z"),
        requested_fields=("amount",),
        idempotency_key="j05-r2",
        deadline_at="2099-01-01T00:00:00Z",
    )
    j1 = svc.start_parse(ws1, art1, request=req1, idempotency_key="j05-j1")
    j2 = svc.start_parse(ws2, art2, request=req2, idempotency_key="j05-j2")
    store.claim_job(ws1, j1.id, lease_owner="w1", lease_seconds=60, max_parallel_per_owner=1)
    with pytest.raises(MmiError) as rate_err:
        store.claim_job(ws2, j2.id, lease_owner="w2", lease_seconds=60, max_parallel_per_owner=1)
    assert rate_err.value.code == "RATE_LIMITED"

    # MMI-J03 + J06: Production executor refuses read even if dev-admitted rows exist in PG.
    mmi_exec = MultimodalToolExecutor(dbs["tool_gateway"])
    ids = commands.submit_task(
        dbs["api"], Scope(tenant["tenantId"], tenant["userId"], tenant["workspaceId"]), "mmi prod check"
    )
    claim = control.claim_run(dbs["runtime"], tenant["tenantId"], ids["runId"], "w-prod")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    assert mmi_exec.list_run_artifacts(claim) == []
    mmi_exec.context["eff-prod"] = {
        "tenant_id": claim.tenant_id,
        "owner_user_id": claim.owner_user_id,
        "task_id": claim.task_id,
        "run_id": claim.run_id,
        "lease_epoch": claim.lease_epoch,
        "goal_revision": claim.goal_revision,
        "worker_ref": claim.worker_ref,
        "restore_incarnation": claim.restore_incarnation,
    }
    with pytest.raises(ExecutorFailed, match="MMI_PRODUCTION_DISABLED"):
        asyncio.run(mmi_exec.execute("eff-prod", {"artifactId": art1, "query": "apple"}, None))
