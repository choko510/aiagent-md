from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aiagent_automation.campaign import FakeClock
from aiagent_automation.change_adapters import (
    DefaultEntityMappingAdapter,
    DefaultExtractionAdapter,
    adapt_ai06_extraction,
    redact_source_url,
)
from aiagent_automation.change_intelligence import (
    ArticleValue,
    ChangeAccessError,
    ChangeBaseline,
    ChangePolicy,
    ChangeSeriesKey,
    ChangeSnapshot,
    ChangeValidationError,
    ChangeVersionConflict,
    FieldObservation,
    MoneyValue,
    ObservationProvenance,
    StockValue,
    StructuredAttributesValue,
    ValidityPeriodValue,
    evaluate_change,
    parse_money_value,
)
from aiagent_automation.change_store import (
    InMemoryChangeStore,
    WatchRegistration,
)
from aiagent_automation.watch import (
    DailyWatch,
    SqliteWatchHarness,
    WatchController,
    WatchObservationDispatcher,
)

T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def _series(
    *,
    tenant_id: str = "t1",
    owner_user_id: str = "u1",
    target_id: str = "item:sku-a",
    entity_mapping_ref: str = "ent-1:rev-1",
    locale: str = "ja-JP",
    region: str = "JP",
    session_profile: str = "anonymous",
    condition: str = "new|tax:included",
    currency: str = "JPY",
    extractor_revision: str = "html-v1",
) -> ChangeSeriesKey:
    return ChangeSeriesKey(
        tenant_id=tenant_id,
        owner_user_id=owner_user_id,
        target_id=target_id,
        entity_mapping_ref=entity_mapping_ref,
        locale=locale,
        region=region,
        session_profile=session_profile,
        condition=condition,
        currency=currency,
        extractor_revision=extractor_revision,
    )


def _price_snap(
    obs_id: str,
    amount: int,
    *,
    at: datetime = T0,
    source_at: datetime | None = None,
    series: ChangeSeriesKey | None = None,
    status: str = "ok",
    etag_hash: str | None = "etag-1",
    tax_mode: str = "included",
    currency: str = "JPY",
    restore_incarnation: int = 1,
    watch_rev: int = 1,
    provenance: ObservationProvenance = "SERVER_OBSERVATION",
) -> ChangeSnapshot:
    sk = series or _series(currency=currency)
    fields = (
        (
            FieldObservation(
                field_path="price.current",
                kind="price",
                value=MoneyValue(minor_units=amount, currency=currency, tax_mode=tax_mode),  # type: ignore[arg-type]
                status="valid",
                source_locator="css:#price",
            ),
        )
        if status == "ok"
        else ()
    )
    return ChangeSnapshot(
        snapshot_id=f"snap-{obs_id}",
        observation_id=obs_id,
        watch_id="w1",
        watch_definition_revision=watch_rev,
        series_key=sk,
        status=status,  # type: ignore[arg-type]
        retrieved_at=at,
        observed_at=at if status == "ok" else None,
        source_at=source_at or at,
        evidence_ref=f"ev://{obs_id}",
        source_url_redacted="https://shop.example.jp/item/sku-a",
        etag_hash=etag_hash,
        fields=fields,
        restore_incarnation=restore_incarnation,
        provenance=provenance,
    )


def _make_store() -> tuple[InMemoryChangeStore, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    class Sink:
        def emit(self, **kw: Any) -> dict[str, Any]:
            item = {
                "id": f"notif-{len(sent) + 1}",
                "bindingId": "bind-1",
                "semanticEventKey": kw["semantic_event_key"],
                "sourceKind": "watch",
                "sourceRef": kw["watch_id"],
                "title": kw["title"],
                "summaryText": kw["summary_text"],
                "evidenceUrls": kw["evidence_urls"],
                "status": "QUEUED",
                "createdAt": T0.isoformat(),
            }
            sent.append(item)
            return item

    store = InMemoryChangeStore(outbox_sink=Sink())
    store.register_watch(
        WatchRegistration(
            tenant_id="t1",
            watch_id="w1",
            owner_user_id="u1",
            workspace_id="ws1",
            revision=1,
            active=True,
        )
    )
    return store, sent


def test_first_baseline_triggers_zero_and_price_drop_triggers_one() -> None:
    store, sent = _make_store()
    policy = ChangePolicy(direction="down", min_abs_delta_minor_units=500)

    r1 = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-1", 10_000, at=T0),
        policy=policy,
        now=T0,
    )
    assert r1["decision"]["outcome"] == "seed"
    assert r1["decision"]["shouldNotify"] is False
    assert r1["baseline"]["version"] == 1
    assert len(sent) == 0

    t1 = T0 + timedelta(minutes=5)
    r2 = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-2", 8_000, at=t1),
        policy=policy,
        now=t1,
    )
    assert r2["decision"]["outcome"] == "changed"
    assert r2["decision"]["shouldNotify"] is True
    assert r2["decision"]["changedFields"][0]["deltaMinorUnits"] == "-2000"
    assert r2["baseline"]["version"] == 2
    assert len(sent) == 1
    assert "-2000" in sent[0]["summaryText"]


