# Benchmark Results — TwiFork vs. twscrape Head-to-Head Parity (R3)

- **Environment**: Linux x86_64 sandbox, CPython `3.13.18`, `twifork==2.5.0`, `twscrape==0.21.1`
- **Test Mode**: **Offline deterministic fixed fixture** (60 raw posts across 3 pages of 20, including 2 deliberate duplicate `post_id`s, `>2^53` snowflake IDs, and deliberate missing `like_count`/`view_count`/`bookmark_count` fields). **Zero live X network calls** (live accuracy/latency remains gated under `external-gates.md`).

## 1. Measured Comparison Table

| Metric | TwiFork (`2.5.0`) | twscrape (`0.21.1`) | Parity / Notes |
|---|---|---|---|
| Normalized Post Parity (`post_id`, `text`, `metrics`) | 58 / 58 | 58 / 58 | **100% exact parity** |
| Duplicate Rate (deduped / raw) | 2 / 60 (3.33%) | 2 / 60 (3.33%) | Identical ID-based dedup |
| Missing Field Preservation (`missing_fields` total) | 83 / 83 | 83 / 83 | 0 fabricated zeros |
| Pages Read | 3 (explicit cursor paging) | 1 (async generator stream) | Both respect `budget.max_posts` & `budget.max_pages` |
| Wall-Clock Time (ms) | `790.18 ms` | `3.92 ms` | TwiFork includes `twikit.Client` + `httpx.AsyncClient` per-call init overhead |
| CPU Time (ms) | `789.18 ms` | `3.92 ms` | Measured via `time.process_time()` |
| Peak Traced Python RAM (`tracemalloc`) | `10,360.0 KiB` | `236.2 KiB` | Fixture-level in-process allocation |
| Cancellation Responsiveness (`cancel_event.set()`) | `0.99 ms` (`CANCELLED`) | `1.56 ms` (`CANCELLED`) | Both fail-closed immediately before network dispatch |
| Error Recovery (429/403/mid-page fault) | Partial result attached, fail-closed | Partial result attached, zero rotation, fail-closed | Verified in `test_x_v2_r2_twifork.py` & `test_x_v2_r3_twscrape.py` |

## 2. Interpretation & Caveats

- Offline fixture benchmarks confirm **100% normalized schema parity**, deterministic deduplication, strict `>2^53` ID string preservation, sub-2ms cancellation responsiveness, and zero fabricated metrics across both providers.
- **No prior assumption of live superiority**: Live X search recall, pagination depth, rate limits, and Cloudflare TLS behavior are **not** measured here and are tracked separately in `external-gates.md` (requires written X permission and authorized test account).
