"""Real PostgreSQL 15.20 integration tests for Migration 0066 (AI Customization Platform 2.0)."""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import conftest
import psycopg
import pytest
from aiagent_core import admin, migrate
from aiagent_core.db import Database, connect
from aiagent_domain import uuid7
from conftest import PgEnv, _with_db, drop_database

pytestmark = pytest.mark.pg

V2_TABLES = (
    "ui_workspace_config_head",
    "ui_extension_installations",
    "ui_config_snapshots",
    "ui_release_dependencies",
    "ui_device_sync_state",
    "ui_extension_storage",
    "ui_extension_marketplace_packages",
)

V1_TABLES = (
    "ui_customization_drafts",
    "ui_customization_releases",
    "ui_customization_installs",
    "ui_customization_revocations",
)


@contextmanager
def _api_tx(db: Database, tenant_id: str, owner_user_id: str | None) -> Iterator[psycopg.Connection]:
    with db.tx(tenant=tenant_id) as c:
        if owner_user_id is not None:
            c.execute("SELECT set_config('aiagent.owner_user_id', %s, true)", (owner_user_id,))
        yield c


def _sha(fill: str) -> str:
    return (fill * 64)[:64]


def _insert_release(
    c: psycopg.Connection,
    *,
    release_id: str,
    tenant_id: str,
    owner_user_id: str,
    workspace_id: str,
    package_kind: str,
    extension_id: str,
    version: str,
    title: str,
    status: str = "ACTIVE",
    quarantine_reason: str | None = None,
    crash_count: int = 0,
) -> None:
    c.execute(
        """
        INSERT INTO agent.ui_customization_releases (
          id, tenant_id, owner_user_id, workspace_id, package_kind,
          extension_id, version, title, status, artifact_json,
          artifact_sha256, quarantine_reason, crash_count
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'{}'::jsonb,%s,%s,%s)
        """,
        (
            release_id,
            tenant_id,
            owner_user_id,
            workspace_id,
            package_kind,
            extension_id,
            version,
            title,
            status,
            _sha("a"),
            quarantine_reason,
            crash_count,
        ),
    )


