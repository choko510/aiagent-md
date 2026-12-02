"""Generic Entity Resolution (12-02: ER-001..ER-018).

Implements Unicode NFKC normalization, GS1 GTIN-8/12/13/14 checksum validation,
domain-aware feature extraction, bounded blocking union, deterministic hard-vetoes,
transparent uncalibrated scoring, and CAS-fenced manual override / split / undo.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aiagent_domain import sha256_hex, uuid7

from .contracts import (
    ConditionClass,
    EntityKind,
    EntityMapping,
    IntelligenceError,
    Principal,
    ResolutionDecision,
    SourceRecord,
)

RULE_VERSION = "er.rules.v1"
DEFAULT_MAX_CANDIDATES_PER_INPUT = 200

_CAPACITY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|ギガバイト|ギガ|テラ|メガ)", re.IGNORECASE)
_BUNDLE_TITLE_RE = re.compile(
    r"(?:^|[\s(（\[])(\d{1,3})\s*(?:個セット|個組|本入|本入り|枚入|枚入り|パック|台セット|-?pack|pcs)\b",
    re.IGNORECASE,
)
_TITLE_USED_RE = re.compile(r"(?:中古|美品|\bused\b|pre-?owned)", re.IGNORECASE)
_TITLE_REFURB_RE = re.compile(r"(?:整備済み|再生品|\brefurbished\b)", re.IGNORECASE)
_TITLE_OPEN_BOX_RE = re.compile(r"(?:開封済み|開封品|\bopen[- ]?box\b)", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")

_COLOR_ALIASES: dict[str, str] = {
    "black": "black",
    "blk": "black",
    "ブラック": "black",
    "黒": "black",
    "midnight": "midnight",
    "white": "white",
    "wht": "white",
    "ホワイト": "white",
    "白": "white",
    "silver": "silver",
    "シルバー": "silver",
    "銀": "silver",
    "blue": "blue",
    "ブルー": "blue",
    "青": "blue",
    "red": "red",
    "レッド": "red",
    "赤": "red",
    "gold": "gold",
    "ゴールド": "gold",
    "green": "green",
    "グリーン": "green",
    "titanium": "titanium",
    "natural titanium": "natural_titanium",
}


def normalize_text(value: str | None) -> str:
    """Apply Unicode NFKC normalization, trim, and collapse whitespace."""
    if not value:
        return ""
    nfkc = unicodedata.normalize("NFKC", value)
    return _SPACE_RE.sub(" ", nfkc.strip()).casefold()


def validate_gtin(raw: str | None) -> str | None:
    """Validate JAN/EAN/UPC/GTIN (8, 12, 13, or 14 digits) via GS1 mod-10 check digit."""
    if not raw:
        return None
    nfkc = unicodedata.normalize("NFKC", raw).strip()
    digits = re.sub(r"[\s-]+", "", nfkc)
    if not digits.isdigit() or len(digits) not in {8, 12, 13, 14}:
        return None
    # Reject all-zero dummy codes.
    if set(digits) == {"0"}:
        return None
    body = digits[:-1]
    check = int(digits[-1])
    total = 0
    for idx, ch in enumerate(reversed(body)):
        weight = 3 if idx % 2 == 0 else 1
        total += int(ch) * weight
    expected = (10 - (total % 10)) % 10
    if check != expected:
        return None
    return digits


def normalize_mpn(raw: str | None) -> tuple[str, str]:
    """Return (original_preserved, normalized_mpn) without silently dropping variant suffixes."""
    if not raw:
        return ("", "")
    orig = unicodedata.normalize("NFKC", raw).strip()
    # Keep alphanumeric and hyphen/slash tokens uppercase so suffixes like -A or /J stay distinct.
    norm = re.sub(r"\s+", "", orig).upper()
    return (orig, norm)


def normalize_capacity(raw: Any) -> tuple[int, str] | None:
    """Normalize storage/memory capacity into canonical integer MB + canonical label."""
    if raw is None:
        return None
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    if not text:
        return None
    m = _CAPACITY_RE.search(text)
    if not m:
        return None
    qty_str, unit_raw = m.group(1), m.group(2).lower()
    qty = float(qty_str)
    if qty <= 0:
        return None
    if unit_raw in {"tb", "テラ"}:
        mb = round(qty * 1_000_000)
        label = f"{int(qty) if qty.is_integer() else qty}TB"
    elif unit_raw in {"gb", "ギガ", "ギガバイト"}:
        mb = round(qty * 1_000)
        label = f"{int(qty) if qty.is_integer() else qty}GB"
    else:
        mb = round(qty)
        label = f"{int(qty) if qty.is_integer() else qty}MB"
    return (mb, label)


def normalize_color(raw: Any) -> str | None:
    if raw is None:
        return None
    norm = normalize_text(str(raw))
    if not norm:
        return None
    return _COLOR_ALIASES.get(norm, norm)


def normalize_generation(raw: Any) -> str | None:
    if raw is None:
        return None
    norm = normalize_text(str(raw))
    return norm or None


def normalize_asin(raw: Any, market: str | None) -> tuple[str, str] | None:
    if not raw:
        return None
    cand = unicodedata.normalize("NFKC", str(raw)).strip().upper()
    if not _ASIN_RE.fullmatch(cand):
        return None
    mkt = (market or "UNKNOWN").strip().upper()
    return (cand, mkt)


@dataclass(frozen=True, slots=True)
class NormalizedFeatures:
    record_key: str
    entity_kind: EntityKind
    title_norm: str
    title_tokens: frozenset[str]
    gtin: str | None
    gtin_invalid_raw: bool
    asin: tuple[str, str] | None
    brand_norm: str
    family_norm: str
    mpn_orig: str
    mpn_norm: str
    capacity: tuple[int, str] | None
    color: str | None
    generation: str | None
    condition: str
    condition_contradiction: bool
    bundle_count: int | None
    bundle_contradiction: bool
    region: str | None
    region_lock_sig: str | None
    property_id: str | None
    room_plan: str | None
    address_norm: str
    geo_cell: str | None
    lat_lon: tuple[float, float] | None
    corp_id: str | None
    merchant_provider_id: str | None
    branch_native_id: str | None
    seller_account_ref: str | None
    official_person_id: str | None
    person_name_norm: str


def extract_features(rec: SourceRecord) -> NormalizedFeatures:
    attrs = rec.attributes
    title_norm = normalize_text(rec.title)
    title_tokens = frozenset(t for t in _NON_ALNUM_RE.split(title_norm) if len(t) >= 2)

    raw_gtin = attrs.get("gtin") or attrs.get("jan") or attrs.get("ean") or attrs.get("upc")
    gtin = validate_gtin(str(raw_gtin)) if raw_gtin is not None else None
    gtin_invalid_raw = raw_gtin is not None and str(raw_gtin).strip() != "" and gtin is None

    region = (
        rec.region.strip().upper()
        if rec.region
        else (str(attrs["market"]).strip().upper() if attrs.get("market") else None)
    )
    asin = normalize_asin(attrs.get("asin"), region)

    brand_norm = normalize_text(str(attrs.get("brand") or attrs.get("manufacturer") or ""))
    family_norm = normalize_text(str(attrs.get("family") or attrs.get("series") or ""))
    mpn_orig, mpn_norm = normalize_mpn(str(attrs.get("mpn") or attrs.get("model") or attrs.get("part_number") or ""))

    cap_raw = attrs.get("capacity") or attrs.get("storage")
    capacity = normalize_capacity(cap_raw)
    if capacity is None and rec.entity_kind == "product":
        # Extract capacity from title only if unambiguous single match.
        matches = _CAPACITY_RE.findall(unicodedata.normalize("NFKC", rec.title))
        if len(matches) == 1:
            capacity = normalize_capacity(f"{matches[0][0]}{matches[0][1]}")

    color = normalize_color(attrs.get("color"))
    generation = normalize_generation(attrs.get("generation") or attrs.get("model_year"))

    # Detect explicit condition contradictions in title (e.g. declared NEW while title states USED).
    title_nfkc = unicodedata.normalize("NFKC", rec.title)
    inferred_title_cond: ConditionClass | None = None
    if _TITLE_USED_RE.search(title_nfkc):
        inferred_title_cond = "USED"
    elif _TITLE_REFURB_RE.search(title_nfkc):
        inferred_title_cond = "REFURBISHED"
    elif _TITLE_OPEN_BOX_RE.search(title_nfkc):
        inferred_title_cond = "OPEN_BOX"
    condition = rec.condition
    condition_contradiction = bool(
        condition != "UNKNOWN" and inferred_title_cond is not None and condition != inferred_title_cond
    )
    if condition == "UNKNOWN" and inferred_title_cond is not None:
        condition = inferred_title_cond

    bundle_count = rec.bundle_count
    if bundle_count is None and attrs.get("bundle_count") is not None:
        bundle_count = int(attrs["bundle_count"])
    bundle_matches = _BUNDLE_TITLE_RE.findall(title_nfkc)
    title_bundle = int(bundle_matches[0]) if len(bundle_matches) == 1 and int(bundle_matches[0]) >= 1 else None
    bundle_contradiction = bool(bundle_count is not None and title_bundle is not None and bundle_count != title_bundle)
    if bundle_count is None and title_bundle is not None:
        bundle_count = title_bundle

    lock_parts = [
        normalize_text(str(attrs.get("voltage") or "")),
        normalize_text(str(attrs.get("plug_type") or "")),
        normalize_text(str(attrs.get("carrier") or "")),
        normalize_text(str(attrs.get("sim_lock") or "")),
    ]
    region_lock_sig = "|".join(p for p in lock_parts if p) or None

    property_id = normalize_text(str(attrs.get("property_id") or "")) or None
    room_plan_parts = [
        normalize_text(str(attrs.get("room_type") or "")),
        normalize_text(str(attrs.get("meal_plan") or "")),
        normalize_text(str(attrs.get("cancel_policy") or "")),
        normalize_text(str(attrs.get("plan_code") or "")),
        normalize_text(str(attrs.get("occupancy") or "")),
        normalize_text(str(attrs.get("checkin_date") or attrs.get("stay_date") or "")),
        normalize_text(str(attrs.get("nights") or "")),
    ]
    room_plan = "|".join(p for p in room_plan_parts if p) or None
    address_norm = normalize_text(str(attrs.get("address") or ""))
    lat = attrs.get("lat")
    lon = attrs.get("lon")
    geo_cell: str | None = None
    lat_lon: tuple[float, float] | None = None
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        geo_cell = f"{round(float(lat), 2)}:{round(float(lon), 2)}"
        lat_lon = (float(lat), float(lon))

    corp_id = normalize_text(str(attrs.get("corporate_id") or attrs.get("registration_number") or "")) or None
    merchant_provider_id = normalize_text(str(attrs.get("merchant_provider_id") or "")) or None
    branch_native_id = normalize_text(str(attrs.get("branch_native_id") or "")) or None
    seller_account_ref = normalize_text(str(attrs.get("seller_account_ref") or "")) or None
    official_person_id = normalize_text(str(attrs.get("official_person_id") or attrs.get("person_id") or "")) or None
    person_name_norm = normalize_text(
        str(attrs.get("person_name") or (rec.title if rec.entity_kind == "public_person" else ""))
    )

    return NormalizedFeatures(
        record_key=rec.record_key(),
        entity_kind=rec.entity_kind,
        title_norm=title_norm,
        title_tokens=title_tokens,
        gtin=gtin,
        gtin_invalid_raw=gtin_invalid_raw,
        asin=asin,
        brand_norm=brand_norm,
        family_norm=family_norm,
        mpn_orig=mpn_orig,
        mpn_norm=mpn_norm,
        capacity=capacity,
        color=color,
        generation=generation,
        condition=condition,
        condition_contradiction=condition_contradiction,
        bundle_count=bundle_count,
        bundle_contradiction=bundle_contradiction,
        region=region,
        region_lock_sig=region_lock_sig,
        property_id=property_id,
        room_plan=room_plan,
        address_norm=address_norm,
        geo_cell=geo_cell,
        lat_lon=lat_lon,
        corp_id=corp_id,
        merchant_provider_id=merchant_provider_id,
        branch_native_id=branch_native_id,
        seller_account_ref=seller_account_ref,
        official_person_id=official_person_id,
        person_name_norm=person_name_norm,
    )


def blocking_keys(feat: NormalizedFeatures) -> tuple[str, ...]:
    """Generate blocking keys per entity kind (union of keys; never cross entity_kind)."""
    k = feat.entity_kind
    keys: list[str] = []
    if k == "product":
        if feat.gtin:
            keys.append(f"{k}:gtin:{feat.gtin}")
        if feat.mpn_norm:
            keys.append(f"{k}:mpn:{feat.brand_norm}:{feat.mpn_norm}")
            keys.append(f"{k}:mpn_only:{feat.mpn_norm}")
        if feat.brand_norm and feat.family_norm:
            if feat.capacity:
                keys.append(f"{k}:bfcap:{feat.brand_norm}:{feat.family_norm}:{feat.capacity[0]}")
            else:
                keys.append(f"{k}:bf:{feat.brand_norm}:{feat.family_norm}")
        if feat.asin:
            keys.append(f"{k}:asin:{feat.asin[1]}:{feat.asin[0]}")
        if not keys and feat.title_tokens:
            for tok in sorted(feat.title_tokens)[:3]:
                keys.append(f"{k}:tok:{tok}")
    elif k == "hotel_property":
        if feat.property_id:
            keys.append(f"{k}:prop:{feat.property_id}")
        if feat.geo_cell:
            keys.append(f"{k}:geo:{feat.geo_cell}")
        if feat.address_norm:
            keys.append(f"{k}:addr:{feat.address_norm[:40]}")
        if feat.title_norm:
            keys.append(f"{k}:name:{feat.title_norm[:40]}")
    elif k == "hotel_rate":
        if feat.property_id:
            keys.append(f"{k}:prop:{feat.property_id}")
        if feat.room_plan:
            keys.append(f"{k}:plan:{feat.room_plan[:60]}")
    elif k == "organization":
        if feat.corp_id:
            keys.append(f"{k}:corp:{feat.corp_id}")
        if feat.title_norm:
            keys.append(f"{k}:org:{feat.title_norm[:60]}")
    elif k == "retailer_storefront":
        if feat.merchant_provider_id:
            keys.append(f"{k}:merch:{feat.merchant_provider_id}:{feat.branch_native_id or ''}")
        if feat.seller_account_ref:
            keys.append(f"{k}:seller:{feat.seller_account_ref}")
        if feat.title_norm:
            keys.append(f"{k}:store:{feat.title_norm[:60]}")
    elif k == "public_person":
        if feat.official_person_id:
            keys.append(f"{k}:pid:{feat.official_person_id}")
        if feat.person_name_norm:
            keys.append(f"{k}:pname:{feat.person_name_norm}")
    elif feat.title_tokens:
        keys.append(f"{k}:tok:{':'.join(sorted(feat.title_tokens)[:2])}")
    return tuple(dict.fromkeys(keys))


@dataclass(frozen=True, slots=True)
class ResolutionPolicy:
    allow_deterministic_auto_match: bool = True
    calibrated_model_version: str | None = None
    max_candidates_per_input: int = DEFAULT_MAX_CANDIDATES_PER_INPUT


@dataclass(frozen=True, slots=True)
class ResolutionComparison:
    left_key: str
    right_key: str
    pair_key: str
    entity_kind: EntityKind
    decision: ResolutionDecision
    score_bps: int
    is_calibrated: bool
    calibrated_probability_bps: int | None
    confidence_label: str
    veto_codes: tuple[str, ...]
    reasons: tuple[str, ...]
    features: dict[str, Any]
    rule_version: str = RULE_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "leftKey": self.left_key,
            "rightKey": self.right_key,
            "pairKey": self.pair_key,
            "entityKind": self.entity_kind,
            "decision": self.decision,
            "scoreBps": self.score_bps,
            "isCalibrated": self.is_calibrated,
            "calibratedProbabilityBps": self.calibrated_probability_bps,
            "confidenceLabel": self.confidence_label,
            "vetoCodes": list(self.veto_codes),
            "reasons": list(self.reasons),
            "features": self.features,
            "ruleVersion": self.rule_version,
        }


def canonical_pair_key(left_key: str, right_key: str) -> str:
    a, b = sorted((left_key, right_key))
    return sha256_hex(f"{a}|{b}")


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def compare_records(
    left: SourceRecord,
    right: SourceRecord,
    *,
    policy: ResolutionPolicy | None = None,
    too_broad: bool = False,
) -> ResolutionComparison:
    """Compare two same-owner SourceRecords deterministically with hard-vetoes and transparent reasons."""
    pol = policy or ResolutionPolicy()
    if (left.tenant_id, left.owner_user_id, left.workspace_id) != (
        right.tenant_id,
        right.owner_user_id,
        right.workspace_id,
    ):
        raise IntelligenceError("CROSS_OWNER_DENIED", "cannot resolve records across owners/tenants", http_status=404)

    fl = extract_features(left)
    fr = extract_features(right)
    pair_key = canonical_pair_key(fl.record_key, fr.record_key)
    vetoes: list[str] = []
    reasons: list[str] = []

    if fl.gtin_invalid_raw or fr.gtin_invalid_raw:
        reasons.append("INVALID_GTIN_CHECKSUM_IGNORED")

    # 1. Kind separation (product vs hotel_property vs hotel_rate vs organization vs retailer_storefront vs person)
    if fl.entity_kind != fr.entity_kind:
        vetoes.append("VETO_ENTITY_KIND_MISMATCH")
        reasons.append(f"KIND_MISMATCH:{fl.entity_kind}!={fr.entity_kind}")
        return ResolutionComparison(
            left_key=fl.record_key,
            right_key=fr.record_key,
            pair_key=pair_key,
            entity_kind=fl.entity_kind,
            decision="REJECT",
            score_bps=0,
            is_calibrated=False,
            calibrated_probability_bps=None,
            confidence_label="UNCALIBRATED_RULE_SCORE",
            veto_codes=tuple(vetoes),
            reasons=tuple(reasons),
            features={"kindLeft": fl.entity_kind, "kindRight": fr.entity_kind},
        )

    kind = fl.entity_kind
    title_sim = _jaccard(fl.title_tokens, fr.title_tokens)
    features: dict[str, Any] = {
        "titleTokenJaccard": round(title_sim, 4),
        "gtinMatch": fl.gtin is not None and fl.gtin == fr.gtin,
        "mpnMatch": bool(fl.mpn_norm and fl.mpn_norm == fr.mpn_norm),
        "capacityMatch": fl.capacity is not None and fr.capacity is not None and fl.capacity[0] == fr.capacity[0],
        "conditionMatch": fl.condition != "UNKNOWN" and fl.condition == fr.condition,
        "regionMatch": fl.region is not None and fr.region is not None and fl.region == fr.region,
        "bundleMatch": fl.bundle_count is not None and fl.bundle_count == fr.bundle_count,
    }

    # 2. Domain-specific hard vetoes
    if kind == "product":
        if fl.condition_contradiction or fr.condition_contradiction:
            vetoes.append("VETO_CONDITION_CONTRADICTION")
        if fl.bundle_contradiction or fr.bundle_contradiction:
            vetoes.append("VETO_BUNDLE_CONTRADICTION")
        if fl.gtin and fr.gtin and fl.gtin != fr.gtin:
            vetoes.append("VETO_GTIN_CONFLICT")
        if fl.capacity and fr.capacity and fl.capacity[0] != fr.capacity[0]:
            vetoes.append("VETO_CAPACITY_MISMATCH")
        if fl.color and fr.color and fl.color != fr.color:
            vetoes.append("VETO_COLOR_MISMATCH")
        if fl.generation and fr.generation and fl.generation != fr.generation:
            vetoes.append("VETO_GENERATION_MISMATCH")
        if fl.condition != "UNKNOWN" and fr.condition not in ("UNKNOWN", fl.condition):
            vetoes.append("VETO_CONDITION_MISMATCH")
        if fl.bundle_count is not None and fr.bundle_count is not None and fl.bundle_count != fr.bundle_count:
            vetoes.append("VETO_BUNDLE_COUNT_MISMATCH")
        if fl.mpn_norm and fr.mpn_norm and fl.mpn_norm != fr.mpn_norm:
            vetoes.append("VETO_MODEL_CONFLICT")
        if fl.brand_norm and fr.brand_norm and fl.brand_norm != fr.brand_norm:
            vetoes.append("VETO_BRAND_CONFLICT")
        if fl.asin and fr.asin and fl.asin[0] == fr.asin[0] and fl.asin[1] != fr.asin[1] and not features["gtinMatch"]:
            vetoes.append("VETO_MARKET_ASIN_CONFLICT")
        if fl.region_lock_sig and fr.region_lock_sig and fl.region_lock_sig != fr.region_lock_sig:
            vetoes.append("VETO_REGION_VARIANT_MISMATCH")
    elif kind == "hotel_property":
        if fl.property_id and fr.property_id and fl.property_id != fr.property_id:
            vetoes.append("VETO_HOTEL_PROPERTY_MISMATCH")
        if fl.address_norm and fr.address_norm and fl.address_norm != fr.address_norm:
            vetoes.append("VETO_HOTEL_ADDRESS_MISMATCH")
        if (
            fl.lat_lon is not None
            and fr.lat_lon is not None
            and (abs(fl.lat_lon[0] - fr.lat_lon[0]) > 0.05 or abs(fl.lat_lon[1] - fr.lat_lon[1]) > 0.05)
        ):
            vetoes.append("VETO_HOTEL_GEO_MISMATCH")
    elif kind == "hotel_rate":
        if fl.property_id and fr.property_id and fl.property_id != fr.property_id:
            vetoes.append("VETO_HOTEL_PROPERTY_MISMATCH")
        if fl.address_norm and fr.address_norm and fl.address_norm != fr.address_norm:
            vetoes.append("VETO_HOTEL_ADDRESS_MISMATCH")
        if fl.room_plan and fr.room_plan and fl.room_plan != fr.room_plan:
            vetoes.append("VETO_HOTEL_RATE_MISMATCH")
    elif kind == "organization":
        if fl.corp_id and fr.corp_id and fl.corp_id != fr.corp_id:
            vetoes.append("VETO_CORPORATE_ID_CONFLICT")
    elif kind == "retailer_storefront":
        if fl.merchant_provider_id and fr.merchant_provider_id and fl.merchant_provider_id != fr.merchant_provider_id:
            vetoes.append("VETO_STOREFRONT_MERCHANT_MISMATCH")
        if fl.branch_native_id and fr.branch_native_id and fl.branch_native_id != fr.branch_native_id:
            vetoes.append("VETO_STOREFRONT_BRANCH_MISMATCH")
        if fl.seller_account_ref and fr.seller_account_ref and fl.seller_account_ref != fr.seller_account_ref:
            vetoes.append("VETO_STOREFRONT_SELLER_MISMATCH")
    elif kind == "public_person":
        if fl.official_person_id and fr.official_person_id and fl.official_person_id != fr.official_person_id:
            vetoes.append("VETO_PERSON_ID_CONFLICT")
        elif not (fl.official_person_id and fr.official_person_id):
            # Never auto-merge people without matching official/provider stable ID (ER-006).
            reasons.append("PERSON_STABLE_ID_MISSING_NO_AUTO_MERGE")

    # 3. Score calculation (uncalibrated deterministic score 0..10000)
    score = round(title_sim * 3000)
    if features["gtinMatch"]:
        score += 5500
        reasons.append("EXACT_GTIN_MATCH")
    if features["mpnMatch"]:
        score += 3500
        reasons.append("EXACT_MPN_MATCH")
    if fl.brand_norm and fl.brand_norm == fr.brand_norm:
        score += 1000
        reasons.append("BRAND_MATCH")
    if features["capacityMatch"]:
        score += 1000
        reasons.append("CAPACITY_MATCH")
    if features["conditionMatch"]:
        score += 500
    if kind == "hotel_property" and fl.property_id and fl.property_id == fr.property_id:
        score += 5000
        reasons.append("EXACT_PROPERTY_ID")
    if (
        kind == "hotel_rate"
        and fl.property_id
        and fl.property_id == fr.property_id
        and fl.room_plan
        and fl.room_plan == fr.room_plan
    ):
        score += 5000
        reasons.append("EXACT_PROPERTY_AND_RATE_PLAN")
    if kind == "organization" and fl.corp_id and fl.corp_id == fr.corp_id:
        score += 6000
        reasons.append("EXACT_CORPORATE_ID")
    if (
        kind == "retailer_storefront"
        and fl.merchant_provider_id
        and fl.merchant_provider_id == fr.merchant_provider_id
        and fl.branch_native_id == fr.branch_native_id
    ):
        score += 5500
        reasons.append("EXACT_STOREFRONT_ID")
    if kind == "public_person" and fl.official_person_id and fl.official_person_id == fr.official_person_id:
        score += 6500
        reasons.append("EXACT_OFFICIAL_PERSON_ID")
    score = max(0, min(10_000, score))

    # 4. Decision logic
    decision: ResolutionDecision
    if vetoes:
        decision = "REJECT"
        score = 0
        reasons.extend(vetoes)
    elif too_broad:
        decision = "REVIEW"
        reasons.append("TOO_BROAD_BLOCKING_CAP_EXCEEDED")
    elif kind == "public_person":
        if fl.official_person_id and fr.official_person_id and fl.official_person_id == fr.official_person_id:
            decision = "MATCH" if pol.allow_deterministic_auto_match else "REVIEW"
        elif fl.person_name_norm and fl.person_name_norm == fr.person_name_norm:
            decision = "REVIEW"
            reasons.append("PERSON_HOMONYM_REVIEW_REQUIRED")
        else:
            decision = "UNRESOLVED"
            reasons.append("INSUFFICIENT_PERSON_IDENTIFIERS")
    elif kind == "product":
        strong_gtin = bool(features["gtinMatch"])
        strong_mpn_cap = bool(
            features["mpnMatch"]
            and (fl.brand_norm == fr.brand_norm or not fl.brand_norm or not fr.brand_norm)
            and (features["capacityMatch"] or (fl.capacity is None and fr.capacity is None))
        )
        ambiguous_reasons: list[str] = []
        if fl.condition != fr.condition:
            ambiguous_reasons.append("AMBIGUOUS_CONDITION_UNKNOWN")
        if (fl.bundle_count is not None and fl.bundle_count > 1 and fr.bundle_count is None) or (
            fr.bundle_count is not None and fr.bundle_count > 1 and fl.bundle_count is None
        ):
            ambiguous_reasons.append("AMBIGUOUS_BUNDLE_COUNT")
        if fl.region and fr.region and fl.region != fr.region and not strong_gtin:
            ambiguous_reasons.append("REGION_DIFFERENCE_REVIEW_REQUIRED")
        if (fl.gtin_invalid_raw or fr.gtin_invalid_raw) and not strong_mpn_cap:
            ambiguous_reasons.append("INVALID_GTIN_CHECKSUM_REVIEW")

        if ambiguous_reasons and (strong_gtin or strong_mpn_cap or title_sim >= 0.35):
            decision = "REVIEW"
            reasons.extend(ambiguous_reasons)
        elif strong_gtin or strong_mpn_cap:
            if pol.allow_deterministic_auto_match:
                decision = "MATCH"
                reasons.append("DETERMINISTIC_PRODUCT_MATCH")
            else:
                decision = "REVIEW"
                reasons.append("AUTO_MATCH_DISABLED_BY_POLICY")
        elif title_sim >= 0.4 or (fl.brand_norm and fl.brand_norm == fr.brand_norm):
            decision = "REVIEW"
            reasons.append("AMBIGUOUS_PRODUCT_CANDIDATE")
        else:
            decision = "UNRESOLVED"
            reasons.append("INSUFFICIENT_IDENTIFYING_FEATURES")
    elif kind == "hotel_property":
        if (fl.property_id and fl.property_id == fr.property_id) or (
            fl.address_norm and fl.address_norm == fr.address_norm and title_sim >= 0.5
        ):
            decision = "MATCH" if pol.allow_deterministic_auto_match else "REVIEW"
        elif title_sim >= 0.4:
            decision = "REVIEW"
            reasons.append("HOTEL_NAME_ONLY_REQUIRES_ADDRESS_OR_ID")
        else:
            decision = "UNRESOLVED"
    elif kind == "hotel_rate":
        if fl.property_id and fl.property_id == fr.property_id and fl.room_plan and fl.room_plan == fr.room_plan:
            decision = "MATCH" if pol.allow_deterministic_auto_match else "REVIEW"
        elif fl.property_id and fl.property_id == fr.property_id and (not fl.room_plan or not fr.room_plan):
            decision = "REVIEW"
            reasons.append("AMBIGUOUS_HOTEL_RATE_PLAN")
        else:
            decision = "REVIEW" if title_sim >= 0.4 else "UNRESOLVED"
    elif kind == "organization":
        if fl.corp_id and fl.corp_id == fr.corp_id:
            decision = "MATCH" if pol.allow_deterministic_auto_match else "REVIEW"
        else:
            decision = "REVIEW" if title_sim >= 0.5 else "UNRESOLVED"
    elif kind == "retailer_storefront":
        if (
            fl.merchant_provider_id
            and fl.merchant_provider_id == fr.merchant_provider_id
            and (fl.branch_native_id == fr.branch_native_id)
        ):
            decision = "MATCH" if pol.allow_deterministic_auto_match else "REVIEW"
        else:
            decision = "REVIEW" if title_sim >= 0.5 else "UNRESOLVED"
    else:
        decision = "REVIEW" if title_sim >= 0.6 else "UNRESOLVED"

    is_calibrated = pol.calibrated_model_version is not None
    return ResolutionComparison(
        left_key=fl.record_key,
        right_key=fr.record_key,
        pair_key=pair_key,
        entity_kind=kind,
        decision=decision,
        score_bps=score,
        is_calibrated=is_calibrated,
        calibrated_probability_bps=score if is_calibrated else None,
        confidence_label="CALIBRATED_MODEL_SCORE" if is_calibrated else "UNCALIBRATED_RULE_SCORE",
        veto_codes=tuple(vetoes),
        reasons=tuple(dict.fromkeys(reasons)),
        features=features,
    )


def resolve_batch(
    records: Sequence[SourceRecord],
    *,
    principal: Principal,
    policy: ResolutionPolicy | None = None,
) -> tuple[list[ResolutionComparison], list[EntityMapping], bool]:
    """Run bounded blocking + pairwise comparison across owner-scoped SourceRecords."""
    pol = policy or ResolutionPolicy()
    for rec in records:
        rec.assert_principal(principal)

    feats = [extract_features(r) for r in records]
    by_key = {r.record_key(): r for r in records}
    index: dict[str, list[str]] = defaultdict(list)
    for f in feats:
        for bk in blocking_keys(f):
            index[bk].append(f.record_key)

    seen_pairs: set[str] = set()
    comparisons: list[ResolutionComparison] = []
    any_too_broad = False
    now = datetime.now(UTC)

    for f in feats:
        cand_keys: list[str] = []
        seen_cands: set[str] = {f.record_key}
        for bk in blocking_keys(f):
            for ck in index[bk]:
                if ck not in seen_cands:
                    seen_cands.add(ck)
                    cand_keys.append(ck)
        too_broad = len(cand_keys) > pol.max_candidates_per_input
        if too_broad:
            any_too_broad = True
            cand_keys = cand_keys[: pol.max_candidates_per_input]

        for ck in cand_keys:
            pk = canonical_pair_key(f.record_key, ck)
            if pk in seen_pairs:
                continue
            seen_pairs.add(pk)
            left_rec, right_rec = (by_key[f.record_key], by_key[ck])
            if left_rec.record_key() > right_rec.record_key():
                left_rec, right_rec = right_rec, left_rec
            comparisons.append(compare_records(left_rec, right_rec, policy=pol, too_broad=too_broad))

    mappings: list[EntityMapping] = []
    for cmp in comparisons:
        canonical_id = f"ent:{cmp.entity_kind}:{cmp.pair_key[:16]}"
        mappings.append(
            EntityMapping(
                mapping_id=str(uuid7()),
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                canonical_entity_id=canonical_id,
                entity_kind=cmp.entity_kind,
                pair_key=cmp.pair_key,
                revision=1,
                status="ACTIVE",
                decision=cmp.decision,
                member_record_keys=(cmp.left_key, cmp.right_key),
                reason_codes=cmp.reasons,
                veto_codes=cmp.veto_codes,
                created_by="rule:er.v1",
                created_at=now,
            )
        )
    return comparisons, mappings, any_too_broad
