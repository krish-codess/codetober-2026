"""Measure API latency and throughput over HTTP against a running server; writes a markdown table.

    python scripts/benchmark.py http://127.0.0.1:8000 <read-token> --out docs/evidence/api-latency.md

Valuations use a fresh Idempotency-Key each time, so every request does the full work (features, applicability,
prediction, SHAP, insert). Cars vary in make, model, year and mileage.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CARS = [
    {"make": "toyota", "model": "camry le", "year": 2015, "odometer": 80000, "condition": "good"},
    {"make": "ford", "model": "f-150 xlt", "year": 2017, "odometer": 60000, "condition": "excellent", "state": "tx"},
    {"make": "honda", "model": "civic ex", "year": 2012, "odometer": 120000},
    {"make": "chevrolet", "model": "silverado 1500 lt", "year": 2014, "odometer": 110000, "drive": "4wd"},
    {"make": "bmw", "model": "328i", "year": 2013, "odometer": 90000, "condition": "good"},
    {"make": "jeep", "model": "wrangler sport", "year": 2018, "odometer": 30000},
]


def call(base: str, token: str, method: str, path: str, body: dict | None = None) -> float:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Idempotency-Key": f"bench-{uuid.uuid4()}",
    }
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)  # noqa: S310
    started = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
        resp.read()
        assert resp.status in (200, 201), resp.status
    return (time.perf_counter() - started) * 1000


def run(base: str, token: str, label: str, fn, n: int, workers: int) -> dict:  # type: ignore[no-untyped-def]
    started = time.perf_counter()
    with ThreadPoolExecutor(workers) as pool:
        ms = sorted(pool.map(lambda i: fn(i), range(n)))
    wall = time.perf_counter() - started
    return {
        "label": label, "n": n, "workers": workers, "p50": statistics.median(ms), "p95": ms[int(0.95 * (n - 1))],
        "max": ms[-1], "per_second": n / wall,
    }  # fmt: skip


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("base")
    p.add_argument("token")
    p.add_argument("--n", type=int, default=200)
    p.add_argument("--out", type=Path)
    a = p.parse_args()

    def valuation(i: int) -> float:
        return call(a.base, a.token, "POST", "/v1/valuations", CARS[i % len(CARS)])

    def comparables(i: int) -> float:
        return call(
            a.base, a.token, "GET", "/v1/comparables?make=ford&model_base=f150&year=2015&odometer=80000&limit=10"
        )

    # one untimed request first: the model is warmed at startup, but connection setup should not count
    valuation(0)
    rows = [
        run(a.base, a.token, "valuation", valuation, a.n, 1),
        run(a.base, a.token, "valuation", valuation, a.n, 8),
        run(a.base, a.token, "comparables (ford f150, the largest model)", comparables, a.n, 1),
        run(a.base, a.token, "comparables (ford f150, the largest model)", comparables, a.n, 8),
    ]
    lines = [
        "| Request | Requests | Concurrent clients | p50 ms | p95 ms | max ms | Requests/s |",
        "|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {r['label']} | {r['n']} | {r['workers']} | {r['p50']:.0f} | {r['p95']:.0f} | {r['max']:.0f} | {r['per_second']:.1f} |"
        for r in rows
    ]
    table = "\n".join(lines)
    print(table)
    if a.out:
        a.out.write_text(
            f"# API latency\n\nMeasured with `scripts/benchmark.py` against `{a.base}` ({time.strftime('%Y-%m-%d')}).\n\n{table}\n"
        )


if __name__ == "__main__":
    main()
