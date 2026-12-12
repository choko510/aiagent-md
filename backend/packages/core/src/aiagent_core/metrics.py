"""Lightweight, zero-dependency, thread-safe Prometheus metrics registry (SPEC-GAP-0104).

Exposes Prometheus text exposition format (0.0.4) with strict cardinality bounds:
- Dynamic route segments (UUIDs, numeric IDs, hex hashes, opaque tokens) are normalized to `:id`.
- Label keys containing secret or PII identifiers are rejected at registration and observation time.
- Label values are capped in length and optionally constrained to explicit allowlists.
- Distinct time-series count per metric is capped to prevent unbounded memory growth.
- The FastAPI `/metrics` handler fails closed in `AIAGENT_PROFILE=production` unless protected by
  an explicit `auth_dependency` or `AIAGENT_METRICS_TOKEN` / `AIAGENT_METRICS_TOKEN_FILE`.
"""

from __future__ import annotations

import hmac
import math
import os
import re
import resource
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any

from . import config

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
DEFAULT_METRICS_TOKEN_ENV = "AIAGENT_METRICS_TOKEN"  # noqa: S105

DEFAULT_HTTP_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

MAX_LABEL_VALUE_LENGTH = 128
DEFAULT_MAX_SERIES = 1000
OVERFLOW_LABEL_VALUE = "__overflow__"

_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# Exact forbidden label keys (high-cardinality identifiers, PII, secrets, request/prompt bodies).
FORBIDDEN_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "user_id",
        "tenant_id",
        "email",
        "token",
        "secret",
        "prompt",
        "body",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "session_id",
        "access_token",
        "refresh_token",
        "client_secret",
        "phone",
        "ssn",
        "ip",
        "ip_address",
        "payload",
    }
)

_FORBIDDEN_LABEL_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "prompt",
    "email",
    "ssn",
)

# Route normalization patterns for dynamic path segments.
_UUID_SEGMENT_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32})$"
)
_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
_HEX_HASH_SEGMENT_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_OPAQUE_ID_SEGMENT_RE = re.compile(r"^[a-zA-Z]{2,8}_[0-9a-zA-Z_-]{8,}$")
_HIGH_ENTROPY_SEGMENT_RE = re.compile(r"^(?=.*\d)(?=.*[a-zA-Z])[0-9a-zA-Z_-]{20,}$")

_HTTP_METHODS_ALLOWLIST: frozenset[str] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "OTHER"}
)
_STATUS_CLASS_ALLOWLIST: frozenset[str] = frozenset({"1xx", "2xx", "3xx", "4xx", "5xx", "other"})


def validate_label_key(key: str) -> None:
    """Validate Prometheus label name syntax and reject forbidden secret/PII/high-cardinality keys."""
    if not _LABEL_NAME_RE.match(key):
        raise ValueError(f"invalid Prometheus label name: {key!r}")
    lower = key.lower()
    if lower in FORBIDDEN_LABEL_KEYS or any(sub in lower for sub in _FORBIDDEN_LABEL_SUBSTRINGS):
        raise ValueError(f"forbidden Prometheus label key: {key!r}")


def normalize_route(path: str) -> str:
    """Normalize dynamic path segments (UUIDs, numeric IDs, hex hashes, opaque IDs) to `:id`."""
    if not path:
        return "/"
    base = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not base:
        return "/"
    if not base.startswith("/"):
        base = "/" + base

    parts = base.split("/")
    normalized: list[str] = []
    for seg in parts:
        if not seg:
            normalized.append("")
            continue
        # Preserve FastAPI-style template segments like `{run_id}` as-is.
        if seg.startswith("{") and seg.endswith("}"):
            normalized.append(seg)
            continue
        if (
            _UUID_SEGMENT_RE.match(seg)
            or _NUMERIC_SEGMENT_RE.match(seg)
            or _HEX_HASH_SEGMENT_RE.match(seg)
            or _OPAQUE_ID_SEGMENT_RE.match(seg)
            or _HIGH_ENTROPY_SEGMENT_RE.match(seg)
        ):
            normalized.append(":id")
        else:
            normalized.append(seg)

    result = "/".join(normalized)
    if not result.startswith("/"):
        result = "/" + result
    # Collapse consecutive slashes without losing leading slash.
    while "//" in result:
        result = result.replace("//", "/")
    if len(result) > MAX_LABEL_VALUE_LENGTH:
        result = result[:MAX_LABEL_VALUE_LENGTH]
    return result


