"""Gateway-mediated, owner-scoped Skill catalog and read-only body disclosure executor."""

from __future__ import annotations

import asyncio
from typing import Any

from aiagent_core.control import Claim
from aiagent_core.db import Database
from aiagent_skills.digest import capability_digest
from aiagent_skills.errors import SkillError
from aiagent_skills.pg_store import PostgresSkillStore, run_is_owned
from aiagent_skills.policy import validate_requested
from aiagent_skills.quarantine import QuarantineStore
from aiagent_skills.registry import SkillRegistry

from .executors import Destination, ExecutorFailed


class SkillToolExecutor:
    """Reads pinned, digest-verified Skill bodies from private quarantine inside Tool Gateway."""

    def __init__(self, db: Database, quarantine: QuarantineStore) -> None:
        self.db = db
        self.quarantine = quarantine
        self.context: dict[str, dict[str, Any]] = {}

    def destination(self) -> Destination | None:
        return None

    def _registry(self, *, lease_epoch: int | None = None, goal_revision: int | None = None) -> SkillRegistry:
        return SkillRegistry(
            PostgresSkillStore(self.db),
            quarantine=self.quarantine,
            run_authorizer=lambda tenant_id, run_id, owner_user_id: run_is_owned(
                self.db,
                tenant_id,
                run_id,
                owner_user_id,
                lease_epoch=lease_epoch,
                goal_revision=goal_revision,
            ),
        )

    def list_run_skills(self, claim: Claim) -> list[dict[str, Any]]:
        if not run_is_owned(
            self.db,
            claim.tenant_id,
            claim.run_id,
            claim.owner_user_id,
            lease_epoch=claim.lease_epoch,
            goal_revision=claim.goal_revision,
        ):
            return []
        reg = self._registry(lease_epoch=claim.lease_epoch, goal_revision=claim.goal_revision)
        entries = reg.catalog(claim.tenant_id, claim.owner_user_id).all_entries()
        return [
            {
                "installationId": entry.installation_id,
                "name": entry.name,
                "description": entry.description[:200],
                "version": entry.version,
            }
            for entry in entries
            if entry.installation_id
        ]

    def _read_sync(self, ctx: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
        tenant_id = str(ctx["tenant_id"])
        owner_user_id = str(ctx["owner_user_id"])
        run_id = str(ctx["run_id"])
        lease_epoch = int(ctx["lease_epoch"])
        goal_revision = int(ctx["goal_revision"])
        installation_id = str(args["installationId"])
        offset = int(args.get("offset", 0))
        max_bytes = int(args.get("maxBytes", 16384))
        reg = self._registry(lease_epoch=lease_epoch, goal_revision=goal_revision)
        installation = reg.store.get_installation(tenant_id, installation_id)
        if installation.owner_user_id != owner_user_id:
            raise ExecutorFailed("SKILL_NOT_FOUND")
        if reg.store.get_pin(tenant_id, run_id, installation_id) is None:
            release = reg.store.get_release(tenant_id, installation.release_id)
            resolution = reg.resolve_dependencies(tenant_id, owner_user_id, release)
            cap_digest = capability_digest(validate_requested(release.manifest.requested_capabilities))
            reg.pin_for_run(
                tenant_id=tenant_id,
                run_id=run_id,
                installation_id=installation_id,
                capability_digest_value=cap_digest,
                dependency_digest_value=resolution.digest,
            )
        text = reg.load_pinned_body(
            tenant_id=tenant_id,
            run_id=run_id,
            installation_id=installation_id,
            offset=offset,
            max_bytes=max_bytes,
        )
        return {
            "untrustedData": True,
            "skillId": text.skill_id,
            "installationId": installation_id,
            "path": text.path,
            "contentDigest": text.content_digest,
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
