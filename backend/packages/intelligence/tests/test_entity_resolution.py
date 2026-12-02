from __future__ import annotations

from datetime import UTC, datetime

import pytest
from aiagent_intelligence import (
    InMemoryIntelligenceStore,
    IntelligenceError,
    IntelligenceService,
    Principal,
    ResolutionPolicy,
    SourceRecord,
    compare_records,
    normalize_capacity,
    normalize_mpn,
    normalize_text,
    resolve_batch,
    validate_gtin,
)


def _principal(tenant: str = "t1", owner: str = "u1", ws: str = "w1") -> Principal:
    return Principal(tenant_id=tenant, owner_user_id=owner, workspace_id=ws)


def _record(
    *,
    source_id: str,
    listing_id: str,
    title: str,
    entity_kind: str = "product",
    price_minor: int | None = 40000,
    currency: str | None = "JPY",
    condition: str = "NEW",
    bundle_count: int | None = 1,
    region: str | None = "JP",
    attributes: dict | None = None,
    tenant: str = "t1",
    owner: str = "u1",
    ws: str = "w1",
) -> SourceRecord:
    now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    return SourceRecord.model_validate(
        {
            "tenant_id": tenant,
            "owner_user_id": owner,
            "workspace_id": ws,
            "source_id": source_id,
            "listing_id": listing_id,
            "entity_kind": entity_kind,
            "title": title,
            "extractor_revision": "v1",
            "fetched_at": now,
            "observed_at": now,
            "evidence_ref": {
                "evidence_id": f"ev:{source_id}:{listing_id}",
                "source_id": source_id,
                "fetched_at": now,
                "source_url_sanitized": f"https://example.invalid/{source_id}/{listing_id}?token=secret123",
            },
            "currency": currency,
            "price_minor": price_minor,
            "price_exponent": 0 if currency == "JPY" else None,
            "condition": condition,
            "bundle_count": bundle_count,
            "region": region,
            "attributes": attributes or {},
        }
    )


def test_normalization_and_gtin_checksum_and_url_redaction() -> None:
    assert normalize_text("  ｉＰｈｏｎｅ　１６  ") == "iphone 16"
    assert validate_gtin("4901234567894") == "4901234567894"  # valid JAN-13
    assert validate_gtin("4901234567895") is None  # bad check digit
    assert validate_gtin("0000000000000") is None
    assert normalize_capacity("２５６ＧＢ") == (256_000, "256GB")
    assert normalize_capacity("1TB") == (1_000_000, "1TB")
    assert normalize_mpn("ab-123/j") == ("ab-123/j", "AB-123/J")

    rec = _record(source_id="site_a", listing_id="1", title="Item")
    assert rec.evidence_ref.source_url_sanitized == "https://example.invalid/site_a/1?token=REDACTED"


def test_same_model_and_capacity_across_two_sites_merges_without_fake_probability() -> None:
    a = _record(
        source_id="shop_a",
        listing_id="a1",
        title="Acme Phone Model-X 256GB Black",
        attributes={"brand": "Acme", "mpn": "MX-256-JP", "capacity": "256GB", "gtin": "4901234567894"},
    )
    b = _record(
        source_id="buyback_b",
        listing_id="b1",
        title="Ａｃｍｅ　ＭＸ－２５６－ＪＰ　２５６ＧＢ",
        attributes={"brand": "Acme", "mpn": "MX-256-JP", "capacity": "256GB", "gtin": "4901234567894"},
    )
    cmp = compare_records(a, b)
    assert cmp.decision == "MATCH"
    assert cmp.is_calibrated is False
    assert cmp.calibrated_probability_bps is None
    assert cmp.confidence_label == "UNCALIBRATED_RULE_SCORE"
    assert "EXACT_GTIN_MATCH" in cmp.reasons


def test_hard_vetoes_reject_capacity_condition_bundle_and_gtin_conflicts() -> None:
    base = _record(
        source_id="s1",
        listing_id="1",
        title="Acme Phone MX 128GB",
        condition="NEW",
        bundle_count=1,
        attributes={"brand": "Acme", "mpn": "MX", "capacity": "128GB", "color": "black"},
    )
    diff_cap = _record(
        source_id="s2",
        listing_id="2",
        title="Acme Phone MX 256GB",
        condition="NEW",
        bundle_count=1,
        attributes={"brand": "Acme", "mpn": "MX", "capacity": "256GB", "color": "black"},
    )
    used_cond = _record(
        source_id="s3",
        listing_id="3",
        title="Acme Phone MX 128GB Used",
        condition="USED",
        bundle_count=1,
        attributes={"brand": "Acme", "mpn": "MX", "capacity": "128GB", "color": "black"},
    )
    bundle_two = _record(
        source_id="s4",
        listing_id="4",
        title="Acme Phone MX 128GB 2-pack",
        condition="NEW",
        bundle_count=2,
        attributes={"brand": "Acme", "mpn": "MX", "capacity": "128GB", "color": "black"},
    )

    assert compare_records(base, diff_cap).decision == "REJECT"
    assert "VETO_CAPACITY_MISMATCH" in compare_records(base, diff_cap).veto_codes
    assert compare_records(base, used_cond).decision == "REJECT"
    assert "VETO_CONDITION_MISMATCH" in compare_records(base, used_cond).veto_codes
    assert compare_records(base, bundle_two).decision == "REJECT"
    assert "VETO_BUNDLE_COUNT_MISMATCH" in compare_records(base, bundle_two).veto_codes