def test_migration_0066_backfill_from_0064_and_down_roundtrip(pg: PgEnv) -> None:
    """Apply 0001..0065, seed legacy 0064 active + disabled-with-LKG rows, upgrade to 0066, then test 0066 down."""
    del pg
    assert conftest.PG
    dbname = f"aiagent_m0066_{secrets.token_hex(4)}"
    with connect(conftest.PG) as c:
        c.execute(f'CREATE DATABASE "{dbname}"')
    owner = _with_db(conftest.PG, dbname)
    try:
        # 1. Apply 0001..0065 only
        applied_65 = migrate.up(owner, target=65)
        assert applied_65 == list(range(1, 66))

        t1 = admin.provision_tenant(owner)
        tid, uid, wid = t1["tenantId"], t1["userId"], t1["workspaceId"]

        theme_v1_id = uuid7()
        theme_v2_id = uuid7()
        ui_lkg_id = uuid7()

        with connect(owner) as c, c.transaction():
            _insert_release(
                c,
                release_id=theme_v1_id,
                tenant_id=tid,
                owner_user_id=uid,
                workspace_id=wid,
                package_kind="client-theme",
                extension_id="legacy.theme",
                version="1.0.0",
                title="Legacy Theme v1",
                status="DISABLED",
            )
            _insert_release(
                c,
                release_id=theme_v2_id,
                tenant_id=tid,
                owner_user_id=uid,
                workspace_id=wid,
                package_kind="client-theme",
                extension_id="legacy.theme",
                version="2.0.0",
                title="Legacy Theme v2",
                status="ACTIVE",
            )
            _insert_release(
                c,
                release_id=ui_lkg_id,
                tenant_id=tid,
                owner_user_id=uid,
                workspace_id=wid,
                package_kind="client-ui",
                extension_id="legacy.sidebar.widget",
                version="0.9.1",
                title="Legacy Sidebar Widget",
                status="QUARANTINED",
                quarantine_reason="crash loop",
                crash_count=3,
            )

            # Active theme slot (active_release_id IS NOT NULL)
            c.execute(
                """
                INSERT INTO agent.ui_customization_installs (
                  tenant_id, owner_user_id, workspace_id, package_kind,
                  active_release_id, lkg_release_id, previous_release_id,
                  revocation_epoch, revision
                ) VALUES (%s,%s,%s,'client-theme',%s,%s,%s,3,5)
                """,
                (tid, uid, wid, theme_v2_id, theme_v1_id, theme_v1_id),
            )
            # Disabled/quarantined UI slot with active_release_id IS NULL and lkg_release_id set
            c.execute(
                """
                INSERT INTO agent.ui_customization_installs (
                  tenant_id, owner_user_id, workspace_id, package_kind,
                  active_release_id, lkg_release_id, previous_release_id,
                  revocation_epoch, revision
                ) VALUES (%s,%s,%s,'client-ui',NULL,%s,%s,2,7)
                """,
                (tid, uid, wid, ui_lkg_id, ui_lkg_id),
            )

        # 2. Apply 0066
        assert migrate.up(owner) == [66]

        with connect(owner) as c:
            migrate.check_compatible(c)

            # Verify ui_workspace_config_head seeded with MAX(revision)=7, MAX(revocation_epoch)=3
            head = c.execute(
                """
                SELECT config_revision, revocation_epoch, host_policy_version
                FROM agent.ui_workspace_config_head
                WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
                """,
                (tid, uid, wid),
            ).fetchone()
            assert head is not None
            assert head["config_revision"] == 7
            assert head["revocation_epoch"] == 3
            assert head["host_policy_version"] == "2.0"

            # Verify backfill preserved BOTH active theme AND disabled-with-LKG UI extension
            installs = c.execute(
                """
                SELECT extension_id, package_kind, active_release_id, lkg_release_id,
                       previous_release_id, enabled, quarantined, quarantine_reason,
                       crash_count, revision
                FROM agent.ui_extension_installations
                WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
                ORDER BY extension_id
                """,
                (tid, uid, wid),
            ).fetchall()
            assert len(installs) == 2
            by_ext = {row["extension_id"]: row for row in installs}

            theme_row = by_ext["legacy.theme"]
            assert theme_row["package_kind"] == "client-theme"
            assert theme_row["active_release_id"] == theme_v2_id
            assert theme_row["lkg_release_id"] == theme_v1_id
            assert theme_row["enabled"] is True
            assert theme_row["quarantined"] is False
            assert theme_row["revision"] == 5

            ui_row = by_ext["legacy.sidebar.widget"]
            assert ui_row["package_kind"] == "client-ui"
            assert ui_row["active_release_id"] is None
            assert ui_row["lkg_release_id"] == ui_lkg_id
            assert ui_row["previous_release_id"] == ui_lkg_id
            assert ui_row["enabled"] is False
            assert ui_row["quarantined"] is True
            assert ui_row["quarantine_reason"] == "crash loop"
            assert ui_row["crash_count"] == 3
            assert ui_row["revision"] == 7

        # 3. Revert 0066 via down.sql and verify 0064 remains completely intact
        os.environ["AIAGENT_ALLOW_DOWN"] = "1"
        assert migrate.down(owner, 65) == [66]

        with connect(owner) as c:
            for tbl in V2_TABLES:
                reg = c.execute("SELECT to_regclass(%s) AS reg", (f"agent.{tbl}",)).fetchone()
                assert reg is not None and reg["reg"] is None, f"Expected agent.{tbl} to be dropped"
            for tbl in V1_TABLES:
                reg = c.execute("SELECT to_regclass(%s) AS reg", (f"agent.{tbl}",)).fetchone()
                assert reg is not None and reg["reg"] is not None, f"Expected agent.{tbl} to remain intact"

            install_count = c.execute(
                "SELECT count(*) AS n FROM agent.ui_customization_installs WHERE tenant_id = %s",
                (tid,),
            ).fetchone()
            assert install_count is not None and install_count["n"] == 2
            rel_count = c.execute(
                "SELECT count(*) AS n FROM agent.ui_customization_releases WHERE tenant_id = %s",
                (tid,),
            ).fetchone()
            assert rel_count is not None and rel_count["n"] == 3

        # 4. Re-apply 0066 cleanly
        assert migrate.up(owner) == [66]
        with connect(owner) as c:
            migrate.check_compatible(c)
            for tbl in V2_TABLES:
                reg = c.execute("SELECT to_regclass(%s) AS reg", (f"agent.{tbl}",)).fetchone()
                assert reg is not None and reg["reg"] is not None
    finally:
        os.environ.pop("AIAGENT_ALLOW_DOWN", None)
        drop_database(dbname)


