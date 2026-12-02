from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from aiagent_intelligence import (
    ClaimValidationRecord,
    IntelligenceError,
    Principal,
    ReliabilityTracker,
    SourceAttemptReceipt,
    SourceKey,
    TrendPoint,
    evaluate_trend,
)


def _principal() -> Principal:
    return Principal(tenant_id="t1", owner_user_id="u1", workspace_id="w1")


def test_reliability_separates_fetch_success_from_truth_and_handles_missing_and_replays() -> None:
    tracker = ReliabilityTracker(min_independent_clusters=30)
    skey = SourceKey(
        provider_id="shop_api",
        method="api",
        endpoint_class="product",
        domain="shop.example.invalid",
        field_name="price",
        region="jp",
    )
    digest = skey.digest()
    tracker.set_admission("t1", digest, "BLOCKED")

    t0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    receipt = SourceAttemptReceipt(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        source_key=skey,
        attempt_id="att-1",
        outcome="SUCCESS",
        fetched_at=t0,
        observed_at=t0,
        source_published_at=None,  # absent -> freshness must be None
        expected_fields=("price", "stock"),
        missing_fields=("stock",),
        cost_units=5,
    )
    # Replaying the exact same receipt must not double count.
    assert tracker.record_attempt(receipt) is True
    assert tracker.record_attempt(receipt) is False

    # 30 reposts sharing the same origin_cluster_id count as only 1 independent origin cluster!
    for i in range(30):
        tracker.record_claim(
            "t1",
            ClaimValidationRecord(
                claim_id=f"c-{i}",
                source_key_digest=digest,
                origin_cluster_id="cluster-single-mirror",
                verdict="VERIFIED",
                recorded_at=t0,
            ),
        )

    prof = tracker.profile_for(tenant_id="t1", owner_user_id="u1", workspace_id="w1", source_key=skey)
    assert prof.attempts == 1
    assert prof.successes == 1
    assert prof.availability_rate == 1.0
    assert prof.missingness_rate == 0.5
    assert prof.freshness_p50_sec is None
    assert prof.independent_origin_clusters == 1
    assert prof.corroboration_status == "UNKNOWN"
    assert prof.corroboration_interval_bps is None
    assert prof.status == "INSUFFICIENT_DATA"
    assert prof.admission == "BLOCKED"
    assert "SOURCE_PUBLISHED_AT_ABSENT" in prof.warnings
    assert "CORROBORATION_INSUFFICIENT_SAMPLE" in prof.warnings

    # Failed fetch (HTTP_429 / HTTP_403) reduces availability without fabricating 0 cost or price.
    tracker.record_attempt(
        SourceAttemptReceipt(
            tenant_id="t1",
            owner_user_id="u1",
            workspace_id="w1",
            source_key=skey,
            attempt_id="att-2",
            outcome="HTTP_429",
            fetched_at=t0 + timedelta(minutes=1),
        )
    )
    prof2 = tracker.profile_for(tenant_id="t1", owner_user_id="u1", workspace_id="w1", source_key=skey)
    assert prof2.attempts == 2
    assert prof2.http_429_count == 1
    assert prof2.availability_rate == 0.5
    assert prof2.cost_per_verified_claim is None


def test_trend_fusion_repost_collapse_missing_vs_zero_and_non_causality() -> None:
    p = _principal()
    ws = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    we = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)

    # 100 reposts in bucket 6 sharing the same upstream_root_id collapse to 1 origin cluster.
    points: list[TrendPoint] = []
    for hour in range(8):
        if hour == 2:
            # Failed fetch in hour 2 must NOT become 0 posts!
            points.append(
                TrendPoint(
                    tenant_id="t1",
                    owner_user_id="u1",
                    workspace_id="w1",
                    source_id="x_api",
                    source_observation_id=f"obs-fail-{hour}",
                    evidence_id=f"ev-{hour}",
                    entity_id="ent:topic:demo",
                    entity_mapping_revision=1,
                    metric="post_count",
                    unit="count",
                    value_decimal=None,
                    quality="UNKNOWN",
                    source_at=ws + timedelta(hours=hour, minutes=10),
                    fetched_at=ws + timedelta(hours=hour, minutes=12),
                    acquisition_outcome="HTTP_429",
                )
            )
            continue
        count = 100 if hour == 6 else 1
        for k in range(count):
            points.append(
                TrendPoint(
                    tenant_id="t1",
                    owner_user_id="u1",
                    workspace_id="w1",
                    source_id="x_api",
                    source_observation_id=f"obs-{hour}-{k}",
                    evidence_id=f"ev-{hour}-{k}",
                    entity_id="ent:topic:demo",
                    entity_mapping_revision=1,
                    metric="post_count",
                    unit="count",
                    value_decimal=Decimal(1),
                    quality="OBSERVED",
                    upstream_root_id="root-post-single",
                    source_at=ws + timedelta(hours=hour, minutes=5),
                    fetched_at=ws + timedelta(hours=hour, minutes=6),
                    sampling_kind="COMPLETE",
                )
            )

    res = evaluate_trend(points, principal=p, window_start=ws, window_end=we, bucket_seconds=3600, now=we)
    assert res.independent_origin_clusters == 1
    assert res.independence == "CORRELATED"
    assert res.buckets[2].mean_decimal is None
    assert res.buckets[2].missing_reason == "ACQUISITION_FAILURE:HTTP_429"
    assert res.buckets[6].mean_decimal == "1.0000"  # 100 reposts collapsed to 1 cluster
    assert res.status == "UNKNOWN"  # single correlated repost burst cannot be reported as independent trend
    assert res.causality_claim == "CORRELATION_OR_OBSERVED_CHANGE_ONLY_NOT_CAUSAL"
    assert res.score_bps is None

    # Mapping revision mismatch marks assessment STALE.
    stale_res = evaluate_trend(
        points,
        principal=p,
        window_start=ws,
        window_end=we,
        bucket_seconds=3600,
        expected_mapping_revision=2,
        now=we,
    )
    assert stale_res.status == "STALE"
    assert "ENTITY_MAPPING_REVISION_STALE" in stale_res.warnings


def test_trend_fusion_isolates_different_mapping_revisions_and_currencies() -> None:
    p = _principal()
    ws = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    we = datetime(2026, 11, 30, 2, 0, tzinfo=UTC)
    p1 = TrendPoint(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        source_id="s1",
        source_observation_id="o1",
        evidence_id="e1",
        entity_id="ent:1",
        entity_mapping_revision=1,
        metric="price",
        unit="JPY",
        currency="JPY",
        value_decimal=Decimal("40000"),
        fetched_at=ws + timedelta(minutes=10),
    )
    p2 = TrendPoint(
        tenant_id="t1",
        owner_user_id="u1",
        workspace_id="w1",
        source_id="s2",
        source_observation_id="o2",
        evidence_id="e2",
        entity_id="ent:1",
        entity_mapping_revision=2,  # different revision must not mix
        metric="price",
        unit="JPY",
        currency="JPY",
        value_decimal=Decimal("41000"),
        fetched_at=ws + timedelta(minutes=20),
    )
    with pytest.raises(IntelligenceError, match="SERIES_SCOPE_MISMATCH"):
        evaluate_trend([p1, p2], principal=p, window_start=ws, window_end=we)
