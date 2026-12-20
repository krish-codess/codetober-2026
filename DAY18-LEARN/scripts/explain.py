"""Capture EXPLAIN (ANALYZE, BUFFERS) for every query an index exists to serve, against a loaded database.

    python scripts/explain.py --source craigslist [--out docs/evidence/explain]

Each file states the query, the index it should use, and the plan PostgreSQL actually chose with real timings.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from carprice import config, db
from carprice.api import _served  # noqa: F401 - imported so a renamed query breaks this script loudly
from carprice.train import LOAD

QUERIES = {
    "comparables": (
        "listing_features_comparables (source_id, model_base): the comparable-listings lookup for one model",
        """WITH cars AS (
  SELECT DISTINCT ON (l.vehicle_key) l.listing_id, l.posted_at, l.price, l.year, l.odometer, l.condition, f.trim,
         l.state, l.region, (abs(l.year - 2015) + coalesce(abs(l.odometer - 80000) / 25000.0, 1.0))::float8 AS distance
  FROM listing_features f JOIN listing l USING (source_id, listing_id)
  WHERE f.source_id = %(source)s AND f.model_base = 'camry' AND l.make = 'toyota' AND l.year BETWEEN 2012 AND 2018
  ORDER BY l.vehicle_key, l.posted_at DESC)
SELECT * FROM cars ORDER BY distance, listing_id LIMIT 11""",
    ),
    "comparables_biggest_model": (
        "the same lookup for the most-listed model (ford f150): the worst case",
        """WITH cars AS (
  SELECT DISTINCT ON (l.vehicle_key) l.listing_id, l.price,
         (abs(l.year - 2015) + coalesce(abs(l.odometer - 80000) / 25000.0, 1.0))::float8 AS distance
  FROM listing_features f JOIN listing l USING (source_id, listing_id)
  WHERE f.source_id = %(source)s AND f.model_base = 'f150' AND l.make = 'ford' AND l.year BETWEEN 2012 AND 2018
  ORDER BY l.vehicle_key, l.posted_at DESC)
SELECT * FROM cars ORDER BY distance, listing_id LIMIT 11""",
    ),
    "partition_rebuild": (
        "listing_by_day (source_id, posted_day): reading one posting day to rebuild its features",
        "SELECT listing_id, posted_at, year, make, model, odometer, cylinders, condition FROM listing"
        " WHERE source_id = %(source)s AND posted_day = '2021-04-20'",
    ),
    "served_model": (
        "model_version_serving (source_id, finished_at DESC) WHERE status = 'complete': which model to serve",
        "SELECT * FROM model_version WHERE source_id = %(source)s AND status = 'complete' ORDER BY finished_at DESC LIMIT 1",
    ),
    "drift_history": (
        "drift_check_by_model (model_id, checked_at DESC, id DESC): a model's drift checks, newest first",
        "SELECT * FROM drift_check WHERE model_id = (SELECT id FROM model_version ORDER BY started_at DESC LIMIT 1)"
        " ORDER BY checked_at DESC, id DESC LIMIT 21",
    ),
    "training_load": (
        "listing PK + listing_features PK, hash join: every vehicle once at its first listing (the training read)",
        LOAD.replace("%s", "%(source)s", 1).replace("%s", "'infinity'"),
    ),
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="craigslist")
    parser.add_argument("--out", type=Path, default=Path("docs/evidence/explain"))
    args = parser.parse_args()
    settings = config.load()
    args.out.mkdir(parents=True, exist_ok=True)
    with db.connect(settings.batch_database_url) as conn:
        source = conn.execute("SELECT id FROM source WHERE name = %s", [args.source]).fetchone()
        assert source is not None, f"no source {args.source}"
        rows = conn.execute("SELECT count(*) AS n FROM listing WHERE source_id = %s", [source["id"]]).fetchone()
        for name, (why, sql) in QUERIES.items():
            plan = conn.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, {"source": source["id"]}).fetchall()  # type: ignore[call-overload]
            text = "\n".join(r["QUERY PLAN"] for r in plan)
            (args.out / f"{name}.txt").write_text(
                f"-- Serves: {why}\n-- Data: source {args.source!r}, {rows['n'] if rows else 0:,} listings\n\n{sql};\n\n{text}\n"
            )
            print(f"{name:28} {text.splitlines()[-1].strip()}")


if __name__ == "__main__":
    main()
