"""Adapters converting existing Observation, web_fetch, search, and connector records into SourceRecord."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from aiagent_core.logging import redact as redact_secrets
from aiagent_domain import sha256_hex

from .contracts import (
    ConditionClass,
    EntityKind,
    EvidenceRef,
    IntelligenceError,
    Principal,
    SourceRecord,
    currency_exponent,
    ensure_utc,
    parse_money,
    sanitize_source_url,
)


def _normalize_condition(raw: Any) -> ConditionClass:
    if not isinstance(raw, str):
        return "UNKNOWN"
    val = raw.strip().upper()
    if val in {"NEW", "BRAND_NEW"}:
        return "NEW"
    if val in {"USED", "PRE_OWNED", "SECOND_HAND"}:
        return "USED"
    if val in {"REFURBISHED", "RENEWED"}:
        return "REFURBISHED"
    if val in {"OPEN_BOX", "OPENED"}:
        return "OPEN_BOX"
    return "UNKNOWN"


def from_observation(obs: Mapping[str, Any], *, principal: Principal) -> SourceRecord:
    """Adapt an Observation / ObservationResult dict (CHAT_01 / CHAT_07) into a SourceRecord."""
    obs_tenant = str(obs.get("tenantId") or principal.tenant_id)
    obs_owner = str(obs.get("ownerUserId") or principal.owner_user_id)
    obs_workspace = str(obs.get("workspaceId") or principal.workspace_id)
    if (obs_tenant, obs_owner, obs_workspace) != principal.scope_key():
        raise IntelligenceError("CROSS_OWNER_DENIED", "observation scope mismatch", http_status=404)

    outcome_raw = str(obs.get("outcome") or "valid").strip().lower()
    outcome_map = {
        "valid": "SUCCESS",
        "ok": "SUCCESS",
        "not_modified": "NO_DATA",
        "unavailable": "NO_DATA",
        "extraction_failed": "PARSER_ERROR",
        "access_denied": "HTTP_403",
        "unknown": "UNKNOWN",
    }
    acquisition_outcome = outcome_map.get(outcome_raw, outcome_raw.upper())

    fetched_at = ensure_utc(obs.get("fetchedAtUtc") or obs.get("fetchedAt"), field_name="fetchedAt")
    if fetched_at is None:
        raise IntelligenceError("MISSING_FETCHED_AT", "observation missing fetchedAt", http_status=422)
    observed_at = ensure_utc(obs.get("observedAtUtc") or obs.get("observedAt"), field_name="observedAt")
    source_published_at = ensure_utc(
        obs.get("sourceAtUtc") or obs.get("publishedAt") or obs.get("sourcePublishedAt"),
        field_name="sourceAt",
    )
    valid_until = ensure_utc(obs.get("validUntil"), field_name="validUntil")

    source_ref = str(obs.get("sourceRef") or obs.get("sourceId") or "observation")
    listing_id = str(obs.get("observationId") or obs.get("id") or obs.get("entityRef") or "obs-item")
    evidence_id = str(obs.get("evidenceRef") or f"ev:{listing_id}")
    sanitized_url = sanitize_source_url(obs.get("sourceUrlSanitized") or obs.get("url"))

    price_obj = obs.get("price") if isinstance(obs.get("price"), Mapping) else None
    currency: str | None = None
    price_minor: int | None = None
    price_exp: int | None = None
    condition: ConditionClass = _normalize_condition(obs.get("condition"))
    if acquisition_outcome == "SUCCESS" and price_obj is not None:
        raw_cur = price_obj.get("currency")
        raw_minor = price_obj.get("minorUnits")
        if raw_cur is not None and raw_minor is not None:
            currency = str(raw_cur).strip().upper()
            price_exp = currency_exponent(currency)
            price_minor = int(str(raw_minor))
        if price_obj.get("condition") is not None:
            condition = _normalize_condition(price_obj.get("condition"))

    entity_kind_raw = str(obs.get("entityKind") or "product")
    valid_kinds: dict[str, EntityKind] = {
        "product": "product",
        "hotel_property": "hotel_property",
        "hotel_rate": "hotel_rate",
        "organization": "organization",
        "retailer_storefront": "retailer_storefront",
        "public_person": "public_person",
        "service": "service",
        "topic": "topic",
    }
    entity_kind: EntityKind = valid_kinds.get(entity_kind_raw, "topic")

    raw_attrs = dict(obs.get("attributes") or {}) if isinstance(obs.get("attributes"), Mapping) else {}
    if obs.get("entityRef"):
        raw_attrs.setdefault("entityRef", str(obs["entityRef"]))

    return SourceRecord(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.owner_user_id,
        workspace_id=principal.workspace_id,
        source_id=source_ref[:128],
        listing_id=listing_id[:256],
        entity_kind=entity_kind,
        title=str(obs.get("title") or obs.get("entityRef") or listing_id)[:1024],
        extractor_revision=str(obs.get("extractorRevision") or obs.get("definitionRevision") or "obs.v1")[:128],
        fetched_at=fetched_at,
        observed_at=observed_at,
        source_published_at=source_published_at,
        valid_until=valid_until,
        evidence_ref=EvidenceRef(
            evidence_id=evidence_id[:128],
            source_id=source_ref[:128],
            fetched_at=fetched_at,
            observed_at=observed_at,
            source_published_at=source_published_at,
            valid_until=valid_until,
            source_url_sanitized=sanitized_url,
            content_sha256=obs.get("contentHash") if isinstance(obs.get("contentHash"), str) else None,
        ),
        currency=currency,
        price_minor=price_minor,
        price_exponent=price_exp,
        condition=condition,
        bundle_count=int(obs["bundleCount"]) if obs.get("bundleCount") is not None else None,
        region=str(obs["region"])[:32] if obs.get("region") else None,
        attributes=raw_attrs,
        upstream_origin_id=str(obs["upstreamRootId"])[:256] if obs.get("upstreamRootId") else None,
        acquisition_outcome=acquisition_outcome,
    )


def from_web_fetch(
    fetch_result: Mapping[str, Any],
    *,
    principal: Principal,
    source_id: str = "http_fetch",
    listing_id: str | None = None,
    entity_kind: EntityKind = "topic",
    title: str | None = None,
    extractor_revision: str = "http_fetch.v1",
    attributes: Mapping[str, Any] | None = None,
    currency: str | None = None,
    price_text: str | None = None,
    condition: ConditionClass = "UNKNOWN",
) -> SourceRecord:
    """Adapt `HttpFetchExecutor` output into a typed `SourceRecord`."""
    status = int(fetch_result.get("status") or 0)
    final_url = sanitize_source_url(
        str(fetch_result.get("finalUrl")) if fetch_result.get("finalUrl") is not None else None
    )
    fetched_at = ensure_utc(fetch_result.get("observedAt"), field_name="observedAt") or datetime.now(UTC)
    content_sha = fetch_result.get("contentSha256")
    valid_sha = content_sha if isinstance(content_sha, str) and len(content_sha) == 64 else None
    raw_text = redact_secrets(str(fetch_result.get("text") or ""))[:4096] or None

    outcome = "SUCCESS"
    if status == 429:
        outcome = "HTTP_429"
    elif status == 403:
        outcome = "HTTP_403"
    elif status < 200 or status >= 400:
        outcome = "NO_DATA" if status == 404 else "UNKNOWN"

    price_minor: int | None = None
    price_exp: int | None = None
    parsed_cur: str | None = None
    if outcome == "SUCCESS" and price_text is not None and currency is not None:
        m = parse_money(price_text, currency)
        parsed_cur = m.currency
        price_minor = m.minor_units
        price_exp = m.exponent

    resolved_listing = listing_id or (valid_sha or sha256_hex(final_url or source_id))[:64]
    ev_id = f"ev:{sha256_hex(f'{source_id}:{resolved_listing}:{fetched_at.isoformat()}')[:24]}"
    resolved_title = (title or final_url or resolved_listing)[:1024]

    return SourceRecord(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.owner_user_id,
        workspace_id=principal.workspace_id,
        source_id=source_id,
        listing_id=resolved_listing,
        entity_kind=entity_kind,
        title=resolved_title,
        extractor_revision=extractor_revision,
        fetched_at=fetched_at,
        observed_at=fetched_at if outcome == "SUCCESS" else None,
        evidence_ref=EvidenceRef(
            evidence_id=ev_id,
            source_id=source_id,
            fetched_at=fetched_at,
            observed_at=fetched_at if outcome == "SUCCESS" else None,
            source_url_sanitized=final_url,
            content_sha256=valid_sha,
            locator={"type": "web", "url": final_url} if final_url else None,
        ),
        currency=parsed_cur,
        price_minor=price_minor,
        price_exponent=price_exp,
        condition=condition,
        attributes=dict(attributes or {}),
        acquisition_outcome=outcome,
        raw_text_sanitized=raw_text,
    )


def from_search_results(
    search_result: Mapping[str, Any],
    *,
    principal: Principal,
    query: str,
    entity_kind: EntityKind = "topic",
    extractor_revision: str = "search_router.v1",
    max_items: int = 20,
) -> list[SourceRecord]:
    """Adapt `SearchRouterExecutor` / `MockSearchExecutor` output into bounded `SourceRecord`s."""
    backend = str(search_result.get("backend") or "search")
    source_id = f"search:{backend}"[:128]
    fetched_at = ensure_utc(search_result.get("observedAt"), field_name="observedAt") or datetime.now(UTC)

    results = search_result.get("results")
    records: list[SourceRecord] = []
    if isinstance(results, list):
        for idx, item in enumerate(results[: max(1, min(max_items, 50))]):
            if not isinstance(item, Mapping):
                continue
            raw_url = str(item.get("url") or "").strip()
            safe_url: str | None = None
            if raw_url:
                try:
                    safe_url = sanitize_source_url(raw_url)
                except IntelligenceError:
                    safe_url = None
            title = redact_secrets(str(item.get("title") or f"result-{idx}")).strip() or f"result-{idx}"
            snippet = redact_secrets(str(item.get("snippet") or "")).strip()
            listing_id = sha256_hex(f"{source_id}:{safe_url or title}:{idx}")[:32]
            ev_id = f"ev:{sha256_hex(f'{source_id}:{listing_id}:{fetched_at.isoformat()}')[:24]}"
            records.append(
                SourceRecord(
                    tenant_id=principal.tenant_id,
                    owner_user_id=principal.owner_user_id,
                    workspace_id=principal.workspace_id,
                    source_id=source_id,
                    listing_id=listing_id,
                    entity_kind=entity_kind,
                    title=title[:1024],
                    extractor_revision=extractor_revision,
                    fetched_at=fetched_at,
                    observed_at=fetched_at,
                    evidence_ref=EvidenceRef(
                        evidence_id=ev_id,
                        source_id=source_id,
                        fetched_at=fetched_at,
                        observed_at=fetched_at,
                        source_url_sanitized=safe_url,
                        locator={"type": "web", "url": safe_url} if safe_url else None,
                    ),
                    attributes={"query": redact_secrets(query)[:200]},
                    raw_text_sanitized=snippet[:4096] if snippet else None,
                    acquisition_outcome="SUCCESS",
                )
            )
    elif isinstance(search_result.get("result"), str):
        # MockSearchExecutor format: {"result": "..."}
        text = redact_secrets(str(search_result["result"]))[:4096]
        listing_id = sha256_hex(f"{source_id}:{query}")[:32]
        ev_id = f"ev:{sha256_hex(f'{source_id}:{listing_id}:{fetched_at.isoformat()}')[:24]}"
        records.append(
            SourceRecord(
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
                source_id=source_id,
                listing_id=listing_id,
                entity_kind=entity_kind,
                title=f"Search: {redact_secrets(query)[:120]}",
                extractor_revision=extractor_revision,
                fetched_at=fetched_at,
                observed_at=fetched_at,
                evidence_ref=EvidenceRef(
                    evidence_id=ev_id,
                    source_id=source_id,
                    fetched_at=fetched_at,
                    observed_at=fetched_at,
                ),
                attributes={"query": redact_secrets(query)[:200]},
                raw_text_sanitized=text,
                acquisition_outcome="SUCCESS",
            )
        )
    return records