def test_migration_0066_forced_rls_all_seven_tables(pg: PgEnv, dbs: dict[str, Database]) -> None:
    """Verify FORCED RLS blocks missing-owner, cross-tenant, and same-tenant cross-user reads/writes on all 7 tables."""
    t1 = admin.provision_tenant(pg.owner)
    t2 = admin.provision_tenant(pg.owner)

    # Create a second user + workspace inside t1's tenant
    same_t_other_u = uuid7()
    same_t_other_w = uuid7()
    with dbs["owner"].conn() as oc, oc.transaction():
        oc.execute("INSERT INTO agent.users(id) VALUES (%s)", (same_t_other_u,))
        oc.execute(
            "INSERT INTO agent.tenant_memberships(tenant_id, user_id, role_code) VALUES (%s,%s,'member')",
            (t1["tenantId"], same_t_other_u),
        )
        oc.execute(
            "INSERT INTO agent.workspaces(tenant_id, id, owner_user_id) VALUES (%s,%s,%s)",
            (t1["tenantId"], same_t_other_w, same_t_other_u),
        )

    tid, uid, wid = t1["tenantId"], t1["userId"], t1["workspaceId"]
    rel_id = uuid7()
    snap_id = uuid7()
    pkg_id = uuid7()

    # Seed one row in every 0066 table as t1 (aiagent_api)
    with _api_tx(dbs["api"], tid, uid) as c:
        _insert_release(
            c,
            release_id=rel_id,
            tenant_id=tid,
            owner_user_id=uid,
            workspace_id=wid,
            package_kind="client-ui",
            extension_id="rls.ext",
            version="1.0.0",
            title="RLS Test Extension",
        )
        c.execute(
            "INSERT INTO agent.ui_workspace_config_head (tenant_id, owner_user_id, workspace_id) VALUES (%s,%s,%s)",
            (tid, uid, wid),
        )
        c.execute(
            """
            INSERT INTO agent.ui_extension_installations
              (tenant_id, owner_user_id, workspace_id, extension_id, active_release_id, package_kind, enabled)
            VALUES (%s,%s,%s,'rls.ext',%s,'client-ui',true)
            """,
            (tid, uid, wid, rel_id),
        )
        c.execute(
            """
            INSERT INTO agent.ui_config_snapshots
              (id, tenant_id, owner_user_id, workspace_id, config_revision, snapshot_sha256, status)
            VALUES (%s,%s,%s,%s,1,%s,'ACTIVE')
            """,
            (snap_id, tid, uid, wid, _sha("b")),
        )
        c.execute(
            """
            INSERT INTO agent.ui_release_dependencies
              (tenant_id, owner_user_id, workspace_id, release_id, depends_on_extension_id, version_range)
            VALUES (%s,%s,%s,%s,'core.base','^1.0.0')
            """,
            (tid, uid, wid, rel_id),
        )
        c.execute(
            """
            INSERT INTO agent.ui_device_sync_state
              (tenant_id, owner_user_id, workspace_id, device_id, platform, applied_snapshot_id)
            VALUES (%s,%s,%s,'dev-1','windows',%s)
            """,
            (tid, uid, wid, snap_id),
        )
        c.execute(
            """
            INSERT INTO agent.ui_extension_storage
              (tenant_id, owner_user_id, workspace_id, extension_id, storage_key, value_json)
            VALUES (%s,%s,%s,'rls.ext','prefs','{"compact":true}'::jsonb)
            """,
            (tid, uid, wid),
        )
        c.execute(
            """
            INSERT INTO agent.ui_extension_marketplace_packages
              (id, tenant_id, owner_user_id, workspace_id, extension_id, version,
               package_kind, publisher, artifact_sha256)
            VALUES (%s,%s,%s,%s,'rls.ext','1.0.0','client-ui','pub-1',%s)
            """,
            (pkg_id, tid, uid, wid, _sha("c")),
        )

    # Owner t1 can read all 7 tables
    with _api_tx(dbs["api"], tid, uid) as c:
        for tbl in V2_TABLES:
            row = c.execute(f"SELECT count(*) AS n FROM agent.{tbl}").fetchone()
            assert row is not None and row["n"] == 1, f"Owner should read 1 row from agent.{tbl}"

    def _forbidden_inserts(target_tid: str, target_uid: str, target_wid: str) -> list[tuple[str, str, tuple[object, ...]]]:
        return [
            (
                "ui_workspace_config_head",
                "INSERT INTO agent.ui_workspace_config_head (tenant_id, owner_user_id, workspace_id) VALUES (%s,%s,%s)",
                (target_tid, target_uid, target_wid),
            ),
            (
                "ui_extension_installations",
                "INSERT INTO agent.ui_extension_installations"
                " (tenant_id, owner_user_id, workspace_id, extension_id, package_kind)"
                " VALUES (%s,%s,%s,'unauth.ext','client-ui')",
                (target_tid, target_uid, target_wid),
            ),
            (
                "ui_config_snapshots",
                "INSERT INTO agent.ui_config_snapshots"
                " (id, tenant_id, owner_user_id, workspace_id, config_revision, snapshot_sha256, status)"
                " VALUES (%s,%s,%s,%s,99,%s,'CANDIDATE')",
                (uuid7(), target_tid, target_uid, target_wid, _sha("d")),
            ),
            (
                "ui_release_dependencies",
                "INSERT INTO agent.ui_release_dependencies"
                " (tenant_id, owner_user_id, workspace_id, release_id, depends_on_extension_id, version_range)"
                " VALUES (%s,%s,%s,%s,'other.dep','^1.0.0')",
                (target_tid, target_uid, target_wid, rel_id),
            ),
            (
                "ui_device_sync_state",
                "INSERT INTO agent.ui_device_sync_state"
                " (tenant_id, owner_user_id, workspace_id, device_id, platform)"
                " VALUES (%s,%s,%s,'unauth-dev','web')",
                (target_tid, target_uid, target_wid),
            ),
            (
                "ui_extension_storage",
                "INSERT INTO agent.ui_extension_storage"
                " (tenant_id, owner_user_id, workspace_id, extension_id, storage_key, value_json)"
                " VALUES (%s,%s,%s,'rls.ext','unauth','{}'::jsonb)",
                (target_tid, target_uid, target_wid),
            ),
            (
                "ui_extension_marketplace_packages",
                "INSERT INTO agent.ui_extension_marketplace_packages"
                " (id, tenant_id, owner_user_id, workspace_id, extension_id, version,"
                "  package_kind, publisher, artifact_sha256)"
                " VALUES (%s,%s,%s,%s,'unauth.pkg','1.0.0','client-ui','pub',%s)",
                (uuid7(), target_tid, target_uid, target_wid, _sha("e")),
            ),
        ]

    # Unauthorized contexts: (1) missing owner_user_id, (2) cross-tenant t2, (3) same-tenant different user
    unauth_contexts = [
        ("missing_owner", tid, None),
        ("cross_tenant", t2["tenantId"], t2["userId"]),
        ("same_tenant_other_user", tid, same_t_other_u),
    ]
    for label, ctx_tid, ctx_uid in unauth_contexts:
        with _api_tx(dbs["api"], ctx_tid, ctx_uid) as c:
            for tbl in V2_TABLES:
                row = c.execute(f"SELECT count(*) AS n FROM agent.{tbl}").fetchone()
                assert row is not None and row["n"] == 0, f"{label} leaked rows in agent.{tbl}"

        for tbl, sql, params in _forbidden_inserts(tid, uid, wid):
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
                with _api_tx(dbs["api"], ctx_tid, ctx_uid) as c:
                    c.execute(sql, params)

    # aiagent_ops has SELECT only across all 7 tables
    with dbs["ops"].conn() as ops_c:
        for tbl in V2_TABLES:
            row = ops_c.execute(f"SELECT count(*) AS n FROM agent.{tbl}").fetchone()
            assert row is not None and row["n"] >= 1, f"aiagent_ops should read agent.{tbl}"

    for tbl, sql, params in _forbidden_inserts(tid, uid, wid):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            with dbs["ops"].conn() as ops_c:
                ops_c.execute(sql, params)