def status_class_for(status_code: int) -> str:
    """Map an HTTP status code to a bounded status class label (`2xx`, `4xx`, `5xx`, etc.)."""
    if 100 <= status_code < 600:
        return f"{status_code // 100}xx"
    return "other"


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _format_float(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.12g}"


def _format_labels(label_names: tuple[str, ...], label_values: tuple[str, ...], extra: tuple[tuple[str, str], ...] = ()) -> str:
    pairs: list[str] = [
        f'{k}="{_escape_label_value(v)}"' for k, v in zip(label_names, label_values, strict=True)
    ]
    for k, v in extra:
        pairs.append(f'{k}="{_escape_label_value(v)}"')
    if not pairs:
        return ""
    return "{" + ",".join(pairs) + "}"


class _BaseMetric:
    metric_type: str = "untyped"

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        if not _METRIC_NAME_RE.match(name):
            raise ValueError(f"invalid Prometheus metric name: {name!r}")
        for key in label_names:
            validate_label_key(key)
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._allowed_values: dict[str, frozenset[str]] = (
            {k: frozenset(v) for k, v in allowed_values.items()} if allowed_values else {}
        )
        self._max_label_length = max(8, max_label_length)
        self._max_series = max(1, max_series)
        self._lock = threading.Lock()

    def _normalize_labels(self, labels: Mapping[str, Any]) -> tuple[str, ...]:
        for k in labels:
            validate_label_key(k)
        if set(labels.keys()) != set(self.label_names):
            expected = ", ".join(self.label_names)
            got = ", ".join(sorted(labels.keys()))
            raise ValueError(f"metric {self.name!r} expects labels ({expected}), got ({got})")
        out: list[str] = []
        for key in self.label_names:
            raw = str(labels[key]).replace("\r", " ").replace("\n", " ").strip()
            if key == "route":
                raw = normalize_route(raw)
            allow = self._allowed_values.get(key)
            if allow is not None and raw not in allow:
                raw = "other" if "other" in allow else "OTHER" if "OTHER" in allow else OVERFLOW_LABEL_VALUE
            if len(raw) > self._max_label_length:
                raw = raw[: self._max_label_length]
            out.append(raw)
        return tuple(out)

    def _overflow_key(self) -> tuple[str, ...]:
        return tuple(OVERFLOW_LABEL_VALUE for _ in self.label_names)

    def render_lines(self) -> list[str]:
        raise NotImplementedError


class _CounterChild:
    def __init__(self, parent: Counter, key: tuple[str, ...]) -> None:
        self._parent = parent
        self._key = key

    def inc(self, amount: float = 1.0) -> None:
        self._parent._inc_key(self._key, amount)

    def value(self) -> float:
        return self._parent._get_key(self._key)


class Counter(_BaseMetric):
    """Monotonically increasing Prometheus counter."""

    metric_type = "counter"

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        super().__init__(
            name,
            help_text,
            label_names,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        self._values: dict[tuple[str, ...], float] = {}
        if not self.label_names:
            self._values[()] = 0.0

    def labels(self, **kwargs: Any) -> _CounterChild:
        key = self._normalize_labels(kwargs)
        return _CounterChild(self, key)

    def inc(self, amount: float = 1.0) -> None:
        if self.label_names:
            raise ValueError(f"counter {self.name!r} requires labels: {self.label_names}")
        self._inc_key((), amount)

    def _inc_key(self, key: tuple[str, ...], amount: float) -> None:
        if amount < 0:
            raise ValueError("counter increment amount must be non-negative")
        with self._lock:
            if key not in self._values and len(self._values) >= self._max_series:
                key = self._overflow_key()
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def _get_key(self, key: tuple[str, ...]) -> float:
        with self._lock:
            return self._values.get(key, 0.0)

    def render_lines(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} counter",
        ]
        with self._lock:
            items = sorted(self._values.items())
        for key, val in items:
            lbl = _format_labels(self.label_names, key)
            lines.append(f"{self.name}{lbl} {_format_float(val)}")
        return lines


