"""Canonical Evidence & Artifact verification for Intelligence Foundation (WEX + MMI).

Resolves referenced `artifactId` + `evidenceRef` directly from DB/store, verifying
owner/tenant/workspace scope, revocation, expiry, immutable SHA-256 bytes,
acquisition provenance, and locator fidelity against original bytes.

User-supplied strings without verified server acquisition + byte-verified locator
remain `USER_PROVIDED` and can never forge `VERIFIED_ACQUISITION` or reliability receipts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from .contracts import IntelligenceError, Principal, RecordProvenance, SourceRecord, currency_exponent, ensure_utc


def _is_valid_uuid(value: str) -> bool:
    try:
        UUID(value)
        return True
    except ValueError:
        return False


def _extract_artifact_id(raw: Mapping[str, Any], ev_ref: Mapping[str, Any]) -> str | None:
    for candidate in (
        ev_ref.get("artifact_id"),
        ev_ref.get("artifactId"),
        raw.get("artifact_id"),
        raw.get("artifactId"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _extract_declared_sha256(raw: Mapping[str, Any], ev_ref: Mapping[str, Any]) -> str | None:
    for candidate in (
        ev_ref.get("content_sha256"),
        ev_ref.get("contentSha256"),
        ev_ref.get("sourceDigest"),
        raw.get("sourceDigest"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _normalize_ev_ref_dict(raw_ev: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize camelCase/snake_case keys into EvidenceRef field names."""
    out = dict(raw_ev)
    aliases = {
        "evidenceId": "evidence_id",
        "sourceId": "source_id",
        "fetchedAt": "fetched_at",
        "observedAt": "observed_at",
        "sourcePublishedAt": "source_published_at",
        "validUntil": "valid_until",
        "artifactId": "artifact_id",
        "sourceUrlSanitized": "source_url_sanitized",
        "contentSha256": "content_sha256",
        "sourceDigest": "content_sha256",
    }
    for camel, snake in aliases.items():
        if camel in out:
            val = out.pop(camel)
            out.setdefault(snake, val)
    return out


_BUYBACK_CUE_RE = re.compile(r"(?i)(?:買取|買い取り|査定|下取り|buyback|trade[\s-]*in|payout|sell\s*(?:to\s*us|back))")
_SHIPPING_ONLY_RE = re.compile(r"(?i)(?:送料|postage|shipping\s*(?:fee|cost)?)")
_OUT_OF_STOCK_RE = re.compile(r"(?i)(?:在庫切れ|売り切れ|品切れ|入荷待ち|out\s*of\s*stock|sold\s*out|unavailable)")
_IN_STOCK_RE = re.compile(r"(?i)(?:在庫あり|在庫有り|在庫僅少|即納|販売中|in\s*stock|instock|available)")
_USED_CONDITION_RE = re.compile(
    r"(?i)(?:中古|訳あり|ジャンク|再生品|pre-?owned|second[\s-]*hand|used|refurbished|junk)"
)
_CONDITION_CUE_RE = re.compile(
    r"(?i)(?:新品|未使用|未開封|中古|美品|状態|コンディション|ランク|買取上限|condition|mint|new|used|refurbished|grade|査定)"
)


