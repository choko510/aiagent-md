"""Read a canonical Python source snapshot from the isolated Git worker.

The Gateway never opens the repository. A canonical Runtime Claim and current
workspace snapshot are checked before a dedicated read-only worker grant is
issued. The result can be passed to the existing AuthorizedCommandExecutor.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import io
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from aiagent_core import control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_core.rpc import RpcClient
from aiagent_development.code_intelligence.git_proof import GitTreeProof, TreeObject, verify_git_tree_proof
from aiagent_development.code_intelligence.models import Coverage, Identity
from aiagent_development.code_intelligence.projection import (
    ProjectionFile,
    ProjectionManifest,
    projection_manifest_digest,
)
from aiagent_development.code_intelligence.projection_stream import ProjectionStreamReceipt
from aiagent_development.ntlint_limits import MAX_NTLINT_FILES
from aiagent_development.ntlint_recipe import NtlintDryRunRecipe, ntlint_dry_run_recipe
from aiagent_development.paths import safe_relative_path
from aiagent_domain import canonical_json, uuid7
from aiagent_sandbox.binary_transfer import MAX_SOURCE, receive_chunks
from aiagent_sandbox.git_worker_rpc import (
    git_source_projection_request_sha256,
    git_transfer_binding,
    git_transfer_key,
    sign_git_source_projection_grant,
)


@dataclass(frozen=True, slots=True)
class GitSourceProjection:
    manifest: ProjectionManifest = field(repr=False)
    proof: GitTreeProof = field(repr=False)
    receipt: ProjectionStreamReceipt
    chunks: tuple[bytes, ...] = field(repr=False)
    selected_paths: tuple[str, ...]
    recipe: NtlintDryRunRecipe


def _current_snapshot(db: Database, claim: Claim, snapshot_id: str, binding_id: str, branch: str) -> dict[str, Any]:
    """Rehydrate the current owner Run and immutable snapshot with the Gateway DB role."""
    with db.tx(tenant=claim.tenant_id) as c:
        c.execute("SELECT set_config('statement_timeout', '1500ms', true)")
        c.execute("SELECT set_config('lock_timeout', '1500ms', true)")
        run = control.check_current(c, claim)
        workspace = str(run["workspace_id"])
        row = c.execute(
            "SELECT s.*,b.active AS binding_active,b.generation AS binding_current_generation,"
            "b.approved_branch AS binding_approved_branch,"
            "b.approved_branch AS binding_approved_branch,"
            "b.approved_commit,b.workspace_revision AS binding_current_revision "
            "FROM agent.workspace_snapshot_heads h "
            "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
            "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
            "WHERE h.tenant_id=%s AND h.workspace_id=%s AND h.snapshot_id=%s AND s.binding_id=%s",
            (claim.tenant_id, workspace, snapshot_id, binding_id),
        ).fetchone()
        if (
            row is None
            or str(row["owner_user_id"]) != claim.owner_user_id
            or str(row["workspace_id"]) != workspace
            or str(row["binding_id"]) != binding_id
            or not row["binding_active"]
            or int(row["binding_generation"]) != int(row["binding_current_generation"])
            or int(row["workspace_revision"]) != int(row["binding_current_revision"])
            or str(row["commit_sha"]) != str(row["approved_commit"])
            or row["binding_approved_branch"] != branch
        ):
            raise ValueError("canonical source snapshot unavailable")
        return dict(row)


def _decode_chunks(events: list[dict[str, Any]], kind: str, *, maximum: int) -> bytes:
    selected = [item for item in events if item.get("kind") == kind]
    output = bytearray()
    for expected, event in enumerate(selected):
        if event.get("sequence") != expected or type(event.get("data")) is not str:
            raise ValueError("source projection chunk sequence invalid")
        part = base64.b64decode(event["data"], validate=True)
        if not 1 <= len(part) <= 128 * 1024 or len(output) + len(part) > maximum:
            raise ValueError("source projection chunk size invalid")
        output.extend(part)
    return bytes(output)


class GitSourceProjectionProvider:
    """Bounded Tool Gateway-side adapter over the isolated Git source worker."""

    def __init__(
        self,
        *,
        db: Database,
        worker_endpoint: str,
        rpc_key: bytes,
        grant_key: bytes,
        transfer_key: bytes,
        binding_resolver: Any,
        branch_resolver: Any,
        max_concurrent: int = 1,
    ) -> None:
        if (
            not worker_endpoint.startswith("unix:/")
            or len(rpc_key) < 32
            or len(grant_key) < 32
            or len(transfer_key) < 32
            or len({rpc_key, grant_key, transfer_key}) != 3
            or not callable(binding_resolver)
            or not callable(branch_resolver)
            or type(max_concurrent) is not int
            or max_concurrent != 1
        ):
            raise ValueError("Git source projection provider unavailable")
        self._db, self._endpoint, self._rpc, self._grant, self._transfer = (
            db,
            worker_endpoint,
            rpc_key,
            grant_key,
            transfer_key,
        )
        self._binding, self._branch = binding_resolver, branch_resolver
        self._slots = asyncio.Semaphore(max_concurrent)

    async def fetch(
        self, claim: Claim, *, snapshot_id: str, selected_paths: tuple[str, ...], arm: str, deadline: float
    ) -> GitSourceProjection:
        if not time.monotonic() < deadline <= time.monotonic() + 60:
            raise ValueError("Git source projection deadline invalid")
        async with self._slots:
            binding_id, branch = await asyncio.gather(
                asyncio.to_thread(self._binding, claim, snapshot_id, deadline=deadline),
                asyncio.to_thread(self._branch, claim, snapshot_id, deadline=deadline),
            )
            if not isinstance(binding_id, str) or not isinstance(branch, str):
                raise ValueError("Git source binding unavailable")
            return await fetch_git_source_projection(
                self._db,
                claim,
                snapshot_id=snapshot_id,
                binding_id=binding_id,
                selected_paths=selected_paths,
                arm=arm,
                branch=branch,
                worker_endpoint=self._endpoint,
                rpc_key=self._rpc,
                grant_key=self._grant,
                transfer_key=self._transfer,
                deadline=deadline,
            )


async def fetch_git_source_projection(
    db: Database,
    claim: Claim,
    *,
    snapshot_id: str,
    binding_id: str,
    selected_paths: tuple[str, ...],
    arm: str,
    branch: str,
    worker_endpoint: str,
    rpc_key: bytes,
    grant_key: bytes,
    transfer_key: bytes,
    deadline: float,
) -> GitSourceProjection:
    """Fetch and validate the exact full Python snapshot from an isolated Git worker.

    Claim, snapshot and binding are trusted internal inputs; API/UI request data
    must first be rehydrated into these values by Tool Gateway. This method does
    not synthesize a Claim or open a Git repository on the Gateway host.
    """
    if (
        not worker_endpoint.startswith("unix:/")
        or len(rpc_key) < 32
        or len(grant_key) < 32
        or len(transfer_key) < 32
        or len({rpc_key, grant_key, transfer_key}) != 3
        or type(deadline) not in (float, int)
        or not math.isfinite(deadline)
        or not time.monotonic() < deadline <= time.monotonic() + 60
        or type(arm) is not str
        or arm not in ("bare", "file")
        or not isinstance(selected_paths, tuple)
        or not 1 <= len(selected_paths) <= MAX_NTLINT_FILES
        or len(set(selected_paths)) != len(selected_paths)
    ):
        raise ValueError("Git source projection unavailable")
    for path in selected_paths:
        if type(path) is not str or safe_relative_path(path) != path or path.startswith("-") or len(path) > 1024:
            raise ValueError("invalid selected source path")
    snapshot = _current_snapshot(db, claim, snapshot_id, binding_id, branch)
    if len(str(snapshot["commit_sha"])) != 40 or len(str(snapshot["tree_sha"])) != 40:
        raise ValueError("isolated Git worker supports SHA-1 snapshots only")
    if not isinstance(branch, str) or snapshot.get("binding_approved_branch") != branch:
        raise ValueError("Git branch is not the canonical binding branch")
    if not 1 <= int(snapshot["source_bytes"]) <= 32 * 1024 * 1024:
        raise ValueError("Python source snapshot exceeds bounded worker projection")
    payload: dict[str, Any] = {
        "version": 1,
        "operation": uuid7(),
        "request_sha256": "0" * 64,
        "attempt": uuid7(),
        "tenant": claim.tenant_id,
        "owner": claim.owner_user_id,
        "workspace": str(snapshot["workspace_id"]),
        "task": claim.task_id,
        "run": claim.run_id,
        "goal": claim.goal_revision,
        "lease": claim.lease_epoch,
        "restore": claim.restore_incarnation,
        "worker_ref": claim.worker_ref,
        "binding": binding_id,
        "generation": int(snapshot["binding_generation"]),
        "branch": branch,
        "snapshot": snapshot_id,
        "revision": int(snapshot["workspace_revision"]),
        "commit": str(snapshot["commit_sha"]),
        "tree": str(snapshot["tree_sha"]),
        "manifest_sha256": str(snapshot["manifest_sha256"]).strip(),
        "source_sha256": str(snapshot["source_sha256"]).strip(),
        "source_bytes": int(snapshot["source_bytes"]),
        "selected_paths": list(selected_paths),
        "arm": arm,
        "expires_at": int(time.time()) + max(1, min(30, int(deadline - time.monotonic()))),
    }
    payload["request_sha256"] = git_source_projection_request_sha256(payload)
    grant = sign_git_source_projection_grant(grant_key, payload)
    rpc = RpcClient(worker_endpoint, "tool_gateway", rpc_key, timeout_s=max(1, deadline - time.monotonic()))
    stop, revoked, ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    received: list[dict[str, Any]] = []
    received_bytes = 0
    max_events = 20000
    max_stream_bytes = 96 * 1024 * 1024
    last_event_at = time.monotonic()
    pulse_failed = asyncio.Event()

    async def heartbeat() -> None:
        try:
            while not stop.is_set() and not revoked.is_set():

                def assert_still_current() -> None:
                    with db.tx(tenant=claim.tenant_id) as c:
                        c.execute("SELECT set_config('statement_timeout', '1000ms', true)")
                        c.execute("SELECT set_config('lock_timeout', '1000ms', true)")
                        control.check_current(c, claim)
                        current = c.execute(
                            "SELECT 1 FROM agent.workspace_snapshot_heads h "
                            "JOIN agent.workspace_snapshot_attestations s ON s.tenant_id=h.tenant_id AND s.id=h.snapshot_id "
                            "JOIN agent.repository_bindings b ON b.tenant_id=s.tenant_id AND b.id=s.binding_id "
                            "WHERE h.tenant_id=%s AND h.workspace_id=%s AND h.snapshot_id=%s AND s.binding_id=%s "
                            "AND b.active AND b.generation=%s AND s.commit_sha=%s AND s.tree_sha=%s "
                            "AND s.manifest_sha256=%s AND s.source_sha256=%s AND s.source_bytes=%s",
                            (
                                claim.tenant_id,
                                payload["workspace"],
                                snapshot_id,
                                binding_id,
                                payload["generation"],
                                payload["commit"],
                                payload["tree"],
                                payload["manifest_sha256"],
                                payload["source_sha256"],
                                payload["source_bytes"],
                            ),
                        ).fetchone()
                        if current is None:
                            raise ValueError("snapshot changed")

                await asyncio.wait_for(asyncio.to_thread(assert_still_current), timeout=1.5)
                result = await asyncio.wait_for(
                    rpc.call(
                        "git.heartbeat",
                        {
                            "operation": payload["operation"],
                            "attempt": payload["attempt"],
                            "request_sha256": payload["request_sha256"],
                        },
                    ),
                    timeout=2,
                )
                if result.get("renewed") is not True:
                    raise ValueError("source worker lease refused")
                ready.set()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.25)
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            revoked.set()
            raise
        except Exception:
            revoked.set()
            pulse_failed.set()

    heartbeat_task: asyncio.Task[None] | None = None
    ready_seen = False
    stream = rpc.stream("git.source_projection", {"grant": grant})
    stream_iter = stream.__aiter__()
    try:
        while True:
            if time.monotonic() >= deadline or (
                ready_seen and time.monotonic() - last_event_at > 2.0 and heartbeat_task is not None
            ):
                raise ValueError("Git source projection stream deadline exceeded")
            try:
                kind, event = await asyncio.wait_for(
                    stream_iter.__anext__(), timeout=min(2.0, max(0.01, deadline - time.monotonic()))
                )
            except StopAsyncIteration:
                break
            except TimeoutError:
                raise ValueError("Git source projection stream stalled") from None
            if kind == "chunk" and isinstance(event, dict) and event.get("kind") == "ready":
                if ready_seen or event.get("operation") != payload["operation"]:
                    raise ValueError("source projection registration mismatch")
                ready_seen = True
                heartbeat_task = asyncio.create_task(heartbeat())
                await asyncio.wait_for(ready.wait(), timeout=max(0.1, deadline - time.monotonic()))
                if revoked.is_set():
                    raise ValueError("source projection authority revoked")
            elif kind == "chunk" and isinstance(event, dict):
                if not ready_seen or revoked.is_set() or pulse_failed.is_set() or time.monotonic() >= deadline:
                    raise ValueError("source projection authority expired")
                if event.get("kind") not in {
                    "projection_header",
                    "manifest",
                    "proof_commit",
                    "proof_tree_header",
                    "proof_tree",
                    "source_frame",
                }:
                    raise ValueError("unexpected Git source projection frame")
                received_bytes += len(canonical_json(event).encode("utf-8"))
                if received_bytes > max_stream_bytes or len(received) >= max_events:
                    raise ValueError("Git source stream bound exceeded")
                received.append(event)
                last_event_at = time.monotonic()
            elif kind == "result" and isinstance(event, dict):
                if event.get("kind") != "complete":
                    raise ValueError("invalid source projection completion")
                received_bytes += len(canonical_json(event).encode("utf-8"))
                if received_bytes > max_stream_bytes or len(received) >= max_events:
                    raise ValueError("Git source stream bound exceeded")
                received.append(event)
                last_event_at = time.monotonic()
            else:
                raise ValueError("invalid source projection stream")
    finally:
        stop.set()
        stream_close = getattr(stream, "aclose", None)
        if callable(stream_close):
            with contextlib.suppress(Exception):
                await stream_close()
        if heartbeat_task is not None:
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        try:
            await asyncio.wait_for(
                rpc.call(
                    "git.cancel",
                    {
                        "operation": payload["operation"],
                        "attempt": payload["attempt"],
                        "request_sha256": payload["request_sha256"],
                    },
                ),
                timeout=2,
            )
        except Exception:
            pass
    if (
        revoked.is_set()
        or pulse_failed.is_set()
        or not ready_seen
        or not received
        or received[-1].get("kind") != "complete"
    ):
        raise ValueError("Git source projection failed or was revoked")
    header = received[0]
    if (
        header.get("kind") != "projection_header"
        or header.get("selected_paths") != list(selected_paths)
        or type(header.get("tree_count")) is not int
        or not 1 <= header["tree_count"] <= 10000
    ):
        raise ValueError("source projection grant does not match header")
    manifest_bytes = _decode_chunks(received, "manifest", maximum=4 * 1024 * 1024)
    if len(manifest_bytes) != header.get("manifest_bytes"):
        raise ValueError("source manifest size mismatch")
    manifest_obj = json.loads(manifest_bytes)
    if canonical_json(manifest_obj).encode() != manifest_bytes:
        raise ValueError("noncanonical source manifest")
    if (
        not isinstance(manifest_obj, dict)
        or set(manifest_obj) != {"identity", "tree", "files", "total_bytes", "coverage", "issues", "policy"}
        or not isinstance(manifest_obj.get("identity"), dict)
        or set(manifest_obj["identity"]) != {"tenant_id", "owner_id", "binding_id", "revision", "commit"}
        or not isinstance(manifest_obj.get("files"), list)
        or not isinstance(manifest_obj.get("issues"), list)
        or not all(
            isinstance(item, dict) and set(item) == {"path", "blob_id", "sha256", "size"}
            for item in manifest_obj["files"]
        )
    ):
        raise ValueError("source manifest format invalid")
    identity_obj = manifest_obj["identity"]
    if not all(type(identity_obj[key]) is str for key in identity_obj):
        raise ValueError("source identity unavailable")
    identity = Identity(
        identity_obj["tenant_id"],
        identity_obj["owner_id"],
        identity_obj["binding_id"],
        identity_obj["revision"],
        identity_obj["commit"],
    )
    manifest = ProjectionManifest(
        identity,
        manifest_obj["tree"],
        tuple(ProjectionFile(**item) for item in manifest_obj["files"]),
        manifest_obj["total_bytes"],
        Coverage(manifest_obj["coverage"]),
        tuple(manifest_obj["issues"]),
        manifest_obj["policy"],
    )
    if (
        identity
        != Identity(claim.tenant_id, claim.owner_user_id, binding_id, str(payload["revision"]), payload["commit"])
        or manifest.tree != payload["tree"]
        or manifest.policy != "python-scip-v1"
        or projection_manifest_digest(manifest) != payload["manifest_sha256"]
        or {path for path in selected_paths} - {file.path for file in manifest.files}
    ):
        raise ValueError("source manifest scope mismatch")
    recipe = ntlint_dry_run_recipe(manifest, selected_paths, arm=cast(Literal["bare", "file"], arm))
    if not hmac.compare_digest(recipe.manifest_sha256, payload["manifest_sha256"]):
        raise ValueError("source recipe manifest mismatch")
    if header.get("recipe_sha256") != recipe.recipe_sha256:
        raise ValueError("source recipe digest mismatch")
    commit_bytes = _decode_chunks(received, "proof_commit", maximum=1024 * 1024)
    if len(commit_bytes) != header.get("commit_bytes"):
        raise ValueError("source commit proof size mismatch")
    trees: list[TreeObject] = []
    proof_total = len(commit_bytes)
    current_oid: str | None = None
    current_size = 0
    current_sequence = 0
    current_data = bytearray()
    seen_oids: set[str] = set()

    def finish_tree() -> None:
        nonlocal current_oid, current_data, current_size
        if current_oid is None:
            return
        if len(current_data) != current_size:
            raise ValueError("proof tree size mismatch")
        trees.append(TreeObject(current_oid, bytes(current_data)))
        current_oid, current_size, current_data = None, 0, bytearray()

    for event in received:
        event_kind = event.get("kind")
        if event_kind == "proof_tree_header":
            finish_tree()
            oid, size = event.get("oid"), event.get("bytes")
            if (
                not isinstance(oid, str)
                or re.fullmatch(r"[a-f0-9]{40}", oid) is None
                or oid in seen_oids
                or type(size) is not int
                or not 1 <= size <= 32 * 1024 * 1024
                or len(trees) >= header["tree_count"]
            ):
                raise ValueError("invalid proof tree header")
            current_oid, current_size, current_sequence = oid, size, 0
            seen_oids.add(oid)
        elif event_kind == "proof_tree":
            oid, sequence, encoded = event.get("oid"), event.get("sequence"), event.get("data")
            if current_oid is None or oid != current_oid or type(sequence) is not int or sequence != current_sequence:
                raise ValueError("invalid proof tree sequence")
            data = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
            if not 1 <= len(data) <= 48 * 1024 or len(current_data) + len(data) > current_size:
                raise ValueError("proof tree chunk limit")
            current_data.extend(data)
            current_sequence += 1
            proof_total += len(data)
            if proof_total > 32 * 1024 * 1024:
                raise ValueError("proof tree aggregate budget exceeded")
        elif current_oid is not None:
            finish_tree()
    finish_tree()
    if len(trees) != header.get("tree_count"):
        raise ValueError("proof tree count mismatch")
    proof = GitTreeProof(commit_bytes, tuple(trees))
    verify_git_tree_proof(
        proof,
        manifest,
        identity,
        deadline=deadline,
        active=lambda: time.monotonic() < deadline and not pulse_failed.is_set() and not revoked.is_set(),
    )
    wire = _decode_chunks(received, "source_frame", maximum=MAX_SOURCE + 16 * 1024 * 1024)
    source_sink = io.BytesIO()
    receive_chunks(
        io.BytesIO(wire),
        source_sink,
        key=git_transfer_key(transfer_key, payload["operation"]),
        binding=git_transfer_binding(payload),
        expected_size=payload["source_bytes"],
        expected_sha256=payload["source_sha256"],
        deadline=deadline,
        active=lambda: not revoked.is_set() and not pulse_failed.is_set(),
    )
    source_wire = source_sink.getvalue()
    chunks = tuple(source_wire[offset : offset + 64 * 1024] for offset in range(0, len(source_wire), 64 * 1024))
    complete = received[-1]
    if set(complete) - {"kind", "receipt"}:
        raise ValueError("invalid projection completion")
    if not isinstance(complete.get("receipt"), dict) or set(complete["receipt"]) != {
        "sha256",
        "byte_length",
        "file_count",
    }:
        raise ValueError("invalid projection receipt")
    receipt = ProjectionStreamReceipt(**complete["receipt"])
    if (
        not chunks
        or sum(len(chunk) for chunk in chunks) != receipt.byte_length
        or receipt.byte_length != payload["source_bytes"]
        or not hmac.compare_digest(receipt.sha256, payload["source_sha256"])
        or hashlib.sha256(b"".join(chunks)).hexdigest() != receipt.sha256
    ):
        raise ValueError("source bytes do not match canonical snapshot")
    return GitSourceProjection(manifest, proof, receipt, chunks, selected_paths, recipe)