class _GaugeChild:
    def __init__(self, parent: Gauge, key: tuple[str, ...]) -> None:
        self._parent = parent
        self._key = key

    def set(self, value: float) -> None:
        self._parent._set_key(self._key, value)

    def inc(self, amount: float = 1.0) -> None:
        self._parent._add_key(self._key, amount)

    def dec(self, amount: float = 1.0) -> None:
        self._parent._add_key(self._key, -amount)

    def value(self) -> float:
        return self._parent._get_key(self._key)


class Gauge(_BaseMetric):
    """Prometheus gauge supporting set/inc/dec and optional live callback evaluation."""

    metric_type = "gauge"

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        callback: Callable[[], float] | None = None,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        super().__init__(
            name,
            help_text,
            label_names,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        if callback is not None and label_names:
            raise ValueError("callback gauges cannot declare label names")
        self._callback = callback
        self._values: dict[tuple[str, ...], float] = {}
        if not self.label_names:
            self._values[()] = 0.0

    def labels(self, **kwargs: Any) -> _GaugeChild:
        key = self._normalize_labels(kwargs)
        return _GaugeChild(self, key)

    def set(self, value: float) -> None:
        if self.label_names:
            raise ValueError(f"gauge {self.name!r} requires labels: {self.label_names}")
        self._set_key((), value)

    def inc(self, amount: float = 1.0) -> None:
        if self.label_names:
            raise ValueError(f"gauge {self.name!r} requires labels: {self.label_names}")
        self._add_key((), amount)

    def dec(self, amount: float = 1.0) -> None:
        if self.label_names:
            raise ValueError(f"gauge {self.name!r} requires labels: {self.label_names}")
        self._add_key((), -amount)

    def value(self) -> float:
        if self._callback is not None:
            return float(self._callback())
        return self._get_key(())

    def _set_key(self, key: tuple[str, ...], value: float) -> None:
        with self._lock:
            if key not in self._values and len(self._values) >= self._max_series:
                key = self._overflow_key()
            self._values[key] = float(value)

    def _add_key(self, key: tuple[str, ...], delta: float) -> None:
        with self._lock:
            if key not in self._values and len(self._values) >= self._max_series:
                key = self._overflow_key()
            self._values[key] = self._values.get(key, 0.0) + float(delta)

    def _get_key(self, key: tuple[str, ...]) -> float:
        with self._lock:
            return self._values.get(key, 0.0)

    def render_lines(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} gauge",
        ]
        if self._callback is not None:
            try:
                val = float(self._callback())
            except Exception:
                val = 0.0
            lines.append(f"{self.name} {_format_float(val)}")
            return lines
        with self._lock:
            items = sorted(self._values.items())
        for key, val in items:
            lbl = _format_labels(self.label_names, key)
            lines.append(f"{self.name}{lbl} {_format_float(val)}")
        return lines


class _HistogramState:
    __slots__ = ("bucket_counts", "count", "total")

    def __init__(self, num_buckets: int) -> None:
        self.bucket_counts: list[int] = [0] * num_buckets
        self.count: int = 0
        self.total: float = 0.0


class _HistogramChild:
    def __init__(self, parent: Histogram, key: tuple[str, ...]) -> None:
        self._parent = parent
        self._key = key

    def observe(self, value: float) -> None:
        self._parent._observe_key(self._key, value)


