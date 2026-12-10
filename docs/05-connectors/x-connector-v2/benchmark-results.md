# Fair Cold/Warm Benchmark Re-Evaluation (Offline Deterministic Fixtures)

Measured on symmetric deterministic client doubles (50 warm iterations, identical single-post `SearchTimeline` normalization, policy gate, and cancellation check):

| Provider | Cold (ms) | Warm Median (ms) | Warm p95 (ms) | Cancel (ms) | CPU Total (ms) | RSS Delta (KB) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `twifork` (2.5.0) | 1.933 | 0.047 | 0.073 | 0.016 | 4.617 | 0 |
| `twscrape` (0.21.1) | 0.237 | 0.051 | 0.070 | 0.013 | 2.994 | 128 |

*Note: Live X network latency, GraphQL query-id handshake (`X-Client-Transaction-Id`), and upstream rate-limit backoff remain gated behind External Verification Gates.*
