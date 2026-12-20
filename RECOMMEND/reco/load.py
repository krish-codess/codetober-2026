"""Seed PostgreSQL from the validated Parquet and the stable id maps. Idempotent twice over: a stage whose inputs
hash matches a recorded ingest run is skipped, and every insert is ON CONFLICT DO NOTHING, so a re-run after a
crash, or a new raw batch overlapping an old one (late arrivals), only adds what is missing. Each stage is one
transaction: it lands completely or not at all."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

import duckdb
import psycopg

from reco.config import log

logger = logging.getLogger(__name__)

STAGES = {
    "users": (
        "SELECT idx, user_id FROM read_parquet('{ids}/users.parquet') ORDER BY idx",
        "CREATE TEMP TABLE stage (user_id bigint, external_id text) ON COMMIT DROP",
        """INSERT INTO users (user_id, external_id) SELECT user_id, external_id FROM stage
           ON CONFLICT DO NOTHING""",
    ),
    "items": (
        """SELECT m.idx, m.asin, c.title, c.store,
                  CASE WHEN c.category_path IS NULL THEN NULL
                       ELSE '{{' || array_to_string(list_transform(c.category_path,
                            x -> '"' || replace(replace(x, '\\', '\\\\'), '"', '\\"') || '"'), ',') || '}}' END,
                  c.price_cents, c.first_available,
                  coalesce(c.title IS NOT NULL OR c.store IS NOT NULL OR c.category_path IS NOT NULL, false)
           FROM read_parquet('{ids}/items.parquet') m LEFT JOIN read_parquet('{pq}/items.parquet') c USING (asin)
           ORDER BY m.idx""",
        """CREATE TEMP TABLE stage (item_id bigint, asin text, title text, store text, category_path text[],
                                    price_cents integer, first_available date, has_metadata boolean) ON COMMIT DROP""",
        """INSERT INTO items (item_id, asin, title, store, category_path, price_cents, first_available, has_metadata,
                              source)
           SELECT item_id, asin, title, store, category_path, price_cents, first_available, has_metadata, 'catalog'
           FROM stage ON CONFLICT DO NOTHING""",
    ),
    "interactions": (
        """SELECT u.idx, strftime(e.event_ts, '%Y-%m-%d %H:%M:%S.%g+00'), i.idx, e.rating
           FROM read_parquet('{pq}/interactions.parquet') e
           JOIN read_parquet('{ids}/users.parquet') u USING (user_id)
           JOIN read_parquet('{ids}/items.parquet') i USING (asin)""",
        "CREATE TEMP TABLE stage (user_id bigint, event_ts timestamptz, item_id bigint, rating smallint) ON COMMIT DROP",
        """INSERT INTO interactions (user_id, event_ts, item_id, rating, source)
           SELECT user_id, event_ts, item_id, rating, 'catalog' FROM stage ON CONFLICT DO NOTHING""",
    ),
}


def _digest(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(p.name.encode())
        h.update(str(p.stat().st_size).encode())
        h.update(str(p.stat().st_mtime_ns).encode())
    return h.hexdigest()


def run(source: str, parquet_dir: Path, ids_dir: Path, tmp_dir: Path, database_url: str, memory: str) -> dict:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET enable_progress_bar=false; SET memory_limit='{memory}'; SET threads=4")
    inputs = {
        "users": [ids_dir / "users.parquet"],
        "items": [ids_dir / "items.parquet", parquet_dir / "items.parquet"],
        "interactions": [parquet_dir / "interactions.parquet", ids_dir / "users.parquet", ids_dir / "items.parquet"],
    }
    report: dict[str, object] = {}
    with psycopg.connect(database_url, autocommit=False) as db:
        for stage, (select, create, insert) in STAGES.items():
            digest = _digest(inputs[stage])
            done = db.execute(
                "SELECT rows_loaded FROM ingest_runs WHERE source = %s AND stage = %s AND inputs_sha256 = %s",
                (source, stage, digest),
            ).fetchone()
            if done:
                report[stage] = "unchanged"
                continue
            started = db.execute("SELECT clock_timestamp()").fetchone()[0]  # type: ignore[index]
            t0 = time.time()
            csv = tmp_dir / f"{stage}.csv"
            con.execute(
                f"COPY ({select.format(ids=ids_dir.as_posix(), pq=parquet_dir.as_posix())}) TO '{csv.as_posix()}' "  # noqa: S608
                "(FORMAT csv, HEADER false)"
            )
            with db.cursor() as cur:
                cur.execute(create)
                with csv.open("rb") as f, cur.copy("COPY stage FROM STDIN (FORMAT csv)") as cp:
                    while block := f.read(1 << 20):
                        cp.write(block)
                rows_in = cur.execute("SELECT count(*) FROM stage").fetchone()[0]  # type: ignore[index]
                loaded = cur.execute(insert).rowcount
                cur.execute(
                    """INSERT INTO ingest_runs (source, stage, inputs_sha256, rows_in, rows_loaded, rows_skipped,
                                                details, started_at, finished_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, clock_timestamp())""",
                    (source, stage, digest, rows_in, loaded, rows_in - loaded,
                     json.dumps({"seconds": round(time.time() - t0, 1)}), started),
                )  # fmt: skip
            db.commit()
            csv.unlink()
            report[stage] = {"rows_in": rows_in, "loaded": loaded, "seconds": round(time.time() - t0, 1)}
            log(logger, "load: stage done", stage=stage, rows_in=rows_in, loaded=loaded)
        # API-created rows take ids after the catalog's
        db.execute("SELECT setval('item_id_seq', greatest((SELECT coalesce(max(item_id), 0) FROM items), 0))")
        db.execute("SELECT setval('user_id_seq', greatest((SELECT coalesce(max(user_id), 0) FROM users), 0))")
        db.commit()
    return report