class Histogram(_BaseMetric):
    """Prometheus cumulative histogram."""

    metric_type = "histogram"

    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        buckets: tuple[float, ...] = DEFAULT_HTTP_BUCKETS,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> None:
        super().__init__(
            name,
            help_text,
            label_names,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        sorted_buckets = tuple(sorted(float(b) for b in buckets if not math.isinf(b)))
        if not sorted_buckets:
            raise ValueError("histogram requires at least one finite bucket")
        self.buckets: tuple[float, ...] = sorted_buckets
        self._series: dict[tuple[str, ...], _HistogramState] = {}
        if not self.label_names:
            self._series[()] = _HistogramState(len(self.buckets))

    def labels(self, **kwargs: Any) -> _HistogramChild:
        key = self._normalize_labels(kwargs)
        return _HistogramChild(self, key)

    def observe(self, value: float) -> None:
        if self.label_names:
            raise ValueError(f"histogram {self.name!r} requires labels: {self.label_names}")
        self._observe_key((), value)

    def _observe_key(self, key: tuple[str, ...], value: float) -> None:
        v = float(value)
        if math.isnan(v):
            return
        with self._lock:
            state = self._series.get(key)
            if state is None:
                if len(self._series) >= self._max_series:
                    key = self._overflow_key()
                    state = self._series.get(key)
                if state is None:
                    state = _HistogramState(len(self.buckets))
                    self._series[key] = state
            state.count += 1
            state.total += v
            for idx, bound in enumerate(self.buckets):
                if v <= bound:
                    state.bucket_counts[idx] += 1

    def render_lines(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} histogram",
        ]
        with self._lock:
            snapshot = [
                (key, list(state.bucket_counts), state.count, state.total)
                for key, state in sorted(self._series.items())
            ]
        for key, counts, total_count, total_sum in snapshot:
            for bound, count in zip(self.buckets, counts, strict=True):
                lbl = _format_labels(self.label_names, key, extra=(("le", _format_float(bound)),))
                lines.append(f"{self.name}_bucket{lbl} {count}")
            inf_lbl = _format_labels(self.label_names, key, extra=(("le", "+Inf"),))
            lines.append(f"{self.name}_bucket{inf_lbl} {total_count}")
            base_lbl = _format_labels(self.label_names, key)
            lines.append(f"{self.name}_sum{base_lbl} {_format_float(total_sum)}")
            lines.append(f"{self.name}_count{base_lbl} {total_count}")
        return lines