def _verify_wex_record_claims(
    scoped: dict[str, Any],
    ev_dict: Mapping[str, Any],
    stored: Any,
    located_text: str,
) -> bool:
    """Independently verify SourceRecord scalar values, role, stock, condition, and source_id against original bytes."""
    from aiagent_web_extraction.extractor import (
        _CURRENCY_DECIMALS,
        _parse_money_text,
        decode_html_bytes,
        parse_html_tree,
    )

    decoded_html, _, _ = decode_html_bytes(
        stored.artifact.content_bytes,
        content_type=stored.artifact.content_type,
        declared_encoding=stored.artifact.encoding,
    )
    tree = parse_html_tree(decoded_html, content_type=stored.artifact.content_type)
    title_nodes = tree.xpath("//head/title | //title | //h1 | //h2 | //h3")
    heading_text = " ".join("".join(n.itertext()) for n in title_nodes)
    full_page_text = " ".join(tree.itertext())

    # 1. source_id consistency with evidence_ref & artifact origin/url
    rec_sid = str(scoped.get("source_id") or "").strip()
    ev_sid = str(ev_dict.get("source_id") or "").strip()
    if not rec_sid or (ev_sid and ev_sid != rec_sid):
        return False
    sid_tokens = [
        tok
        for tok in re.findall(r"[a-z0-9]+", rec_sid.lower())
        if tok not in {"com", "jp", "net", "org", "test", "www", "http", "https"}
    ]
    url_tokens = set(re.findall(r"[a-z0-9]+", stored.artifact.base_url.lower()))
    if sid_tokens and not all(tok in url_tokens for tok in sid_tokens):
        return False

    # 2. Price, currency, and decimal exponent binding against exact locator text
    raw_minor = scoped.get("price_minor")
    raw_curr = scoped.get("currency")
    raw_exp = scoped.get("price_exponent")
    if raw_minor is not None or raw_curr is not None:
        if raw_minor is None or raw_curr is None or isinstance(raw_minor, (bool, float)):
            return False
        dec_str, parsed_cur, _cond, _reason = _parse_money_text(located_text)
        if dec_str is None or parsed_cur is None:
            return False
        expected_cur = str(raw_curr).strip().upper()
        if parsed_cur.upper() != expected_cur:
            return False
        exp = _CURRENCY_DECIMALS.get(expected_cur, currency_exponent(expected_cur))
        if raw_exp is not None and int(raw_exp) != exp:
            return False
        try:
            parsed_minor = int(Decimal(dec_str) * (Decimal(10) ** exp))
        except Exception:
            return False
        if int(raw_minor) != parsed_minor:
            return False

    # 3. Price role binding (prevent retail listing relabeled as buyback_quote/net_payout or shipping relabeled as offer)
    role = str(scoped.get("price_role") or "retail_reference")
    if role in ("buyback_quote", "net_payout"):
        if not _BUYBACK_CUE_RE.search(f"{located_text} {heading_text} {full_page_text}"):
            return False
    elif role == "purchase_offer" and _SHIPPING_ONLY_RE.search(located_text):
        return False

    # 4. Stock availability binding
    if scoped.get("stock_available") is True:
        if _OUT_OF_STOCK_RE.search(located_text) or _OUT_OF_STOCK_RE.search(full_page_text):
            return False
        if not _IN_STOCK_RE.search(full_page_text):
            return False

    # 5. Condition / grading verification binding
    claimed_cond = str(scoped.get("condition") or "UNKNOWN").strip().upper()
    if claimed_cond == "NEW" and _USED_CONDITION_RE.search(full_page_text):
        return False
    return not (scoped.get("condition_verified") is True and not _CONDITION_CUE_RE.search(full_page_text))


