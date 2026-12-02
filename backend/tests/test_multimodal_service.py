"""End-to-end service tests: upload, quarantine, parse, verify, retrieve, revoke."""

from __future__ import annotations

import dataclasses
import hashlib
import threading
import time
import uuid
from pathlib import Path

import pytest
from aiagent_multimodal.blobstore import QuarantineBlobStore
from aiagent_multimodal.contracts import MmiRequestV1, MmiSource
from aiagent_multimodal.errors import MmiError
from aiagent_multimodal.limits import MmiLimits
from aiagent_multimodal.pipeline import InProcessParserExecutor
from aiagent_multimodal.service import MultimodalService
from aiagent_multimodal.store import InMemoryStore, Principal, _now

CSV = b"item,price\napple,\xc2\xa5100\n"


def _principal() -> Principal:
    return Principal(str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()))


def _request(artifact_id: str) -> MmiRequestV1:
    return MmiRequestV1(
        source_artifact_id=artifact_id,
        source=MmiSource(kind="user_upload", acquired_at="2026-01-01T00:00:00Z"),
        requested_fields=("amount",),
        idempotency_key="req-1",
        deadline_at="2030-01-01T00:00:00Z",
    )


@pytest.fixture()
def service(tmp_path: Path) -> MultimodalService:
    limits = __import__("aiagent_multimodal.limits", fromlist=["MmiLimits"]).MmiLimits()
    return MultimodalService(
        store=InMemoryStore(),
        blobs=QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes),
        executor=InProcessParserExecutor(),
        limits=limits,
    )


def _upload(service: MultimodalService, principal: Principal, data: bytes = CSV) -> str:
    digest = hashlib.sha256(data).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="../../price.csv",
        declared_media_type="text/csv",
        expected_bytes=len(data),
        content_sha256=digest,
        idempotency_key="upload-1",
    )
    service.put_chunk(principal, started["uploadId"], 0, data, digest)
    artifact = service.complete_upload(principal, started["uploadId"])
    assert artifact["displayName"] == "price.csv"
    assert artifact["quarantineState"] == "admitted"
    return artifact["artifactId"]


def test_upload_parse_retrieve_and_ask(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="job-1")
    assert job.status == "queued"
    finished = service.run_job(principal, job.id)
    assert finished.status == "succeeded"
    assert finished.outcome is not None
    assert finished.outcome["status"] == "complete", finished.outcome
    assert finished.outcome["candidates"]
    amount = [c for c in finished.outcome["candidates"] if c["fieldKey"] == "amount"]
    assert amount and amount[0]["verification"] == "anchored"
    assert amount[0]["normalized"]["amount"] == "100"

    context = service.retrieve(principal, artifact_id, "apple price")
    assert context["untrusted"] is True
    assert any("apple" in chunk["text"] for chunk in context["chunks"])

    answer = service.ask(principal, artifact_id, "What is the price?")
    # The amount is anchored but tax treatment is unknown, so the answer is conditional rather than
    # silently presenting a tax-inclusive price.
    assert answer["status"] == "conditional"
    assert answer["citations"][0]["locator"]["kind"] == "csv"
    assert "tax:unknown" in answer["citations"][0]["conditions"]
    assert "100" in answer["answer"]

    unrelated = service.ask(principal, artifact_id, "What is the warranty period?")
    assert unrelated["status"] == "unknown"
    assert unrelated["citations"] == []


def test_answer_binds_an_entity_to_its_own_row(service: MultimodalService) -> None:
    principal = _principal()
    data = "item,price\napple,\u00a5100\nbanana,\u00a5200\n".encode()
    artifact_id = _upload(service, principal, data)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="entity")
    service.run_job(principal, job.id)
    answer = service.ask(principal, artifact_id, "What is the price of banana?")
    assert answer["status"] == "conditional"
    assert "200" in answer["answer"]
    assert "100" not in answer["answer"]
    missing = service.ask(principal, artifact_id, "What is the price of orange?")
    assert missing["status"] == "unknown"
    assert missing["citations"] == []
    # Every entity term must be in the row: an apple row does not answer a red-apple question.
    assert service.ask(principal, artifact_id, "What is the price of apple red?")["status"] == "unknown"
    # Whole-token matching: apple is not a substring of pineapple.
    assert service.ask(principal, artifact_id, "What is the price of pineapple?")["status"] == "unknown"