def read_process_resident_memory_bytes() -> float:
    """Read live process resident memory (RSS) in bytes from `/proc/self/statm`, falling back to `resource`."""
    try:
        statm = Path("/proc/self/statm").read_text(encoding="ascii").strip().split()
        if len(statm) >= 2:
            resident_pages = int(statm[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            return float(resident_pages * page_size)
    except Exception:
        pass
    try:
        # On Linux, ru_maxrss is in kilobytes.
        return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
    except Exception:
        return 0.0


class MetricsRegistry:
    """Thread-safe container of Prometheus metrics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, _BaseMetric] = {}

    def register(self, metric: _BaseMetric) -> _BaseMetric:
        with self._lock:
            if metric.name in self._metrics:
                raise ValueError(f"metric already registered: {metric.name!r}")
            self._metrics[metric.name] = metric
            return metric

    def counter(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> Counter:
        m = Counter(
            name,
            help_text,
            label_names,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        self.register(m)
        return m

    def gauge(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        callback: Callable[[], float] | None = None,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> Gauge:
        m = Gauge(
            name,
            help_text,
            label_names,
            callback=callback,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        self.register(m)
        return m

    def histogram(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        *,
        buckets: tuple[float, ...] = DEFAULT_HTTP_BUCKETS,
        allowed_values: Mapping[str, frozenset[str]] | None = None,
        max_label_length: int = MAX_LABEL_VALUE_LENGTH,
        max_series: int = DEFAULT_MAX_SERIES,
    ) -> Histogram:
        m = Histogram(
            name,
            help_text,
            label_names,
            buckets=buckets,
            allowed_values=allowed_values,
            max_label_length=max_label_length,
            max_series=max_series,
        )
        self.register(m)
        return m

    def get(self, name: str) -> _BaseMetric | None:
        with self._lock:
            return self._metrics.get(name)

    def metric_names(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._metrics.keys())

    def render_prometheus(self) -> str:
        with self._lock:
            metrics = list(self._metrics.values())
        blocks: list[str] = []
        for metric in metrics:
            blocks.append("\n".join(metric.render_lines()))
        if not blocks:
            return ""
        return "\n\n".join(blocks) + "\n"


def register_core_metrics(registry: MetricsRegistry) -> MetricsRegistry:
    """Register the standard production metrics on `registry`."""
    registry.counter(
        "aiagent_http_requests_total",
        "Total HTTP requests handled by method, normalized route, and status class.",
        ("method", "route", "status_class"),
        allowed_values={"method": _HTTP_METHODS_ALLOWLIST, "status_class": _STATUS_CLASS_ALLOWLIST},
    )
    registry.histogram(
        "aiagent_http_request_duration_seconds",
        "HTTP request latency in seconds by method and normalized route.",
        ("method", "route"),
        buckets=DEFAULT_HTTP_BUCKETS,
        allowed_values={"method": _HTTP_METHODS_ALLOWLIST},
    )
    registry.counter(
        "aiagent_worker_jobs_total",
        "Total background worker jobs processed by kind and terminal status.",
        ("kind", "status"),
    )
    registry.counter(
        "aiagent_outbox_events_total",
        "Total transactional outbox events processed by status.",
        ("status",),
    )
    registry.counter(
        "aiagent_gateway_calls_total",
        "Total external gateway calls by gateway name and status.",
        ("gateway", "status"),
    )
    registry.counter(
        "aiagent_resource_admissions_total",
        "Total resource governor admission decisions.",
        ("decision",),
    )
    registry.counter(
        "aiagent_cost_guard_decisions_total",
        "Total cost guard decisions by pricing source and decision.",
        ("pricing_source", "decision"),
    )
    registry.counter(
        "aiagent_privacy_jobs_total",
        "Total privacy/erasure/export jobs processed by kind and status.",
        ("kind", "status"),
    )
    registry.gauge(
        "aiagent_process_resident_memory_bytes",
        "Resident memory size (RSS) of the current process in bytes.",
        callback=read_process_resident_memory_bytes,
    )
    return registry


_DEFAULT_REGISTRY_LOCK = threading.Lock()
_DEFAULT_REGISTRY: MetricsRegistry | None = None


def default_registry() -> MetricsRegistry:
    """Return the process-wide singleton `MetricsRegistry` with core metrics pre-registered."""
    global _DEFAULT_REGISTRY
    if _DEFAULT_REGISTRY is None:
        with _DEFAULT_REGISTRY_LOCK:
            if _DEFAULT_REGISTRY is None:
                _DEFAULT_REGISTRY = register_core_metrics(MetricsRegistry())
    return _DEFAULT_REGISTRY


def reset_default_registry() -> MetricsRegistry:
    """Reset the singleton registry (intended for tests)."""
    global _DEFAULT_REGISTRY
    with _DEFAULT_REGISTRY_LOCK:
        _DEFAULT_REGISTRY = register_core_metrics(MetricsRegistry())
        return _DEFAULT_REGISTRY


def render_prometheus(registry: MetricsRegistry | None = None) -> str:
    """Render metrics in Prometheus text exposition format (0.0.4)."""
    reg = registry if registry is not None else default_registry()
    return reg.render_prometheus()


# ---------------------------------------------------------------------------
# Convenience recorders for core production metrics
# ---------------------------------------------------------------------------


def record_http_request(
    method: str,
    route: str,
    status_code: int,
    duration_seconds: float,
    *,
    registry: MetricsRegistry | None = None,
) -> None:
    reg = registry if registry is not None else default_registry()
    m_method = method.upper() if method else "OTHER"
    m_route = normalize_route(route)
    m_status = status_class_for(status_code)
    req_counter = reg.get("aiagent_http_requests_total")
    if isinstance(req_counter, Counter):
        req_counter.labels(method=m_method, route=m_route, status_class=m_status).inc()
    dur_hist = reg.get("aiagent_http_request_duration_seconds")
    if isinstance(dur_hist, Histogram):
        dur_hist.labels(method=m_method, route=m_route).observe(max(0.0, float(duration_seconds)))


def record_worker_job(kind: str, status: str, *, registry: MetricsRegistry | None = None) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_worker_jobs_total")
    if isinstance(m, Counter):
        m.labels(kind=kind, status=status).inc()


def record_outbox_event(status: str, *, registry: MetricsRegistry | None = None) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_outbox_events_total")
    if isinstance(m, Counter):
        m.labels(status=status).inc()


def record_gateway_call(gateway: str, status: str, *, registry: MetricsRegistry | None = None) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_gateway_calls_total")
    if isinstance(m, Counter):
        m.labels(gateway=gateway, status=status).inc()


def record_resource_admission(decision: str, *, registry: MetricsRegistry | None = None) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_resource_admissions_total")
    if isinstance(m, Counter):
        m.labels(decision=decision).inc()


def record_cost_guard_decision(
    pricing_source: str,
    decision: str,
    *,
    registry: MetricsRegistry | None = None,
) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_cost_guard_decisions_total")
    if isinstance(m, Counter):
        m.labels(pricing_source=pricing_source, decision=decision).inc()


def record_privacy_job(kind: str, status: str, *, registry: MetricsRegistry | None = None) -> None:
    reg = registry if registry is not None else default_registry()
    m = reg.get("aiagent_privacy_jobs_total")
    if isinstance(m, Counter):
        m.labels(kind=kind, status=status).inc()


# ---------------------------------------------------------------------------
# FastAPI / Starlette metrics endpoint helper
# ---------------------------------------------------------------------------


def _load_metrics_token(env_name: str = DEFAULT_METRICS_TOKEN_ENV) -> str | None:
    file_path = os.environ.get(f"{env_name}_FILE", "").strip()
    if file_path:
        try:
            val = Path(file_path).read_text(encoding="utf-8").strip()
            if val:
                return val
        except OSError:
            return None
    inline = os.environ.get(env_name, "").strip()
    if inline:
        return inline
    return None


def _extract_presented_token(headers: Mapping[str, str]) -> str | None:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    alt = headers.get("x-metrics-token") or headers.get("X-Metrics-Token") or ""
    if alt.strip():
        return alt.strip()
    return None


def create_metrics_handler(
    auth_dependency: Callable[..., Any] | None = None,
    *,
    registry: MetricsRegistry | None = None,
    metrics_token_env: str = DEFAULT_METRICS_TOKEN_ENV,
) -> Callable[..., Any]:
    """Build a FastAPI endpoint callable for `/metrics`.

    Authentication policy:
    - If `auth_dependency` is provided, FastAPI resolves it via `Depends(auth_dependency)` (e.g., admin auth).
    - Otherwise, if `AIAGENT_METRICS_TOKEN` (or `AIAGENT_METRICS_TOKEN_FILE`) is set, the caller must present
      a matching `Authorization: Bearer <token>` or `X-Metrics-Token: <token>` header (401 on mismatch/missing).
    - Otherwise, if `AIAGENT_PROFILE == "production"`, requests are rejected with 403 Forbidden (fail-closed)
      so `/metrics` is never exposed unauthenticated in production by default.
    - In `development` / `test` with no token or dependency configured, `/metrics` is accessible directly.
    """
    from fastapi import Depends, HTTPException, Request, Response

    def _render() -> Response:
        return Response(content=render_prometheus(registry), media_type=PROMETHEUS_CONTENT_TYPE)

    if auth_dependency is not None:

        async def metrics_endpoint_with_auth(_auth: Any) -> Any:
            return _render()

        metrics_endpoint_with_auth.__annotations__ = {
            "_auth": Annotated[Any, Depends(auth_dependency)],
            "return": Response,
        }
        return metrics_endpoint_with_auth

    async def metrics_endpoint(request: Any) -> Any:
        expected = _load_metrics_token(metrics_token_env)
        if expected is not None:
            presented = _extract_presented_token(request.headers)
            if not presented or not hmac.compare_digest(presented, expected):
                raise HTTPException(status_code=401, detail="invalid or missing metrics token")
            return _render()

        eff_profile = config.profile()
        if eff_profile == "production":
            raise HTTPException(
                status_code=403,
                detail="metrics endpoint requires authentication in production",
            )
        return _render()

    metrics_endpoint.__annotations__ = {"request": Request, "return": Response}
    return metrics_endpoint