def test_entity_kind_separation_hotel_and_person_homonym_never_auto_merged() -> None:
    hotel_prop = _record(
        source_id="hotel_a",
        listing_id="p1",
        entity_kind="hotel_property",
        title="Grand Example Hotel Tokyo",
        attributes={"property_id": "htl-100", "address": "1-1 Chiyoda Tokyo"},
    )
    hotel_rate = _record(
        source_id="hotel_a",
        listing_id="r1",
        entity_kind="hotel_rate",
        title="Grand Example Hotel Tokyo Deluxe King",
        attributes={"property_id": "htl-100", "room_type": "deluxe_king", "meal_plan": "breakfast"},
    )
    hotel_other_branch = _record(
        source_id="hotel_b",
        listing_id="p2",
        entity_kind="hotel_property",
        title="Grand Example Hotel Osaka",
        attributes={"property_id": "htl-200", "address": "2-2 Kita Osaka"},
    )

    # Hotel building vs room plan must never merge.
    prop_vs_rate = compare_records(hotel_prop, hotel_rate)
    assert prop_vs_rate.decision == "REJECT"
    assert "VETO_ENTITY_KIND_MISMATCH" in prop_vs_rate.veto_codes

    # Same chain different address / property_id rejected.
    assert compare_records(hotel_prop, hotel_other_branch).decision == "REJECT"

    # Person homonym without official stable ID must NOT auto-merge -> REVIEW only.
    person_a = _record(
        source_id="news_a",
        listing_id="pa",
        entity_kind="public_person",
        title="Taro Yamada",
        price_minor=None,
        currency=None,
    )
    person_b = _record(
        source_id="sns_b",
        listing_id="pb",
        entity_kind="public_person",
        title="Taro Yamada",
        price_minor=None,
        currency=None,
    )
    homonym_cmp = compare_records(person_a, person_b)
    assert homonym_cmp.decision == "REVIEW"
    assert "PERSON_HOMONYM_REVIEW_REQUIRED" in homonym_cmp.reasons

    # Organization vs retailer_storefront kept separate.
    org = _record(
        source_id="reg",
        listing_id="org1",
        entity_kind="organization",
        title="Example Retail Corp",
        price_minor=None,
        currency=None,
        attributes={"corporate_id": "1234567890123"},
    )
    store = _record(
        source_id="mp",
        listing_id="st1",
        entity_kind="retailer_storefront",
        title="Example Retail Corp Shinjuku",
        price_minor=None,
        currency=None,
        attributes={"merchant_provider_id": "m-1", "branch_native_id": "b-1"},
    )
    assert compare_records(org, store).decision == "REJECT"


def test_blocking_cap_and_manual_override_cas_and_stale_invalidation() -> None:
    p = _principal()
    svc = IntelligenceService(store=InMemoryIntelligenceStore())
    r1 = _record(
        source_id="s1",
        listing_id="1",
        title="Widget Alpha Pro",
        attributes={"brand": "Widget", "family": "Alpha"},
    )
    r2 = _record(
        source_id="s2",
        listing_id="2",
        title="Widget Alpha Pro Edition",
        attributes={"brand": "Widget", "family": "Alpha"},
    )
    analysis = svc.analyze_records(p, [r1, r2])
    mappings = svc.list_mappings(p)
    assert len(mappings) == 1
    m = mappings[0]
    assert m.decision == "REVIEW"

    # Forcing MATCH without second confirmation is rejected.
    with pytest.raises(IntelligenceError, match="second_confirmation"):
        svc.override_mapping(
            p,
            mapping_id=m.mapping_id,
            expected_revision=m.revision,
            action="MATCH",
            reason="operator verified SKU",
            second_confirmation=False,
        )

    # Stale expected_revision fails CAS (409).
    with pytest.raises(IntelligenceError, match="REVISION_CONFLICT"):
        svc.override_mapping(
            p,
            mapping_id=m.mapping_id,
            expected_revision=m.revision + 5,
            action="MATCH",
            reason="stale",
            second_confirmation=True,
        )

    # Valid override succeeds and marks prior analysis STALE.
    res = svc.override_mapping(
        p,
        mapping_id=m.mapping_id,
        expected_revision=m.revision,
        action="MATCH",
        reason="operator verified SKU",
        second_confirmation=True,
    )
    assert res["mapping"]["revision"] == 2
    assert res["mapping"]["decision"] == "MATCH"
    assert analysis["assessmentId"] in res["invalidatedAssessmentIds"]
    assert svc.get_analysis(p, analysis["assessmentId"])["status"] == "STALE"

    # Blocking cap exceeded marks TOO_BROAD -> REVIEW.
    many = [
        _record(
            source_id=f"s{i}",
            listing_id=f"id{i}",
            title=f"Common Gadget {i}",
            attributes={"brand": "Common", "mpn": "CG-1"},
        )
        for i in range(6)
    ]
    cmps, _, too_broad = resolve_batch(many, principal=p, policy=ResolutionPolicy(max_candidates_per_input=2))
    assert too_broad is True
    assert all(c.decision == "REVIEW" for c in cmps)
