from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from aiagent_automation.change_adapters import DefaultObservationProjectionAdapter
from aiagent_automation.change_intelligence import ChangeAccessError, ChangePolicy, MoneyValue
from aiagent_automation.change_store import InMemoryChangeStore, WatchRegistration
from aiagent_automation.watch_runner import (
    WatchRunner,
    watch_auto_dispatch_availability_decision,
    watch_auto_dispatch_enabled,
)

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
TENANT_ID = "01980000-0000-7000-8000-000000000001"
USER_ID = "01980000-0000-7000-8000-000000000002"
WS_ID = "01980000-0000-7000-8000-000000000003"
BINDING_ID = "01980000-0000-7000-8000-000000000010"


def test_watch_auto_dispatch_default_off_and_production_hard_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", raising=False)
    monkeypatch.setenv("AIAGENT_PROFILE", "development")
    assert watch_auto_dispatch_enabled() is False
    assert watch_auto_dispatch_availability_decision() == (False, "WATCH_AUTO_DISPATCH_DISABLED")

    monkeypatch.setenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", "1")
    assert watch_auto_dispatch_availability_decision(profile="development") == (True, "OK")
    assert watch_auto_dispatch_availability_decision(profile="production") == (
        False,
        "WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED",
    )


def test_watch_runner_skips_when_disabled_or_production(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailIfCalledDb:
        def conn(self) -> Any:
            raise AssertionError("DB must not be queried when disabled")

        def tx(self, *, tenant: str | None = None) -> Any:
            del tenant
            raise AssertionError("DB tx must not run when disabled")

    runner = WatchRunner(_FailIfCalledDb())  # type: ignore[arg-type]

    monkeypatch.delenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", raising=False)
    rep_off = runner.tick_once(now=T0)
    assert rep_off.skipped_reason == "WATCH_AUTO_DISPATCH_DISABLED"
    assert rep_off.slots_claimed == 0

    monkeypatch.setenv("AIAGENT_WATCH_AUTO_DISPATCH_ENABLED", "1")
    monkeypatch.setenv("AIAGENT_PROFILE", "production")
    rep_prod = runner.tick_once(now=T0)
    assert rep_prod.skipped_reason == "WATCH_AUTO_DISPATCH_PRODUCTION_DISABLED"
    assert rep_prod.slots_claimed == 0


def test_observation_projection_port_wex_and_ai05_and_safety() -> None:
    adapter = DefaultObservationProjectionAdapter()

    # 1. Valid WEX observationRecords -> SERVER_OBSERVATION MoneyValue
    snap_ok, _ = adapter.project_observation(
        watch_id="w1",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationRecords": [
                {
                    "observationId": "obs-wex-1",
                    "acquisition": "succeeded",
                    "fetchedAt": T0.isoformat(),
                    "observedAt": T0.isoformat(),
                    "sourceUrlSanitized": "https://shop.example/item?token=REDACTED",
                    "sourceArtifactId": "art-1",
                    "fieldKey": "price.current",
                    "role": "price",
                    "valueState": "ok",
                    "value": "45000",
                    "currency": "JPY",
                    "provenanceKind": "SERVER_FETCH",
                    "verifiedLocator": True,
                    "verifiedAcquisition": True,
                }
            ]
        },
        default_now=T0,
    )
    assert snap_ok.status == "ok"
    assert snap_ok.provenance == "SERVER_OBSERVATION"
    assert isinstance(snap_ok.fields[0].value, MoneyValue)
    assert snap_ok.fields[0].value.minor_units == 45000

    # 2. Failed acquisition NEVER becomes ok or price 0
    snap_fail, _ = adapter.project_observation(
        watch_id="w1",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationRecords": [
                {
                    "observationId": "obs-wex-fail",
                    "acquisition": "failed",
                    "fetchedAt": T0.isoformat(),
                    "fieldKey": "price.current",
                    "role": "price",
                    "valueState": "unknown",
                    "value": None,
                    "provenanceKind": "SERVER_FETCH",
                }
            ]
        },
        default_now=T0,
    )
    assert snap_fail.status == "unavailable"
    assert snap_fail.fields == ()

    # 3. USER_PROVIDED provenance is NEVER promoted to SERVER_OBSERVATION
    snap_user, _ = adapter.project_observation(
        watch_id="w1",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationRecords": [
                {
                    "observationId": "obs-user-1",
                    "acquisition": "succeeded",
                    "fetchedAt": T0.isoformat(),
                    "fieldKey": "price.current",
                    "role": "price",
                    "valueState": "ok",
                    "value": "1000",
                    "currency": "JPY",
                    "provenanceKind": "USER_PROVIDED",
                }
            ]
        },
        default_now=T0,
    )
    assert snap_user.provenance == "USER_PROVIDED"

    # 4. AI-05 canonical hook readiness
    class _Ai05Source:
        def to_canonical_observation_snapshot(self, **kw: Any) -> tuple[Any, ChangePolicy]:
            return adapter.project_observation(
                watch_id=kw["watch_id"],
                watch_definition_revision=kw["watch_definition_revision"],
                tenant_id=kw["tenant_id"],
                owner_user_id=kw["owner_user_id"],
                payload={
                    "observationId": "obs-ai05-1",
                    "currency": "JPY",
                    "fields": [
                        {
                            "fieldPath": "price.current",
                            "kind": "price",
                            "status": "valid",
                            "value": {"kind": "money", "minorUnits": "39800", "currency": "JPY", "taxMode": "included"},
                        }
                    ],
                },
                default_now=kw["default_now"],
                provenance=kw["provenance"],
            )

    snap_ai05, _ = adapter.project_observation(
        watch_id="w1",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload=_Ai05Source(),  # type: ignore[arg-type]
        default_now=T0,
    )
    assert snap_ai05.status == "ok"
    assert isinstance(snap_ai05.fields[0].value, MoneyValue)
    assert snap_ai05.fields[0].value.minor_units == 39800