class CanonicalEvidenceResolver:
    """Resolves and verifies WEX / MMI artifact evidence for incoming Intelligence SourceRecords."""

    def __init__(
        self,
        *,
        db: Any = None,
        wex_store: Any = None,
        mmi_store: Any = None,
        profile: str | None = None,
    ) -> None:
        self._db = db
        self._wex_store = wex_store
        self._mmi_store = mmi_store
        self._profile = profile

    def _effective_wex_store(self) -> Any:
        if self._wex_store is not None:
            return self._wex_store
        if self._db is not None:
            from aiagent_web_extraction.service import PostgresWebArtifactStore, load_web_artifact_key_ring

            return PostgresWebArtifactStore(
                self._db,
                key_ring=load_web_artifact_key_ring(profile=self._profile),
            )
        return None

    def _resolve_mmi_artifact(
        self,
        principal: Principal,
        artifact_id: str,
        *,
        declared_sha: str | None,
        locator: Mapping[str, Any] | None,
        eval_now: datetime,
    ) -> dict[str, Any] | None:
        art_row: dict[str, Any] | None = None
        job_outcome: dict[str, Any] | None = None

        if self._mmi_store is not None:
            from aiagent_multimodal.store import Principal as MmiPrincipal

            mmi_p = MmiPrincipal(
                tenant_id=principal.tenant_id,
                owner_user_id=principal.owner_user_id,
                workspace_id=principal.workspace_id,
            )
            art = self._mmi_store.get_artifact(mmi_p, artifact_id)
            if art is None:
                return None
            art_row = {
                "id": art.id,
                "owner_user_id": art.owner_user_id,
                "workspace_id": art.workspace_id,
                "content_sha256": art.content_sha256,
                "quarantine_state": art.quarantine_state,
                "expires_at": art.expires_at,
                "revoked_at": art.revoked_at,
                "created_at": art.created_at,
            }
            job = self._mmi_store.latest_job(mmi_p, artifact_id)
            if job is not None and job.status == "succeeded" and isinstance(job.outcome, dict):
                job_outcome = job.outcome
        elif self._db is not None and _is_valid_uuid(artifact_id):
            with self._db.tx(tenant=principal.tenant_id) as c:
                row = c.execute(
                    "SELECT id, owner_user_id, workspace_id, content_sha256, quarantine_state,"
                    " expires_at, revoked_at, created_at"
                    " FROM agent.mmi_artifacts"
                    " WHERE tenant_id=%s AND id=%s AND owner_user_id=%s AND workspace_id=%s",
                    (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
                ).fetchone()
                if row is None:
                    return None
                art_row = dict(row)
                jrow = c.execute(
                    "SELECT status, outcome_json FROM agent.mmi_parse_jobs"
                    " WHERE tenant_id=%s AND artifact_id=%s AND owner_user_id=%s AND workspace_id=%s"
                    " AND status='succeeded' ORDER BY created_at DESC LIMIT 1",
                    (principal.tenant_id, artifact_id, principal.owner_user_id, principal.workspace_id),
                ).fetchone()
                if jrow is not None and isinstance(jrow.get("outcome_json"), dict):
                    job_outcome = jrow["outcome_json"]
        else:
            return None

        assert art_row is not None
        if (
            str(art_row["owner_user_id"]) != principal.owner_user_id
            or str(art_row["workspace_id"]) != principal.workspace_id
        ):
            return None
        q_state = str(art_row["quarantine_state"])
        if art_row.get("revoked_at") is not None or q_state == "revoked":
            raise IntelligenceError("EVIDENCE_REVOKED", "referenced MMI artifact is revoked", http_status=410)
        if q_state != "admitted":
            raise IntelligenceError("EVIDENCE_QUARANTINED", "referenced MMI artifact is not admitted", http_status=409)
        exp_dt = ensure_utc(art_row["expires_at"], field_name="expires_at")
        if exp_dt is not None and exp_dt <= eval_now:
            raise IntelligenceError("EVIDENCE_EXPIRED", "referenced MMI artifact is expired", http_status=410)

        sha = str(art_row["content_sha256"]).strip()
        if declared_sha is not None and declared_sha != sha:
            raise IntelligenceError("EVIDENCE_DIGEST_MISMATCH", "MMI artifact SHA-256 mismatch", http_status=422)

        if locator is not None:
            loc_sha = locator.get("sourceSha256") or locator.get("sourceDigest")
            if loc_sha is not None and str(loc_sha) != sha:
                raise IntelligenceError("EVIDENCE_DIGEST_MISMATCH", "MMI locator digest mismatch", http_status=422)
            loc_aid = locator.get("artifactId") or locator.get("artifact_id")
            if loc_aid is not None and str(loc_aid) != artifact_id:
                raise IntelligenceError("EVIDENCE_LOCATOR_MISMATCH", "MMI locator artifactId mismatch", http_status=422)
            if job_outcome is not None and locator.get("excerpt"):
                excerpt = str(locator["excerpt"])
                candidates = job_outcome.get("candidates") or []
                matched_excerpt = any(
                    isinstance(cand, Mapping) and excerpt in str(cand.get("rawText") or cand.get("value") or "")
                    for cand in candidates
                )
                if candidates and not matched_excerpt:
                    raise IntelligenceError(
                        "EVIDENCE_LOCATOR_MISMATCH",
                        "MMI locator excerpt not found in parse outcome",
                        http_status=422,
                    )

        created_dt = ensure_utc(art_row["created_at"], field_name="created_at") or eval_now
        return {
            "artifact_id": str(art_row["id"]),
            "content_sha256": sha,
            "fetched_at": created_dt,
            "verified_acquisition": False,  # MMI uploads are USER_PROVIDED, never SERVER_FETCH/SERVER_BROWSER
        }

    def resolve_record(
        self,
        principal: Principal,
        raw: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> SourceRecord:
        if not isinstance(raw, Mapping):
            raise IntelligenceError("INVALID_SOURCE_RECORD", "record must be an object", http_status=422)
        for field_name, expected in (
            ("tenant_id", principal.tenant_id),
            ("owner_user_id", principal.owner_user_id),
            ("workspace_id", principal.workspace_id),
        ):
            if field_name in raw and str(raw[field_name]) != expected:
                raise IntelligenceError("CROSS_OWNER_DENIED", "record scope mismatch", http_status=404)

        eval_now = ensure_utc(now, field_name="now") or datetime.now(UTC)
        raw_ev_in = raw.get("evidence_ref") if isinstance(raw.get("evidence_ref"), Mapping) else raw.get("evidenceRef")
        ev_dict = _normalize_ev_ref_dict(raw_ev_in) if isinstance(raw_ev_in, Mapping) else {}
        artifact_id = _extract_artifact_id(raw, ev_dict)

        scoped = dict(raw)
        scoped.pop("artifact_id", None)
        scoped.pop("artifactId", None)
        scoped.pop("evidenceRef", None)
        scoped["tenant_id"] = principal.tenant_id
        scoped["owner_user_id"] = principal.owner_user_id
        scoped["workspace_id"] = principal.workspace_id

        if artifact_id is None:
            # User-supplied strings can NEVER self-assert VERIFIED_ACQUISITION.
            scoped["provenance"] = "USER_PROVIDED"
            if ev_dict:
                scoped["evidence_ref"] = ev_dict
            try:
                return SourceRecord.model_validate(scoped)
            except IntelligenceError:
                raise
            except Exception as exc:
                raise IntelligenceError("INVALID_SOURCE_RECORD", str(exc), http_status=422) from exc

        declared_sha = _extract_declared_sha256(raw, ev_dict)
        locator_raw = ev_dict.get("locator")
        locator = locator_raw if isinstance(locator_raw, Mapping) else None

        wex = self._effective_wex_store()
        if wex is not None:
            from aiagent_web_extraction.adapters import resolve_locator_against_bytes
            from aiagent_web_extraction.contracts import WebExtractionError
            from aiagent_web_extraction.service import OwnerPrincipal

            owner = OwnerPrincipal(principal.tenant_id, principal.owner_user_id, principal.workspace_id)
            stored = None
            try:
                stored = wex.get(owner, artifact_id, allow_expired=True, allow_revoked=True)
            except WebExtractionError as exc:
                if exc.code != "NOT_FOUND":
                    raise IntelligenceError(exc.code, exc.detail, http_status=exc.http_status) from exc

            if stored is not None:
                if stored.revoked_at is not None:
                    raise IntelligenceError("EVIDENCE_REVOKED", "referenced WEX artifact is revoked", http_status=410)
                if stored.expires_at is not None:
                    exp_dt = ensure_utc(stored.expires_at, field_name="expires_at")
                    if exp_dt is not None and exp_dt <= eval_now:
                        raise IntelligenceError(
                            "EVIDENCE_EXPIRED", "referenced WEX artifact is expired", http_status=410
                        )
                actual_sha = sha256(stored.artifact.content_bytes).hexdigest()
                if actual_sha != stored.artifact.source_digest:
                    raise IntelligenceError(
                        "EVIDENCE_DIGEST_MISMATCH",
                        "stored artifact bytes failed integrity verification",
                        http_status=422,
                    )
                if declared_sha is not None and declared_sha != stored.artifact.source_digest:
                    raise IntelligenceError(
                        "EVIDENCE_DIGEST_MISMATCH",
                        "evidenceRef content_sha256 does not match immutable artifact",
                        http_status=422,
                    )

                verified_acq = stored.artifact.provenance_kind in ("SERVER_FETCH", "SERVER_BROWSER")
                verified_loc = False
                located_text = ""
                if locator is not None:
                    try:
                        verified_loc, located_text = resolve_locator_against_bytes(stored.artifact, locator)
                    except WebExtractionError as exc:
                        raise IntelligenceError("EVIDENCE_DIGEST_MISMATCH", exc.detail, http_status=422) from exc
                    if not verified_loc:
                        raise IntelligenceError(
                            "EVIDENCE_LOCATOR_MISMATCH",
                            "evidence locator failed verification against original bytes",
                            http_status=422,
                        )

                values_verified = verified_loc and _verify_wex_record_claims(scoped, ev_dict, stored, located_text)
                provenance: RecordProvenance = (
                    "VERIFIED_ACQUISITION" if (verified_acq and verified_loc and values_verified) else "USER_PROVIDED"
                )
                origin_host = (urlsplit(stored.artifact.base_url).netloc or "").lower()
                if origin_host and not scoped.get("upstream_origin_id"):
                    scoped["upstream_origin_id"] = origin_host
                ev_dict["artifact_id"] = stored.artifact_id
                ev_dict["content_sha256"] = stored.artifact.source_digest
                ev_dict["fetched_at"] = stored.artifact.fetched_at
                ev_dict["source_url_sanitized"] = stored.artifact.base_url
                ev_dict.setdefault("evidence_id", f"ev:{stored.artifact_id[:16]}")
                ev_dict["source_id"] = str(scoped.get("source_id") or ev_dict.get("source_id") or "web_extraction")
                scoped["fetched_at"] = stored.artifact.fetched_at
                scoped["evidence_ref"] = ev_dict
                scoped["provenance"] = provenance
                try:
                    return SourceRecord.model_validate(scoped)
                except IntelligenceError:
                    raise
                except Exception as exc:
                    raise IntelligenceError("INVALID_SOURCE_RECORD", str(exc), http_status=422) from exc

        mmi_meta = self._resolve_mmi_artifact(
            principal,
            artifact_id,
            declared_sha=declared_sha,
            locator=locator,
            eval_now=eval_now,
        )
        if mmi_meta is not None:
            ev_dict["artifact_id"] = mmi_meta["artifact_id"]
            ev_dict["content_sha256"] = mmi_meta["content_sha256"]
            ev_dict.setdefault("fetched_at", mmi_meta["fetched_at"])
            ev_dict.setdefault("evidence_id", f"ev:{mmi_meta['artifact_id'][:16]}")
            ev_dict.setdefault("source_id", str(scoped.get("source_id") or "multimodal"))
            scoped.setdefault("fetched_at", mmi_meta["fetched_at"])
            scoped["evidence_ref"] = ev_dict
            scoped["provenance"] = "USER_PROVIDED"
            try:
                return SourceRecord.model_validate(scoped)
            except IntelligenceError:
                raise
            except Exception as exc:
                raise IntelligenceError("INVALID_SOURCE_RECORD", str(exc), http_status=422) from exc

        raise IntelligenceError("EVIDENCE_NOT_FOUND", "referenced artifact not found", http_status=404)

    def resolve_records(
        self,
        principal: Principal,
        raw_list: Sequence[Mapping[str, Any]],
        *,
        now: datetime | None = None,
    ) -> list[SourceRecord]:
        return [self.resolve_record(principal, raw, now=now) for raw in raw_list]
