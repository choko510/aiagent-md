"""Trusted adapter from Development dry-run RPC to the canonical command path.

The adapter accepts no Claim, source manifest, receipt, recipe or credential from
the API. A server-owned provider must resolve an active canonical Runtime claim,
an existing operator-approved recipe and an authenticated projection. Dispatch
goes through ToolGateway's committed-proposal check and ordinary submit ledger.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, TypeVar, cast

from aiagent_core.control import Claim
from aiagent_development.code_intelligence.git_proof import GitTreeProof
from aiagent_development.code_intelligence.projection import ProjectionManifest, projection_manifest_digest
from aiagent_development.code_intelligence.projection_stream import ProjectionStreamReceipt
from aiagent_development.ntlint_dry_run import NtlintDryRunEstimate
from aiagent_development.ntlint_limits import MAX_NTLINT_FILES
from aiagent_development.ntlint_recipe import (
    NtlintDryRunRecipe,
    ntlint_dry_run_recipe,
    ntlint_dry_run_recipe_for_snapshot,
)
from aiagent_development.paths import safe_relative_path
from aiagent_domain import is_uuid7
from aiagent_domain.rpcwire import RpcError

from .command_dispatch import AuthorizedCommandExecutor
from .command_receipt_reader import NtlintDryRunReceiptReader

_LANGUAGE = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".rs": "rust",
    ".go": "go",
}
_LOGGER = logging.getLogger("aiagent.ntlint_dry_run")
_SingleFlightResult = TypeVar("_SingleFlightResult")


@dataclass(frozen=True, slots=True)
class NtlintDryRunProjection:
    """Projection data already authenticated against the canonical snapshot."""

    manifest: ProjectionManifest = field(repr=False)
    receipt: ProjectionStreamReceipt
    proof: GitTreeProof = field(repr=False)
    chunks: tuple[bytes, ...] = field(repr=False)
    allowed_paths: tuple[str, ...] | None = None
    allowed_arm: Literal["bare", "file"] | None = None


@dataclass(frozen=True, slots=True)
class NtlintDryRunExecution:
    """Existing Run authority and preapproved command binding, supplied by Runtime."""

    claim: Claim = field(repr=False)
    snapshot_id: str
    recipe_id: str
    recipe: NtlintDryRunRecipe
    projection: NtlintDryRunProjection = field(repr=False)
    receipt_key: bytes = field(repr=False)
    lifecycle: Any = field(repr=False)
    supervisor_endpoint: str = field(repr=False)
    supervisor_rpc_key: bytes = field(repr=False)
    ticket_key: bytes = field(repr=False)
    grant_key: bytes = field(repr=False)
    private_parent: Path = field(repr=False)
    timeout_seconds: float = 40.0


@dataclass(frozen=True, slots=True)
class NtlintDryRunHistoryRef:
    """Identity copied from an existing canonical Tool Intent result_json."""

    paths: tuple[str, ...]
    arm: Literal["bare", "file"]
    execution_id: str
    receipt_id: str


@dataclass(frozen=True, slots=True)
class PreparedNtlintProposal:
    """A fixed approved proposal resolved for the existing Tool Gateway submit."""

    scope: dict[str, Any] = field(repr=False)
    execution: NtlintDryRunExecution = field(repr=False)
    executor: AuthorizedCommandExecutor = field(repr=False)
    paths: tuple[str, ...]
    arm: Literal["bare", "file"]


class NtlintDryRunRuntimeProvider(Protocol):
    """Server-owned resolver; never implement this from an API request payload."""

    def projection(self, scope: dict[str, Any]) -> NtlintDryRunProjection | None: ...

    def execution(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: Literal["bare", "file"]
    ) -> NtlintDryRunExecution | None: ...

    def execution_for_user_request(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: Literal["bare", "file"]
    ) -> NtlintDryRunExecution | None: ...

    def execution_for_proposal(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: Literal["bare", "file"], tool_call_id: str
    ) -> NtlintDryRunExecution | None: ...

    def history(self, scope: dict[str, Any]) -> dict[str, Any] | None: ...

    def history_item(self, scope: dict[str, Any], execution_id: str) -> dict[str, Any] | None: ...

    def record_history(
        self,
        scope: dict[str, Any],
        execution: NtlintDryRunExecution,
        execution_id: str,
        receipt_id: str,
        body_sha256: str,
        paths: tuple[str, ...],
        arm: Literal["bare", "file"],
        estimate: NtlintDryRunEstimate,
    ) -> None: ...


class NtlintDryRunServiceAdapter:
    """Implement the existing ToolGateway dry-run service protocol fail-closed."""

    def __init__(self, runtime: NtlintDryRunRuntimeProvider | None) -> None:
        self._runtime = runtime
        self._gateway: Any | None = None
        self._run_lock = threading.Lock()
        self._single_flight_owned: contextvars.ContextVar[bool] = contextvars.ContextVar(
            f"ntlint_single_flight_owned_{id(self)}", default=False
        )

    async def with_single_flight(
        self, action: Callable[[], Coroutine[Any, Any, _SingleFlightResult]]
    ) -> _SingleFlightResult:
        """Run one UI or Agent dry-run under the same process-local slot.

        Nested calls from the UI adapter into ToolGateway inherit the ownership
        marker and do not reacquire the non-reentrant thread lock. Cancellation
        waits for an admitted command to settle before releasing the slot.
        """
        if self._single_flight_owned.get():
            return await action()
        if not self._run_lock.acquire(blocking=False):
            raise RpcError("NTLINT_RUNNER_BUSY")
        token = self._single_flight_owned.set(True)
        task = asyncio.create_task(action())
        try:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(task)
                except Exception:
                    pass
                raise
        finally:
            self._single_flight_owned.reset(token)
            self._run_lock.release()

    def bind_gateway(self, gateway: Any) -> None:
        """Bind once after ToolGateway construction so dispatch re-enters its ledger."""
        if self._gateway is not None or not callable(getattr(gateway, "dispatch_approved_ntlint_dry_run", None)):
            raise ValueError("ntlint dry-run dispatch unavailable")
        self._gateway = gateway

    @staticmethod
    async def _call(method: Callable[..., Any], *args: Any) -> Any:
        try:
            async with asyncio.timeout(20):
                if inspect.iscoroutinefunction(method):
                    return await method(*args)
                value = await asyncio.to_thread(method, *args)
                return await value if inspect.isawaitable(value) else value
        except RpcError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE") from None

    @staticmethod
    def is_ntlint_dry_run_proposal(args: dict[str, Any]) -> bool:
        """Recognize only the complete pinned offline CLI argv shape."""
        return NtlintDryRunServiceAdapter._proposal_paths(args) is not None

    @staticmethod
    def _validate_projection(scope: dict[str, Any], projection: NtlintDryRunProjection) -> None:
        manifest, receipt = projection.manifest, projection.receipt
        if (
            manifest.identity.tenant_id != scope.get("tenantId")
            or manifest.identity.owner_id != scope.get("ownerUserId")
            or manifest.identity.commit != scope.get("commitSha")
            or manifest.identity.revision != scope.get("workspaceRevision")
            or projection_manifest_digest(manifest) != scope.get("manifestSha256")
            or receipt.sha256 != scope.get("sourceSha256")
            or receipt.byte_length != scope.get("sourceBytes")
            or receipt.file_count != len(manifest.files)
            or manifest.total_bytes != sum(item.size for item in manifest.files)
        ):
            raise RpcError("NTLINT_SNAPSHOT_UNAVAILABLE")

    @staticmethod
    def _validate_execution(
        scope: dict[str, Any],
        execution: NtlintDryRunExecution,
        paths: tuple[str, ...],
        arm: Literal["bare", "file"],
    ) -> None:
        claim, projection = execution.claim, execution.projection
        expected = ntlint_dry_run_recipe(projection.manifest, paths, arm=arm)
        if (
            not is_uuid7(execution.snapshot_id)
            or not is_uuid7(execution.recipe_id)
            or len(execution.receipt_key) < 32
            or claim.tenant_id != scope.get("tenantId")
            or claim.owner_user_id != scope.get("ownerUserId")
            or claim.task_id != scope.get("taskId")
            or claim.run_id != scope.get("runId")
            or claim.goal_revision < 1
            or claim.lease_epoch < 1
            or not claim.worker_ref
            or execution.recipe != expected
            or projection_manifest_digest(projection.manifest) != scope.get("manifestSha256")
            or projection.manifest.identity.commit != scope.get("commitSha")
            or projection.manifest.identity.revision != scope.get("workspaceRevision")
            or projection.receipt.sha256 != scope.get("sourceSha256")
            or projection.receipt.byte_length != scope.get("sourceBytes")
        ):
            raise RpcError("NTLINT_RECIPE_UNAVAILABLE")

    def _authorized_executor(self, execution: NtlintDryRunExecution) -> AuthorizedCommandExecutor:
        gateway = self._gateway
        if gateway is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        if (
            len(execution.receipt_key) < 32
            or len(execution.supervisor_rpc_key) < 32
            or len(execution.ticket_key) < 32
            or len(execution.grant_key) < 32
        ):
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        executor = AuthorizedCommandExecutor(
            gateway.db,
            claim=execution.claim,
            snapshot_id=execution.snapshot_id,
            recipe_id=execution.recipe_id,
            lifecycle=execution.lifecycle,
            manifest=execution.projection.manifest,
            receipt=execution.projection.receipt,
            proof=execution.projection.proof,
            chunks=execution.projection.chunks,
            endpoint=execution.supervisor_endpoint,
            rpc_key=execution.supervisor_rpc_key,
            ticket_key=execution.ticket_key,
            grant_key=execution.grant_key,
            receipt_key=execution.receipt_key,
            private_parent=execution.private_parent,
            timeout_seconds=execution.timeout_seconds,
            ntlint_dry_run=execution.recipe,
        )
        if not executor.matches_ntlint_dry_run(
            claim=execution.claim,
            snapshot_id=execution.snapshot_id,
            recipe_id=execution.recipe_id,
            manifest=execution.projection.manifest,
            receipt=execution.projection.receipt,
            proof=execution.projection.proof,
            recipe=execution.recipe,
            lifecycle=execution.lifecycle,
            receipt_key=execution.receipt_key,
        ):
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        return executor

    @staticmethod
    def _proposal_paths(args: dict[str, Any]) -> tuple[tuple[str, ...], Literal["bare", "file"]] | None:
        if set(args) != {"argv", "cwdRelative"} or args.get("cwdRelative") != ".":
            return None
        argv = args.get("argv")
        if not isinstance(argv, list) or any(type(item) is not str for item in argv) or len(argv) < 10:
            return None
        arm = argv[-3]
        if arm not in ("bare", "file"):
            return None
        paths = tuple(argv[4:-5])
        try:
            expected = ntlint_dry_run_recipe_for_snapshot("0" * 64, paths, arm=arm)
        except Exception:
            return None
        if expected.argv != tuple(argv):
            return None
        return paths, arm

    async def prepare_committed_proposal(
        self, claim: Claim, scope: dict[str, Any], tool_call_id: str, args: dict[str, Any]
    ) -> PreparedNtlintProposal | None:
        """Prepare only an exact, freshly submitted, operator-approved proposal."""
        runtime, gateway = self._runtime, self._gateway
        if runtime is None or gateway is None:
            return None
        parsed = self._proposal_paths(args)
        resolver = getattr(runtime, "execution_for_proposal", None)
        if parsed is None or not callable(resolver):
            return None
        paths, arm = parsed
        execution = await self._call(resolver, scope, paths, arm, tool_call_id)
        if execution is None:
            return None
        if not isinstance(execution, NtlintDryRunExecution):
            raise RpcError("NTLINT_RECIPE_UNAVAILABLE")
        self._validate_projection(scope, execution.projection)
        self._validate_execution(scope, execution, paths, arm)
        if execution.claim != claim:
            raise RpcError("NTLINT_RUN_CLAIM_UNAVAILABLE")
        return PreparedNtlintProposal(scope, execution, self._authorized_executor(execution), paths, arm)

    async def record_committed_proposal(self, prepared: PreparedNtlintProposal, outcome: dict[str, Any]) -> None:
        """Store the sanitized summary after the normal Tool Gateway ledger confirms execution."""
        if outcome.get("status") != "CONFIRMED":
            return
        result = outcome.get("result")
        if not isinstance(result, dict) or set(result) != {
            "toolAttemptId",
            "executionId",
            "receiptId",
            "bodySha256",
            "kind",
            "testId",
        }:
            _LOGGER.warning("confirmed ntlint proposal did not include a canonical command receipt")
            return
        if (
            result.get("kind") != "static-check"
            or result.get("testId") is not None
            or any(not isinstance(result.get(key), str) or not result[key] for key in ("executionId", "receiptId"))
            or not isinstance(result.get("bodySha256"), str)
        ):
            _LOGGER.warning("confirmed ntlint proposal receipt did not match its fixed command")
            return
        execution = prepared.execution
        try:
            estimate, digest = NtlintDryRunReceiptReader(
                execution.lifecycle, execution.receipt_key, execution.recipe
            ).read(result["executionId"], result["receiptId"])
            if digest != result["bodySha256"]:
                raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
            writer = getattr(self._runtime, "record_history", None)
            if callable(writer):
                await self._call(
                    writer,
                    prepared.scope,
                    execution,
                    result["executionId"],
                    result["receiptId"],
                    result["bodySha256"],
                    prepared.paths,
                    prepared.arm,
                    estimate,
                )
        except Exception:
            # The standard command intent is already CONFIRMED. A summary-store
            # failure must not make the executed command appear retryable.
            _LOGGER.warning("ntlint estimate history was not recorded")

    async def candidates(self, scope: dict[str, Any]) -> dict[str, Any]:
        if self._runtime is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        approved_candidates = getattr(self._runtime, "approved_scope_candidates", None)
        if callable(approved_candidates):
            response = await self._call(approved_candidates, scope)
            if not isinstance(response, dict) or response.get("status") != "AVAILABLE":
                raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
            if response.get("commitSha") != scope.get("commitSha"):
                raise RpcError("NTLINT_SNAPSHOT_UNAVAILABLE")
            files = response.get("files")
            if not isinstance(files, list) or len(files) > MAX_NTLINT_FILES:
                raise RpcError("NTLINT_CANDIDATES_INVALID")
            return response
        # The proposal-bound candidate path remains for compatible test/runtime
        # providers while configured production code exposes approved metadata.
        projection = await self._call(self._runtime.projection, scope)
        if projection is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        self._validate_projection(scope, projection)
        available = {item.path for item in projection.manifest.files}
        ordered_paths = (
            projection.allowed_paths
            if projection.allowed_paths is not None
            else tuple(item.path for item in projection.manifest.files)
        )
        if len(set(ordered_paths)) != len(ordered_paths) or not set(ordered_paths) <= available:
            raise RpcError("NTLINT_SNAPSHOT_UNAVAILABLE")
        files = [
            {"path": path, "language": _LANGUAGE[suffix]}
            for path in ordered_paths
            if (suffix := PurePosixPath(path).suffix.lower()) in _LANGUAGE
        ]
        return {
            "status": "AVAILABLE",
            "commitSha": scope["commitSha"],
            "files": files,
            "maxFilesPerRun": MAX_NTLINT_FILES,
            **({"approvedArm": projection.allowed_arm} if projection.allowed_arm is not None else {}),
        }

    async def run(self, scope: dict[str, Any], paths: tuple[str, ...], arm: str) -> dict[str, Any]:
        return await self.with_single_flight(lambda: self._run(scope, paths, arm))

    async def run_user_request(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: str, request_id: str
    ) -> dict[str, Any]:
        return await self.with_single_flight(lambda: self._run_user_request(scope, paths, arm, request_id))

    async def _run_user_request(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: str, request_id: str
    ) -> dict[str, Any]:
        """Run an authenticated UI request through the existing Tool Intent ledger.

        This resolver accepts no assistant proposal id. The operator-approved
        recipe and current snapshot authorize the fixed argv; the owner request
        is recorded as a user entry on the isolated ntlint stream.
        """
        if self._runtime is None or self._gateway is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        try:
            checked = tuple(safe_relative_path(path) for path in paths)
        except Exception:
            raise RpcError("BAD_REQUEST") from None
        if checked != paths or not 1 <= len(paths) <= MAX_NTLINT_FILES or len(set(paths)) != len(paths):
            raise RpcError("BAD_REQUEST")
        if arm not in ("bare", "file") or not isinstance(request_id, str):
            raise RpcError("BAD_REQUEST")
        chosen_arm: Literal["bare", "file"] = "bare" if arm == "bare" else "file"
        replay = await self._gateway.replay_user_requested_ntlint_dry_run(
            tenant_id=str(scope["tenantId"]),
            owner_user_id=str(scope["ownerUserId"]),
            workspace_id=str(scope["workspaceId"]),
            project_id=str(scope["projectId"]),
            cycle_id=str(scope["cycleId"]),
            request_id=request_id,
            paths=paths,
            arm=arm,
        )
        if replay is not None:
            if replay.get("status") != "CONFIRMED":
                raise RpcError("NTLINT_EXECUTION_" + str(replay.get("status") or "UNKNOWN").upper())
            result = replay.get("result")
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("executionId"), str)
                or not isinstance(result.get("receiptId"), str)
                or not isinstance(result.get("bodySha256"), str)
            ):
                raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
            item_reader = getattr(self._runtime, "history_item", None)
            if callable(item_reader):
                item = await self._call(item_reader, scope, result["executionId"])
            else:
                # Compatibility for injected runtime adapters predating the
                # scoped single-item reader. The configured runtime always
                # uses history_item so replay does not depend on the display cap.
                history = await self._call(self._runtime.history, scope)
                items = history.get("items") if isinstance(history, dict) else None
                if not isinstance(items, list):
                    raise RpcError("NTLINT_HISTORY_UNAVAILABLE")
                item = next(
                    (
                        candidate
                        for candidate in items
                        if isinstance(candidate, dict) and candidate.get("executionId") == result["executionId"]
                    ),
                    None,
                )
            if item is None and callable(item_reader):
                # CONFIRMED intent plus absent summary means the previous
                # request settled before its separate summary transaction.
                # Rehydrate only while the canonical Run/lease and receipt are
                # still current; never dispatch the command again.
                resolver = getattr(self._runtime, "execution_for_user_request", None)
                if not callable(resolver):
                    raise RpcError("NTLINT_HISTORY_RECOVERY_UNAVAILABLE")
                try:
                    execution = await self._call(resolver, scope, paths, chosen_arm)
                    if not isinstance(execution, NtlintDryRunExecution):
                        raise RpcError("NTLINT_HISTORY_RECOVERY_UNAVAILABLE")
                    self._validate_projection(scope, execution.projection)
                    self._validate_execution(scope, execution, paths, chosen_arm)
                    estimate, digest = await self._call(
                        NtlintDryRunReceiptReader(execution.lifecycle, execution.receipt_key, execution.recipe).read,
                        result["executionId"],
                        result["receiptId"],
                    )
                    if digest != result["bodySha256"]:
                        raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
                    writer = getattr(self._runtime, "record_history", None)
                    if not callable(writer):
                        raise RpcError("NTLINT_HISTORY_RECOVERY_UNAVAILABLE")
                    await self._call(
                        writer,
                        scope,
                        execution,
                        result["executionId"],
                        result["receiptId"],
                        result["bodySha256"],
                        paths,
                        chosen_arm,
                        estimate,
                    )
                    item = await self._call(item_reader, scope, result["executionId"])
                except RpcError:
                    raise RpcError("NTLINT_HISTORY_RECOVERY_UNAVAILABLE") from None
            if (
                item is None
                or item.get("commitSha") != scope["commitSha"]
                or item.get("paths") != list(paths)
                or item.get("executionId") != result["executionId"]
                or item.get("receiptId") != result["receiptId"]
                or not isinstance(item.get("estimate"), dict)
                or not isinstance(item.get("receiptId"), str)
            ):
                raise RpcError("NTLINT_HISTORY_UNAVAILABLE")
            return {
                "status": item["status"],
                "commitSha": scope["commitSha"],
                "paths": list(paths),
                "executionId": item["executionId"],
                "receiptId": item["receiptId"],
                "estimate": item["estimate"],
                **({"createdAt": item["createdAt"]} if isinstance(item.get("createdAt"), str) else {}),
            }
        resolver = getattr(self._runtime, "execution_for_user_request", None)
        if not callable(resolver):
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        execution = await self._call(resolver, scope, paths, chosen_arm)
        if execution is None or not isinstance(execution, NtlintDryRunExecution):
            raise RpcError("NTLINT_RECIPE_UNAVAILABLE")
        self._validate_projection(scope, execution.projection)
        self._validate_execution(scope, execution, paths, chosen_arm)
        expected_args = {"argv": list(execution.recipe.argv), "cwdRelative": "."}
        executor = self._authorized_executor(execution)
        settings = getattr(self._runtime, "_settings", None)
        toolchain_sha256 = getattr(settings, "toolchain_sha256", None)
        image_digest = getattr(settings, "image_digest", None)
        if not isinstance(toolchain_sha256, str) or not isinstance(image_digest, str):
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        outcome = await self._gateway.dispatch_user_requested_ntlint_dry_run(
            tenant_id=str(scope["tenantId"]),
            owner_user_id=str(scope["ownerUserId"]),
            workspace_id=str(scope["workspaceId"]),
            project_id=str(scope["projectId"]),
            cycle_id=str(scope["cycleId"]),
            request_id=request_id,
            paths=paths,
            arm=chosen_arm,
            expected_args=expected_args,
            command_executor=executor,
            toolchain_sha256=toolchain_sha256,
            image_digest=image_digest,
        )
        if outcome.get("status") != "CONFIRMED":
            raise RpcError("NTLINT_EXECUTION_" + str(outcome.get("status") or "UNKNOWN").upper())
        result = outcome.get("result")
        if not isinstance(result, dict):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        execution_id, receipt_id, body_sha = (
            result.get("executionId"),
            result.get("receiptId"),
            result.get("bodySha256"),
        )
        if not all(isinstance(value, str) for value in (execution_id, receipt_id, body_sha)):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        estimate, digest = NtlintDryRunReceiptReader(execution.lifecycle, execution.receipt_key, execution.recipe).read(
            cast(str, execution_id), cast(str, receipt_id)
        )
        if digest != body_sha:
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        writer = getattr(self._runtime, "record_history", None)
        if callable(writer):
            await self._call(writer, scope, execution, execution_id, receipt_id, body_sha, paths, chosen_arm, estimate)
        return {
            "status": estimate.status,
            "commitSha": scope["commitSha"],
            "paths": list(paths),
            "executionId": execution_id,
            "receiptId": receipt_id,
            "estimate": {
                "status": estimate.status,
                "tests": estimate.tests,
                "files": estimate.files,
                "questions": estimate.questions,
                "estimatedInputTokens": estimate.estimated_input_tokens,
                "displayedUsd": estimate.displayed_usd,
                "displayedUsdPerMillion": estimate.displayed_usd_per_million,
            },
        }

    async def _run(self, scope: dict[str, Any], paths: tuple[str, ...], arm: str) -> dict[str, Any]:
        if self._runtime is None or self._gateway is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        try:
            checked = tuple(safe_relative_path(path) for path in paths)
        except Exception:
            raise RpcError("BAD_REQUEST") from None
        if checked != paths or not 1 <= len(paths) <= MAX_NTLINT_FILES or len(set(paths)) != len(paths):
            raise RpcError("BAD_REQUEST")
        if arm not in ("bare", "file"):
            raise RpcError("BAD_REQUEST")
        chosen_arm: Literal["bare", "file"] = "bare" if arm == "bare" else "file"
        execution = await self._call(self._runtime.execution, scope, paths, chosen_arm)
        if execution is None:
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        self._validate_projection(scope, execution.projection)
        self._validate_execution(scope, execution, paths, chosen_arm)
        args = {"argv": list(execution.recipe.argv), "cwdRelative": "."}
        executor = self._authorized_executor(execution)
        outcome = await self._gateway.dispatch_approved_ntlint_dry_run(
            tenant_id=str(scope["tenantId"]),
            owner_user_id=str(scope["ownerUserId"]),
            workspace_id=str(scope["workspaceId"]),
            project_id=str(scope["projectId"]),
            cycle_id=str(scope["cycleId"]),
            paths=paths,
            arm=chosen_arm,
            expected_args=args,
            command_executor=executor,
        )
        status = outcome.get("status")
        if status != "CONFIRMED":
            code = str(status) if isinstance(status, str) and status.isascii() and status.isalnum() else "UNKNOWN"
            raise RpcError("NTLINT_EXECUTION_" + code.upper())
        result = outcome.get("result")
        if not isinstance(result, dict):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        execution_id, receipt_id, body_sha = (
            result.get("executionId"),
            result.get("receiptId"),
            result.get("bodySha256"),
        )
        if not all(isinstance(value, str) for value in (execution_id, receipt_id, body_sha)):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        estimate, digest = NtlintDryRunReceiptReader(execution.lifecycle, execution.receipt_key, execution.recipe).read(
            cast(str, execution_id), cast(str, receipt_id)
        )
        if digest != body_sha:
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        writer = getattr(self._runtime, "record_history", None)
        if callable(writer):
            await self._call(writer, scope, execution, execution_id, receipt_id, body_sha, paths, chosen_arm, estimate)
        return {
            "status": estimate.status,
            "commitSha": scope["commitSha"],
            "paths": list(paths),
            "executionId": execution_id,
            "receiptId": receipt_id,
            "estimate": {
                "status": estimate.status,
                "tests": estimate.tests,
                "files": estimate.files,
                "questions": estimate.questions,
                "estimatedInputTokens": estimate.estimated_input_tokens,
                "displayedUsd": estimate.displayed_usd,
                "displayedUsdPerMillion": estimate.displayed_usd_per_million,
            },
        }

    async def history(self, scope: dict[str, Any]) -> dict[str, Any]:
        if self._runtime is None:
            return {"status": "UNAVAILABLE", "commitSha": scope["commitSha"], "items": []}
        reader = getattr(self._runtime, "history", None)
        if not callable(reader):
            return {"status": "UNAVAILABLE", "commitSha": scope["commitSha"], "items": []}
        result = await self._call(reader, scope)
        if not isinstance(result, dict) or not isinstance(result.get("items"), list):
            return {"status": "UNAVAILABLE", "commitSha": scope["commitSha"], "items": []}
        return {
            "status": result.get("status", "AVAILABLE"),
            "commitSha": scope["commitSha"],
            "items": result["items"][:50],
        }
