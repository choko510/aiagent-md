"""Gateway-mediated, owner-scoped Skill catalog and read-only body disclosure executor."""

from __future__ import annotations

import asyncio
from typing import Any

from aiagent_core import control
from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_domain.canonical import sha256_hex
from aiagent_domain.tools import PROFILE_TOOLS, TOOLS
from aiagent_skills.errors import SkillError, SkillScopeViolation
from aiagent_skills.pg_store import _ACTIVE_CONNECTION, PostgresSkillStore, run_is_owned
from aiagent_skills.policy import CapabilityDecision, effective_capabilities, validate_requested
from aiagent_skills.quarantine import QuarantineStore
from aiagent_skills.registry import SkillRegistry

from .executors import Destination, ExecutorFailed

_EMPTY_SURFACE_DIGEST = sha256_hex("[]")


class SkillToolExecutor:
    """Reads frozen, digest-verified Skill bodies from private quarantine inside Tool Gateway."""

    def __init__(self, db: Database, quarantine: QuarantineStore) -> None:
        self.db = db
        self.quarantine = quarantine
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    @staticmethod
    def _effective_decision(release: Any, profile_code: str) -> CapabilityDecision:
        """Compute declarative profile-narrowed Skill capability metadata (advisory only; never grants authority)."""
        profile_caps = frozenset(f"tool:{t}" for t in PROFILE_TOOLS.get(profile_code, ()))
        gateway_caps = frozenset(f"tool:{t}" for t in TOOLS)
        requested = validate_requested(release.manifest.requested_capabilities)
        return effective_capabilities(
            tuple(requested),
            actor_grants=gateway_caps,
            tenant_policy=gateway_caps,
            run_policy=profile_caps,
            gateway_policy=gateway_caps,
            approved_allowlist=gateway_caps,
        )

    def _registry(
        self,
        *,
        store: PostgresSkillStore,
        claim: Claim,
        workspace_id: str,
        for_update: bool = False,
    ) -> SkillRegistry:
        return SkillRegistry(
            store,
            quarantine=self.quarantine,
            run_authorizer=lambda tenant_id, run_id, owner_user_id: run_is_owned(
                self.db,
                tenant_id,
                run_id,
                owner_user_id,
                workspace_id=workspace_id,
                task_id=claim.task_id,
                worker_ref=claim.worker_ref,
                lease_epoch=claim.lease_epoch,
                goal_revision=claim.goal_revision,
                restore_incarnation=claim.restore_incarnation,
                for_update=for_update,
            ),
        )

    def list_run_skills(self, claim: Claim) -> list[dict[str, Any]]:
        try:
            with self.db.tx(claim.tenant_id) as conn:
                run = control.check_current(conn, claim, for_update=True)
                task = conn.execute(
                    "SELECT workspace_id, profile_code FROM agent.tasks WHERE tenant_id=%s AND id=%s",
                    (claim.tenant_id, claim.task_id),
                ).fetchone()
                if task is None or int(run.get("restore_incarnation", 0)) != claim.restore_incarnation:
                    return []
                workspace_id = str(task["workspace_id"])
                profile_code = str(task["profile_code"])
                store = PostgresSkillStore(self.db)
                token = _ACTIVE_CONNECTION.set((claim.tenant_id, conn))
                try:
                    reg = self._registry(store=store, claim=claim, workspace_id=workspace_id, for_update=False)
                    surface = store.get_run_surface(claim.tenant_id, claim.run_id)
                    if surface is None:
                        catalog = reg.catalog(claim.tenant_id, claim.owner_user_id)
                        entries = catalog.all_entries()
                        pinned_entries: list[dict[str, Any]] = []
                        for entry in entries:
                            if not entry.installation_id:
                                continue
                            installation = store.get_installation(claim.tenant_id, entry.installation_id)
                            release = store.get_release(claim.tenant_id, installation.release_id)
                            resolution = reg.resolve_dependencies(claim.tenant_id, claim.owner_user_id, release)
                            decision = self._effective_decision(release, profile_code)
                            reg.pin_for_run(
                                tenant_id=claim.tenant_id,
                                run_id=claim.run_id,
                                installation_id=entry.installation_id,
                                capability_digest_value=decision.digest,
                                dependency_digest_value=resolution.digest,
                            )
                            pinned_entries.append(
                                {
                                    "installationId": entry.installation_id,
                                    "name": entry.name,
                                    "description": entry.description[:200],
                                    "version": entry.version,
                                }
                            )
                        surface_digest = catalog.surface_digest() if pinned_entries else _EMPTY_SURFACE_DIGEST
                        surface = store.save_run_surface(
                            tenant_id=claim.tenant_id,
                            run_id=claim.run_id,
                            owner_user_id=claim.owner_user_id,
                            workspace_id=workspace_id,
                            profile_code=profile_code,
                            surface_digest=surface_digest,
                            pinned_entries=pinned_entries,
                        )
                    elif (
                        surface["ownerUserId"] != claim.owner_user_id
                        or surface["workspaceId"] != workspace_id
                        or surface["profileCode"] != profile_code
                    ):
                        return []
                    live_entries: list[dict[str, Any]] = []
                    for item in surface["pinnedEntries"]:
                        inst_id = str(item.get("installationId", ""))
                        if not inst_id:
                            continue
                        pin = store.get_pin(claim.tenant_id, claim.run_id, inst_id)
                        if pin is None:
                            continue
                        try:
                            installation = store.get_installation(claim.tenant_id, inst_id)
                            release = store.get_release(claim.tenant_id, pin.release_id)
                            reg._assert_live_installation(installation, pin)
                            if release.state.value == "REVOKED":
                                continue
                            reg._assert_dependencies_current(claim.tenant_id, claim.owner_user_id, pin)
                        except SkillError:
                            continue
                        live_entries.append(item)
                    return live_entries
                finally:
                    _ACTIVE_CONNECTION.reset(token)
        except control.ControlError:
            return []

    def _read_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        tenant_id = str(ctx["tenant_id"])
        owner_user_id = str(ctx["owner_user_id"])
        run_id = str(ctx["run_id"])
        claim = Claim(
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            task_id=str(ctx["task_id"]),
            run_id=run_id,
            lease_epoch=int(ctx["lease_epoch"]),
            goal_revision=int(ctx["goal_revision"]),
            worker_ref=str(ctx["worker_ref"]),
            restore_incarnation=int(ctx["restore_incarnation"]),
        )
        installation_id = str(args["installationId"])
        offset = int(args.get("offset", 0))
        max_bytes = int(args.get("maxBytes", 16384))
        try:
            with self.db.tx(tenant_id) as conn:
                control.check_current(conn, claim, for_update=True)
                task = conn.execute(
                    "SELECT workspace_id, profile_code FROM agent.tasks WHERE tenant_id=%s AND id=%s",
                    (tenant_id, claim.task_id),
                ).fetchone()
                if task is None:
                    raise ExecutorFailed("SKILL_SCOPE_VIOLATION")
                workspace_id = str(task["workspace_id"])
                profile_code = str(task["profile_code"])
                if ctx.get("workspace_id") and str(ctx["workspace_id"]) != workspace_id:
                    raise ExecutorFailed("SKILL_SCOPE_VIOLATION")
                store = PostgresSkillStore(self.db)
                token = _ACTIVE_CONNECTION.set((tenant_id, conn))
                try:
                    reg = self._registry(store=store, claim=claim, workspace_id=workspace_id, for_update=False)
                    surface = store.get_run_surface(tenant_id, run_id)
                    allowed_ids = (
                        {str(item.get("installationId", "")) for item in surface["pinnedEntries"]}
                        if surface is not None
                        else set()
                    )
                    if (
                        surface is None
                        or surface["workspaceId"] != workspace_id
                        or surface["ownerUserId"] != owner_user_id
                        or installation_id not in allowed_ids
                    ):
                        raise SkillScopeViolation("Skill was not frozen into this Run's catalog")
                    pin = store.get_pin(tenant_id, run_id, installation_id)
                    if pin is None:
                        raise SkillScopeViolation("Run has no pre-pinned Skill snapshot")
                    installation = store.get_installation(tenant_id, installation_id)
                    if installation.owner_user_id != owner_user_id:
                        raise ExecutorFailed("SKILL_NOT_FOUND")
                    pinned_release = store.get_release(tenant_id, pin.release_id)
                    decision = self._effective_decision(pinned_release, profile_code)
                    if pin.capability_digest != decision.digest:
                        raise SkillScopeViolation("Skill capability digest no longer matches Run profile policy")
                    text = reg.load_pinned_body(
                        tenant_id=tenant_id,
                        run_id=run_id,
                        installation_id=installation_id,
                        offset=offset,
                        max_bytes=max_bytes,
                    )
                finally:
                    _ACTIVE_CONNECTION.reset(token)
        except control.ControlError as exc:
            raise ExecutorFailed(exc.code) from exc
        return {
            "untrustedData": True,
            "skillId": text.skill_id,
            "installationId": installation_id,
            "path": text.path,
            "contentDigest": text.content_digest,
            "effectiveCapabilities": sorted(decision.effective),
            "capabilitiesAdvisoryOnly": True,
            "text": text.text,
            "nextOffset": text.next_offset,
            "truncated": text.truncated,
        }

    async def execute(self, effect_key: str, args: dict[str, Any], permit: str | None) -> dict[str, Any]:
        del permit
        ctx = self.context.pop(effect_key, None)
        if ctx is None:
            raise ExecutorFailed("missing skill execution context")
        try:
            return await asyncio.to_thread(self._read_sync, ctx, args)
        except ExecutorFailed:
            raise
        except SkillError as exc:
            raise ExecutorFailed(exc.code) from exc

    async def query(self, effect_key: str, permit: str | None = None) -> dict[str, Any] | None:
        del effect_key, permit
        return None