def test_html_noise_only_triggers_zero_even_when_raw_html_changes() -> None:
    store, sent = _make_store()
    extractor = DefaultExtractionAdapter()
    sk = _series()
    policy = ChangePolicy()

    html1 = """
    <html><head><title>Laptop Deal</title><meta name="csrf-token" content="tok-111"></head>
    <body>
      <aside class="ad-banner">Buy Ads 111</aside>
      <div class="promo-clock">2026-11-30T09:00:00Z</div>
      <span data-change-field="price">¥10,000</span>
      <span data-change-field="stock">in_stock</span>
      <main>Core i7 Laptop session_id=abc123 2026-11-30T09:00:00Z</main>
    </body></html>
    """
    html2 = """
    <html><head><title>Laptop Deal</title><meta name="csrf-token" content="tok-999"></head>
    <body>
      <aside class="ad-banner">Buy Ads 999 DIFFERENT</aside>
      <div class="promo-clock">2026-11-30T09:10:00Z</div>
      <span data-change-field="price">¥10,000</span>
      <span data-change-field="stock">in_stock</span>
      <main>Core i7 Laptop session_id=zzz999 2026-11-30T09:10:00Z</main>
    </body></html>
    """

    snap1 = extractor.extract(
        snapshot_id="s1",
        observation_id="obs-h1",
        watch_id="w1",
        watch_definition_revision=1,
        series_key=sk,
        raw_payload=html1,
        content_type="text/html",
        retrieved_at=T0,
        source_url="https://shop.example.jp/item?token=secret123&id=1",
    )
    snap2 = extractor.extract(
        snapshot_id="s2",
        observation_id="obs-h2",
        watch_id="w1",
        watch_definition_revision=1,
        series_key=sk,
        raw_payload=html2,
        content_type="text/html",
        retrieved_at=T0 + timedelta(minutes=10),
        source_url="https://shop.example.jp/item?token=secret999&id=1",
    )
    assert snap1.raw_html_sha256 != snap2.raw_html_sha256
    assert snap1.source_url_redacted == "https://shop.example.jp/item?token=REDACTED&id=1"
    snap1 = ChangeSnapshot(**{**snap1.__dict__, "provenance": "SERVER_OBSERVATION"})
    snap2 = ChangeSnapshot(**{**snap2.__dict__, "provenance": "SERVER_OBSERVATION"})

    store.evaluate_and_record(
        tenant_id="t1", owner_user_id="u1", workspace_id="ws1", watch_id="w1", snapshot=snap1, policy=policy, now=T0
    )
    res2 = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=snap2,
        policy=policy,
        now=T0 + timedelta(minutes=10),
    )
    assert res2["decision"]["outcome"] == "unchanged"
    assert res2["decision"]["shouldNotify"] is False
    assert "NOISE_SUPPRESSED" in res2["decision"]["reasonCodes"]
    assert len(sent) == 0


