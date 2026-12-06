"""Goal-driven Autonomous Opportunity Radar with bounded exploration, dedup, feedback weighting, and Watch approval (BE-18, BE-19, BE-20)."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DiscoverySource:
    source_id: str
    url: str
    reliability_score: float
    tags: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DiscoveryPlan:
    goal_id: str
    selected_sources: tuple[DiscoverySource, ...]
    excluded_sources: tuple[str, ...]
    reused_evidence_ids: tuple[str, ...]


@dataclass
class EventOrderingGuard:
    """Rejects duplicate and out-of-order external events per stream."""

    _last_seq_by_stream: dict[str, int] = field(default_factory=dict)
    _seen_ids: set[str] = field(default_factory=set)

    def accept(self, *, stream_id: str, event_id: str, sequence: int) -> bool:
        if event_id in self._seen_ids:
            return False
        last = self._last_seq_by_stream.get(stream_id, -1)
        if sequence <= last:
            return False
        self._seen_ids.add(event_id)
        self._last_seq_by_stream[stream_id] = sequence
        return True


class AutonomousDiscoveryPlanner:
    """Generates bounded, deduplicated discovery plans incorporating Feedback exclusions and cached evidence."""

    def __init__(self, *, max_sources: int = 5) -> None:
        self._max_sources = max_sources
        self._evidence_cache: dict[str, str] = {}

    def cache_evidence(self, source_url: str, evidence_id: str) -> None:
        self._evidence_cache[source_url] = evidence_id

    def build_plan(
        self,
        *,
        goal_id: str,
        candidates: list[DiscoverySource],
        excluded_tags: frozenset[str] = frozenset(),
    ) -> DiscoveryPlan:
        seen_urls: set[str] = set()
        selected: list[DiscoverySource] = []
        excluded: list[str] = []
        reused: list[str] = []

        ordered = sorted(candidates, key=lambda s: (-s.reliability_score, s.source_id))
        for src in ordered:
            if src.url in seen_urls:
                continue
            seen_urls.add(src.url)
            if excluded_tags and (src.tags & excluded_tags):
                excluded.append(src.source_id)
                continue
            if src.url in self._evidence_cache:
                reused.append(self._evidence_cache[src.url])
                continue
            if len(selected) < self._max_sources:
                selected.append(src)

        return DiscoveryPlan(
            goal_id=goal_id,
            selected_sources=tuple(selected),
            excluded_sources=tuple(excluded),
            reused_evidence_ids=tuple(reused),
        )

    @staticmethod
    def authorize_watch_modification(*, approved_by_human: bool) -> bool:
        """Explicit Watch condition modifications require human approval."""
        return approved_by_human