def test_migration_0066_concurrent_multi_extension_installs(pg: PgEnv, dbs: dict[str, Database]) -> None:
    """Verify 6+ extensions can be simultaneously enabled alongside 1 active theme + dependency reverse index."""
    t1 = admin.provision_tenant(pg.owner)
    tid, uid, wid = t1["tenantId"], t1["userId"], t1["workspaceId"]

    theme_rel = uuid7()
    ext_ids = [f"acme.ext.{i}" for i in range(1, 8)]  # 7 concurrent client-ui extensions
    ext_rels = {ext_id: uuid7() for ext_id in ext_ids}

    with _api_tx(dbs["api"], tid, uid) as c:
        _insert_release(
            c,
            release_id=theme_rel,
            tenant_id=tid,
            owner_user_id=uid,
            workspace_id=wid,
            package_kind="client-theme",
            extension_id="acme.theme.ocean",
            version="2.1.0",
            title="Ocean Theme",
        )
        c.execute(
            """
            INSERT INTO agent.ui_extension_installations
              (tenant_id, owner_user_id, workspace_id, extension_id, active_release_id, package_kind, enabled)
            VALUES (%s,%s,%s,'acme.theme.ocean',%s,'client-theme',true)
            """,
            (tid, uid, wid, theme_rel),
        )

        for idx, ext_id in enumerate(ext_ids, start=1):
            rel_id = ext_rels[ext_id]
            _insert_release(
                c,
                release_id=rel_id,
                tenant_id=tid,
                owner_user_id=uid,
                workspace_id=wid,
                package_kind="client-ui",
                extension_id=ext_id,
                version=f"1.{idx}.0",
                title=f"Extension {idx}",
            )
            c.execute(
                """
                INSERT INTO agent.ui_extension_installations
                  (tenant_id, owner_user_id, workspace_id, extension_id, active_release_id, package_kind, enabled)
                VALUES (%s,%s,%s,%s,%s,'client-ui',true)
                """,
                (tid, uid, wid, ext_id, rel_id),
            )
            if idx > 1:
                c.execute(
                    """
                    INSERT INTO agent.ui_release_dependencies
                      (tenant_id, owner_user_id, workspace_id, release_id, depends_on_extension_id, version_range)
                    VALUES (%s,%s,%s,%s,'acme.ext.1','^1.0.0')
                    """,
                    (tid, uid, wid, rel_id),
                )

    with _api_tx(dbs["api"], tid, uid) as c:
        enabled_ui = c.execute(
            """
            SELECT count(*) AS n FROM agent.ui_extension_installations
            WHERE workspace_id = %s AND package_kind = 'client-ui' AND enabled = true
            """,
            (wid,),
        ).fetchone()
        assert enabled_ui is not None and enabled_ui["n"] == 7

        enabled_theme = c.execute(
            """
            SELECT count(*) AS n FROM agent.ui_extension_installations
            WHERE workspace_id = %s AND package_kind = 'client-theme' AND enabled = true
            """,
            (wid,),
        ).fetchone()
        assert enabled_theme is not None and enabled_theme["n"] == 1

        # Reverse dependency lookup (used for cascade-disable on revoke/quarantine)
        dependents = c.execute(
            """
            SELECT count(*) AS n FROM agent.ui_release_dependencies
            WHERE tenant_id = %s AND owner_user_id = %s AND workspace_id = %s
              AND depends_on_extension_id = 'acme.ext.1'
            """,
            (tid, uid, wid),
        ).fetchone()
        assert dependents is not None and dependents["n"] == 6


