# API latency

Measured with `scripts/benchmark.py` against `http://127.0.0.1:8018` (2026-10-22).

| Request | Requests | Concurrent clients | p50 ms | p95 ms | max ms | Requests/s |
|---|---|---|---|---|---|---|
| valuation | 40 | 1 | 336 | 454 | 522 | 2.9 |
| valuation | 40 | 8 | 1047 | 1479 | 1537 | 7.2 |
| comparables (ford f150, the largest model) | 40 | 1 | 171 | 218 | 361 | 5.7 |
| comparables (ford f150, the largest model) | 40 | 8 | 727 | 1475 | 1560 | 9.2 |