@pytest.mark.parametrize(
    ("status", "etag", "expected_outcome"),
    [
        ("unavailable", None, "unavailable"),
        ("unauthorized", None, "unauthorized"),
        ("stale", None, "stale"),
        ("extraction_failed", None, "extraction_failed"),
        ("not_modified", "etag-1", "unchanged"),
        ("not_modified", "etag-other", "unknown"),
    ],
)
def test_failure_and_304_preserve_previous_valid_baseline_and_trigger_zero(
    status: str, etag: str | None, expected_outcome: str
) -> None:
    store, sent = _make_store()
    policy = ChangePolicy()

    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-1", 10_000, at=T0, etag_hash="etag-1"),
        policy=policy,
        now=T0,
    )
    t1 = T0 + timedelta(minutes=5)
    res = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-2", 0, at=t1, status=status, etag_hash=etag),
        policy=policy,
        now=t1,
    )
    assert res["decision"]["outcome"] == expected_outcome
    assert res["decision"]["shouldNotify"] is False
    assert res["decision"]["baselineUpdated"] is False
    assert res["baseline"]["version"] == 1
    assert res["baseline"]["fields"]["price.current"]["value"]["minorUnits"] == "10000"
    assert len(sent) == 0


@pytest.mark.parametrize(
    "override",
    [
        {"currency": "USD"},
        {"condition": "used|tax:included"},
        {"locale": "en-US"},
        {"region": "US"},
        {"session_profile": "auth:vip"},
        {"entity_mapping_ref": "ent-2:rev-1"},
        {"extractor_revision": "html-v2"},
    ],
)
def test_cross_series_comparison_rejected(override: dict[str, str]) -> None:
    store, sent = _make_store()
    policy = ChangePolicy()

    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-1", 10_000, at=T0),
        policy=policy,
        now=T0,
    )
    t1 = T0 + timedelta(minutes=5)
    other_series = _series(**override)
    curr = override.get("currency", "JPY")
    res = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-2", 5_000, at=t1, series=other_series, currency=curr),
        policy=policy,
        now=t1,
    )
    assert res["decision"]["outcome"] == "scope_mismatch"
    assert res["decision"]["shouldNotify"] is False
    assert res["decision"]["baselineUpdated"] is False
    assert len(sent) == 0


def test_out_of_order_and_duplicate_observations_never_emit_duplicate_or_regress() -> None:
    store, sent = _make_store()
    policy = ChangePolicy()

    t2 = T0 + timedelta(minutes=10)
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-newer", 10_000, at=t2, source_at=t2),
        policy=policy,
        now=t2,
    )
    # Older source_at arrives later
    res_old = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-older", 7_000, at=t2 + timedelta(minutes=1), source_at=T0),
        policy=policy,
        now=t2 + timedelta(minutes=1),
    )
    assert res_old["decision"]["outcome"] == "out_of_order"
    assert res_old["decision"]["shouldNotify"] is False
    assert res_old["baseline"]["version"] == 1

    # Valid change
    t3 = t2 + timedelta(minutes=5)
    res_chg = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-chg", 8_000, at=t3, source_at=t3),
        policy=policy,
        now=t3,
    )
    assert res_chg["decision"]["outcome"] == "changed"
    assert len(sent) == 1

    # Duplicate observation_id -> deduplicated, 0 new notifications
    res_dup = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-chg", 8_000, at=t3, source_at=t3),
        policy=policy,
        now=t3,
    )
    assert res_dup["decision"]["deduplicated"] is True
    assert res_dup["decision"]["shouldNotify"] is False
    assert len(sent) == 1


def test_stopped_revoked_and_restore_incarnation_fencing() -> None:
    store, sent = _make_store()
    policy = ChangePolicy()

    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-1", 10_000, at=T0),
        policy=policy,
        now=T0,
    )
    # Pause watch
    store.set_watch_active("t1", "w1", False)
    r_paused = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-2", 8_000, at=T0 + timedelta(minutes=1)),
        policy=policy,
        now=T0 + timedelta(minutes=1),
    )
    assert r_paused["decision"]["outcome"] == "blocked"
    assert "WATCH_INACTIVE" in r_paused["decision"]["reasonCodes"]

    # Re-enable watch, bump restore incarnation -> old snapshot incarnation blocked
    store.set_watch_active("t1", "w1", True)
    store.bump_restore_incarnation()
    r_inc = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-3", 8_000, at=T0 + timedelta(minutes=2), restore_incarnation=1),
        policy=policy,
        now=T0 + timedelta(minutes=2),
    )
    assert r_inc["decision"]["outcome"] == "blocked"
    assert "RESTORE_INCARNATION_MISMATCH" in r_inc["decision"]["reasonCodes"]

    # Revoke owner -> blocked
    store.revoke_owner("t1", "w1")
    r_rev = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("obs-4", 8_000, at=T0 + timedelta(minutes=3), restore_incarnation=2),
        policy=policy,
        now=T0 + timedelta(minutes=3),
    )
    assert r_rev["decision"]["outcome"] == "blocked"
    assert "OWNER_REVOKED" in r_rev["decision"]["reasonCodes"]
    assert len(sent) == 0