def test_migration_0066_snapshot_cas_and_storage_cap(pg: PgEnv, dbs: dict[str, Database]) -> None:
    """Verify unique CAS config_revision on ui_config_snapshots and 16384-byte cap on ui_extension_storage."""
    t1 = admin.provision_tenant(pg.owner)
    tid, uid, wid = t1["tenantId"], t1["userId"], t1["workspaceId"]

    # 1. Snapshot unique CAS config_revision
    with _api_tx(dbs["api"], tid, uid) as c:
        c.execute(
            """
            INSERT INTO agent.ui_config_snapshots
              (id, tenant_id, owner_user_id, workspace_id, config_revision, snapshot_sha256, status)
            VALUES (%s,%s,%s,%s,42,%s,'ACTIVE')
            """,
            (uuid7(), tid, uid, wid, _sha("f")),
        )

    with pytest.raises(psycopg.errors.UniqueViolation):
        with _api_tx(dbs["api"], tid, uid) as c:
            c.execute(
                """
                INSERT INTO agent.ui_config_snapshots
                  (id, tenant_id, owner_user_id, workspace_id, config_revision, snapshot_sha256, status)
                VALUES (%s,%s,%s,%s,42,%s,'CANDIDATE')
                """,
                (uuid7(), tid, uid, wid, _sha("0")),
            )

    # Invalid sha256 length rejected
    with pytest.raises(psycopg.errors.CheckViolation):
        with _api_tx(dbs["api"], tid, uid) as c:
            c.execute(
                """
                INSERT INTO agent.ui_config_snapshots
                  (id, tenant_id, owner_user_id, workspace_id, config_revision, snapshot_sha256, status)
                VALUES (%s,%s,%s,%s,43,'short_hash','CANDIDATE')
                """,
                (uuid7(), tid, uid, wid),
            )

    # 2. Storage 16384-byte cap (jsonb::text adds a space after ':' -> '{"v": "..."}', 9 bytes overhead)
    ok_payload = json.dumps({"v": "x" * 16375})
    assert len(ok_payload) == 16384
    with _api_tx(dbs["api"], tid, uid) as c:
        c.execute(
            """
            INSERT INTO agent.ui_extension_storage
              (tenant_id, owner_user_id, workspace_id, extension_id, storage_key, value_json)
            VALUES (%s,%s,%s,'cap.ext','max_ok',%s::jsonb)
            """,
            (tid, uid, wid, ok_payload),
        )
        sz = c.execute(
            "SELECT octet_length(value_json::text) AS sz FROM agent.ui_extension_storage"
            " WHERE workspace_id = %s AND storage_key = 'max_ok'",
            (wid,),
        ).fetchone()
        assert sz is not None and sz["sz"] == 16384

    too_large_payload = json.dumps({"v": "x" * 16376})
    with pytest.raises(psycopg.errors.CheckViolation):
        with _api_tx(dbs["api"], tid, uid) as c:
            c.execute(
                """
                INSERT INTO agent.ui_extension_storage
                  (tenant_id, owner_user_id, workspace_id, extension_id, storage_key, value_json)
                VALUES (%s,%s,%s,'cap.ext','too_big',%s::jsonb)
                """,
                (tid, uid, wid, too_large_payload),
            )