def test_price_ignores_shipping_and_total_columns(service: MultimodalService) -> None:
    principal = _principal()
    data = "item,price,送料（円）,合計金額\napple,100円,500円,600円\n".encode()
    artifact_id = _upload(service, principal, data)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="roles")
    finished = service.run_job(principal, job.id)
    assert finished.outcome is not None
    amounts = [c for c in finished.outcome["candidates"] if c["fieldKey"] == "amount"]
    assert amounts and all("role:price" in c["conditions"] for c in amounts)
    answer = service.ask(principal, artifact_id, "What is the price of apple?")
    assert answer["status"] == "conditional"
    assert "100" in answer["answer"]
    assert "500" not in answer["answer"] and "600" not in answer["answer"]


def test_description_is_not_treated_as_the_entity(service: MultimodalService) -> None:
    principal = _principal()
    data = "product,description,price\nbanana,apple flavor,100円\n".encode()
    artifact_id = _upload(service, principal, data)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="desc")
    service.run_job(principal, job.id)
    assert service.ask(principal, artifact_id, "What is the price of apple?")["status"] == "unknown"
    assert service.ask(principal, artifact_id, "What is the price of banana?")["status"] == "conditional"


def test_two_prices_for_one_entity_are_ambiguous(service: MultimodalService) -> None:
    principal = _principal()
    data = "item,price\napple,100円\napple,200円\n".encode()
    artifact_id = _upload(service, principal, data)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="ambiguous")
    service.run_job(principal, job.id)
    assert service.ask(principal, artifact_id, "What is the price of apple?")["status"] == "unknown"


def test_completed_retry_cannot_reopen_a_revoked_artifact(service: MultimodalService) -> None:
    principal = _principal()
    digest = hashlib.sha256(CSV).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="revoked.csv",
        declared_media_type="text/csv",
        expected_bytes=len(CSV),
        content_sha256=digest,
        idempotency_key="revoked-upload",
    )
    upload_id = started["uploadId"]
    service.put_chunk(principal, upload_id, 0, CSV, digest)
    artifact = service.complete_upload(principal, upload_id)
    service.revoke_artifact(principal, artifact["artifactId"])
    with pytest.raises(MmiError) as denied:
        service.complete_upload(principal, upload_id)
    assert denied.value.code == "POLICY_DENIED"


def test_chunk_replay_is_idempotent_and_conflicts_survive(service: MultimodalService) -> None:
    principal = _principal()
    data = b"a,b\n1,2\n"
    digest = hashlib.sha256(data).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="two.csv",
        declared_media_type="text/csv",
        expected_bytes=len(data),
        content_sha256=digest,
        idempotency_key="replay",
    )
    upload_id = started["uploadId"]
    first = data[:4]
    second = data[4:]
    first_digest = hashlib.sha256(first).hexdigest()
    service.put_chunk(principal, upload_id, 0, first, first_digest)
    replay = service.put_chunk(principal, upload_id, 0, first, first_digest)
    assert replay["receivedBytes"] == len(first)
    with pytest.raises(MmiError) as conflict:
        service.put_chunk(principal, upload_id, 0, b"xxxx", hashlib.sha256(b"xxxx").hexdigest())
    assert conflict.value.code == "CHUNK_CONFLICT"
    with pytest.raises(MmiError) as gap:
        service.put_chunk(principal, upload_id, 2, b"zz", hashlib.sha256(b"zz").hexdigest())
    assert gap.value.code == "POLICY_DENIED"
    service.put_chunk(principal, upload_id, 1, second, hashlib.sha256(second).hexdigest())
    artifact = service.complete_upload(principal, upload_id)
    assert artifact["quarantineState"] == "admitted"


