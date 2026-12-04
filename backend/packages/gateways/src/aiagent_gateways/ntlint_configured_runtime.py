"""Development-only composition for an existing approved ntlint proposal.

No Claim, recipe or source is accepted from the API. Git objects are read by
the separately isolated Git worker and verified against the current snapshot.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from aiagent_core import config, control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_core.logging import register_secret
from aiagent_development.code_intelligence.indexer_recipe import approved_recipe_digest
from aiagent_development.contracts import InvalidEvidence
from aiagent_development.ntlint_recipe import NTLINT_VERSION, NtlintDryRunRecipe, validate_ntlint_dry_run_recipe
from aiagent_domain import sha256_hex
from aiagent_domain.rpcwire import RpcError
from aiagent_sandbox.command_authority import command_template_digest

from .command_receipt_reader import NtlintDryRunReceiptReader
from .development_authorization import find_operator_approved_ntlint_dry_run
from .execution_capture_proof import HmacCaptureVerifier
from .execution_lifecycle import ExecutionLifecycle
from .git_source_projection import fetch_git_source_projection
from .ntlint_dry_run_service import NtlintDryRunExecution, NtlintDryRunProjection


@dataclass(frozen=True, slots=True)
class NtlintRuntimeConfig:
    git_endpoint: str
    git_rpc_key: bytes = field(repr=False)
    git_grant_key: bytes = field(repr=False)
    git_transfer_key: bytes = field(repr=False)
    supervisor_endpoint: str
    supervisor_rpc_key: bytes = field(repr=False)
    ticket_key: bytes = field(repr=False)
    grant_key: bytes = field(repr=False)
    receipt_key: bytes = field(repr=False)
    private_parent: Path = field(repr=False)
    toolchain_sha256: str
    image_digest: str

    def __post_init__(self) -> None:
        keys = (
            self.git_rpc_key,
            self.git_grant_key,
            self.git_transfer_key,
            self.supervisor_rpc_key,
            self.ticket_key,
            self.grant_key,
            self.receipt_key,
        )
        if (
            not self.git_endpoint.startswith("unix:/")
            or not self.supervisor_endpoint.startswith("unix:/")
            or not self.private_parent.is_absolute()
            or any(not isinstance(key, bytes) or len(key) < 32 for key in keys)
            or len(set(keys)) != len(keys)
            or re.fullmatch(r"[a-f0-9]{64}", self.toolchain_sha256) is None
            or re.fullmatch(r"sha256:[a-f0-9]{64}", self.image_digest) is None
        ):
            raise ValueError("ntlint runtime configuration unavailable")


class ConfiguredNtlintRuntime:
    """Resolve only already committed and operator-approved dry-run proposals."""

    def __init__(self, db: Database, settings: NtlintRuntimeConfig) -> None:
        if config.profile() == "production":
            raise ValueError("ntlint runtime unavailable in production")
        self._db, self._settings = db, settings
        self._source_lock = threading.Lock()

    def _proposal(
        self, scope: dict[str, Any], paths: tuple[str, ...] | None = None, arm: str | None = None
    ) -> tuple[Claim, str, NtlintDryRunRecipe]:
        if config.profile() == "production":
            raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
        with self._db.tx(tenant=str(scope["tenantId"])) as c:
            c.execute("SELECT set_config('statement_timeout', '2000ms', true)")
            row = c.execute(
                "SELECT t.owner_user_id,t.workspace_id,t.goal_revision,t.active_run_id,"
                "r.lease_epoch,r.lease_owner_ref,r.restore_incarnation "
                "FROM agent.tasks t JOIN agent.runs r ON r.tenant_id=t.tenant_id AND r.task_id=t.id AND r.id=%s "
                "WHERE t.tenant_id=%s AND t.id=%s",
                (scope["runId"], scope["tenantId"], scope["taskId"]),
            ).fetchone()
            if (
                row is None
                or str(row["owner_user_id"]) != scope["ownerUserId"]
                or str(row["workspace_id"]) != scope["workspaceId"]
                or str(row["active_run_id"]) != scope["runId"]
                or not row["lease_owner_ref"]
            ):
                raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
            claim = Claim(
                str(scope["tenantId"]),
                str(scope["ownerUserId"]),
                str(scope["taskId"]),
                str(scope["runId"]),
                int(row["lease_epoch"]),
                int(row["goal_revision"]),
                str(row["lease_owner_ref"]),
                int(row["restore_incarnation"]),
            )
            control.check_current(c, claim)
            if not control.verify_head_chain(c, claim.tenant_id, claim.run_id):
                raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
            cycle = c.execute(
                "SELECT cycle_json FROM agent.dev_cycles WHERE tenant_id=%s AND id=%s AND owner_user_id=%s "
                "AND workspace_id=%s AND task_id=%s AND run_id=%s",
                (
                    claim.tenant_id,
                    scope["cycleId"],
                    claim.owner_user_id,
                    scope["workspaceId"],
                    claim.task_id,
                    claim.run_id,
                ),
            ).fetchone()
            plan = cycle["cycle_json"].get("plan") if cycle is not None else None
            if not isinstance(plan, dict):
                raise RpcError("NTLINT_RUNNER_UNAVAILABLE")
            found: list[tuple[str, NtlintDryRunRecipe]] = []
            for entry in control.head_entries(c, claim.tenant_id, claim.run_id):
                checkpoint = entry["checkpoint_json"]
                if entry["entry_kind"] != "assistant" or not isinstance(checkpoint, dict):
                    continue
                for call in checkpoint.get("tool_calls", []):
                    if (
                        not isinstance(call, dict)
                        or call.get("name") != "sandbox_exec"
                        or type(call.get("id")) is not str
                    ):
                        continue
                    args = call.get("args")
                    if (
                        not isinstance(args, dict)
                        or set(args) != {"argv", "cwdRelative"}
                        or args.get("cwdRelative") != "."
                    ):
                        continue
                    argv = args.get("argv")
                    if (
                        not isinstance(argv, list)
                        or len(argv) < 10
                        or (paths is not None and tuple(argv[4:-5]) != paths)
                    ):
                        continue
                    if arm is not None and argv[-3] != arm:
                        continue
                    recipe_sha = sha256_hex(
                        {
                            "version": "ntlint-dry-run-v1",
                            "tool_version": NTLINT_VERSION,
                            "argv": tuple(argv),
                            "manifest": scope["manifestSha256"],
                        }
                    )
                    recipe = NtlintDryRunRecipe(tuple(argv), str(scope["manifestSha256"]), recipe_sha)
                    try:
                        validate_ntlint_dry_run_recipe(recipe)
                    except (InvalidEvidence, TypeError, ValueError):
                        continue
                    request_sha = sha256_hex({"tool": "sandbox_exec", "args": args})
                    template = command_template_digest({"kind": "static-check", "test_id": None, **args})
                    approved = c.execute(
                        "SELECT id,plan_json,plan_sha256,recipe_sha256 FROM agent.execution_recipe_approvals "
                        "WHERE tenant_id=%s AND cycle_id=%s AND goal_revision=%s AND active "
                        "AND kind='static-check' AND test_id IS NULL AND request_sha256=%s AND template_sha256=%s "
                        "AND toolchain_sha256=%s AND image_digest=%s LIMIT 2",
                        (
                            claim.tenant_id,
                            scope["cycleId"],
                            claim.goal_revision,
                            request_sha,
                            template,
                            self._settings.toolchain_sha256,
                            self._settings.image_digest,
                        ),
                    ).fetchall()
                    if len(approved) != 1:
                        continue
                    approval = approved[0]
                    plan_sha = sha256_hex(plan)
                    expected = approved_recipe_digest(
                        kind="static-check",
                        test_id=None,
                        plan_sha256=plan_sha,
                        request_sha256=request_sha,
                        template_sha256=template,
                        toolchain_sha256=self._settings.toolchain_sha256,
                        image_digest=self._settings.image_digest,
                    )
                    if (
                        approval["plan_json"] == plan
                        and str(approval["plan_sha256"]).strip() == plan_sha
                        and str(approval["recipe_sha256"]).strip() == expected
                    ):
                        found.append((call["id"], recipe))
            if not found or (paths is not None and len(found) != 1):
                raise RpcError("NTLINT_RECIPE_UNAVAILABLE")
            return claim, found[-1][0], found[-1][1]

    def _source(self, scope: dict[str, Any], claim: Claim, recipe: NtlintDryRunRecipe) -> NtlintDryRunProjection:
        settings = self._settings
        if not self._source_lock.acquire(blocking=False):
            raise RpcError("NTLINT_RUNNER_BUSY")
        try:
            bundle = asyncio.run(
                fetch_git_source_projection(
                    self._db,
                    claim,
                    snapshot_id=str(scope["snapshotId"]),
                    binding_id=str(scope["bindingId"]),
                    selected_paths=tuple(recipe.argv[4:-5]),
                    arm=recipe.argv[-3],
                    branch=str(scope["branch"]),
                    worker_endpoint=settings.git_endpoint,
                    rpc_key=settings.git_rpc_key,
                    grant_key=settings.git_grant_key,
                    transfer_key=settings.git_transfer_key,
                    deadline=time.monotonic() + 15,
                )
            )
        finally:
            self._source_lock.release()
        return NtlintDryRunProjection(
            bundle.manifest,
            bundle.receipt,
            bundle.proof,
            bundle.chunks,
            bundle.selected_paths,
            "bare" if recipe.argv[-3] == "bare" else "file",
        )

    def projection(self, scope: dict[str, Any]) -> NtlintDryRunProjection:
        claim, _, recipe = self._proposal(scope)
        return self._source(scope, claim, recipe)

    def execution(
        self, scope: dict[str, Any], paths: tuple[str, ...], arm: Literal["bare", "file"]
    ) -> NtlintDryRunExecution:
        claim, _, recipe = self._proposal(scope, paths, arm)
        projection = self._source(scope, claim, recipe)
        settings = self._settings
        recipe_id, verified_recipe = find_operator_approved_ntlint_dry_run(
            self._db,
            claim,
            cycle_id=str(scope["cycleId"]),
            snapshot_id=str(scope["snapshotId"]),
            manifest=projection.manifest,
            paths=paths,
            arm=arm,
            toolchain_sha256=settings.toolchain_sha256,
            image_digest=settings.image_digest,
        )
        lifecycle = ExecutionLifecycle(self._db, claim, HmacCaptureVerifier(self._db, settings.receipt_key))
        return NtlintDryRunExecution(
            claim,
            str(scope["snapshotId"]),
            recipe_id,
            verified_recipe,
            projection,
            settings.receipt_key,
            lifecycle,
            settings.supervisor_endpoint,
            settings.supervisor_rpc_key,
            settings.ticket_key,
            settings.grant_key,
            settings.private_parent,
        )

    def history(self, scope: dict[str, Any]) -> dict[str, Any]:
        claim, call_id, recipe = self._proposal(scope)
        with self._db.tx(tenant=claim.tenant_id) as c:
            control.check_current(c, claim)
            row = c.execute(
                "SELECT status_code,result_json FROM agent.tool_intents WHERE tenant_id=%s AND run_id=%s "
                "AND invocation_key=%s AND tool_key='sandbox_exec'",
                (claim.tenant_id, claim.run_id, call_id),
            ).fetchone()
        if row is None or row["status_code"] != "CONFIRMED":
            return {"status": "AVAILABLE", "items": []}
        result = row["result_json"]
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("executionId"), str)
            or not isinstance(result.get("receiptId"), str)
        ):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        lifecycle = ExecutionLifecycle(self._db, claim, HmacCaptureVerifier(self._db, self._settings.receipt_key))
        estimate, digest = NtlintDryRunReceiptReader(lifecycle, self._settings.receipt_key, recipe).read(
            result["executionId"], result["receiptId"]
        )
        if digest != result.get("bodySha256"):
            raise RpcError("NTLINT_RECEIPT_UNAVAILABLE")
        return {
            "status": "AVAILABLE",
            "items": [
                {
                    "status": estimate.status,
                    "commitSha": scope["commitSha"],
                    "paths": list(recipe.argv[4:-5]),
                    "executionId": result["executionId"],
                    "receiptId": result["receiptId"],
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
            ],
        }


def configured_ntlint_runtime(db: Database) -> ConfiguredNtlintRuntime | None:
    if os.environ.get("AIAGENT_NTLINT_DRY_RUN_ENABLED", "0") != "1":
        return None
    if config.profile() == "production":
        raise config.ConfigError("ntlint dry-run is unavailable in production")

    def key(name: str) -> bytes:
        secret = config.secret(name)
        assert secret is not None
        try:
            value = bytes.fromhex(secret.reveal())
        except ValueError as exc:
            raise config.ConfigError(f"invalid {name}") from exc
        register_secret(secret.reveal())
        return value

    settings = NtlintRuntimeConfig(
        config.env("AIAGENT_NTLINT_GIT_WORKER_ENDPOINT"),
        key("AIAGENT_NTLINT_GIT_RPC_KEY"),
        key("AIAGENT_NTLINT_GIT_GRANT_KEY"),
        key("AIAGENT_NTLINT_GIT_TRANSFER_KEY"),
        config.env("AIAGENT_SANDBOX_ENDPOINT"),
        key("AIAGENT_SANDBOX_RPC_KEY"),
        key("AIAGENT_SANDBOX_SOURCE_TICKET_KEY"),
        key("AIAGENT_SANDBOX_GRANT_KEY"),
        key("AIAGENT_SANDBOX_CAPTURE_KEY"),
        Path(config.env("AIAGENT_NTLINT_CAPTURE_ROOT")),
        config.env("AIAGENT_NTLINT_TOOLCHAIN_SHA256"),
        config.env("AIAGENT_NTLINT_IMAGE_DIGEST"),
    )
    return ConfiguredNtlintRuntime(db, settings)