def test_zero_denominator_percentage_and_jpy_decimal_validation() -> None:
    with pytest.raises(ChangeValidationError, match="DECIMAL_NOT_ALLOWED_FOR_ZERO_EXP_CURRENCY"):
        parse_money_value("44.1", "JPY")
    assert parse_money_value("12.34", "USD").minor_units == 1234

    sk = _series()
    baseline = ChangeBaseline(
        tenant_id="t1",
        owner_user_id="u1",
        watch_id="w1",
        series_digest=sk.digest(),
        series_key=sk,
        watch_definition_revision=1,
        version=1,
        snapshot_id="s0",
        observation_id="o0",
        source_at=T0,
        observed_at=T0,
        retrieved_at=T0,
        etag_hash=None,
        evidence_ref="ev://0",
        fields={
            "price.current": FieldObservation(
                field_path="price.current",
                kind="price",
                value=MoneyValue(minor_units=0, currency="JPY", tax_mode="included"),
            )
        },
    )
    snap = _price_snap("o1", 500, at=T0 + timedelta(minutes=5))
    # With min_rel_bps > 0 and before == 0 -> guarded, no ZeroDivisionError, does not trigger
    dec_guarded = evaluate_change(
        snap,
        baseline,
        ChangePolicy(min_abs_delta_minor_units=1, min_rel_bps=500),
        now=T0 + timedelta(minutes=5),
        decision_id="d1",
    )
    assert dec_guarded.should_notify is False
    assert any("ZERO_DENOMINATOR_GUARD" in r for r in dec_guarded.reason_codes)

    # With min_rel_bps == 0 -> abs diff fires cleanly with relative_bps=None
    dec_abs = evaluate_change(
        snap,
        baseline,
        ChangePolicy(min_abs_delta_minor_units=100, min_rel_bps=0),
        now=T0 + timedelta(minutes=5),
        decision_id="d2",
    )
    assert dec_abs.should_notify is True
    assert dec_abs.changed_fields[0].relative_bps is None
    assert dec_abs.changed_fields[0].delta_minor_units == "500"