def test_0066_head_snapshot_foreign_keys_enforced(
    dbs: dict[str, Database],
    tenant: dict[str, str],
) -> None:
    """P1-6: ui_workspace_config_head.active_snapshot_id & lkg_snapshot_id FKs reference ui_config_snapshots(id)."""
    tid, uid, wid = tenant["tenantId"], tenant["userId"], tenant["workspaceId"]

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with _api_tx(dbs["api"], tid, uid) as c:
            c.execute(
                """
                INSERT INTO agent.ui_workspace_config_head
                  (tenant_id, owner_user_id, workspace_id, active_snapshot_id)
                VALUES (%s, %s, %s, %s)
                """,
                (tid, uid, wid, uuid7()),
            )

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with _api_tx(dbs["api"], tid, uid) as c:
            c.execute(
                """
                INSERT INTO agent.ui_workspace_config_head
                  (tenant_id, owner_user_id, workspace_id, lkg_snapshot_id)
                VALUES (%s, %s, %s, %s)
                """,
                (tid, uid, wid, uuid7()),
            )


def test_postgres_ui_customization_v2_store_full_persistence_and_rls(
    dbs: dict[str, Database],
    tenant: dict[str, str],
    pg: PgEnv,
) -> None:
    """P0-1 & P1-6: Standalone PostgresUiCustomizationV2Store persists across all 7 tables + RLS."""
    from aiagent_core.commands import Scope
    from aiagent_core.ui_customization_v2 import (
        InMemoryUiCustomizationV2Store,
        PostgresUiCustomizationV2Store,
        REFERENCE_EXTENSIONS,
        UiCustomizationV2Error,
    )

    assert not issubclass(PostgresUiCustomizationV2Store, InMemoryUiCustomizationV2Store)

    tid1, uid1, wid1 = tenant["tenantId"], tenant["userId"], tenant["workspaceId"]
    t2 = admin.provision_tenant(pg.owner)
    tid2, uid2, wid2 = t2["tenantId"], t2["userId"], t2["workspaceId"]

    s1 = Scope(tenant_id=tid1, user_id=uid1, workspace_id=wid1)
    s2 = Scope(tenant_id=tid2, user_id=uid2, workspace_id=wid2)

    store = PostgresUiCustomizationV2Store(dbs["api"])

    # 1. Create, approve, activate base extension
    base_rel = store.create_release(
        s1,
        extension_id="ext.cost-tracker",
        version="1.0.0",
        package_kind="client-ui",
        manifest=REFERENCE_EXTENSIONS["ext.cost-tracker"],
    )
    approved = store.approve_release(
        s1,
        release_id=base_rel["releaseId"],
        expected_artifact_sha256=base_rel["artifactSha256"],
        approved_capabilities=base_rel["permissions"],
    )
    assert approved["status"] == "APPROVED"

    # Stale CAS fails with 409
    with pytest.raises(UiCustomizationV2Error) as exc_cas:
        store.activate_release(
            s1,
            release_id=base_rel["releaseId"],
            expected_artifact_sha256=base_rel["artifactSha256"],
            expected_config_revision=99,
        )
    assert exc_cas.value.http_status == 409

    act1 = store.activate_release(
        s1,
        release_id=base_rel["releaseId"],
        expected_artifact_sha256=base_rel["artifactSha256"],
        expected_config_revision=1,
    )
    assert act1["configRevision"] == 2

    # 2. Fresh store instance reads back exact persisted state from PostgreSQL (zero in-memory state)
    fresh_store = PostgresUiCustomizationV2Store(dbs["api"])
    st = fresh_store.get_state(s1)
    assert st["configRevision"] == 2
    assert st["activeSnapshotId"] == act1["snapshot"]["id"]
    assert any(i["extensionId"] == "ext.cost-tracker" and i["enabled"] for i in st["installations"])

    # Cross-tenant isolation via FORCED RLS
    assert fresh_store.list_releases(s2) == []
    with pytest.raises(UiCustomizationV2Error) as exc_rls:
        fresh_store.get_release(s2, base_rel["releaseId"])
    assert exc_rls.value.http_status == 404

    # 3. Dependent extension + LKG + disable cascade + rollback + revoke cascade
    child_manifest = {
        "schemaVersion": 2,
        "tier": 1,
        "extensionId": "acme.pg-child",
        "publisher": "acme",
        "name": "pg-child",
        "displayName": "PG Child",
        "version": "1.0.0",
        "minHostVersion": "2.0.0",
        "kind": "ui-extension",
        "platforms": ["desktop_egui", "web_wasm_dom", "android", "ios"],
        "permissions": ["ui.slot.home_widgets"],
        "dependencies": {"ext.cost-tracker": "^1.0.0"},
        "contributes": {
            "slots": [{"contributionId": "pg-c", "slotId": "home.widgets", "mutation": "append", "title": "PG Child"}]
        },
        "integrity": {"catalogId": "aiagent.rich.v2", "wasmAllowed": False, "scriptAllowed": False},
    }
    c_rel = fresh_store.create_release(
        s1,
        extension_id="acme.pg-child",
        version="1.0.0",
        package_kind="client-ui",
        manifest=child_manifest,
    )
    fresh_store.approve_release(
        s1,
        release_id=c_rel["releaseId"],
        expected_artifact_sha256=c_rel["artifactSha256"],
        approved_capabilities=c_rel["permissions"],
    )
    act2 = fresh_store.activate_release(
        s1,
        release_id=c_rel["releaseId"],
        expected_artifact_sha256=c_rel["artifactSha256"],
        expected_config_revision=2,
    )
    assert act2["configRevision"] == 3

    lkg = fresh_store.promote_lkg(s1, expected_config_revision=3)
    assert lkg["lkgSnapshotId"] == act2["snapshot"]["id"]

    dis = fresh_store.disable_extension(s1, extension_id="ext.cost-tracker", expected_config_revision=3)
    assert dis["cascadeDisabled"] == ["acme.pg-child"]
    assert dis["configRevision"] == 4

    rb = fresh_store.rollback(s1, confirm_reauth=True, expected_config_revision=4)
    assert rb["configRevision"] == 5
    assert rb["rolledBackToRevision"] == 3

    rev = fresh_store.revoke_release(s1, release_id=base_rel["releaseId"], reason="pg_test", expected_config_revision=5)
    assert rev["revocationEpoch"] == 2
    assert rev["cascadeDisabled"] == ["acme.pg-child"]

    # 4. Device sync persistence & revocation purge flag
    ds = fresh_store.sync_device(
        s1,
        device_id="pg-dev-1",
        platform="web",
        applied_config_revision=2,
        applied_revocation_epoch=1,
        device_overrides={"density": "compact"},
    )
    assert ds["mustPurgeRevokedState"] is True
    assert ds["desiredRevocationEpoch"] == 2

    # 5. Transactional KV persistence & 64 KiB / 32-key quota enforcement
    kv1 = fresh_store.kv_set(s1, extension_id="ext.quick-prompts", key="p1", value={"text": "hello"})
    assert kv1["revision"] == 1
    assert fresh_store.kv_get(s1, extension_id="ext.quick-prompts", key="p1")["value"] == {"text": "hello"}
    assert len(fresh_store.kv_list(s1, extension_id="ext.quick-prompts")) == 1
    assert fresh_store.kv_delete(s1, extension_id="ext.quick-prompts", key="p1") is True

    # 32-key quota in PG
    for i in range(32):
        fresh_store.kv_set(s1, extension_id="acme.pg-kv", key=f"k_{i}", value=i)
    with pytest.raises(UiCustomizationV2Error) as exc_kv:
        fresh_store.kv_set(s1, extension_id="acme.pg-kv", key="k_32", value=32)
    assert exc_kv.value.http_status == 413

    # 6. Marketplace publish, list, and install persistence
    pkg = fresh_store.publish_marketplace_package(s1, release_id=c_rel["releaseId"], visibility="workspace", license_name="MIT")
    assert len(fresh_store.list_marketplace_packages(s1, visibility="workspace")) == 1
    installed = fresh_store.install_marketplace_package(s1, package_id=pkg["id"])
    assert installed["extensionId"] == "acme.pg-child"
    assert installed["status"] == "PENDING_APPROVAL"