def test_watch_pipeline_price_change_vs_failure_noise_and_user_provided() -> None:
    sent: list[dict[str, Any]] = []

    class _Sink:
        def emit(self, **kw: Any) -> dict[str, Any]:
            sent.append(kw)
            return {"id": f"n-{len(sent)}", "status": "QUEUED"}

    store = InMemoryChangeStore(outbox_sink=_Sink())
    store.register_watch(
        WatchRegistration(
            tenant_id=TENANT_ID,
            watch_id="w-price",
            owner_user_id=USER_ID,
            workspace_id=WS_ID,
            revision=1,
            active=True,
            notification_binding_ids=(BINDING_ID,),
        )
    )
    adapter = DefaultObservationProjectionAdapter()

    # 1. Seed baseline 45,000 JPY (HTML with ad/clock noise) -> 0 notifications
    html_seed = (
        "<html><body>"
        "<div class='ad-banner'>Promo 99999</div>"
        "<span class='timestamp'>10:00:00</span>"
        "<span data-change-field='price'>45000</span>"
        "</body></html>"
    )
    snap1, pol1 = adapter.project_observation(
        watch_id="w-price",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={"observationId": "obs-1", "rawPayload": html_seed, "contentType": "text/html", "currency": "JPY"},
        default_now=T0,
        provenance="SERVER_OBSERVATION",
    )
    r1 = store.evaluate_and_record(
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        workspace_id=WS_ID,
        watch_id="w-price",
        snapshot=snap1,
        policy=pol1,
        now=T0,
        binding_ids=[BINDING_ID],
    )
    assert r1["decision"]["outcome"] == "seed"
    assert len(sent) == 0

    # 2. Ad/timestamp noise only -> unchanged -> 0 notifications
    html_noise = (
        "<html><body>"
        "<div class='ad-banner'>Different AD 12345</div>"
        "<span class='timestamp'>10:05:00</span>"
        "<span data-change-field='price'>45000</span>"
        "</body></html>"
    )
    snap_noise, pol_noise = adapter.project_observation(
        watch_id="w-price",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationId": "obs-noise",
            "rawPayload": html_noise,
            "contentType": "text/html",
            "currency": "JPY",
        },
        default_now=T0 + timedelta(minutes=5),
        provenance="SERVER_OBSERVATION",
    )
    r_noise = store.evaluate_and_record(
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        workspace_id=WS_ID,
        watch_id="w-price",
        snapshot=snap_noise,
        policy=pol_noise,
        now=T0 + timedelta(minutes=5),
        binding_ids=[BINDING_ID],
    )
    assert r_noise["decision"]["outcome"] == "unchanged"
    assert len(sent) == 0

    # 3. Fetch failure -> unavailable, 0 notifications, baseline preserved at 45,000 JPY
    snap_fail, pol_fail = adapter.project_observation(
        watch_id="w-price",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationRecords": [
                {
                    "observationId": "obs-fail",
                    "acquisition": "unavailable",
                    "fetchedAt": (T0 + timedelta(minutes=10)).isoformat(),
                    "fieldKey": "price.current",
                    "role": "price",
                    "valueState": "unknown",
                    "value": None,
                    "provenanceKind": "SERVER_FETCH",
                }
            ]
        },
        default_now=T0 + timedelta(minutes=10),
        provenance="SERVER_OBSERVATION",
    )
    r_fail = store.evaluate_and_record(
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        workspace_id=WS_ID,
        watch_id="w-price",
        snapshot=snap_fail,
        policy=pol_fail,
        now=T0 + timedelta(minutes=10),
        binding_ids=[BINDING_ID],
    )
    assert r_fail["decision"]["outcome"] == "unavailable"
    assert r_fail["decision"]["baselineUpdated"] is False
    assert len(sent) == 0

    # 4. USER_PROVIDED observation -> 403 UNVERIFIED_OBSERVATION_FORBIDDEN, 0 notifications
    snap_user, pol_user = adapter.project_observation(
        watch_id="w-price",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={
            "observationId": "obs-user",
            "currency": "JPY",
            "provenanceKind": "USER_PROVIDED",
            "fields": [
                {
                    "fieldPath": "price.current",
                    "kind": "price",
                    "status": "valid",
                    "value": {"kind": "money", "minorUnits": "40000", "currency": "JPY", "taxMode": "included"},
                }
            ],
        },
        default_now=T0 + timedelta(minutes=12),
    )
    with pytest.raises(ChangeAccessError, match="UNVERIFIED_OBSERVATION_FORBIDDEN"):
        store.evaluate_and_record(
            tenant_id=TENANT_ID,
            owner_user_id=USER_ID,
            workspace_id=WS_ID,
            watch_id="w-price",
            snapshot=snap_user,
            policy=pol_user,
            now=T0 + timedelta(minutes=12),
            binding_ids=[BINDING_ID],
        )
    assert len(sent) == 0

    # 5. Real price drop 45,000 -> 42,000 JPY -> sends 1 notification
    html_drop = "<html><body><span data-change-field='price'>42000</span></body></html>"
    snap_drop, pol_drop = adapter.project_observation(
        watch_id="w-price",
        watch_definition_revision=1,
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        payload={"observationId": "obs-drop", "rawPayload": html_drop, "contentType": "text/html", "currency": "JPY"},
        default_now=T0 + timedelta(minutes=15),
        provenance="SERVER_OBSERVATION",
    )
    r_drop = store.evaluate_and_record(
        tenant_id=TENANT_ID,
        owner_user_id=USER_ID,
        workspace_id=WS_ID,
        watch_id="w-price",
        snapshot=snap_drop,
        policy=pol_drop,
        now=T0 + timedelta(minutes=15),
        binding_ids=[BINDING_ID],
    )
    assert r_drop["decision"]["outcome"] == "changed"
    assert r_drop["decision"]["shouldNotify"] is True
    assert len(sent) == 1