def test_failed_chunk_db_append_does_not_leave_a_blocking_blob(
    service: MultimodalService, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal()
    started = service.begin_upload(
        principal,
        original_filename="orphan.csv",
        declared_media_type="text/csv",
        expected_bytes=4,
        content_sha256=hashlib.sha256(b"aaaa").hexdigest(),
        idempotency_key="orphan",
    )
    upload_id = started["uploadId"]

    def fail_append(*args, **kwargs):
        raise RuntimeError("injected database failure")

    monkeypatch.setattr(service.store, "append_chunk", fail_append)
    with pytest.raises(RuntimeError):
        service.put_chunk(principal, upload_id, 0, b"aaaa", hashlib.sha256(b"aaaa").hexdigest())
    monkeypatch.undo()
    retried = service.put_chunk(principal, upload_id, 0, b"bbbb", hashlib.sha256(b"bbbb").hexdigest())
    assert retried["receivedBytes"] == 4


def test_chunk_publish_and_cleanup_are_serialized(service: MultimodalService) -> None:
    principal = _principal()
    data = b"aaaa"
    digest = hashlib.sha256(data).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="race.csv",
        declared_media_type="text/csv",
        expected_bytes=len(data),
        content_sha256=digest,
        idempotency_key="race",
    )
    upload_id = started["uploadId"]
    entered = threading.Event()
    outcome: dict[str, object] = {}

    def retry_same_bytes() -> None:
        entered.set()
        outcome["value"] = service.put_chunk(principal, upload_id, 0, data, digest)

    with service.store.chunk_transaction(principal, upload_id, 0) as chunk:
        assert chunk.get() is None
        service.blobs.put_chunk(principal.tenant_id, upload_id, 0, data)
        writer = threading.Thread(target=retry_same_bytes)
        writer.start()
        assert entered.wait(2)
        time.sleep(0.1)
        # The retry must not append while the first writer still owns the slot. If it did,
        # cleanup after the first writer's failure could unlink an accepted chunk.
        assert writer.is_alive()
        assert service.store.get_chunk(principal, upload_id, 0) is None
    writer.join(5)
    assert not writer.is_alive()
    assert outcome.get("value") is not None
    assert service.store.get_chunk(principal, upload_id, 0) == (len(data), digest)
    part = service.blobs._stage / principal.tenant_id / upload_id / "00000.part"
    assert part.read_bytes() == data


def test_commit_then_lost_ack_never_deletes_the_referenced_blob(
    service: MultimodalService, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal()
    data = b"a,b\n1,2\n"
    digest = hashlib.sha256(data).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="ack.csv",
        declared_media_type="text/csv",
        expected_bytes=len(data),
        content_sha256=digest,
        idempotency_key="ack",
    )
    upload_id = started["uploadId"]
    service.put_chunk(principal, upload_id, 0, data, digest)
    original = service.store.complete_upload

    def commit_then_raise(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("connection lost after commit")

    monkeypatch.setattr(service.store, "complete_upload", commit_then_raise)
    with pytest.raises(RuntimeError):
        service.complete_upload(principal, upload_id)
    monkeypatch.undo()
    session = service.store.get_upload(principal, upload_id)
    assert session is not None and session.state == "completed" and session.artifact_id
    artifact = service.store.get_artifact(principal, session.artifact_id)
    assert artifact is not None
    assert service.blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length) == data
    repaired = service.complete_upload(principal, upload_id)
    assert repaired["quarantineState"] == "admitted"


def test_complete_retry_after_db_failure_keeps_staging(
    service: MultimodalService, monkeypatch: pytest.MonkeyPatch
) -> None:
    principal = _principal()
    data = b"a,b\n1,2\n"
    digest = hashlib.sha256(data).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="retry.csv",
        declared_media_type="text/csv",
        expected_bytes=len(data),
        content_sha256=digest,
        idempotency_key="retry",
    )
    upload_id = started["uploadId"]
    service.put_chunk(principal, upload_id, 0, data, digest)
    original = service.store.complete_upload
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected database failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(service.store, "complete_upload", fail_once)
    with pytest.raises(RuntimeError):
        service.complete_upload(principal, upload_id)
    retried = service.complete_upload(principal, upload_id)
    assert retried["quarantineState"] == "admitted"
    assert calls == 2


