"""Adapters bridging HTTP Fetch / Browser Snapshots into ExtractRequest and AI-01/AI-07 Observation records."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from hashlib import sha256
from typing import Any

from aiagent_domain import uuid7

from .contracts import (
    ExpectedFieldSpec,
    ExtractRequest,
    ExtractResult,
    ProvenanceKind,
    ResponseArtifact,
    SelectorQuery,
    WebExtractionError,
    sanitize_url,
    utc_now_iso,
)


def from_http_fetch_response(
    response: Any,
    *,
    artifact_id: str | None = None,
    provenance_kind: ProvenanceKind = "USER_PROVIDED",
    expected_fields: tuple[ExpectedFieldSpec, ...] = (),
    selectors: tuple[SelectorQuery, ...] = (),
    locale_hint: str | None = None,
    timezone_hint: str | None = None,
    char_budget: int = 16_384,
    token_budget: int = 4_096,
    max_claims: int = 100,
) -> ExtractRequest:
    """Build an ExtractRequest from `FetchedHttpResponse` or a serialized fetch result dict."""
    if isinstance(response, Mapping):
        raw_url = str(response.get("finalUrl") or response.get("url") or response.get("baseUrl") or "")
        status_code = int(response.get("status") or response.get("statusCode") or 200)
        content_type = str(response.get("contentType") or "text/html; charset=utf-8")
        fetched_at = str(response.get("observedAt") or response.get("fetchedAt") or utc_now_iso())
        truncated = bool(response.get("truncated", False))
        declared_sha = response.get("contentSha256") or response.get("sourceDigest")
        if isinstance(response.get("body"), (bytes, bytearray)):
            body = bytes(response["body"])
        elif isinstance(response.get("bodyB64"), str):
            body = base64.b64decode(response["bodyB64"].encode("ascii"), validate=True)
        elif isinstance(response.get("html"), str):
            body = response["html"].encode("utf-8")
        elif isinstance(response.get("text"), str):
            body = response["text"].encode("utf-8")
        else:
            raise WebExtractionError("INVALID_REQUEST", "fetch response missing body/html")
    else:
        raw_url = str(getattr(response, "final_url", ""))
        status_code = int(getattr(response, "status", 200))
        content_type = str(getattr(response, "content_type", "text/html; charset=utf-8"))
        fetched_at = str(getattr(response, "observed_at", utc_now_iso()))
        truncated = bool(getattr(response, "truncated", False))
        declared_sha = getattr(response, "content_sha256", None)
        body = bytes(getattr(response, "body", b""))

    digest = sha256(body).hexdigest()
    if declared_sha is not None and str(declared_sha) != digest:
        raise WebExtractionError("SOURCE_DIGEST_MISMATCH", "fetch response digest mismatch")

    artifact = ResponseArtifact(
        source_digest=digest,
        base_url=raw_url,
        status_code=status_code,
        content_type=content_type,
        fetched_at=fetched_at,
        content_bytes=body,
        truncated=truncated,
        artifact_id=artifact_id,
        source_kind="http_fetch",
        provenance_kind=provenance_kind,
    )
    return ExtractRequest(
        artifact=artifact,
        expected_fields=expected_fields,
        selectors=selectors,
        locale_hint=locale_hint,
        timezone_hint=timezone_hint,
        char_budget=char_budget,
        token_budget=token_budget,
        max_claims=max_claims,
    )


def from_browser_snapshot(
    snapshot: Any,
    *,
    base_url: str | None = None,
    html_bytes: bytes | None = None,
    artifact_id: str | None = None,
    provenance_kind: ProvenanceKind = "USER_PROVIDED",
    expected_fields: tuple[ExpectedFieldSpec, ...] = (),
    selectors: tuple[SelectorQuery, ...] = (),
    char_budget: int = 16_384,
    token_budget: int = 4_096,
) -> ExtractRequest:
    """Adapt a Browser `Observation` or snapshot dict into an ExtractRequest."""
    if isinstance(snapshot, Mapping):
        url = str(base_url or snapshot.get("currentUrl") or snapshot.get("baseUrl") or "fixture://browser.snapshot/")
        status_code = int(snapshot.get("statusCode") or 200)
        fetched_at = str(snapshot.get("observedAt") or snapshot.get("fetchedAt") or utc_now_iso())
        truncated = bool(snapshot.get("truncated", False))
        if html_bytes is not None:
            raw = html_bytes
        elif isinstance(snapshot.get("html"), str):
            raw = snapshot["html"].encode("utf-8")
        elif isinstance(snapshot.get("observation"), str):
            raw = f"<html><body><pre>{snapshot['observation']}</pre></body></html>".encode()
        else:
            raise WebExtractionError("INVALID_REQUEST", "browser snapshot missing html or observation")
    else:
        url = str(base_url or f"fixture://browser.session/{getattr(snapshot, 'session_id', 'unknown')}")
        status_code = 200
        fetched_at = utc_now_iso()
        truncated = bool(getattr(snapshot, "text_truncated", False))
        if html_bytes is not None:
            raw = html_bytes
        else:
            text = str(getattr(snapshot, "text", ""))
            raw = f"<html><body><pre>{text}</pre></body></html>".encode()

    artifact = ResponseArtifact.from_bytes(
        content_bytes=raw,
        base_url=url,
        status_code=status_code,
        content_type="text/html; charset=utf-8",
        fetched_at=fetched_at,
        truncated=truncated,
        artifact_id=artifact_id,
        source_kind="browser_snapshot",
        provenance_kind=provenance_kind,
    )
    return ExtractRequest(
        artifact=artifact,
        expected_fields=expected_fields,
        selectors=selectors,
        char_budget=char_budget,
        token_budget=token_budget,
    )


def _acquisition_status(result: ExtractResult) -> str:
    if result.status_code in (401, 403, 429):
        return "restricted"
    if result.status == "complete":
        return "ok"
    if result.status == "partial":
        return "incomplete"
    return "failed"


def to_observation_records(
    result: ExtractResult,
    *,
    task_id: str | None = None,
    run_id: str | None = None,
    watch_id: str | None = None,
    owner_user_id: str | None = None,
    artifact_id: str | None = None,
) -> list[dict[str, Any]]:
    """Emit AI-01 (`ObservationV1`) / AI-07 watch-compatible normalized records."""
    acq = _acquisition_status(result)
    published_at = next(
        (str(f.normalized_value) for f in result.fields if f.role == "published_at" and f.normalized_value),
        None,
    )
    valid_until = next(
        (str(f.normalized_value) for f in result.fields if f.role == "valid_until" and f.normalized_value),
        None,
    )
    safe_url = sanitize_url(result.base_url, allow_fixture=True)
    records: list[dict[str, Any]] = []
    for f in result.fields:
        val = None if f.value_state == "unknown" else f.normalized_value
        web_locator: dict[str, Any] | None = None
        if f.locator is not None:
            text_range = (
                {"start": f.locator.char_span[0], "end": f.locator.char_span[1]}
                if f.locator.char_span is not None
                else None
            )
            web_locator = {
                "type": "web",
                "url": safe_url,
                "fragment": f.locator.selector,
                "textRange": text_range,
                "kind": f.locator.kind,
                "selector": f.locator.selector,
                "byteSpan": list(f.locator.byte_span) if f.locator.byte_span is not None else None,
                "excerpt": f.raw_excerpt,
                "sourceDigest": f.source_digest,
            }
        records.append(
            {
                "schemaVersion": "1.0",
                "observationId": uuid7(),
                "taskId": task_id,
                "runId": run_id,
                "watchId": watch_id,
                "ownerUserId": owner_user_id,
                "sourceArtifactId": artifact_id,
                "sourceDigest": result.source_digest,
                "acquisition": acq,
                "fetchedAt": result.fetched_at,
                "observedAt": result.extracted_at,
                "publishedAt": published_at,
                "validUntil": valid_until,
                "sourceUrlSanitized": safe_url,
                "fieldKey": f.field_key,
                "role": f.role,
                "valueState": f.value_state,
                "value": val,
                "currency": f.currency,
                "unit": f.unit,
                "condition": f.condition,
                "sourceLayer": f.source_layer,
                "extractorName": result.parser_name,
                "extractorVersion": result.parser_version,
                "provenanceKind": result.provenance_kind,
                "verifiedLocator": f.verified,
                "verifiedAcquisition": result.provenance_kind in ("SERVER_FETCH", "SERVER_BROWSER"),
                "verified": bool(f.verified and result.provenance_kind in ("SERVER_FETCH", "SERVER_BROWSER")),
                "unknownReason": f.unknown_reason,
                "locator": web_locator,
                "untrustedData": True,
            }
        )
    return records


def to_evidence_records(
    result: ExtractResult,
    *,
    artifact_id: str | None = None,
) -> list[dict[str, Any]]:
    """Project verified/unverified extracted fields into grounded Evidence citation entries."""
    verified_acq = result.provenance_kind in ("SERVER_FETCH", "SERVER_BROWSER")
    out: list[dict[str, Any]] = []
    for f in result.fields:
        eff_verified = bool(f.verified and verified_acq)
        out.append(
            {
                "artifactId": artifact_id,
                "fieldKey": f.field_key,
                "role": f.role,
                "valueState": f.value_state,
                "normalizedValue": None if f.value_state == "unknown" else f.normalized_value,
                "currency": f.currency,
                "unit": f.unit,
                "condition": f.condition,
                "sourceLayer": f.source_layer,
                "rawExcerpt": f.raw_excerpt,
                "sourceDigest": f.source_digest,
                "baseUrl": result.base_url,
                "fetchedAt": result.fetched_at,
                "provenanceKind": result.provenance_kind,
                "verifiedLocator": f.verified,
                "verifiedAcquisition": verified_acq,
                "verified": eff_verified,
                "verification": (
                    "verified" if eff_verified else ("locator_only_unverified_source" if f.verified else "unverified")
                ),
                "unknownReason": f.unknown_reason,
                "locator": f.locator.to_dict() if f.locator is not None else None,
                "untrustedData": True,
            }
        )
    return out
