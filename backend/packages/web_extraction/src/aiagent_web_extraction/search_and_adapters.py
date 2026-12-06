"""Multi-provider Search Router, HTTP-vs-Browser fetch selector, and feature-flagged Lightpanda/Scrapling adapters (BE-24, BE-25, BE-26)."""

from __future__ import annotations

import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum


class FetchStrategy(StrEnum):
    HTTP_FETCH = "http_fetch"
    BROWSER_FETCH = "browser_fetch"


@dataclass(frozen=True)
class SearchResultItem:
    title: str
    url: str
    snippet: str
    provider: str
    rank: int


@dataclass(frozen=True)
class SearchProviderSpec:
    provider_id: str
    supports_freshness: bool = True
    supports_locale: bool = True
    max_retries: int = 1
    priority: int = 10


SearchCallFn = Callable[[str, str], Awaitable[list[SearchResultItem]]]


class SearchRouter:
    """Routes search queries across providers with failover, bounded retries, and provenance."""

    def __init__(self, providers: list[SearchProviderSpec]) -> None:
        self._providers = sorted(providers, key=lambda p: (p.priority, p.provider_id))

    async def search(
        self,
        *,
        query: str,
        call_provider: SearchCallFn,
        require_freshness: bool = False,
    ) -> tuple[str, list[SearchResultItem], list[str]]:
        errors: list[str] = []
        eligible = [p for p in self._providers if (not require_freshness or p.supports_freshness)]
        for prov in eligible:
            for attempt in range(prov.max_retries + 1):
                try:
                    items = await call_provider(prov.provider_id, query)
                    return prov.provider_id, items, errors
                except Exception as exc:
                    errors.append(f"{prov.provider_id}#attempt{attempt + 1}:{exc}")
        raise RuntimeError(f"all search providers failed: {errors}")

    @staticmethod
    def select_fetch_strategy(
        *, url: str, requires_js: bool = False, requires_interaction: bool = False
    ) -> FetchStrategy:
        if requires_js or requires_interaction:
            return FetchStrategy.BROWSER_FETCH
        if url.lower().endswith((".json", ".xml", ".txt", ".md", ".csv", ".rss")):
            return FetchStrategy.HTTP_FETCH
        return FetchStrategy.HTTP_FETCH


@dataclass(frozen=True)
class AdapterCapabilityStatus:
    adapter_name: str
    enabled: bool
    binary_available: bool
    read_only_only: bool
    status: str
    notes: str = ""


class LightpandaAdapter:
    """Feature-flagged read-only Lightpanda adapter (never misreports Chromium as Lightpanda)."""

    def __init__(self, *, enabled: bool | None = None, binary_name: str = "lightpanda") -> None:
        self._enabled = enabled if enabled is not None else os.environ.get("AIAGENT_LIGHTPANDA_ENABLED", "0") == "1"
        self._binary_name = binary_name

    def probe(self) -> AdapterCapabilityStatus:
        found = shutil.which(self._binary_name) is not None
        if not self._enabled:
            return AdapterCapabilityStatus(
                adapter_name="lightpanda",
                enabled=False,
                binary_available=found,
                read_only_only=True,
                status="DISABLED_BY_DEFAULT",
                notes="opt-in feature flag AIAGENT_LIGHTPANDA_ENABLED=1 required",
            )
        if not found:
            return AdapterCapabilityStatus(
                adapter_name="lightpanda",
                enabled=True,
                binary_available=False,
                read_only_only=True,
                status="PARKED_EXTERNAL",
                notes=f"binary {self._binary_name!r} not found in PATH",
            )
        return AdapterCapabilityStatus(
            adapter_name="lightpanda",
            enabled=True,
            binary_available=True,
            read_only_only=True,
            status="READY",
        )


@dataclass(frozen=True)
class ExtractionComparison:
    baseline_fields: int
    adapter_fields: int
    baseline_ms: float
    adapter_ms: float
    recommend_adoption: bool
    rationale: str = ""
    extra_metadata: dict[str, object] = field(default_factory=dict)


class ScraplingAdapter:
    """Feature-flagged Scrapling evaluation adapter compared against existing extraction worker."""

    def __init__(self, *, enabled: bool | None = None) -> None:
        self._enabled = enabled if enabled is not None else os.environ.get("AIAGENT_SCRAPLING_ENABLED", "0") == "1"

    @property
    def enabled(self) -> bool:
        return self._enabled

    @staticmethod
    def compare_with_baseline(
        *, baseline_fields: int, adapter_fields: int, baseline_ms: float, adapter_ms: float
    ) -> ExtractionComparison:
        better_accuracy = adapter_fields > baseline_fields
        much_faster = adapter_fields >= baseline_fields and adapter_ms < baseline_ms * 0.7
        adopt = better_accuracy or much_faster
        rationale = (
            "adapter improves field coverage or cuts latency >=30%"
            if adopt
            else "existing extraction worker satisfies spec without adding external dependency"
        )
        return ExtractionComparison(
            baseline_fields=baseline_fields,
            adapter_fields=adapter_fields,
            baseline_ms=baseline_ms,
            adapter_ms=adapter_ms,
            recommend_adoption=adopt,
            rationale=rationale,
        )