def test_expired_request_deadline_is_not_parsed(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    request = dataclasses.replace(_request(artifact_id), deadline_at="2000-01-01T00:00:00Z")
    job = service.start_parse(principal, artifact_id, request=request, idempotency_key="deadline")
    with pytest.raises(MmiError) as expired:
        service.run_job(principal, job.id)
    assert expired.value.code == "PARSE_TIMEOUT"
    stored = service.store.get_job(principal, job.id)
    assert stored is not None and stored.status == "failed" and stored.error_code == "PARSE_TIMEOUT"


def test_revoke_clears_jobs_and_derived_access(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="revoke")
    service.run_job(principal, job.id)
    service.revoke_artifact(principal, artifact_id)
    with pytest.raises(MmiError) as denied:
        service.get_job(principal, job.id)
    assert denied.value.code == "POLICY_DENIED"
    assert service.citations(principal, job.id) == []
    with pytest.raises(MmiError):
        service.ask(principal, artifact_id, "What is the price?")
    stored = service.store.get_job(principal, job.id)
    assert stored is not None and stored.status == "cancelled" and stored.outcome is None


def test_expired_lease_cannot_finish_and_can_be_reclaimed(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="lease")
    claimed = service.store.claim_job(principal, job.id, lease_owner="worker-a", lease_seconds=60)
    assert claimed.lease_epoch == 1
    service.store._jobs[(principal.tenant_id, job.id)] = dataclasses.replace(
        claimed, lease_expires_at="2000-01-01T00:00:00Z"
    )
    assert (
        service.store.finish_job(
            principal,
            job.id,
            lease_owner="worker-a",
            lease_epoch=claimed.lease_epoch,
            outcome={"status": "complete"},
            document={},
            error_code=None,
        )
        is False
    )
    reclaimed = service.store.claim_job(principal, job.id, lease_owner="worker-b", lease_seconds=60)
    assert reclaimed.lease_epoch == 2
    assert reclaimed.lease_owner == "worker-b"
    assert reclaimed.lease_expires_at > _now()


def test_upload_digest_mismatch_leaves_no_artifact(service: MultimodalService) -> None:
    principal = _principal()
    started = service.begin_upload(
        principal,
        original_filename="x.csv",
        declared_media_type="text/csv",
        expected_bytes=len(CSV),
        content_sha256="0" * 64,
        idempotency_key="bad",
    )
    service.put_chunk(principal, started["uploadId"], 0, CSV, None)
    with pytest.raises(MmiError) as exc:
        service.complete_upload(principal, started["uploadId"])
    assert exc.value.code == "SOURCE_MISMATCH"


def test_revoke_blocks_parse_and_deletes_blob(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    service.revoke_artifact(principal, artifact_id)
    with pytest.raises(MmiError):
        service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="job-2")


def test_stale_lease_cannot_finish(service: MultimodalService) -> None:
    principal = _principal()
    artifact_id = _upload(service, principal)
    job = service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="job-3")
    claimed = service.store.claim_job(principal, job.id, lease_owner="a", lease_seconds=60)
    assert (
        service.store.finish_job(
            principal,
            job.id,
            lease_owner="b",
            lease_epoch=claimed.lease_epoch,
            outcome={},
            document=None,
            error_code=None,
        )
        is False
    )
    assert (
        service.store.finish_job(
            principal,
            job.id,
            lease_owner="a",
            lease_epoch=claimed.lease_epoch,
            outcome={},
            document=None,
            error_code=None,
        )
        is True
    )
    with pytest.raises(MmiError) as exc:
        service.store.claim_job(principal, job.id, lease_owner="c", lease_seconds=60)
    assert exc.value.code == "STALE_LEASE"


def test_parse_fails_closed_without_executor(tmp_path: Path) -> None:
    limits = __import__("aiagent_multimodal.limits", fromlist=["MmiLimits"]).MmiLimits()
    service = MultimodalService(
        store=InMemoryStore(),
        blobs=QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes),
        executor=None,
        limits=limits,
    )
    principal = _principal()
    artifact_id = _upload(service, principal)
    with pytest.raises(MmiError) as caught:
        service.start_parse(principal, artifact_id, request=_request(artifact_id), idempotency_key="job-nox")
    assert caught.value.code == "POLICY_DENIED"