def test_stock_validity_attributes_article_identifier_and_thresholds() -> None:
    sk = _series(currency="NONE")
    store, sent = _make_store()

    def multi_snap(
        obs_id: str,
        at: datetime,
        stock: str,
        until: datetime,
        tag: str,
        title: str,
        shipping: str,
    ) -> ChangeSnapshot:
        return ChangeSnapshot(
            snapshot_id=f"s-{obs_id}",
            observation_id=obs_id,
            watch_id="w1",
            watch_definition_revision=1,
            series_key=sk,
            status="ok",
            retrieved_at=at,
            observed_at=at,
            source_at=at,
            fields=(
                FieldObservation("stock.availability", "stock", StockValue(stock)),  # type: ignore[arg-type]
                FieldObservation(
                    "campaign.validity",
                    "validity_period",
                    ValidityPeriodValue(valid_from=T0, valid_until=until, label="promo"),
                ),
                FieldObservation("release.identifier", "identifier", tag),
                FieldObservation(
                    "article.main",
                    "article",
                    ArticleValue(title=title, normalized_text=f"Body for {tag}"),
                ),
                FieldObservation(
                    "terms.attributes",
                    "attributes",
                    StructuredAttributesValue({"shipping": shipping}),
                ),
            ),
            provenance="SERVER_OBSERVATION",
        )

    policy = ChangePolicy(debounce_count=2, cooldown_seconds=600)
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=multi_snap("m1", T0, "unknown", T0 + timedelta(days=5), "v1.0.0", "Release 1", "free"),
        policy=policy,
        now=T0,
    )
    # unknown -> unavailable MUST NOT trigger stock change
    r_unk = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=multi_snap(
            "m2", T0 + timedelta(minutes=1), "unavailable", T0 + timedelta(days=5), "v1.0.0", "Release 1", "free"
        ),
        policy=policy,
        now=T0 + timedelta(minutes=1),
    )
    assert r_unk["decision"]["outcome"] == "unchanged"
    assert "STOCK_UNKNOWN_NO_TRIGGER:stock.availability" in r_unk["decision"]["reasonCodes"]

    # Now unavailable -> available + tag/period/article/shipping change (debounce 1/2 -> suppressed!)
    s3 = multi_snap(
        "m3", T0 + timedelta(minutes=2), "available", T0 + timedelta(days=7), "v1.1.0", "Release 1.1", "paid"
    )
    r_deb1 = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=s3,
        policy=policy,
        now=T0 + timedelta(minutes=2),
    )
    assert r_deb1["decision"]["outcome"] == "suppressed"
    assert any(r.startswith("DEBOUNCE_PENDING:1/2") for r in r_deb1["decision"]["reasonCodes"])
    assert len(sent) == 0

    # Debounce 2/2 confirms!
    s4 = multi_snap(
        "m4", T0 + timedelta(minutes=3), "available", T0 + timedelta(days=7), "v1.1.0", "Release 1.1", "paid"
    )
    r_deb2 = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=s4,
        policy=policy,
        now=T0 + timedelta(minutes=3),
    )
    assert r_deb2["decision"]["outcome"] == "changed"
    assert len(r_deb2["decision"]["changedFields"]) == 5
    assert len(sent) == 1

    # Immediate next change within cooldown (600s) is suppressed
    s5 = multi_snap(
        "m5", T0 + timedelta(minutes=4), "unavailable", T0 + timedelta(days=7), "v1.2.0", "Release 1.2", "paid"
    )
    r_cool = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=s5,
        policy=ChangePolicy(debounce_count=1, cooldown_seconds=600),
        now=T0 + timedelta(minutes=4),
    )
    assert r_cool["decision"]["outcome"] == "suppressed"
    assert "COOLDOWN_ACTIVE" in r_cool["decision"]["reasonCodes"]
    assert len(sent) == 1


def test_hysteresis_suppresses_small_oscillation() -> None:
    store, sent = _make_store()
    policy = ChangePolicy(direction="any", min_abs_delta_minor_units=100, hysteresis_minor_units=500)
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("h1", 10_000, at=T0),
        policy=policy,
        now=T0,
    )
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("h2", 9_000, at=T0 + timedelta(minutes=1)),
        policy=policy,
        now=T0 + timedelta(minutes=1),
    )
    assert len(sent) == 1

    # 9,000 -> 9,200 (delta=200 >= min_abs=100, but < hysteresis=500 from last notified 9,000)
    r_hyst = store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("h3", 9_200, at=T0 + timedelta(minutes=2)),
        policy=policy,
        now=T0 + timedelta(minutes=2),
    )
    assert r_hyst["decision"]["shouldNotify"] is False
    assert any("HYSTERESIS_SUPPRESSED" in r for r in r_hyst["decision"]["reasonCodes"])
    assert len(sent) == 1


def test_concurrent_cas_updates_emit_at_most_one_notification() -> None:
    store, sent = _make_store()
    policy = ChangePolicy()
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=_price_snap("c1", 10_000, at=T0),
        policy=policy,
        now=T0,
    )

    def worker(obs_id: str) -> str:
        try:
            res = store.evaluate_and_record(
                tenant_id="t1",
                owner_user_id="u1",
                workspace_id="ws1",
                watch_id="w1",
                snapshot=_price_snap(obs_id, 8_000, at=T0 + timedelta(minutes=5)),
                policy=policy,
                now=T0 + timedelta(minutes=5),
                expected_version=1,
            )
            return str(res["decision"]["outcome"])
        except ChangeVersionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(worker, ["race-1", "race-2", "race-3", "race-4"]))

    assert outcomes.count("changed") == 1
    assert outcomes.count("conflict") == 3
    assert len(sent) == 1


