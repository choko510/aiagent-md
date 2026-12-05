"""Wave 4 ART-05 tests: `_verify_published_at_semantics` and canonical extraction alignment.

Verifies that:
- `dateCreated`, generic `<meta name="date">`, release dates (`発売日`), `dateModified`/`更新日`,
  and `priceValidUntil`/`有効期限` are NEVER promoted to `published_at` / `source_at`.
- Explicit publish metadata (`datePublished`, `article:published_time`, `og:published_time`,
  `dc.date.issued`, explicit DOM `公開日時`) is preserved.
- Multiple agreeing publish timestamps preserve the instant; conflicting candidates yield `None`.
- Downstream AI-07 `ChangeTracker` consumes the resulting canonical `ChangeSnapshot` safely.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest
from aiagent_automation.change_intelligence import (
    ChangePolicy,
    ChangeSeriesKey,
    evaluate_change,
)
from aiagent_domain import uuid7
from aiagent_web_extraction.adapters import (
    _verify_published_at_semantics,
    to_canonical_observation_snapshot,
    to_observation_records,
)
from aiagent_web_extraction.contracts import ExtractRequest, ResponseArtifact
from aiagent_web_extraction.extractor import extract_document
from aiagent_web_extraction.service import InMemoryWebArtifactStore, OwnerPrincipal, StoredWebArtifact
from lxml import html as lxml_html


def _owner() -> OwnerPrincipal:
    return OwnerPrincipal(tenant_id=uuid7(), owner_user_id=uuid7(), workspace_id=uuid7())


def _series() -> ChangeSeriesKey:
    return ChangeSeriesKey(
        tenant_id=uuid7(),
        owner_user_id=uuid7(),
        target_id="art05-item",
        entity_mapping_ref="unmapped:0",
        locale="ja-JP",
        region="JP",
        session_profile="anonymous",
        condition="new",
        currency="JPY",
        extractor_revision="v1",
    )


def _store_server_html(
    html_text: str,
    *,
    owner: OwnerPrincipal,
    fetched_at: str = "2026-12-06T00:00:00+00:00",
) -> tuple[InMemoryWebArtifactStore, StoredWebArtifact]:
    store = InMemoryWebArtifactStore()
    art = ResponseArtifact.from_bytes(
        content_bytes=html_text.encode("utf-8"),
        base_url="https://shop.example.test/item/art05",
        status_code=200,
        content_type="text/html; charset=utf-8",
        fetched_at=fetched_at,
        source_kind="http_fetch",
        provenance_kind="SERVER_FETCH",
    )
    stored = store.put(owner, art)
    return store, stored


def _canonical_snapshot(html_text: str, *, fetched_at: str = "2026-12-06T00:00:00+00:00"):
    owner = _owner()
    store, stored = _store_server_html(html_text, owner=owner, fetched_at=fetched_at)
    res = extract_document(ExtractRequest(artifact=stored.artifact))
    snap = to_canonical_observation_snapshot(
        extract_result=res,
        owner=owner,
        watch_id=uuid7(),
        watch_definition_revision=1,
        series_key=_series(),
        store=store,
        artifact_id=stored.artifact_id,
    )
    return res, snap


@pytest.mark.parametrize(
    ("meta_attr", "meta_key", "expected"),
    [
        ("property", "article:published_time", True),
        ("property", "og:published_time", True),
        ("name", "pubdate", True),
        ("name", "datePublished", True),
        ("name", "dc.date.issued", True),
        ("name", "dcterms.issued", True),
        ("name", "date", False),
        ("name", "dateCreated", False),
        ("property", "article:modified_time", False),
        ("property", "og:updated_time", False),
        ("name", "last-modified", False),
        ("name", "expires", False),
    ],
)
def test_verify_published_at_semantics_meta_keys(meta_attr: str, meta_key: str, expected: bool) -> None:
    node = lxml_html.fromstring(
        f'<html><head><meta {meta_attr}="{meta_key}" content="2026-11-01T10:00:00Z"></head></html>'
    ).xpath("//meta")[0]
    ok = _verify_published_at_semantics(
        meta_key.lower(),
        {"kind": "meta", "selector": f"meta[{meta_attr}='{meta_key}']"},
        node,
        "2026-11-01T10:00:00Z",
    )
    assert ok is expected


@pytest.mark.parametrize(
    ("json_ld_key", "expected"),
    [
        ("datePublished", True),
        ("publishedAt", True),
        ("dateCreated", False),
        ("dateModified", False),
        ("priceValidUntil", False),
        ("releaseDate", False),
    ],
)
def test_verify_published_at_semantics_json_ld_keys(json_ld_key: str, expected: bool) -> None:
    ok = _verify_published_at_semantics(
        "published_at",
        {"kind": "json_ld", "selector": f"#/0/{json_ld_key}"},
        None,
        "2026-11-01T10:00:00Z",
    )
    assert ok is expected


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ('<time class="published-at">公開日時: 2026-11-01T10:00:00Z</time>', True),
        ('<time itemprop="datePublished">2026-11-01T10:00:00Z</time>', True),
        ('<time class="release-date">発売日: 2026-11-01</time>', False),
        ('<time class="created-at">作成日: 2026-11-01</time>', False),
        ('<time class="updated-at">最終更新: 2026-11-01</time>', False),
        ('<time class="valid-until">有効期限: 2026-12-31</time>', False),
        ('<time class="published-updated">公開日 / 更新日: 2026-11-01</time>', False),
    ],
)
def test_verify_published_at_semantics_dom_cues(snippet: str, expected: bool) -> None:
    node = lxml_html.fromstring(snippet)
    text = "".join(node.itertext())
    ok = _verify_published_at_semantics("published_at", {"kind": "css", "selector": "time"}, node, text)
    assert ok is expected


def test_counterexamples_do_not_produce_published_at_or_source_at() -> None:
    html = """<!doctype html>
    <html><head>
      <title>Counterexample Product</title>
      <meta name="date" content="2026-11-01T00:00:00Z">
      <meta name="dateCreated" content="2026-11-02T00:00:00Z">
      <meta property="article:modified_time" content="2026-11-03T00:00:00Z">
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Counterexample Product",
        "dateCreated": "2026-11-02T00:00:00Z",
        "dateModified": "2026-11-03T00:00:00Z",
        "offers": {
          "@type": "Offer",
          "price": "1980",
          "priceCurrency": "JPY",
          "availability": "https://schema.org/InStock",
          "priceValidUntil": "2026-12-31T23:59:59Z"
        }
      }
      </script>
    </head><body><h1>Counterexample Product</h1><p>発売日: 2026-11-05</p></body></html>
    """
    res, snap = _canonical_snapshot(html)
    assert all(f.role != "published_at" for f in res.fields)
    assert snap.source_at is None
    obs_records = to_observation_records(res, artifact_id=uuid7())
    assert obs_records
    assert all(r["publishedAt"] is None for r in obs_records)


def test_positive_explicit_date_published_and_agreeing_meta_preserved() -> None:
    html = """<!doctype html>
    <html><head>
      <title>Agreeing Publish Date</title>
      <meta property="article:published_time" content="2026-11-20T09:00:00+09:00">
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": "Agreeing Publish Date",
        "datePublished": "2026-11-20T00:00:00Z",
        "dateModified": "2026-11-25T00:00:00Z"
      }
      </script>
    </head><body><h1>Agreeing Publish Date</h1><p>Body text for article.</p></body></html>
    """
    res, snap = _canonical_snapshot(html)
    assert snap.source_at == datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    obs_records = to_observation_records(res, artifact_id=uuid7())
    assert obs_records and obs_records[0]["publishedAt"] is not None


def test_conflicting_published_at_candidates_resolve_to_none() -> None:
    html = """<!doctype html>
    <html><head>
      <title>Conflicting Publish Dates</title>
      <meta property="article:published_time" content="2026-11-10T00:00:00Z">
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": "Conflicting Publish Dates",
        "datePublished": "2026-11-15T00:00:00Z"
      }
      </script>
    </head><body><h1>Conflicting Publish Dates</h1><p>Conflicting metadata.</p></body></html>
    """
    res, snap = _canonical_snapshot(html)
    assert snap.source_at is None
    obs_records = to_observation_records(res, artifact_id=uuid7())
    assert obs_records
    assert all(r["publishedAt"] is None for r in obs_records)


def test_ai07_downstream_tracker_accepts_canonical_snapshot_with_art05_semantics() -> None:
    html_v1 = """<!doctype html>
    <html><head>
      <title>Widget Alpha</title>
      <meta name="date" content="2026-11-01T00:00:00Z">
      <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "Widget Alpha",
        "datePublished": "2026-11-18T12:00:00Z",
        "offers": {
          "@type": "Offer",
          "price": "5000",
          "priceCurrency": "JPY",
          "availability": "https://schema.org/InStock"
        }
      }
      </script>
    </head><body><h1>Widget Alpha</h1><p>Current price: 5000 JPY</p></body></html>
    """
    html_v2 = html_v1.replace("5000", "4200").replace("2026-11-18T12:00:00Z", "2026-11-19T12:00:00Z")
    owner = _owner()
    series = _series()
    watch_id = uuid7()
    store = InMemoryWebArtifactStore()
    art1 = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=html_v1.encode("utf-8"),
            base_url="https://shop.example.test/item/art05",
            status_code=200,
            content_type="text/html; charset=utf-8",
            fetched_at="2026-11-20T00:00:00+00:00",
            source_kind="http_fetch",
            provenance_kind="SERVER_FETCH",
        ),
    )
    art2 = store.put(
        owner,
        ResponseArtifact.from_bytes(
            content_bytes=html_v2.encode("utf-8"),
            base_url="https://shop.example.test/item/art05",
            status_code=200,
            content_type="text/html; charset=utf-8",
            fetched_at="2026-11-21T00:00:00+00:00",
            source_kind="http_fetch",
            provenance_kind="SERVER_FETCH",
        ),
    )
    res1 = extract_document(ExtractRequest(artifact=art1.artifact))
    res2 = extract_document(ExtractRequest(artifact=art2.artifact))
    snap1 = to_canonical_observation_snapshot(
        extract_result=res1,
        owner=owner,
        watch_id=watch_id,
        watch_definition_revision=1,
        series_key=series,
        store=store,
        artifact_id=art1.artifact_id,
    )
    snap2 = to_canonical_observation_snapshot(
        extract_result=res2,
        owner=owner,
        watch_id=watch_id,
        watch_definition_revision=1,
        series_key=series,
        store=store,
        artifact_id=art2.artifact_id,
    )
    assert snap1.source_at == datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    assert snap2.source_at == datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    assert snap1.raw_html_sha256 == hashlib.sha256(html_v1.encode("utf-8")).hexdigest()

    policy = ChangePolicy()
    d1 = evaluate_change(snap1, None, policy, now=datetime(2026, 11, 20, 0, 1, tzinfo=UTC), decision_id="d1")
    assert d1.outcome == "seed"
    assert d1.next_baseline is not None
    assert d1.next_baseline.source_at == datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    d2 = evaluate_change(
        snap2, d1.next_baseline, policy, now=datetime(2026, 11, 21, 0, 1, tzinfo=UTC), decision_id="d2"
    )
    assert d2.baseline_updated is True
    assert d2.next_baseline is not None
    assert d2.next_baseline.source_at == datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
    assert len(d2.changed_fields) >= 1