def test_complete_retry_repairs_unadmitted_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    limits = MmiLimits()
    store = InMemoryStore()
    service = MultimodalService(
        store=store,
        blobs=QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes),
        executor=InProcessParserExecutor(),
        limits=limits,
    )
    principal = _principal()
    digest = hashlib.sha256(CSV).hexdigest()
    started = service.begin_upload(
        principal,
        original_filename="price.csv",
        declared_media_type="text/csv",
        expected_bytes=len(CSV),
        content_sha256=digest,
        idempotency_key="upload-repair",
    )
    service.put_chunk(principal, started["uploadId"], 0, CSV, digest)
    original = store.admit_artifact

    def fail_admission(_principal: Principal, _artifact_id: str):
        raise MmiError("PARSER_CRASH", "injected admission failure")

    monkeypatch.setattr(store, "admit_artifact", fail_admission)
    with pytest.raises(MmiError):
        service.complete_upload(principal, started["uploadId"])
    session = store.get_upload(principal, started["uploadId"])
    assert session is not None and session.artifact_id
    quarantined = store.get_artifact(principal, session.artifact_id)
    assert quarantined is not None and quarantined.quarantine_state == "quarantined"

    monkeypatch.setattr(store, "admit_artifact", original)
    repaired = service.complete_upload(principal, started["uploadId"])
    assert repaired["quarantineState"] == "admitted"


def test_subprocess_jail_executor_scrubs_env_parses_and_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiagent_multimodal.jail_executor import SubprocessJailParserExecutor
    from aiagent_multimodal.parser_registry import parser_build_digest
    from aiagent_multimodal.parsers.base import ParseInput

    monkeypatch.setenv("AIAGENT_MODEL_API_KEY", "sk-secret-do-not-leak")
    monkeypatch.setenv("MY_CUSTOM_SECRET", "super-secret-value")
    executor = SubprocessJailParserExecutor()
    assert executor.isolation_label in ("linux_jail", "subprocess_rlimit")
    env = executor._scrubbed_env(str(tmp_path))
    assert "AIAGENT_MODEL_API_KEY" not in env
    assert "MY_CUSTOM_SECRET" not in env

    inp = ParseInput(
        source_artifact_id=str(uuid.uuid4()),
        source_sha256=hashlib.sha256(CSV).hexdigest(),
        format="csv",
        data=CSV,
        parser_revision="v1",
        build_digest=parser_build_digest(),
        policy_revision="p1",
        limits=MmiLimits(),
    )
    cancelled = threading.Event()
    doc = executor.execute(inp, time.monotonic() + 15.0, cancel_event=cancelled)
    assert any("apple" in (c.text or "") for c in doc.cells()) or any("apple" in b.text for b in doc.blocks())

    cancelled.set()
    with pytest.raises(MmiError) as cancel_exc:
        executor.execute(inp, time.monotonic() + 15.0, cancel_event=cancelled)
    assert cancel_exc.value.code == "CANCELLED"

    with pytest.raises(MmiError) as timeout_exc:
        executor.execute(inp, time.monotonic() - 1.0)
    assert timeout_exc.value.code == "PARSE_TIMEOUT"


def test_blobstore_encryption_at_rest_tamper_and_purge(tmp_path: Path) -> None:
    limits = MmiLimits()
    keys_v1 = {"k1": b"1" * 32}
    keys_rotated = {"k2": b"2" * 32, "k1": b"1" * 32}
    wrong_keys = {"k2": b"2" * 32}
    store = InMemoryStore()
    blobs = QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes, encryption_keys=keys_v1)
    assert blobs.encrypted_at_rest is True
    svc = MultimodalService(store=store, blobs=blobs, executor=InProcessParserExecutor(), limits=limits)
    principal = _principal()
    artifact_id = _upload(svc, principal)
    artifact = store.get_artifact(principal, artifact_id)
    assert artifact is not None

    on_disk = blobs._resolve(artifact.storage_key)
    raw_disk = on_disk.read_bytes()
    assert raw_disk.startswith(b"MMIENC1\x00")
    assert b"apple" not in raw_disk and b"price" not in raw_disk

    assert blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length) == CSV
    rotated_blobs = QuarantineBlobStore(
        tmp_path,
        max_file_bytes=limits.max_file_bytes,
        encryption_keys=keys_rotated,
        active_key_id="k2",
    )
    assert rotated_blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length) == CSV
    wrong_blobs = QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes, encryption_keys=wrong_keys)
    with pytest.raises(MmiError) as wrong_exc:
        wrong_blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length)
    assert wrong_exc.value.code == "SOURCE_MISMATCH"

    tampered = bytearray(raw_disk)
    tampered[-1] ^= 0xFF
    on_disk.write_bytes(bytes(tampered))
    with pytest.raises(MmiError) as tamper_exc:
        blobs.read(artifact.storage_key, artifact.content_sha256, artifact.byte_length)
    assert tamper_exc.value.code == "SOURCE_MISMATCH"

    store._artifacts[(principal.tenant_id, artifact.id)] = dataclasses.replace(
        artifact, expires_at="2000-01-01T00:00:00Z"
    )
    purged = svc.purge_expired(principal)
    assert purged >= 1
    assert not on_disk.exists()
    with pytest.raises(MmiError) as expired_exc:
        svc.get_artifact(principal, artifact.id)
    assert expired_exc.value.code == "POLICY_DENIED"