def test_end_to_end_watch_scheduler_to_change_intelligence_and_outbox(tmp_path: Path) -> None:
    class MockQueue:
        def __init__(self) -> None:
            self.keys: list[str] = []

        def request_watch(self, *, tenant_id: str, watch_id: str, slot_utc: str, dedupe_key: str) -> bool:
            del tenant_id, watch_id, slot_utc
            self.keys.append(dedupe_key)
            return True

    clock = FakeClock(datetime(2026, 11, 30, 0, 5, tzinfo=UTC))  # 09:05 JST
    watch_store = SqliteWatchHarness(tmp_path / "watch.sqlite")
    queue = MockQueue()
    ctrl = WatchController(watch_store, clock, queue)
    change_store, sent = _make_store()
    dispatcher = WatchObservationDispatcher(ctrl, change_store)

    dw = DailyWatch("w1", "t1", 1, "Asia/Tokyo", 9, 0, "2026-01-01T00:00:00Z", 5)
    policy = ChangePolicy(direction="down", min_abs_delta_minor_units=500)

    # Day 1 slot: seeds baseline (0 notifications)
    out1 = dispatcher.run_slot(
        dw,
        owner_user_id="u1",
        workspace_id="ws1",
        snapshot=_price_snap("slot-d1", 10_000, at=clock.now()),
        policy=policy,
    )
    assert out1["claimed"] is True
    assert len(sent) == 0

    # Day 2 slot: price drops 10,000 -> 8,000 -> emits 1 Outbox notification
    clock.advance(hours=24)
    out2 = dispatcher.run_slot(
        dw,
        owner_user_id="u1",
        workspace_id="ws1",
        snapshot=_price_snap("slot-d2", 8_000, at=clock.now()),
        policy=policy,
    )
    assert out2["claimed"] is True
    assert len(sent) == 1


def test_ai06_and_ai01_adapters_and_url_redaction() -> None:
    assert (
        redact_source_url("https://user:pass@shop.jp/p?token=abc&item=1#frag")
        == "https://shop.jp/p?token=REDACTED&item=1"
    )

    ent = DefaultEntityMappingAdapter().resolve(
        tenant_id="t1", target_id="t", raw_attributes={"entityId": "sku-9", "mappingRevision": "m3"}
    )
    assert ent.to_series_ref() == "sku-9:m3"

    sk = _series(entity_mapping_ref=ent.to_series_ref())
    snap = adapt_ai06_extraction(
        snapshot_id="s-ai06",
        observation_id="o-ai06",
        watch_id="w1",
        watch_definition_revision=1,
        series_key=sk,
        retrieved_at=T0,
        ai06_outcome={
            "candidates": [
                {
                    "fieldKey": "amount",
                    "value": "8000",
                    "currency": "JPY",
                    "verification": "anchored",
                    "conditions": ["tax:unknown"],
                },
            ]
        },
        ai06_citations=[{"locator": {"kind": "csv", "row": 1}}],
    )
    # Unknown tax fails closed -> no valid fields -> extraction_failed
    assert snap.status == "extraction_failed"


def test_observation_provenance_and_digest_conflict() -> None:
    store, sent = _make_store()
    policy = ChangePolicy()

    # CHG-01: USER_PROVIDED observation cannot mutate baseline/Outbox via evaluate_and_record.
    user_snap = _price_snap("obs-user-1", 10_000, at=T0, provenance="USER_PROVIDED")
    with pytest.raises(ChangeAccessError) as exc_prov:
        store.evaluate_and_record(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="ws1",
            watch_id="w1",
            snapshot=user_snap,
            policy=policy,
            now=T0,
        )
    assert exc_prov.value.code == "UNVERIFIED_OBSERVATION_FORBIDDEN"
    assert len(sent) == 0

    # Same observation_id with altered payload raises OBSERVATION_DIGEST_CONFLICT (412).
    srv_snap1 = _price_snap("obs-srv-1", 10_000, at=T0, provenance="SERVER_OBSERVATION")
    store.evaluate_and_record(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="ws1",
        watch_id="w1",
        snapshot=srv_snap1,
        policy=policy,
        now=T0,
    )
    srv_snap_altered = _price_snap("obs-srv-1", 7_777, at=T0, provenance="SERVER_OBSERVATION")
    with pytest.raises(ChangeVersionConflict, match="OBSERVATION_DIGEST_CONFLICT"):
        store.evaluate_and_record(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="ws1",
            watch_id="w1",
            snapshot=srv_snap_altered,
            policy=policy,
            now=T0,
        )
