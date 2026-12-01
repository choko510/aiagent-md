"""Trend Fusion (12-03: TRND-001..TRND-020).

Separates event time from ingestion time, collapses repost/syndication clusters,
isolates series across entity mapping revisions/units/conditions/regions,
distinguishes missing/failed observations from true zero, and never claims causality.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from aiagent_domain import sha256_hex
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .contracts import (
    ConditionClass,
    IntelligenceError,
    Principal,
    SourceRecord,
    ensure_utc,
    input_digest_of,
)

ALGORITHM_VERSION = "trend.robust_delta.v1"
MAX_BUCKETS = 1000
MAX_POINTS = 100_000

TrendMetric = Literal[
    "post_count",
    "price",
    "buyback_price",
    "availability",
    "site_change_count",
    "verified_announcement_count",
]
SamplingKind = Literal["COMPLETE", "FILTERED", "SAMPLED", "UNKNOWN"]
TrendStatus = Literal["TREND", "NO_CLEAR_CHANGE", "LOW_COVERAGE", "UNKNOWN", "STALE"]
TrendDirection = Literal["UP", "DOWN", "FLAT", "UNKNOWN"]
IndependenceKind = Literal["INDEPENDENT", "CORRELATED", "UNKNOWN"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TrendPoint(_StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    tenant_id: str = Field(min_length=1, max_length=128)
    owner_user_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    source_observation_id: str = Field(min_length=1, max_length=256)
    evidence_id: str = Field(min_length=1, max_length=128)
    entity_id: str = Field(min_length=1, max_length=128)
    entity_mapping_revision: int = Field(ge=1)
    metric: TrendMetric
    unit: str = Field(min_length=1, max_length=32)
    currency: str | None = Field(default=None, max_length=3)
    condition: ConditionClass = "UNKNOWN"
    region: str | None = Field(default=None, max_length=32)
    value_decimal: Decimal | None = None
    quality: Literal["OBSERVED", "ESTIMATED", "UNKNOWN"] = "OBSERVED"
    original_id: str | None = Field(default=None, max_length=256)
    upstream_root_id: str | None = Field(default=None, max_length=256)
    source_at: datetime | None = None
    observed_at: datetime | None = None
    fetched_at: datetime
    sampling_kind: SamplingKind = "COMPLETE"
    acquisition_outcome: str = Field(default="SUCCESS", max_length=64)
    source_profile_revision: int | None = Field(default=None, ge=1)
    query_revision: str | None = Field(default=None, max_length=64)

    @field_validator("source_at", "observed_at", "fetched_at", mode="before")
    @classmethod
    def _val_ts(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="trend_timestamp")

    @field_validator("value_decimal", mode="before")
    @classmethod
    def _val_dec(cls, v: Any) -> Decimal | None:
        if v is None:
            return None
        if isinstance(v, (bool, float)):
            raise IntelligenceError("INVALID_TREND_VALUE", "float/bool forbidden for trend value", http_status=422)
        d = Decimal(str(v))
        if not d.is_finite():
            raise IntelligenceError("INVALID_TREND_VALUE", "non-finite trend value", http_status=422)
        return d

    def scope_key(self) -> str:
        return sha256_hex(
            "|".join(
                [
                    self.tenant_id,
                    self.owner_user_id,
                    self.workspace_id,
                    self.entity_id,
                    str(self.entity_mapping_revision),
                    self.metric,
                    self.unit,
                    self.currency or "",
                    self.condition,
                    self.region or "",
                    self.query_revision or "",
                ]
            )
        )

    def origin_cluster_key(self) -> str:
        if self.upstream_root_id:
            return f"root:{self.upstream_root_id}"
        if self.original_id:
            return f"orig:{self.original_id}"
        return f"obs:{self.source_id}:{self.source_observation_id}"


@dataclass(frozen=True, slots=True)
class TrendBucket:
    start_utc: datetime
    end_utc: datetime
    valid_points: int
    raw_points: int
    independent_clusters: int
    mean_decimal: str | None
    missing_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "startUtc": self.start_utc.isoformat(),
            "endUtc": self.end_utc.isoformat(),
            "validPoints": self.valid_points,
            "rawPoints": self.raw_points,
            "independentClusters": self.independent_clusters,
            "meanDecimal": self.mean_decimal,
            "missingReason": self.missing_reason,
        }


@dataclass(frozen=True, slots=True)
class TrendAssessment:
    entity_id: str
    entity_mapping_revision: int
    metric: TrendMetric
    unit: str
    currency: str | None
    scope_key: str
    window_start: datetime
    window_end: datetime
    watermark: datetime
    status: TrendStatus
    direction: TrendDirection
    change_ratio: float | None
    score_bps: int | None
    is_calibrated: bool
    independence: IndependenceKind
    independent_origin_clusters: int
    total_raw_points: int
    deduped_points: int
    coverage_ratio: float
    missing_buckets: int
    lag_p50_sec: float | None
    lag_p95_sec: float | None
    freshness_sec: float | None
    time_basis: Literal["EVENT_TIME", "FETCH_SERIES_ONLY", "MIXED"]
    causality_claim: Literal["CORRELATION_OR_OBSERVED_CHANGE_ONLY_NOT_CAUSAL"]
    evidence_ids: tuple[str, ...]
    warnings: tuple[str, ...]
    buckets: tuple[TrendBucket, ...]
    algorithm_version: str
    input_digest: str
    computed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "entityId": self.entity_id,
            "entityMappingRevision": self.entity_mapping_revision,
            "metric": self.metric,
            "unit": self.unit,
            "currency": self.currency,
            "scopeKey": self.scope_key,
            "windowStart": self.window_start.isoformat(),
            "windowEnd": self.window_end.isoformat(),
            "watermark": self.watermark.isoformat(),
            "status": self.status,
            "direction": self.direction,
            "changeRatio": self.change_ratio,
            "scoreBps": self.score_bps,
            "isCalibrated": self.is_calibrated,
            "independence": self.independence,
            "independentOriginClusters": self.independent_origin_clusters,
            "totalRawPoints": self.total_raw_points,
            "dedupedPoints": self.deduped_points,
            "coverageRatio": self.coverage_ratio,
            "missingBuckets": self.missing_buckets,
            "lagP50Sec": self.lag_p50_sec,
            "lagP95Sec": self.lag_p95_sec,
            "freshnessSec": self.freshness_sec,
            "timeBasis": self.time_basis,
            "causalityClaim": self.causality_claim,
            "evidenceIds": list(self.evidence_ids),
            "warnings": list(self.warnings),
            "buckets": [b.to_dict() for b in self.buckets],
            "algorithmVersion": self.algorithm_version,
            "inputDigest": self.input_digest,
            "computedAt": self.computed_at.isoformat(),
        }


def points_from_source_records(
    records: Sequence[SourceRecord],
    *,
    entity_id: str,
    entity_mapping_revision: int,
    metric: TrendMetric = "price",
) -> list[TrendPoint]:
    """Convert owner-scoped SourceRecords into TrendPoints for a specific entity mapping revision."""
    out: list[TrendPoint] = []
    for rec in records:
        if metric in {"price", "buyback_price"}:
            m = rec.money()
            val = m.to_decimal() if m is not None else None
            unit = m.currency if m is not None else (rec.currency or "UNKNOWN")
            cur = m.currency if m is not None else rec.currency
        else:
            raw_v = rec.attributes.get("metric_value")
            val = (
                Decimal(str(raw_v))
                if raw_v is not None
                else (Decimal(1) if rec.acquisition_outcome == "SUCCESS" else None)
            )
            unit = str(rec.attributes.get("unit") or "count")
            cur = None
        out.append(
            TrendPoint(
                tenant_id=rec.tenant_id,
                owner_user_id=rec.owner_user_id,
                workspace_id=rec.workspace_id,
                source_id=rec.source_id,
                source_observation_id=rec.listing_id,
                evidence_id=rec.evidence_ref.evidence_id,
                entity_id=entity_id,
                entity_mapping_revision=entity_mapping_revision,
                metric=metric,
                unit=unit,
                currency=cur,
                condition=rec.condition,
                region=rec.region,
                value_decimal=val,
                quality="OBSERVED" if val is not None and rec.acquisition_outcome == "SUCCESS" else "UNKNOWN",
                original_id=str(rec.attributes.get("original_id")) if rec.attributes.get("original_id") else None,
                upstream_root_id=rec.upstream_origin_id,
                source_at=rec.source_published_at,
                observed_at=rec.observed_at,
                fetched_at=rec.fetched_at,
                sampling_kind=rec.attributes.get("sampling_kind", "COMPLETE"),
                acquisition_outcome=rec.acquisition_outcome,
            )
        )
    return out


def _percentile(vals: list[float], pct: float) -> float:
    if len(vals) == 1:
        return vals[0]
    idx = (len(vals) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return vals[lo]
    return vals[lo] + (vals[hi] - vals[lo]) * (idx - lo)


def evaluate_trend(
    points: Sequence[TrendPoint],
    *,
    principal: Principal,
    window_start: datetime,
    window_end: datetime,
    bucket_seconds: int = 3600,
    allowed_lateness_seconds: int = 7200,
    min_coverage_ratio: float = 0.80,
    min_baseline_buckets: int = 3,
    min_current_buckets: int = 2,
    expected_mapping_revision: int | None = None,
    source_degraded: bool = False,
    now: datetime | None = None,
) -> TrendAssessment:
    """Evaluate a time-aligned, deduplicated sliding-window trend without claiming causality."""
    ws = ensure_utc(window_start, field_name="window_start")
    we = ensure_utc(window_end, field_name="window_end")
    assert ws is not None and we is not None
    if we <= ws:
        raise IntelligenceError("INVALID_WINDOW", "window_end must be after window_start", http_status=422)
    if bucket_seconds < 60:
        raise IntelligenceError("INVALID_BUCKET_SIZE", "bucket_seconds must be >= 60", http_status=422)
    if len(points) > MAX_POINTS:
        raise IntelligenceError("TREND_POINTS_LIMIT_EXCEEDED", "too many points in trend window", http_status=422)

    total_seconds = int((we - ws).total_seconds())
    num_buckets = math.ceil(total_seconds / bucket_seconds)
    if num_buckets > MAX_BUCKETS:
        raise IntelligenceError(
            "TREND_BUCKETS_LIMIT_EXCEEDED", f"buckets {num_buckets} > {MAX_BUCKETS}", http_status=422
        )
    if not points:
        raise IntelligenceError(
            "NO_TREND_POINTS", "at least one scoped TrendPoint metadata is required", http_status=422
        )

    for p in points:
        if (p.tenant_id, p.owner_user_id, p.workspace_id) != principal.scope_key():
            raise IntelligenceError("CROSS_OWNER_DENIED", "trend point belongs to another owner", http_status=404)

    first = points[0]
    scope = first.scope_key()
    for p in points[1:]:
        if p.scope_key() != scope:
            raise IntelligenceError(
                "SERIES_SCOPE_MISMATCH",
                "cannot mix different entity, mapping revision, metric, unit, currency, condition, or region",
                http_status=422,
            )

    eval_now = ensure_utc(now, field_name="now") or datetime.now(UTC)
    watermark = eval_now - timedelta(seconds=allowed_lateness_seconds)

    # Deduplicate by (source_id, source_observation_id), keeping earliest fetched_at for idempotency.
    deduped_map: dict[tuple[str, str], TrendPoint] = {}
    for p in sorted(points, key=lambda x: x.fetched_at):
        k = (p.source_id, p.source_observation_id)
        if k not in deduped_map:
            deduped_map[k] = p
    deduped = list(deduped_map.values())

    warnings: list[str] = []
    stale = False
    if expected_mapping_revision is not None and first.entity_mapping_revision != expected_mapping_revision:
        stale = True
        warnings.append("ENTITY_MAPPING_REVISION_STALE")
    if source_degraded:
        stale = True
        warnings.append("SOURCE_RELIABILITY_DEGRADED")

    has_event_time = sum(1 for p in deduped if p.source_at is not None)
    if has_event_time == len(deduped):
        time_basis: Literal["EVENT_TIME", "FETCH_SERIES_ONLY", "MIXED"] = "EVENT_TIME"
    elif has_event_time == 0:
        time_basis = "FETCH_SERIES_ONLY"
        warnings.append("SOURCE_TIME_ABSENT_FETCH_SERIES_ONLY")
    else:
        time_basis = "MIXED"
        warnings.append("MIXED_EVENT_AND_FETCH_TIMESTAMPS")

    lags: list[float] = []
    for p in deduped:
        if p.source_at is not None:
            lag = (p.fetched_at - p.source_at).total_seconds()
            if lag >= 0:
                lags.append(lag)
            else:
                warnings.append("CLOCK_SKEW_OBSERVED")
    lags.sort()
    lag_p50 = round(_percentile(lags, 0.50), 3) if lags else None
    lag_p95 = round(_percentile(lags, 0.95), 3) if lags else None

    latest_event_ts = max((p.source_at or p.observed_at or p.fetched_at) for p in deduped)
    freshness_sec = round(max(0.0, (eval_now - latest_event_ts).total_seconds()), 3)

    # Assign points to half-open UTC buckets [start, end)
    bucket_points: list[list[TrendPoint]] = [[] for _ in range(num_buckets)]
    late_beyond_watermark = False
    for p in deduped:
        t = p.source_at or p.observed_at or p.fetched_at
        if t < ws or t >= we:
            continue
        if t < watermark and p.fetched_at > we:
            late_beyond_watermark = True
        idx = int((t - ws).total_seconds() // bucket_seconds)
        if 0 <= idx < num_buckets:
            bucket_points[idx].append(p)
    if late_beyond_watermark:
        warnings.append("LATE_OBSERVATION_AFTER_WATERMARK")

    buckets: list[TrendBucket] = []
    valid_means: list[Decimal] = []
    all_clusters: set[str] = set()
    all_sources: set[str] = set()
    evidence_ids: list[str] = []

    for i in range(num_buckets):
        b_start = ws + timedelta(seconds=i * bucket_seconds)
        b_end = min(we, b_start + timedelta(seconds=bucket_seconds))
        pts = bucket_points[i]
        if not pts:
            buckets.append(
                TrendBucket(
                    start_utc=b_start,
                    end_utc=b_end,
                    valid_points=0,
                    raw_points=0,
                    independent_clusters=0,
                    mean_decimal=None,
                    missing_reason="NO_OBSERVATIONS_NOT_ZERO",
                )
            )
            continue

        failed_pts = [p for p in pts if p.acquisition_outcome != "SUCCESS"]
        incomplete_pts = [p for p in pts if p.sampling_kind != "COMPLETE"]
        valid_pts = [
            p
            for p in pts
            if p.acquisition_outcome == "SUCCESS" and p.value_decimal is not None and p.quality != "UNKNOWN"
        ]

        # Collapse reposts/mirrors by origin_cluster_key inside bucket.
        cluster_vals: dict[str, list[Decimal]] = {}
        for vp in valid_pts:
            ck = vp.origin_cluster_key()
            all_clusters.add(ck)
            all_sources.add(vp.source_id)
            evidence_ids.append(vp.evidence_id)
            assert vp.value_decimal is not None
            cluster_vals.setdefault(ck, []).append(vp.value_decimal)

        if not valid_pts:
            reason = (
                f"ACQUISITION_FAILURE:{failed_pts[0].acquisition_outcome}" if failed_pts else "VALUE_UNKNOWN_NOT_ZERO"
            )
            buckets.append(
                TrendBucket(
                    start_utc=b_start,
                    end_utc=b_end,
                    valid_points=0,
                    raw_points=len(pts),
                    independent_clusters=0,
                    mean_decimal=None,
                    missing_reason=reason,
                )
            )
            continue

        if incomplete_pts and first.metric in {"post_count", "site_change_count"}:
            # Partial/filtered count cannot be treated as complete universe count.
            buckets.append(
                TrendBucket(
                    start_utc=b_start,
                    end_utc=b_end,
                    valid_points=0,
                    raw_points=len(pts),
                    independent_clusters=len(cluster_vals),
                    mean_decimal=None,
                    missing_reason="INCOMPLETE_SAMPLING_NOT_ZERO",
                )
            )
            continue

        if first.metric in {"post_count", "site_change_count", "verified_announcement_count"}:
            # Count unique origin clusters (reposts/mirrors do not inflate count!).
            bucket_val = Decimal(len(cluster_vals))
        else:
            # Mean across independent origin clusters (equal weight per origin cluster).
            cluster_means = [sum(vs, Decimal(0)) / Decimal(len(vs)) for vs in cluster_vals.values()]
            bucket_val = sum(cluster_means, Decimal(0)) / Decimal(len(cluster_means))

        valid_means.append(bucket_val)
        buckets.append(
            TrendBucket(
                start_utc=b_start,
                end_utc=b_end,
                valid_points=len(valid_pts),
                raw_points=len(pts),
                independent_clusters=len(cluster_vals),
                mean_decimal=str(bucket_val.quantize(Decimal("0.0001"))),
                missing_reason=None,
            )
        )

    missing_buckets = sum(1 for b in buckets if b.mean_decimal is None)
    coverage_ratio = round((num_buckets - missing_buckets) / num_buckets, 4)
    independent_count = len(all_clusters)
    if independent_count == 0:
        independence: IndependenceKind = "UNKNOWN"
    elif len(deduped) > independent_count and independent_count == 1:
        independence = "CORRELATED"
        warnings.append("SINGLE_UPSTREAM_ORIGIN_CLUSTER_REPOST_COLLAPSED")
    elif len(all_sources) >= 2 and independent_count >= 2:
        independence = "INDEPENDENT"
    else:
        independence = "CORRELATED" if len(deduped) > independent_count else "UNKNOWN"

    # Split valid buckets chronologically into baseline and current halves.
    mid = num_buckets // 2
    baseline_vals = [Decimal(b.mean_decimal) for b in buckets[:mid] if b.mean_decimal is not None]
    current_vals = [Decimal(b.mean_decimal) for b in buckets[mid:] if b.mean_decimal is not None]

    status: TrendStatus
    direction: TrendDirection = "UNKNOWN"
    change_ratio: float | None = None

    if stale:
        status = "STALE"
    elif (
        coverage_ratio < min_coverage_ratio
        or len(baseline_vals) < min_baseline_buckets
        or len(current_vals) < min_current_buckets
    ):
        status = "LOW_COVERAGE"
        warnings.append("INSUFFICIENT_COVERAGE_FOR_TREND")
    elif independence == "CORRELATED" and independent_count <= 1 and first.metric == "post_count":
        status = "UNKNOWN"
        warnings.append("REPOST_BURST_NOT_INDEPENDENT_TREND")
    else:
        base_mean = sum(baseline_vals, Decimal(0)) / Decimal(len(baseline_vals))
        curr_mean = sum(current_vals, Decimal(0)) / Decimal(len(current_vals))
        if first.metric in {"post_count", "site_change_count"}:
            # Smoothed delta (TRND-007 alpha=1) only on complete windows.
            ratio = float((curr_mean + Decimal(1)) / (base_mean + Decimal(1))) - 1.0
        elif base_mean == 0:
            ratio = 0.0 if curr_mean == 0 else 1.0
        else:
            ratio = float((curr_mean - base_mean) / abs(base_mean))
        change_ratio = round(ratio, 4)
        if ratio >= 0.05:
            direction = "UP"
            status = "TREND"
        elif ratio <= -0.05:
            direction = "DOWN"
            status = "TREND"
        else:
            direction = "FLAT"
            status = "NO_CLEAR_CHANGE"

    digest = input_digest_of(
        {
            "scope": scope,
            "ws": ws.isoformat(),
            "we": we.isoformat(),
            "bucket_seconds": bucket_seconds,
            "points": [(p.source_id, p.source_observation_id, p.fetched_at.isoformat()) for p in deduped],
        }
    )

    return TrendAssessment(
        entity_id=first.entity_id,
        entity_mapping_revision=first.entity_mapping_revision,
        metric=first.metric,
        unit=first.unit,
        currency=first.currency,
        scope_key=scope,
        window_start=ws,
        window_end=we,
        watermark=watermark,
        status=status,
        direction=direction,
        change_ratio=change_ratio,
        score_bps=None,  # Uncalibrated detector never emits fake calibrated score (TRND-010).
        is_calibrated=False,
        independence=independence,
        independent_origin_clusters=independent_count,
        total_raw_points=len(points),
        deduped_points=len(deduped),
        coverage_ratio=coverage_ratio,
        missing_buckets=missing_buckets,
        lag_p50_sec=lag_p50,
        lag_p95_sec=lag_p95,
        freshness_sec=freshness_sec,
        time_basis=time_basis,
        causality_claim="CORRELATION_OR_OBSERVED_CHANGE_ONLY_NOT_CAUSAL",
        evidence_ids=tuple(dict.fromkeys(evidence_ids)),
        warnings=tuple(dict.fromkeys(warnings)),
        buckets=tuple(buckets),
        algorithm_version=ALGORITHM_VERSION,
        input_digest=digest,
        computed_at=eval_now,
    )
