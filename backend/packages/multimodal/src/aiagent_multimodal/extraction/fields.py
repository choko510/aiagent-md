"""Deterministic field candidates from typed document text (15-01 §12).

A candidate always carries its source locator and remains `unverified` until
the independent verifier re-reads the source. The extractor never fills an
unreadable amount with a guess, never evaluates a spreadsheet formula and never
converts a cached formula error to zero.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Final

from ..contracts import MmiCandidate, MmiSourceLocator
from ..errors import MmiError
from ..limits import MmiLimits
from ..parsers.base import Document
from .normalization import NORMALIZER_VERSION, MoneyParse, parse_money, tax_condition

_KNOWN_FIELDS: Final[frozenset[str]] = frozenset(
    {"amount", "currency", "tax", "effective_price", "date", "quantity", "unit"}
)
_ALIASES: Final[dict[str, str]] = {"price": "amount", "total": "amount", "effectiveprice": "effective_price"}
_DATE = re.compile(r"(?P<y>20\d{2})\s*[-/年]\s*(?P<m>\d{1,2})\s*[-/月]\s*(?P<d>\d{1,2})\s*日?(?!\d)")
_QUANTITY = re.compile(
    r"(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?P<unit>個|点|枚|箱|袋|本|kg|g|ml|L|パック)"
)
_AMOUNT = re.compile(r"[+\-−△]?\s*[¥￥$€£]?\s*(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,3})?\s*(?:円|ドル|ユーロ)?")
_MAX_CANDIDATES = 250
_MAX_SOURCES = 5_000


@dataclass(frozen=True, slots=True)
class TextSource:
    text: str
    locator: MmiSourceLocator
    method: str
    confidence: float | None = None
    hidden: bool = False
    value_state: str = "observed"
    formula: str | None = None
    cached_error: str | None = None
    flags: tuple[str, ...] = ()
    column_header: str = ""
    column_role: str | None = None
    row_context: str = ""


@dataclass(frozen=True, slots=True)
class Extraction:
    candidates: tuple[MmiCandidate, ...]
    warnings: tuple[str, ...]
    missing_fields: tuple[str, ...]


def extract_candidates(
    document: Document,
    requested_fields: Iterable[str] = (),
    *,
    locale: str | None = None,
    limits: MmiLimits | None = None,
    deadline_monotonic: float | None = None,
) -> Extraction:
    fields = [_canonical(name) for name in requested_fields] or ["amount"]
    sources, truncated = _sources(document)
    warnings: list[str] = []
    if truncated:
        warnings.append("EXTRACTION_TRUNCATED")
    out: list[MmiCandidate] = []
    seen: set[str] = set()

    for source in sources:
        if deadline_monotonic is not None and time.monotonic() > deadline_monotonic:
            raise MmiError("PARSE_TIMEOUT", "extraction deadline exceeded", retryable=True)
        tax = tax_condition(source.text)
        money_parses = _money_matches(source, locale)
        if "amount" in fields:
            for raw, parsed, role in money_parses:
                candidate = _money_candidate(document, source, raw, parsed, tax, role=role, fields=("amount",))
                _add(out, seen, candidate, "amount")
            if not source.text and (source.cached_error or source.formula or source.value_state == "unknown"):
                reason = "FORMULA_CACHED_ERROR" if source.cached_error else "UNKNOWN_FORMULA_VALUE"
                _add(
                    out,
                    seen,
                    _unknown(document, source, "amount", reason, conditions=_conditions(source, ())),
                    "amount",
                )
        if "currency" in fields and money_parses:
            _raw, parsed, _role = money_parses[0]
            if parsed.currency is None:
                _add(out, seen, _unknown(document, source, "currency", parsed.reason or "UNKNOWN_CURRENCY"), "currency")
            else:
                _add(
                    out,
                    seen,
                    _text_candidate(
                        document,
                        source,
                        "currency",
                        parsed.currency,
                        {"schema": "mmi.currency/1", "code": parsed.currency},
                    ),
                    "currency",
                )
        if "tax" in fields:
            conditions = (f"tax:{tax}",)
            if tax == "unknown":
                _add(
                    out,
                    seen,
                    _unknown(document, source, "tax", "UNKNOWN_TAX_TREATMENT", conditions=conditions),
                    "tax",
                )
            else:
                _add(
                    out,
                    seen,
                    _text_candidate(
                        document,
                        source,
                        "tax",
                        tax,
                        {"schema": "mmi.tax/1", "value": tax},
                        conditions=conditions,
                    ),
                    "tax",
                )
        if "amount" in fields or "effective_price" in fields:
            for _raw, parsed, _role in money_parses:
                if "effective_price" in fields:
                    _add(
                        out,
                        seen,
                        _effective_price(document, source, parsed, tax),
                        "effective_price",
                    )
    if "date" in fields:
        for source in sources:
            for date_match in _DATE.finditer(source.text):
                try:
                    value = date(
                        int(date_match.group("y")), int(date_match.group("m")), int(date_match.group("d"))
                    ).isoformat()
                except ValueError:
                    _add(out, seen, _unknown(document, source, "date", "INVALID_DATE"), "date")
                    continue
                _add(
                    out,
                    seen,
                    _text_candidate(
                        document,
                        source,
                        "date",
                        date_match.group(0),
                        {"schema": "mmi.date/1", "value": value},
                    ),
                    "date",
                )
    if "quantity" in fields or "unit" in fields:
        for source in sources:
            for quantity_match in _QUANTITY.finditer(source.text):
                if "quantity" in fields:
                    _add(
                        out,
                        seen,
                        _text_candidate(
                            document,
                            source,
                            "quantity",
                            quantity_match.group("num"),
                            {
                                "schema": "mmi.quantity/1",
                                "value": quantity_match.group("num").replace(",", ""),
                            },
                        ),
                        "quantity",
                    )
                if "unit" in fields:
                    _add(
                        out,
                        seen,
                        _text_candidate(
                            document,
                            source,
                            "unit",
                            quantity_match.group("unit"),
                            {"schema": "mmi.unit/1", "value": quantity_match.group("unit")},
                        ),
                        "unit",
                    )
    generic = [f for f in fields if f not in _KNOWN_FIELDS]
    for field in generic:
        _generic_field(document, sources, field, out, seen)

    missing = tuple(field for field in dict.fromkeys(fields) if not any(c.field_key == field for c in out))
    if len(out) > _MAX_CANDIDATES:
        out = out[:_MAX_CANDIDATES]
        warnings.append("CANDIDATE_LIMIT_REACHED")
    return Extraction(tuple(out), tuple(dict.fromkeys(warnings)), missing)


def _sources(document: Document) -> tuple[list[TextSource], bool]:
    out: list[TextSource] = []
    truncated = False
    for block in document.blocks():
        if block.text:
            hidden = bool(block.locator.hidden_state and block.locator.hidden_state != "visible")
            out.append(
                TextSource(
                    text=block.text,
                    locator=block.locator,
                    method=block.extraction_method,
                    confidence=block.recognition_confidence_raw,
                    hidden=hidden,
                    value_state="unknown" if hidden else "observed",
                    flags=block.flags,
                )
            )
    for table in document.tables():
        headers = [h.strip() if h else "" for h in table.headers]
        by_row: dict[int, list[str]] = {}
        for cell in table.cells:
            if cell.text:
                hidden = cell.hidden or (cell.locator.hidden_state not in {None, "visible"})
                if not hidden:
                    by_row.setdefault(cell.row, []).append(cell.text)
        for cell in table.cells:
            header = headers[cell.column - 1] if 0 < cell.column <= len(headers) else ""
            row_context = " ".join(by_row.get(cell.row) or [])
            if cell.text or cell.formula or cell.cached_error or cell.value_state != "observed":
                hidden = cell.hidden or (cell.locator.hidden_state not in {None, "visible"})
                out.append(
                    TextSource(
                        text=cell.text or "",
                        locator=cell.locator,
                        method=_cell_method(document.format),
                        hidden=hidden,
                        value_state="unknown" if hidden else cell.value_state,
                        formula=cell.formula,
                        cached_error=cell.cached_error,
                        flags=cell.flags,
                        column_header=header,
                        column_role=_header_role(header),
                        row_context=row_context,
                    )
                )
            if len(out) >= _MAX_SOURCES:
                truncated = True
                break
        if truncated:
            break
    if len(out) > _MAX_SOURCES:
        return out[:_MAX_SOURCES], True
    return out, truncated


def _cell_method(fmt: str) -> str:
    return {"csv": "csv", "tsv": "csv", "xlsx": "xlsx", "docx": "ooxml", "pptx": "ooxml", "pdf": "native"}.get(
        fmt, "native"
    )


_NON_PRICE_ROLES: Final = frozenset({"unit_price", "shipping", "tax", "discount", "fee", "points", "total", "subtotal"})
_ROLE_LABELS: Final = tuple(
    (re.compile(pattern, re.IGNORECASE), role)
    for pattern, role in (
        (r"(?:unit\s*price|単価|定価)", "unit_price"),
        (r"(?:小計金額|subtotal|小計)", "subtotal"),
        (r"(?:shipping|handling|送料|配送料)", "shipping"),
        (r"(?:discount|割引|値引)", "discount"),
        (r"(?:fee|手数料)", "fee"),
        (r"(?:tax|消費税|税)", "tax"),
        (r"(?:points?|ポイント)", "points"),
        (r"(?:合計金額|支払金額|総額|total|合計)", "total"),
        (r"(?:販売価格|税込価格|税抜価格|通常価格|セール価格|price|価格)", "price"),
        (r"(?:amount|cost|金額|料金)", "amount"),
    )
)


def _header_role(header: str) -> str | None:
    value = " ".join(header.strip().casefold().split())
    if not value:
        return None
    # Header labels commonly carry units/parentheses ("送料（円）", "Price (JPY)"). Prefer the
    # most specific token so "合計金額" is total and "税込価格" is price, not the substring roles.
    found: tuple[tuple[int, int], str] | None = None
    for pattern, role in _ROLE_LABELS:
        match = pattern.search(value)
        if match is None:
            continue
        key = (-len(match.group(0)), match.start())
        if found is None or key < found[0]:
            found = (key, role)
    return found[1] if found is not None else None


def _label_role(prefix: str) -> str | None:
    # The label nearest the number owns it ("価格 100円 送料 500円"). For a compound label at
    # the same end position ("合計金額"), prefer the longer, more specific token.
    role: str | None = None
    best: tuple[int, int] | None = None
    for pattern, candidate in _ROLE_LABELS:
        for match in pattern.finditer(prefix):
            key = (match.end(), len(match.group(0)))
            if best is None or key > best:
                role = candidate
                best = key
    return role


def _money_matches(source: TextSource, locale: str | None) -> list[tuple[str, MoneyParse, str]]:
    text = source.text
    near_text = f"{text} {source.row_context}"
    has_explicit_currency = bool(re.search(r"[¥￥$€£]|円|ドル|ユーロ", text))
    header_role = source.column_role or _header_role(source.column_header)
    if header_role in _NON_PRICE_ROLES:
        # A shipping/tax/total column is not the item price, even when its cell has a currency.
        return []
    has_label = _label_role(text) is not None
    if not (has_explicit_currency or header_role or has_label):
        # A bare integer in a serial/quantity/date column is not a price. The caller may
        # still request a generic field, but amount extraction must not guess.
        return []
    out: list[tuple[str, MoneyParse, str]] = []
    for match in _AMOUNT.finditer(text):
        matched = match.group(0)
        raw = matched.strip()
        if not raw or not any(ch.isdigit() for ch in raw):
            continue
        start = match.start() + len(matched) - len(matched.lstrip())
        end = start + len(raw)
        before = text[start - 1] if start else ""
        after = text[end] if end < len(text) else ""
        if before.isalnum() or (before and before in "_,."):
            continue
        if after.isalnum() or (after and after in "_%,./"):
            continue
        # The closest preceding column/label role owns this number. `価格: 100円、送料: 500円`
        # must not report 500 as the price, with or without a colon.
        role = header_role or _label_role(text[:start]) or "unclassified"
        if role in _NON_PRICE_ROLES:
            continue
        out.append((raw, parse_money(raw, locale=locale, near_text=near_text), role))
    return out


def _money_candidate(
    document: Document,
    source: TextSource,
    raw: str,
    parsed: MoneyParse,
    tax: str,
    *,
    role: str,
    fields: tuple[str, ...],
) -> MmiCandidate:
    conditions = [f"tax:{tax}", f"role:{role}"]
    if source.hidden:
        conditions.append("hidden_source")
    if source.method == "ocr" and source.confidence is not None and source.confidence < 70:
        conditions.append("low_ocr_confidence")
    conditions = list(_conditions(source, tuple(conditions)))
    if parsed.reason is not None:
        return _unknown(document, source, "amount", parsed.reason, raw=raw, conditions=tuple(conditions))
    normalized = {
        "schema": "mmi.money/1",
        "amount": parsed.amount,
        "currency": parsed.currency,
        "tax": tax,
    }
    return _build(
        document,
        source,
        "amount",
        raw,
        "estimated" if source.method == "ocr" and (source.confidence or 0) < 70 else "observed",
        normalized,
        tuple(conditions),
        None,
    )


def _effective_price(document: Document, source: TextSource, parsed: MoneyParse, tax: str) -> MmiCandidate:
    conditions = [f"tax:{tax}"]
    if parsed.reason is not None or parsed.amount is None:
        return _unknown(
            document, source, "effective_price", parsed.reason or "AMOUNT_UNKNOWN", conditions=tuple(conditions)
        )
    if tax == "unknown":
        return _unknown(document, source, "effective_price", "UNKNOWN_TAX_TREATMENT", conditions=tuple(conditions))
    if tax == "excluded":
        return _unknown(document, source, "effective_price", "TAX_RATE_UNKNOWN", conditions=tuple(conditions))
    return _build(
        document,
        source,
        "effective_price",
        parsed.raw,
        "derived",
        {"schema": "mmi.money/1", "amount": parsed.amount, "currency": parsed.currency, "tax": "included"},
        tuple(conditions),
        None,
    )


def _generic_field(
    document: Document, sources: list[TextSource], field: str, out: list[MmiCandidate], seen: set[str]
) -> None:
    pattern = re.compile(rf"{re.escape(field)}\s*[:：]\s*(?P<value>[^\n\r]{{1,200}})", re.IGNORECASE)
    for source in sources:
        match = pattern.search(source.text)
        if not match:
            continue
        value = match.group("value").strip()
        if not value:
            _add(out, seen, _unknown(document, source, field, "EMPTY_VALUE"), field)
        else:
            _add(
                out,
                seen,
                _text_candidate(document, source, field, value, {"schema": "mmi.text/1", "value": value}),
                field,
            )
    for table in document.tables():
        headers = [h.strip().casefold() if h else "" for h in table.headers]
        if field.casefold() not in headers:
            continue
        column = headers.index(field.casefold()) + 1
        for cell in table.cells:
            if cell.column != column or cell.row == 1:
                continue
            source = TextSource(
                text=cell.text or "",
                locator=cell.locator,
                method=_cell_method(document.format),
                hidden=cell.hidden,
                value_state=cell.value_state,
                formula=cell.formula,
                cached_error=cell.cached_error,
                flags=cell.flags,
            )
            if not cell.text:
                _add(out, seen, _unknown(document, source, field, "EMPTY_VALUE"), field)
            else:
                _add(
                    out,
                    seen,
                    _text_candidate(document, source, field, cell.text, {"schema": "mmi.text/1", "value": cell.text}),
                    field,
                )


def _text_candidate(
    document: Document,
    source: TextSource,
    field: str,
    raw: str,
    normalized: Mapping[str, object],
    *,
    conditions: tuple[str, ...] = (),
) -> MmiCandidate:
    return _build(document, source, field, raw, "observed", normalized, _conditions(source, conditions), None)


def _unknown(
    document: Document,
    source: TextSource,
    field: str,
    reason: str,
    *,
    raw: str | None = None,
    conditions: tuple[str, ...] = (),
) -> MmiCandidate:
    return _build(
        document,
        source,
        field,
        raw,
        "unknown",
        None,
        _conditions(source, conditions),
        reason,
    )


def _conditions(source: TextSource, extra: tuple[str, ...]) -> tuple[str, ...]:
    out = list(extra)
    if source.hidden and "hidden_source" not in out:
        out.append("hidden_source")
    if source.formula:
        out.append("formula_not_evaluated")
    if source.cached_error:
        out.append("formula_cached_error")
    if source.value_state == "estimated":
        out.append("formula_cached_value")
    if source.method == "ocr":
        out.append("ocr_unverified")
        if source.confidence is not None and source.confidence < 70:
            out.append("low_ocr_confidence")
    return tuple(dict.fromkeys(out))


def _build(
    document: Document,
    source: TextSource,
    field: str,
    raw: str | None,
    value_state: str,
    normalized: Mapping[str, object] | None,
    conditions: tuple[str, ...],
    missing_reason: str | None,
) -> MmiCandidate:
    # A derived/observed candidate cannot be stronger than its source cell. A cached
    # formula value stays estimated; an invalid/error cell stays unknown.
    if source.value_state != "observed" and value_state in {"observed", "derived"}:
        value_state = source.value_state
    if value_state == "unknown":
        # An unknown/hidden/formula-error value must not smuggle a normalized amount that a
        # consumer could mistake for an observed fact.
        normalized = None
    return MmiCandidate(
        field_key=field,
        raw_text=raw,
        value_state=value_state,
        normalized=normalized,
        conditions=conditions,
        missing_reason=missing_reason,
        locator=source.locator,
        extraction_method=source.method,
        recognition_confidence_raw=source.confidence,
        verification="unverified",
        provenance={
            "artifactId": document.source_artifact_id,
            "sourceSha256": document.source_sha256,
            "parserRevision": document.parser_revision,
            "parserBuildDigest": document.build_digest,
            "normalizerVersion": NORMALIZER_VERSION,
            "extractionMethod": source.method,
        },
    )


def _add(out: list[MmiCandidate], seen: set[str], candidate: MmiCandidate, field: str) -> None:
    key = json.dumps(
        {
            "field": field,
            "raw": candidate.raw_text,
            "state": candidate.value_state,
            "normalized": candidate.normalized,
            "locator": candidate.locator.to_dict() if candidate.locator else None,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    if key in seen:
        return
    seen.add(key)
    out.append(candidate)


def _canonical(name: str) -> str:
    compact = name.strip().replace("_", "").replace("-", "").casefold()
    mapped = _ALIASES.get(compact)
    if mapped:
        return mapped
    for known in _KNOWN_FIELDS:
        if compact == known.replace("_", ""):
            return known
    return name.strip()