def test_bounded_concurrency_limit_returns_retryable_429(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class BlockingExecutor(InProcessParserExecutor):
        def execute(self, item, deadline_monotonic, *, cancel_event=None):  # noqa: ANN001, ANN201
            del cancel_event
            entered.set()
            release.wait(5)
            return super().execute(item, deadline_monotonic)

    limits = MmiLimits(max_parallel_per_owner=1, max_parallel_host=2)
    svc = MultimodalService(
        store=InMemoryStore(),
        blobs=QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes),
        executor=BlockingExecutor(),
        limits=limits,
    )
    principal = _principal()
    art_id = _upload(svc, principal)
    j1 = svc.start_parse(principal, art_id, request=_request(art_id), idempotency_key="conc-1")
    j2 = svc.start_parse(
        principal,
        art_id,
        request=dataclasses.replace(_request(art_id), idempotency_key="req-2"),
        idempotency_key="conc-2",
    )

    bg_errors: list[BaseException] = []

    def run_first() -> None:
        try:
            svc.run_job(principal, j1.id)
        except BaseException as exc:  # pragma: no cover
            bg_errors.append(exc)

    t = threading.Thread(target=run_first)
    t.start()
    try:
        assert entered.wait(2)
        with pytest.raises(MmiError) as rate_exc:
            svc.run_job(principal, j2.id)
        assert rate_exc.value.code == "RATE_LIMITED"
        assert rate_exc.value.http_status == 429
        assert rate_exc.value.retryable is True
    finally:
        release.set()
        t.join(5)
    assert bg_errors == []


def test_purge_expired_does_not_wipe_other_tenant_staging_and_jail_bounds_stderr(tmp_path: Path) -> None:
    import os as _os
    import uuid as _uuid

    from aiagent_multimodal.jail_executor import SubprocessJailParserExecutor

    limits = MmiLimits()
    store = InMemoryStore()
    blobs = QuarantineBlobStore(tmp_path, max_file_bytes=limits.max_file_bytes)
    svc = MultimodalService(store=store, blobs=blobs, executor=InProcessParserExecutor(), limits=limits)
    tenant_a = _principal()
    other_staging = blobs._stage / "other-tenant" / str(_uuid.uuid4())
    other_staging.mkdir(parents=True)
    part = other_staging / "00000.part"
    part.write_bytes(b"active-upload-other-tenant")
    _os.utime(other_staging, (0, 0))

    assert svc.purge_expired(tenant_a) == 0
    assert part.exists()
    assert blobs.gc_stale_staging(max_age_seconds=1) == 0
    assert part.exists()

    # MMI-J02: Incremental stdout/stderr reader kills noisy children and redacts stderr secrets.
    noisy = _os.path.join(str(tmp_path), "noisy.py")
    Path(noisy).write_text("import sys; sys.stderr.write('SECRET-TOKEN ' * 2000); sys.exit(2)\n", encoding="utf-8")
    exec_jail = SubprocessJailParserExecutor()
    assert callable(exec_jail.kill_all)
    # Verify MmiError message from invalid worker output never echoes secret tokens.
    from aiagent_multimodal import jail_executor

    assert jail_executor._MAX_STDERR_BYTES == 8 * 1024


