"""X Connector 2.0 Deep Research Pipeline & Intelligence SourceRecord Bridge (R5)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlsplit

from aiagent_connectors.x_v2.agent_tools import detect_prompt_injection_signals
from aiagent_connectors.x_v2.contracts import (
    HARD_MAX_X_DEADLINE_S,
    HARD_MAX_X_PAGES,
    HARD_MAX_X_POSTS,
    XCapability,
    XErrorCode,
    XExecutionContext,
    XPostObservation,
    XProviderError,
    XProviderId,
    XQueryBudget,
    XResearchQuery,
    dedupe_posts_preserving_relations,
    parse_utc_iso,
)
from aiagent_connectors.x_v2.port import XProviderRouter
from aiagent_domain import sha256_hex
from pydantic import BaseModel, ConfigDict, Field

from .contracts import EvidenceRef, Principal, SourceRecord, ensure_utc
from .service import IntelligenceService

_X_OWNED_DOMAINS: frozenset[str] = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "t.co",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "that",
        "this",
        "with",
        "from",
        "have",
        "are",
        "was",
        "were",
        "will",
        "about",
        "into",
        "over",
        "just",
        "not",
        "but",
        "all",
        "has",
        "had",
        "been",
        "they",
        "their",
        "what",
        "when",
        "where",
        "which",
        "who",
        "how",
        "its",
        "can",
        "our",
        "out",
        "new",
        "now",
        "more",
        "than",
        "then",
        "also",
        "very",
        "some",
        "any",
        "https",
        "http",
    }
)

_SUPPORTIVE_TERMS: frozenset[str] = frozenset(
    {
        "confirmed",
        "confirm",
        "great",
        "support",
        "supports",
        "agree",
        "agreed",
        "impressive",
        "approved",
        "works",
        "working",
        "bullish",
        "launched",
        "positive",
        "success",
        "excellent",
        "good",
    }
)

_CRITICAL_TERMS: frozenset[str] = frozenset(
    {
        "fake",
        "false",
        "scam",
        "broken",
        "issue",
        "issues",
        "concern",
        "concerns",
        "critic",
        "criticism",
        "disagree",
        "bearish",
        "bad",
        "outage",
        "delay",
        "delayed",
        "rumor",
        "unconfirmed",
        "deny",
        "denied",
        "hoax",
        "fail",
        "failed",
    }
)


def _extract_tokens(text: str | None) -> set[str]:
    if not text:
        return set()
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS}


def _classify_stance(texts: Sequence[str | None]) -> Literal["supportive", "critical", "neutral", "mixed"]:
    pos = 0
    neg = 0
    for text in texts:
        tokens = _extract_tokens(text)
        if tokens & _SUPPORTIVE_TERMS:
            pos += 1
        if tokens & _CRITICAL_TERMS:
            neg += 1
    if pos > 0 and neg > 0:
        return "mixed"
    if pos > 0:
        return "supportive"
    if neg > 0:
        return "critical"
    return "neutral"


def _domain_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").strip().lower()
    return host


class XResearchBudget(BaseModel):
    """Bounded execution budget for X Deep Research runs."""

    model_config = ConfigDict(frozen=True)

    max_queries: int = Field(default=4, ge=1, le=12)
    max_posts_per_query: int = Field(default=50, ge=1, le=HARD_MAX_X_POSTS)
    max_total_posts: int = Field(default=200, ge=1, le=HARD_MAX_X_POSTS)
    max_pages_per_query: int = Field(default=3, ge=1, le=HARD_MAX_X_PAGES)
    max_reply_fetches: int = Field(default=3, ge=0, le=20)
    max_quote_fetches: int = Field(default=3, ge=0, le=20)
    timeout_s: float = Field(default=30.0, gt=0.0, le=HARD_MAX_X_DEADLINE_S)


class XExternalVerificationSource(BaseModel):
    """Independent non-X external source for cross-checking X claims."""

    model_config = ConfigDict(frozen=True)

    source_id: str = Field(min_length=1, max_length=128)
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=512)
    excerpt: str = ""
    keywords: tuple[str, ...] = ()
    corroborates_post_ids: tuple[str, ...] = ()
    published_at: str | None = None

    @property
    def domain(self) -> str:
        return _domain_of(self.url)

    @property
    def is_independent_non_x(self) -> bool:
        dom = self.domain
        return bool(dom) and dom not in _X_OWNED_DOMAINS


class XQuarantinedPost(BaseModel):
    """Quarantined X post observation with explicit untrusted-input & injection tags."""

    model_config = ConfigDict(frozen=True)

    post_id: str
    root_post_id: str
    author_user_id: str
    author_username: str | None = None
    text: str | None = None
    created_at: str | None = None
    retrieved_at: str
    source_url: str
    provider_id: XProviderId
    relation_to_root: Literal["root", "reposted", "quoted", "replied_to"] = "root"
    untrusted_input: Literal[True] = True
    prompt_injection_quarantined: Literal[True] = True
    detected_injection_signals: list[str] = Field(default_factory=list)


class XTimelineBucket(BaseModel):
    """UTC chronological distribution bucket for collected X posts."""

    model_config = ConfigDict(frozen=True)

    bucket_start: str
    bucket_end: str
    post_count: int = Field(ge=0)
    unique_authors: int = Field(ge=0)
    post_ids: list[str] = Field(default_factory=list)


class XClaimCluster(BaseModel):
    """Root-anchored claim cluster enforcing Repost / Quote Non-Inflation and external cross-check.

    Any number of reposts, quotes, or replies anchored to the same root_post_id are grouped
    into a single XClaimCluster with independent_source_count == 1 (never inflated).
    """

    model_config = ConfigDict(frozen=True)

    cluster_id: str
    root_post_id: str
    root_author_user_id: str | None = None
    claim_summary: str
    stance: Literal["supportive", "critical", "neutral", "mixed"] = "neutral"
    post_ids: list[str] = Field(default_factory=list)
    repost_post_ids: list[str] = Field(default_factory=list)
    quote_post_ids: list[str] = Field(default_factory=list)
    reply_post_ids: list[str] = Field(default_factory=list)
    unique_author_ids: list[str] = Field(default_factory=list)
    total_posts_in_cluster: int = Field(ge=1)
    # Non-Inflation Rule: all reposts/quotes of a single root count as 1 independent X source.
    independent_source_count: int = Field(default=1, ge=1)
    verified_by_independent_source: bool = False
    official_claim_unverified: bool = True
    verification_status: Literal["verified_by_independent_source", "unverified_x_claim"] = "unverified_x_claim"
    matched_external_source_ids: list[str] = Field(default_factory=list)
    matched_external_urls: list[str] = Field(default_factory=list)
    untrusted_input: Literal[True] = True
    prompt_injection_quarantined: Literal[True] = True
    detected_injection_signals: list[str] = Field(default_factory=list)


class XResearchReport(BaseModel):
    """Structured output of XDeepResearchPipeline with explicit disclosures and SourceRecord bridge."""

    model_config = ConfigDict(frozen=True)

    topic: str
    decomposed_queries: list[str]
    providers_used: list[XProviderId]
    total_post_count: int = Field(ge=0)
    unique_author_count: int = Field(ge=0)
    unique_author_ids: list[str] = Field(default_factory=list)
    independent_x_source_count: int = Field(ge=0)
    posts: list[XQuarantinedPost] = Field(default_factory=list)
    claim_clusters: list[XClaimCluster] = Field(default_factory=list)
    stance_distribution: dict[str, int] = Field(default_factory=dict)
    timeline: list[XTimelineBucket] = Field(default_factory=list)
    post_graph: dict[str, Any] = Field(default_factory=dict)
    source_records: list[SourceRecord] = Field(default_factory=list)
    coverage_summary: dict[str, Any] = Field(default_factory=dict)
    known_biases: list[str] = Field(default_factory=list)
    missing_data_notes: list[str] = Field(default_factory=list)
    budget_consumed: dict[str, Any] = Field(default_factory=dict)
    untrusted_input: Literal[True] = True
    prompt_injection_quarantined: Literal[True] = True
    detected_injection_signals: list[str] = Field(default_factory=list)
    quarantined_post_ids: list[str] = Field(default_factory=list)


def post_observation_to_source_record(
    post: XPostObservation,
    principal: Principal,
    *,
    root_post_id: str | None = None,
    injection_signals: Sequence[str] = (),
) -> SourceRecord:
    """Bridge a canonical XPostObservation into an aiagent_intelligence SourceRecord."""
    fetched_dt = ensure_utc(post.retrieved_at, field_name="retrieved_at")
    if fetched_dt is None:
        fetched_dt = datetime.now(UTC)
    published_dt = ensure_utc(post.created_at, field_name="created_at") if post.created_at else None
    effective_root = root_post_id or post.post_id
    source_id = f"x:{post.provider_id}"
    title_raw = (post.text or "").strip() or f"X post {post.post_id}"

    ev_ref = EvidenceRef(
        evidence_id=f"x:{post.provider_id}:{post.post_id}",
        source_id=source_id,
        fetched_at=fetched_dt,
        observed_at=fetched_dt,
        source_published_at=published_dt,
        source_url_sanitized=post.source_url,
        content_sha256=sha256_hex(post.text or ""),
        locator={
            "post_id": post.post_id,
            "root_post_id": effective_root,
            "author_user_id": post.author_user_id,
            "provider_id": post.provider_id,
        },
    )

    return SourceRecord(
        tenant_id=principal.tenant_id,
        owner_user_id=principal.owner_user_id,
        workspace_id=principal.workspace_id,
        source_id=source_id,
        listing_id=post.post_id,
        entity_kind="topic",
        title=title_raw[:1024],
        extractor_revision=f"{post.provider_id}@{post.provider_version}",
        fetched_at=fetched_dt,
        observed_at=fetched_dt,
        source_published_at=published_dt,
        evidence_ref=ev_ref,
        provenance="VERIFIED_ACQUISITION",
        upstream_origin_id=f"x:root:{effective_root}",
        acquisition_outcome="SUCCESS",
        raw_text_sanitized=post.text[:4096] if post.text is not None else None,
        trust_boundary="UNTRUSTED_EXTERNAL_DATA",
        attributes={
            "post_id": post.post_id,
            "root_post_id": effective_root,
            "author_user_id": post.author_user_id,
            "author_username": post.author_username,
            "conversation_id": post.conversation_id,
            "provider_id": post.provider_id,
            "untrusted_input": True,
            "prompt_injection_quarantined": True,
            "detected_injection_signals": list(injection_signals),
        },
    )


def decompose_research_topic(
    topic: str,
    budget: XResearchBudget,
    *,
    sub_queries: Sequence[str] | None = None,
) -> list[str]:
    """Decompose a research topic into primary + related sub-queries within XResearchBudget."""
    cleaned = " ".join(topic.strip().split())
    if not cleaned:
        raise ValueError("Research topic must be non-empty")

    candidates: list[str] = [cleaned]
    if sub_queries:
        for sq in sub_queries:
            norm = " ".join(sq.strip().split())
            if norm and norm not in candidates:
                candidates.append(norm)
    else:
        # Split compound clauses if present (e.g., "A vs B", "A, B")
        parts = [p.strip() for p in re.split(r"\s+(?:vs\.?|versus|and)\s+|[,;]", cleaned, flags=re.IGNORECASE) if p.strip()]
        if len(parts) > 1:
            for part in parts:
                if part not in candidates:
                    candidates.append(part)

        # Add complementary research angles
        for suffix in (
            "official announcement OR statement",
            "reaction OR analysis",
            "issue OR criticism OR rumor",
        ):
            q = f"{cleaned} {suffix}"
            if q not in candidates:
                candidates.append(q)

    return candidates[: budget.max_queries]


def _resolve_root_and_relation(
    post: XPostObservation,
    posts_by_id: dict[str, XPostObservation],
) -> tuple[str, Literal["root", "reposted", "quoted", "replied_to"]]:
    """Trace repost/quote/reply references transitively to the root post_id (with cycle guard)."""
    direct_relation: Literal["root", "reposted", "quoted", "replied_to"] = "root"
    current: XPostObservation | None = post
    current_id = post.post_id
    visited: set[str] = {current_id}

    # Priority order for claim ancestry: reposted > quoted > replied_to
    relation_priority = ("reposted", "quoted", "replied_to")

    while current is not None:
        next_ref = None
        for rel in relation_priority:
            for ref in current.referenced_posts:
                if ref.relation == rel:
                    next_ref = ref
                    break
            if next_ref is not None:
                break

        if next_ref is None:
            if (
                current.conversation_id is not None
                and current.conversation_id != current.post_id
                and current.conversation_id in posts_by_id
                and current.conversation_id not in visited
            ):
                if direct_relation == "root":
                    direct_relation = "replied_to"
                current_id = current.conversation_id
                visited.add(current_id)
                current = posts_by_id.get(current_id)
                continue
            break

        if direct_relation == "root":
            direct_relation = next_ref.relation
        target_id = next_ref.post_id
        if target_id in visited:
            break
        visited.add(target_id)
        current_id = target_id
        current = posts_by_id.get(target_id)

    return current_id, direct_relation


def _build_timeline_buckets(
    posts: Sequence[XPostObservation],
    *,
    granularity: Literal["hour", "day", "auto"] = "auto",
) -> tuple[list[XTimelineBucket], int]:
    """Bucket posts chronologically in UTC without fabricating missing timestamps."""
    parsed_pairs: list[tuple[datetime, XPostObservation]] = []
    missing_ts_count = 0
    for post in posts:
        dt = parse_utc_iso(post.created_at)
        if dt is None:
            missing_ts_count += 1
            continue
        parsed_pairs.append((dt, post))

    if not parsed_pairs:
        return [], missing_ts_count

    parsed_pairs.sort(key=lambda pair: pair[0])
    span = parsed_pairs[-1][0] - parsed_pairs[0][0]
    eff_granularity: Literal["hour", "day"] = (
        "day" if (granularity == "day" or (granularity == "auto" and span > timedelta(hours=48))) else "hour"
    )

    bucket_map: dict[datetime, list[XPostObservation]] = defaultdict(list)
    for dt, post in parsed_pairs:
        if eff_granularity == "day":
            b_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            b_start = dt.replace(minute=0, second=0, microsecond=0)
        bucket_map[b_start].append(post)

    step = timedelta(days=1) if eff_granularity == "day" else timedelta(hours=1)
    buckets: list[XTimelineBucket] = []
    for b_start in sorted(bucket_map.keys()):
        b_posts = bucket_map[b_start]
        unique_auths = {p.author_user_id for p in b_posts}
        buckets.append(
            XTimelineBucket(
                bucket_start=b_start.isoformat(),
                bucket_end=(b_start + step).isoformat(),
                post_count=len(b_posts),
                unique_authors=len(unique_auths),
                post_ids=[p.post_id for p in b_posts],
            )
        )
    return buckets, missing_ts_count


def _match_external_sources(
    root_post_id: str,
    cluster_post_ids: set[str],
    cluster_texts: Sequence[str | None],
    external_sources: Sequence[XExternalVerificationSource],
) -> list[XExternalVerificationSource]:
    """Match independent non-X external sources against a claim cluster."""
    cluster_tokens: set[str] = set()
    for text in cluster_texts:
        cluster_tokens |= _extract_tokens(text)

    matched: list[XExternalVerificationSource] = []
    for src in external_sources:
        if not src.is_independent_non_x:
            continue
        if root_post_id in src.corroborates_post_ids or bool(cluster_post_ids & set(src.corroborates_post_ids)):
            matched.append(src)
            continue
        src_tokens = _extract_tokens(f"{src.title} {src.excerpt} {' '.join(src.keywords)}")
        overlap = cluster_tokens & src_tokens
        if len(overlap) >= 2:
            matched.append(src)
    return matched


class XDeepResearchPipeline:
    """Deep Research pipeline over XProviderRouter (purpose='deep_research') and IntelligenceService."""

    def __init__(
        self,
        router: XProviderRouter,
        *,
        intelligence_service: IntelligenceService | None = None,
    ) -> None:
        self._router = router
        self._intelligence_service = intelligence_service

    async def run(
        self,
        topic: str,
        ctx: XExecutionContext,
        *,
        budget: XResearchBudget | None = None,
        sub_queries: Sequence[str] | None = None,
        external_sources: Sequence[XExternalVerificationSource] | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        expand_replies: bool = False,
        expand_quotes: bool = False,
        preferred_provider: XProviderId | None = None,
        timeline_granularity: Literal["hour", "day", "auto"] = "auto",
    ) -> XResearchReport:
        """Execute bounded deep research on X with graph linking, non-inflation clustering, and cross-checks."""
        eff_budget = budget or XResearchBudget()
        queries = decompose_research_topic(topic, eff_budget, sub_queries=sub_queries)

        collected_posts: list[XPostObservation] = []
        providers_used: list[XProviderId] = []
        missing_data_notes: list[str] = []
        exhausted_reasons: list[str] = []
        partial_any = False
        pages_read_total = 0
        queries_executed = 0
        reply_fetches_executed = 0
        quote_fetches_executed = 0

        for q_text in queries:
            if queries_executed >= eff_budget.max_queries:
                exhausted_reasons.append("max_queries_reached")
                break
            if len(collected_posts) >= eff_budget.max_total_posts:
                exhausted_reasons.append("max_total_posts_reached")
                break

            remaining = eff_budget.max_total_posts - len(collected_posts)
            per_query_cap = min(eff_budget.max_posts_per_query, remaining)
            req = XResearchQuery(
                capability=XCapability.SEARCH_POSTS,
                query=q_text,
                start_time=start_time,
                end_time=end_time,
                budget=XQueryBudget(
                    max_posts=per_query_cap,
                    max_pages=eff_budget.max_pages_per_query,
                    timeout_s=eff_budget.timeout_s,
                ),
                purpose="deep_research",
                preferred_provider=preferred_provider,
            )
            result = await self._router.execute(req, ctx)
            queries_executed += 1
            pages_read_total += result.coverage.pages_read
            if result.coverage.provider_id not in providers_used:
                providers_used.append(result.coverage.provider_id)
            if result.coverage.partial:
                partial_any = True
                reason = result.coverage.truncated_reason or "partial_pagination"
                missing_data_notes.append(f"Query {q_text!r} returned partial results ({reason}).")
            collected_posts.extend(result.posts)

        # Deduplicate strictly by post_id before optional reply/quote expansion
        deduped_posts, _ = dedupe_posts_preserving_relations(collected_posts)
        if len(deduped_posts) > eff_budget.max_total_posts:
            deduped_posts = deduped_posts[: eff_budget.max_total_posts]
            if "max_total_posts_reached" not in exhausted_reasons:
                exhausted_reasons.append("max_total_posts_reached")
            missing_data_notes.append(
                f"Collected posts were capped at max_total_posts={eff_budget.max_total_posts}."
            )

        # Optional bounded reply / quote graph expansion
        expanded_posts: list[XPostObservation] = list(deduped_posts)
        seed_ids = [p.post_id for p in deduped_posts]

        if expand_replies and eff_budget.max_reply_fetches > 0:
            for pid in seed_ids[: eff_budget.max_reply_fetches]:
                if len(expanded_posts) >= eff_budget.max_total_posts:
                    exhausted_reasons.append("max_total_posts_reached")
                    break
                remaining = eff_budget.max_total_posts - len(expanded_posts)
                try:
                    rep_res = await self._router.execute(
                        XResearchQuery(
                            capability=XCapability.GET_REPLIES,
                            post_id=pid,
                            budget=XQueryBudget(
                                max_posts=min(eff_budget.max_posts_per_query, remaining),
                                max_pages=1,
                                timeout_s=eff_budget.timeout_s,
                            ),
                            purpose="deep_research",
                            preferred_provider=preferred_provider,
                        ),
                        ctx,
                    )
                    reply_fetches_executed += 1
                    pages_read_total += rep_res.coverage.pages_read
                    if rep_res.coverage.provider_id not in providers_used:
                        providers_used.append(rep_res.coverage.provider_id)
                    expanded_posts.extend(rep_res.posts)
                except XProviderError as exc:
                    if exc.code == XErrorCode.UNSUPPORTED_CAPABILITY:
                        missing_data_notes.append(f"Replies expansion unsupported by provider for post {pid}.")
                        break
                    raise

        if expand_quotes and eff_budget.max_quote_fetches > 0:
            for pid in seed_ids[: eff_budget.max_quote_fetches]:
                if len(expanded_posts) >= eff_budget.max_total_posts:
                    exhausted_reasons.append("max_total_posts_reached")
                    break
                remaining = eff_budget.max_total_posts - len(expanded_posts)
                try:
                    q_res = await self._router.execute(
                        XResearchQuery(
                            capability=XCapability.GET_QUOTES,
                            post_id=pid,
                            budget=XQueryBudget(
                                max_posts=min(eff_budget.max_posts_per_query, remaining),
                                max_pages=1,
                                timeout_s=eff_budget.timeout_s,
                            ),
                            purpose="deep_research",
                            preferred_provider=preferred_provider,
                        ),
                        ctx,
                    )
                    quote_fetches_executed += 1
                    pages_read_total += q_res.coverage.pages_read
                    if q_res.coverage.provider_id not in providers_used:
                        providers_used.append(q_res.coverage.provider_id)
                    expanded_posts.extend(q_res.posts)
                except XProviderError as exc:
                    if exc.code == XErrorCode.UNSUPPORTED_CAPABILITY:
                        missing_data_notes.append(f"Quotes expansion unsupported by provider for post {pid}.")
                        break
                    raise

        final_posts, _ = dedupe_posts_preserving_relations(expanded_posts)
        if len(final_posts) > eff_budget.max_total_posts:
            final_posts = final_posts[: eff_budget.max_total_posts]
            if "max_total_posts_reached" not in exhausted_reasons:
                exhausted_reasons.append("max_total_posts_reached")

        # ------------------------------------------------------------------
        # Graph linking (replies / quotes / reposts -> root post_id)
        # ------------------------------------------------------------------
        posts_by_id: dict[str, XPostObservation] = {p.post_id: p for p in final_posts}
        root_by_post_id: dict[str, str] = {}
        relation_by_post_id: dict[str, Literal["root", "reposted", "quoted", "replied_to"]] = {}
        replies_by_root: dict[str, list[str]] = defaultdict(list)
        quotes_by_root: dict[str, list[str]] = defaultdict(list)
        reposts_by_root: dict[str, list[str]] = defaultdict(list)
        edges: list[dict[str, str]] = []

        for post in final_posts:
            root_id, rel = _resolve_root_and_relation(post, posts_by_id)
            root_by_post_id[post.post_id] = root_id
            relation_by_post_id[post.post_id] = rel
            if rel == "replied_to":
                replies_by_root[root_id].append(post.post_id)
            elif rel == "quoted":
                quotes_by_root[root_id].append(post.post_id)
            elif rel == "reposted":
                reposts_by_root[root_id].append(post.post_id)
            for ref in post.referenced_posts:
                edges.append(
                    {
                        "from_post_id": post.post_id,
                        "to_post_id": ref.post_id,
                        "relation": ref.relation,
                    }
                )

        # ------------------------------------------------------------------
        # Prompt-injection quarantine & SourceRecord bridge
        # ------------------------------------------------------------------
        principal = Principal(
            tenant_id=ctx.tenant_id,
            owner_user_id=ctx.owner_id,
            workspace_id=ctx.workspace_id,
        )
        all_signals: list[str] = []
        quarantined_post_ids: list[str] = []
        quarantined_posts: list[XQuarantinedPost] = []
        source_records: list[SourceRecord] = []
        signals_by_post_id: dict[str, list[str]] = {}

        for post in final_posts:
            sigs = detect_prompt_injection_signals(post.text)
            quoted_raw = post.provenance.get("quoted_text")
            if isinstance(quoted_raw, str):
                for qs in detect_prompt_injection_signals(quoted_raw):
                    if qs not in sigs:
                        sigs.append(qs)
            signals_by_post_id[post.post_id] = sigs
            if sigs:
                quarantined_post_ids.append(post.post_id)
                for s in sigs:
                    if s not in all_signals:
                        all_signals.append(s)

            root_id = root_by_post_id[post.post_id]
            quarantined_posts.append(
                XQuarantinedPost(
                    post_id=post.post_id,
                    root_post_id=root_id,
                    author_user_id=post.author_user_id,
                    author_username=post.author_username,
                    text=post.text,
                    created_at=post.created_at,
                    retrieved_at=post.retrieved_at,
                    source_url=post.source_url,
                    provider_id=post.provider_id,
                    relation_to_root=relation_by_post_id[post.post_id],
                    untrusted_input=True,
                    prompt_injection_quarantined=True,
                    detected_injection_signals=list(sigs),
                )
            )
            source_records.append(
                post_observation_to_source_record(
                    post,
                    principal,
                    root_post_id=root_id,
                    injection_signals=sigs,
                )
            )

        if self._intelligence_service is not None and source_records:
            self._intelligence_service.record_source_records(principal, source_records)

        # ------------------------------------------------------------------
        # Claim clustering with Repost/Quote Non-Inflation & external cross-check
        # ------------------------------------------------------------------
        cluster_members: dict[str, list[XPostObservation]] = defaultdict(list)
        for post in final_posts:
            cluster_members[root_by_post_id[post.post_id]].append(post)

        ext_list = list(external_sources or ())
        if not ext_list:
            missing_data_notes.append(
                "No independent non-X external sources were provided; all X claims remain unverified."
            )

        claim_clusters: list[XClaimCluster] = []
        stance_counts: dict[str, int] = defaultdict(int)
        for root_id, members in cluster_members.items():
            root_post = posts_by_id.get(root_id)
            root_author_id = root_post.author_user_id if root_post is not None else None
            if root_author_id is None:
                for m in members:
                    for ref in m.referenced_posts:
                        if ref.post_id == root_id and ref.author_user_id:
                            root_author_id = ref.author_user_id
                            break
                    if root_author_id is not None:
                        break

            summary_text = (
                (root_post.text if root_post and root_post.text else None)
                or next((m.text for m in members if m.text), None)
                or f"Claim anchored to X post {root_id}"
            )
            member_texts = [m.text for m in members]
            stance = _classify_stance(member_texts)
            stance_counts[stance] += 1

            member_ids = [m.post_id for m in members]
            unique_auths = list(dict.fromkeys(m.author_user_id for m in members))
            cluster_sigs: list[str] = []
            for m in members:
                for s in signals_by_post_id.get(m.post_id, ()):
                    if s not in cluster_sigs:
                        cluster_sigs.append(s)

            matched_ext = _match_external_sources(root_id, set(member_ids), member_texts, ext_list)
            is_verified = len(matched_ext) > 0

            claim_clusters.append(
                XClaimCluster(
                    cluster_id=f"claim:{root_id}",
                    root_post_id=root_id,
                    root_author_user_id=root_author_id,
                    claim_summary=summary_text[:512],
                    stance=stance,
                    post_ids=member_ids,
                    repost_post_ids=list(reposts_by_root.get(root_id, ())),
                    quote_post_ids=list(quotes_by_root.get(root_id, ())),
                    reply_post_ids=list(replies_by_root.get(root_id, ())),
                    unique_author_ids=unique_auths,
                    total_posts_in_cluster=len(members),
                    independent_source_count=1,
                    verified_by_independent_source=is_verified,
                    official_claim_unverified=not is_verified,
                    verification_status=(
                        "verified_by_independent_source" if is_verified else "unverified_x_claim"
                    ),
                    matched_external_source_ids=[s.source_id for s in matched_ext],
                    matched_external_urls=[s.url for s in matched_ext],
                    untrusted_input=True,
                    prompt_injection_quarantined=True,
                    detected_injection_signals=cluster_sigs,
                )
            )

        # ------------------------------------------------------------------
        # Timeline bucketing & author deduplication
        # ------------------------------------------------------------------
        timeline_buckets, missing_ts_count = _build_timeline_buckets(
            final_posts,
            granularity=timeline_granularity,
        )
        if missing_ts_count > 0:
            missing_data_notes.append(
                f"{missing_ts_count} post(s) lacked created_at timestamps and were excluded from timeline buckets."
            )

        unique_authors = list(dict.fromkeys(p.author_user_id for p in final_posts))
        independent_x_sources = len(claim_clusters)

        known_biases = [
            "X platform self-selection bias: active X posters are not representative of the general population.",
            "Algorithmic and recency ranking bias: search endpoints surface a bounded subset of public posts.",
            "Repost/quote amplification skew: viral repost chains originate from a single root claim and are counted as 1 independent source.",
            "Unverified social claim risk: X posts are untrusted external inputs and cannot establish confirmed facts without independent non-X corroboration.",
        ]
        if partial_any or exhausted_reasons:
            known_biases.append(
                "Truncation/budget bias: results were bounded by query or pagination limits and may omit relevant posts."
            )

        budget_consumed = {
            "queries_executed": queries_executed,
            "max_queries": eff_budget.max_queries,
            "posts_collected": len(final_posts),
            "max_total_posts": eff_budget.max_total_posts,
            "reply_fetches_executed": reply_fetches_executed,
            "quote_fetches_executed": quote_fetches_executed,
            "pages_read": pages_read_total,
            "budget_exhausted": bool(exhausted_reasons),
            "exhausted_reasons": list(dict.fromkeys(exhausted_reasons)),
        }

        coverage_summary = {
            "providers_used": list(providers_used),
            "queries_executed": queries_executed,
            "total_posts_collected": len(final_posts),
            "unique_authors": len(unique_authors),
            "independent_x_sources": independent_x_sources,
            "partial_results": partial_any or bool(exhausted_reasons),
            "complete": not partial_any and not exhausted_reasons,
            "time_from": start_time,
            "time_to": end_time,
        }

        post_graph = {
            "root_by_post_id": root_by_post_id,
            "replies_by_root": dict(replies_by_root),
            "quotes_by_root": dict(quotes_by_root),
            "reposts_by_root": dict(reposts_by_root),
            "edges": edges,
        }

        return XResearchReport(
            topic=topic,
            decomposed_queries=queries,
            providers_used=providers_used,
            total_post_count=len(final_posts),
            unique_author_count=len(unique_authors),
            unique_author_ids=unique_authors,
            independent_x_source_count=independent_x_sources,
            posts=quarantined_posts,
            claim_clusters=claim_clusters,
            stance_distribution=dict(stance_counts),
            timeline=timeline_buckets,
            post_graph=post_graph,
            source_records=source_records,
            coverage_summary=coverage_summary,
            known_biases=known_biases,
            missing_data_notes=missing_data_notes,
            budget_consumed=budget_consumed,
            untrusted_input=True,
            prompt_injection_quarantined=True,
            detected_injection_signals=all_signals,
            quarantined_post_ids=quarantined_post_ids,
        )
