"""Load test for the critical path, POST /v1/ask, against a running API. Reproducible: a fixed, seeded mix of the
evaluation questions, a fixed number of concurrent clients, and the results written to docs/evidence/.

    python scripts/loadtest.py --url http://127.0.0.1:8000 --token $TANT_READ_TOKEN --clients 4 --requests 200

Latency budget (DECISIONS.md): p95 under 2 s for /v1/ask with 4 concurrent clients on one API process.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import threading
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))], 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--token", required=True)
    ap.add_argument("--clients", type=int, default=4)
    ap.add_argument("--requests", type=int, default=200)
    ap.add_argument("--questions", type=Path, default=REPO / "eval" / "real_questions.jsonl")
    ap.add_argument("--out", type=Path, default=REPO / "docs" / "evidence" / "loadtest.json")
    args = ap.parse_args()
    qs = [json.loads(x)["question"] for x in args.questions.read_text("utf-8").splitlines() if x.strip()]
    rng = random.Random(5)
    work = [rng.choice(qs) for _ in range(args.requests)]
    lock = threading.Lock()
    lat: list[float] = []
    statuses: dict[str, int] = {}

    def client() -> None:
        with httpx.Client(base_url=args.url, headers={"Authorization": f"Bearer {args.token}"}, timeout=60) as c:
            while True:
                with lock:
                    if not work:
                        return
                    q = work.pop()
                t0 = time.perf_counter()
                try:
                    r = c.post("/v1/ask", json={"question": q})
                    key = str(r.status_code) + ("" if r.status_code != 200 else f":{r.json()['status']}")
                except httpx.HTTPError as exc:
                    key = type(exc).__name__
                ms = (time.perf_counter() - t0) * 1000
                with lock:
                    lat.append(ms)
                    statuses[key] = statuses.get(key, 0) + 1

    started = time.perf_counter()
    threads = [threading.Thread(target=client) for _ in range(args.clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - started
    res = {"endpoint": "POST /v1/ask", "clients": args.clients, "requests": len(lat), "wall_s": round(wall, 1),
           "throughput_rps": round(len(lat) / wall, 2), "statuses": statuses,
           "latency_ms": {"p50": pct(lat, 50), "p95": pct(lat, 95), "p99": pct(lat, 99),
                          "mean": round(statistics.fmean(lat), 1), "max": round(max(lat), 1)}}  # fmt: skip
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
