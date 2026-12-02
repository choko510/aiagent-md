"""Source Reliability Profiles (12-05: SRC-001..SRC-019).

Separates acquisition quality (attempts, failures, missingness, freshness, cost)
from truth corroboration (independent origin clusters, corrections, contradictions)
and from access/admission policy (ALLOWED vs BLOCKED/EXPIRED).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from aiagent_domain import sha256_hex
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .contracts import IntelligenceError, ensure_utc

MethodKind = Literal["api", "http", "browser", "webhook", "search"]
AdmissionStatus = Literal["ALLOWED", "PENDING_REVIEW", "BLOCKED", "EXPIRED", "UNKNOWN"]
AttemptOutcome = Literal["SUCCESS", "NO_DATA", "HTTP_429", "HTTP_403", "TIMEOUT", "PARSER_ERROR", "REVOKED", "UNKNOWN"]
ClaimVerdict = Literal["VERIFIED", "CONTRADICTED", "UNVERIFIED"]
ProfileStatus = Literal["INSUFFICIENT_DATA", "MEASURED", "DEGRADED", "STALE"]

METRIC_VERSION = "src.metrics.v1"
DEFAULT_MIN_INDEPENDENT_CLUSTERS = 30


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SourceKey(_StrictModel):
    provider_id: str = Field(min_length=1, max_length=128)
    method: MethodKind
    endpoint_class: str = Field(min_length=1, max_length=128)
    domain: str = Field(min_length=1, max_length=128)
    field_name: str = Field(default="*", min_length=1, max_length=128)
    region: str = Field(default="global", min_length=1, max_length=32)

    @field_validator("provider_id", "endpoint_class", "domain", "field_name", "region", mode="before")
    @classmethod
    def _lower_canonical(cls, v: Any) -> str:
        s = str(v).strip().lower()
        if not s or len(s) > 128:
            raise IntelligenceError("INVALID_SOURCE_KEY", "invalid source key component", http_status=422)
        return s

    def digest(self) -> str:
        return sha256_hex(
            f"{self.provider_id}|{self.method}|{self.endpoint_class}|{self.domain}|{self.field_name}|{self.region}"
        )


class SourceAttemptReceipt(_StrictModel):
    schema_version: Literal["1.0"] = "1.0"
    tenant_id: str = Field(min_length=1, max_length=128)
    owner_user_id: str = Field(min_length=1, max_length=128)
    workspace_id: str = Field(min_length=1, max_length=128)
    source_key: SourceKey
    attempt_id: str = Field(min_length=1, max_length=128)
    outcome: AttemptOutcome
    fetched_at: datetime
    observed_at: datetime | None = None
    source_published_at: datetime | None = None
    corrected_at: datetime | None = None
    bytes_read: int = Field(default=0, ge=0, le=100_000_000)
    cost_units: int | None = Field(default=None, ge=0, le=1_000_000)
    upstream_cluster_id: str | None = Field(default=None, max_length=256)
    evidence_ids: tuple[str, ...] = ()
    expected_fields: tuple[str, ...] = ()
    missing_fields: tuple[str, ...] = ()

    @field_validator("fetched_at", "observed_at", "source_published_at", "corrected_at", mode="before")
    @classmethod
    def _val_ts(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="receipt_timestamp")


class ClaimValidationRecord(_StrictModel):
    claim_id: str = Field(min_length=1, max_length=128)
    source_key_digest: str = Field(min_length=64, max_length=64)
    origin_cluster_id: str = Field(min_length=1, max_length=256)
    verdict: ClaimVerdict
    recorded_at: datetime
    is_correction: bool = False

    @field_validator("recorded_at", mode="before")
    @classmethod
    def _val_ts(cls, v: Any) -> datetime | None:
        return ensure_utc(v, field_name="recorded_at")


def wilson_interval_bps(positive: int, total: int, *, z: float = 1.96) -> tuple[int, int] | None:
    """Compute Wilson binomial interval in basis points (0..10000). Never claims true probability."""
    if total <= 0:
        return None
    p = positive / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    low = max(0, min(10_000, round((center - half) * 10_000)))
    high = max(0, min(10_000, round((center + half) * 10_000)))
    return (low, high)


@dataclass(frozen=True, slots=True)
class SourceReliabilityProfile:
    source_key: SourceKey
    source_key_digest: str
    tenant_id: str
    owner_user_id: str
    workspace_id: str
    profile_revision: int
    metric_version: str
    attempts: int
    successes: int
    no_data_count: int
    http_429_count: int
    http_403_count: int
    timeout_count: int
    parser_error_count: int
    revoked_count: int
    availability_rate: float | None
    missingness_rate: float | None
    freshness_p50_sec: float | None
    freshness_p95_sec: float | None
    verified_claims: int
    contradicted_claims: int
    unverified_claims: int
    independent_origin_clusters: int
    correction_count: int
    corroboration_status: Literal["MEASURED", "UNKNOWN"]
    corroboration_interval_bps: tuple[int, int] | None
    cost_per_verified_claim: str | None
    admission: AdmissionStatus
    status: ProfileStatus
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sourceKey": self.source_key.model_dump(mode="json"),
            "sourceKeyDigest": self.source_key_digest,
            "profileRevision": self.profile_revision,
            "metricVersion": self.metric_version,
            "attempts": self.attempts,
            "successes": self.successes,
            "failures": {
                "noData": self.no_data_count,
                "http429": self.http_429_count,
                "http403": self.http_403_count,
                "timeout": self.timeout_count,
                "parserError": self.parser_error_count,
                "revoked": self.revoked_count,
            },
            "availabilityRate": self.availability_rate,
            "missingnessRate": self.missingness_rate,
            "freshnessP50Sec": self.freshness_p50_sec,
            "freshnessP95Sec": self.freshness_p95_sec,
            "verifiedClaims": self.verified_claims,
            "contradictedClaims": self.contradicted_claims,
            "unverifiedClaims": self.unverified_claims,
            "independentOriginClusters": self.independent_origin_clusters,
            "correctionCount": self.correction_count,
            "corroborationStatus": self.corroboration_status,
            "corroborationIntervalBps": list(self.corroboration_interval_bps)
            if self.corroboration_interval_bps is not None
            else None,
            "costPerVerifiedClaim": self.cost_per_verified_claim,
            "admission": self.admission,
            "status": self.status,
            "warnings": list(self.warnings),
        }


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = (len(sorted_vals) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


class ReliabilityTracker:
    """In-memory / pure aggregator with idempotent receipt deduplication and origin-cluster grouping."""

    def __init__(self, *, min_independent_clusters: int = DEFAULT_MIN_INDEPENDENT_CLUSTERS) -> None:
        self.min_independent_clusters = min_independent_clusters
        self._receipts: dict[tuple[str, str, str], SourceAttemptReceipt] = {}
        self._claims: dict[tuple[str, str, str], ClaimValidationRecord] = {}
        self._admissions: dict[tuple[str, str], AdmissionStatus] = {}
        self._revisions: dict[tuple[str, str], int] = {}

    def set_admission(self, tenant_id: str, source_key_digest: str, admission: AdmissionStatus) -> None:
        self._admissions[(tenant_id, source_key_digest)] = admission

    def record_attempt(self, receipt: SourceAttemptReceipt) -> bool:
        """Idempotently record an acquisition attempt. Returns True if newly recorded."""
        digest = receipt.source_key.digest()
        dedupe = (receipt.tenant_id, digest, receipt.attempt_id)
        if dedupe in self._receipts:
            return False
        self._receipts[dedupe] = receipt
        rev_key = (receipt.tenant_id, digest)
        self._revisions[rev_key] = self._revisions.get(rev_key, 0) + 1
        return True

    def record_claim(self, tenant_id: str, claim: ClaimValidationRecord) -> bool:
        dedupe = (tenant_id, claim.source_key_digest, claim.claim_id)
        if dedupe in self._claims:
            return False
        self._claims[dedupe] = claim
        rev_key = (tenant_id, claim.source_key_digest)
        self._revisions[rev_key] = self._revisions.get(rev_key, 0) + 1
        return True

    def profile_for(
        self,
        *,
        tenant_id: str,
        owner_user_id: str,
        workspace_id: str,
        source_key: SourceKey,
    ) -> SourceReliabilityProfile:
        digest = source_key.digest()
        matching_receipts = [
            r
            for (t, d, _), r in self._receipts.items()
            if t == tenant_id and d == digest and r.owner_user_id == owner_user_id and r.workspace_id == workspace_id
        ]
        matching_claims = [c for (t, d, _), c in self._claims.items() if t == tenant_id and d == digest]

        attempts = len(matching_receipts)
        successes = sum(1 for r in matching_receipts if r.outcome == "SUCCESS")
        no_data = sum(1 for r in matching_receipts if r.outcome == "NO_DATA")
        http_429 = sum(1 for r in matching_receipts if r.outcome == "HTTP_429")
        http_403 = sum(1 for r in matching_receipts if r.outcome == "HTTP_403")
        timeouts = sum(1 for r in matching_receipts if r.outcome == "TIMEOUT")
        parser_errs = sum(1 for r in matching_receipts if r.outcome == "PARSER_ERROR")
        revoked = sum(1 for r in matching_receipts if r.outcome == "REVOKED")

        availability_rate: float | None = round(successes / attempts, 4) if attempts > 0 else None

        expected_total = sum(len(r.expected_fields) for r in matching_receipts if r.outcome == "SUCCESS")
        missing_total = sum(len(r.missing_fields) for r in matching_receipts if r.outcome == "SUCCESS")
        missingness_rate: float | None = round(missing_total / expected_total, 4) if expected_total > 0 else None

        lags: list[float] = []
        clock_skew_count = 0
        absent_pub_count = 0
        for r in matching_receipts:
            if r.outcome != "SUCCESS":
                continue
            if r.source_published_at is None:
                absent_pub_count += 1
                continue
            delta = (r.fetched_at - r.source_published_at).total_seconds()
            if delta < 0:
                clock_skew_count += 1
                continue
            lags.append(delta)
        lags.sort()
        freshness_p50 = round(_percentile(lags, 0.50), 3) if lags else None
        freshness_p95 = round(_percentile(lags, 0.95), 3) if lags else None

        # Collapse claims by independent origin_cluster_id so 30 mirrors = 1 cluster.
        cluster_verdicts: dict[str, set[ClaimVerdict]] = {}
        correction_count = 0
        for c in matching_claims:
            cluster_verdicts.setdefault(c.origin_cluster_id, set()).add(c.verdict)
            if c.is_correction or c.verdict == "CONTRADICTED":
                correction_count += 1

        verified_clusters = sum(1 for vs in cluster_verdicts.values() if "VERIFIED" in vs and "CONTRADICTED" not in vs)
        contradicted_clusters = sum(1 for vs in cluster_verdicts.values() if "CONTRADICTED" in vs)
        unverified_clusters = len(cluster_verdicts) - verified_clusters - contradicted_clusters
        independent_clusters = len(cluster_verdicts)

        warnings: list[str] = []
        if absent_pub_count > 0:
            warnings.append("SOURCE_PUBLISHED_AT_ABSENT")
        if clock_skew_count > 0:
            warnings.append("CLOCK_SKEW_EXCLUDED")
        if http_429 > 0:
            warnings.append("RATE_LIMITED_429_OBSERVED")
        if http_403 > 0 or revoked > 0:
            warnings.append("ACCESS_DENIED_OR_REVOKED_OBSERVED")

        if independent_clusters < self.min_independent_clusters or (verified_clusters + contradicted_clusters) == 0:
            corroboration_status: Literal["MEASURED", "UNKNOWN"] = "UNKNOWN"
            corroboration_interval = None
            warnings.append("CORROBORATION_INSUFFICIENT_SAMPLE")
        else:
            corroboration_status = "MEASURED"
            corroboration_interval = wilson_interval_bps(
                verified_clusters,
                verified_clusters + contradicted_clusters,
            )

        known_costs = [r.cost_units for r in matching_receipts if r.cost_units is not None]
        cost_per_verified: str | None = None
        if verified_clusters > 0 and known_costs and len(known_costs) == len(matching_receipts):
            cost_per_verified = str(
                (Decimal(sum(known_costs)) / Decimal(verified_clusters)).quantize(Decimal("0.0001"))
            )

        admission = self._admissions.get((tenant_id, digest), "UNKNOWN")
        status: ProfileStatus
        if attempts == 0:
            status = "INSUFFICIENT_DATA"
        elif (
            http_403 > 0
            or revoked > 0
            or (availability_rate is not None and availability_rate < 0.5)
            or (contradicted_clusters > 0 and verified_clusters == 0)
        ):
            status = "DEGRADED"
        elif corroboration_status == "UNKNOWN" and attempts < 5:
            status = "INSUFFICIENT_DATA"
        else:
            status = "MEASURED"

        return SourceReliabilityProfile(
            source_key=source_key,
            source_key_digest=digest,
            tenant_id=tenant_id,
            owner_user_id=owner_user_id,
            workspace_id=workspace_id,
            profile_revision=self._revisions.get((tenant_id, digest), 1),
            metric_version=METRIC_VERSION,
            attempts=attempts,
            successes=successes,
            no_data_count=no_data,
            http_429_count=http_429,
            http_403_count=http_403,
            timeout_count=timeouts,
            parser_error_count=parser_errs,
            revoked_count=revoked,
            availability_rate=availability_rate,
            missingness_rate=missingness_rate,
            freshness_p50_sec=freshness_p50,
            freshness_p95_sec=freshness_p95,
            verified_claims=verified_clusters,
            contradicted_claims=contradicted_clusters,
            unverified_claims=unverified_clusters,
            independent_origin_clusters=independent_clusters,
            correction_count=correction_count,
            corroboration_status=corroboration_status,
            corroboration_interval_bps=corroboration_interval,
            cost_per_verified_claim=cost_per_verified,
            admission=admission,
            status=status,
            warnings=tuple(warnings),
        )
