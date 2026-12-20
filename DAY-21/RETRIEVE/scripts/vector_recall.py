"""HNSW recall against exact search, and what each ef_search costs, for both vector indexes.

Queries are the evaluation questions (what the indexes actually serve). Exact top-k comes from the same ORDER BY
with index scans disabled. Written to docs/evidence/vector_recall.json.

    python scripts/vector_recall.py
"""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

import psycopg

from tant import config, embed

REPO = Path(__file__).resolve().parent.parent
K = 10
EF = [10, 20, 40, 100, 200]


def main() -> None:
    s = config.load()
    qs = [
        json.loads(x)["question"]
        for x in (s.data_dir / "generated" / "questions.jsonl").read_text("utf-8").splitlines()
    ]
    qs += [json.loads(x)["question"] for x in (REPO / "eval" / "real_questions.jsonl").read_text("utf-8").splitlines()]
    vecs = [embed.literal(embed.query(q, s.embed_model, s.model_dir)) for q in qs]
    out: dict[str, object] = {"k": K, "queries": len(vecs)}
    with psycopg.connect(s.api_database_url, autocommit=True) as conn:
        for table in ("extracted_table", "text_chunk"):
            sql = f"SELECT id FROM {table} ORDER BY embedding <=> %s::vector LIMIT {K}"  # noqa: S608 - fixed names
            conn.execute("SET enable_indexscan = off")
            exact = []
            t_exact = []
            for v in vecs:
                t0 = time.perf_counter()
                exact.append({r[0] for r in conn.execute(sql, (v,)).fetchall()})
                t_exact.append((time.perf_counter() - t0) * 1000)
            conn.execute("SET enable_indexscan = on")
            rows = conn.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608
            res: dict[str, object] = {"rows": rows[0] if rows else 0,
                                      "exact_ms_p50": round(statistics.median(t_exact), 2)}  # fmt: skip
            for ef in EF:
                conn.execute(f"SET hnsw.ef_search = {ef}")
                hits, times = [], []
                for v, ex in zip(vecs, exact, strict=True):
                    t0 = time.perf_counter()
                    got = {r[0] for r in conn.execute(sql, (v,)).fetchall()}
                    times.append((time.perf_counter() - t0) * 1000)
                    hits.append(len(got & ex) / K)
                res[f"ef_search={ef}"] = {"recall_at_10": round(statistics.fmean(hits), 4),
                                          "min_recall": round(min(hits), 2),
                                          "ms_p50": round(statistics.median(times), 2)}  # fmt: skip
            out[table] = res
            print(table, json.dumps(res))
    (REPO / "docs" / "evidence" / "vector_recall.json").write_text(json.dumps(out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