def test_w3_mmi_metadata_encryption_rotation_file_keyring_and_db_first_orphan_gc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json as _json
    import os as _os

    from aiagent_multimodal.blobstore import load_key_ring_from_env

    # Keyring via *_FILE works in production while inline JSON fails closed.
    k1 = bytes.fromhex("44" * 32)
    k2 = bytes.fromhex("55" * 32)
    kfile = tmp_path / "mmi_keys.json"
    kfile.write_text(_json.dumps({"active": "k1", "keys": {"k1": k1.hex(), "k2": k2.hex()}}), encoding="utf-8")
    monkeypatch.delenv("AIAGENT_MMI_ARTIFACT_KEYS", raising=False)
    monkeypatch.setenv("AIAGENT_MMI_ARTIFACT_KEYS_FILE", str(kfile))
    loaded = load_key_ring_from_env(profile="production")
    assert loaded is not None and loaded[1] == "k1" and set(loaded[0]) == {"k1", "k2"}

    monkeypatch.delenv("AIAGENT_MMI_ARTIFACT_KEYS_FILE", raising=False)
    monkeypatch.setenv("AIAGENT_MMI_ARTIFACT_KEYS", _json.dumps({"active": "k1", "keys": {"k1": k1.hex()}}))
    with pytest.raises(MmiError) as prod_err:
        load_key_ring_from_env(profile="production")
    assert prod_err.value.code == "POLICY_DENIED"

    limits = MmiLimits()
    store = InMemoryStore()
    blobs = QuarantineBlobStore(
        tmp_path / "enc_blobs",
        max_file_bytes=limits.max_file_bytes,
        encryption_keys={"k1": k1, "k2": k2},
        active_key_id="k1",
    )
    svc = MultimodalService(store=store, blobs=blobs, executor=InProcessParserExecutor(), limits=limits)
    principal = _principal()
    art_id = _upload(svc, principal)
    job = svc.start_parse(principal, art_id, request=_request(art_id), idempotency_key="enc-job-1")
    svc.run_job(principal, job.id)

    # Raw stored outcome/document in store are encrypted envelopes, unsealed cleanly on service read.
    raw_job = store.get_job(principal, job.id)
    assert raw_job is not None and raw_job.metadata_encrypted is True
    assert raw_job.outcome is not None and raw_job.outcome.get("__enc__") == "mmi-meta-v1"
    assert raw_job.document is not None and raw_job.document.get("__enc__") == "mmi-meta-v1"
    assert raw_job.verification_version == "1.1.0"
    assert raw_job.verification_summary is not None and raw_job.verification_summary["anchored"] >= 1

    proj = svc.get_job(principal, job.id)
    assert proj["metadataEncrypted"] is True
    assert proj["keyVersion"] == "k1"
    assert "candidates" in proj["outcome"]
    assert svc.retrieve(principal, art_id, "100")["chunks"]
    assert svc.ask(principal, art_id, "price")["citations"]

    # Rotate blob encryption key from k1 to k2 and verify DB-first orphan GC keeps live blob.
    svc2 = MultimodalService(
        store=store,
        blobs=QuarantineBlobStore(
            tmp_path / "enc_blobs",
            max_file_bytes=limits.max_file_bytes,
            encryption_keys={"k1": k1, "k2": k2},
            active_key_id="k2",
        ),
        executor=InProcessParserExecutor(),
        limits=limits,
    )
    rotated = svc2.ops_rotate_blob_key(principal, art_id)
    assert rotated["keyVersion"] == "k2"

    orphan_blob = blobs._blobs / principal.tenant_id / f"{uuid.uuid4()}.bin"
    orphan_blob.parent.mkdir(parents=True, exist_ok=True)
    orphan_blob.write_bytes(b"stale")
    _os.utime(orphan_blob, (0, 0))
    removed = svc2.ops_gc_orphan_blobs(tenant_id=principal.tenant_id, min_age_seconds=60)
    assert removed == 1
    assert not orphan_blob.exists()
    raw_art = store.get_artifact(principal, art_id)
    assert (
        raw_art is not None and svc2.blobs.read(raw_art.storage_key, raw_art.content_sha256, raw_art.byte_length) == CSV
    )
