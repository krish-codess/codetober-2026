"""Raw files to validated Parquet. Raw inputs are never modified; every output is a pure function of them.

Both sources (the real Amazon Reviews 2023 dump and the synthetic generator) land the same file shapes in
raw/<source>/, so everything from here on is source-agnostic:
  interactions*.csv.gz   user_id,parent_asin,rating,timestamp(epoch ms)   any number of files, any order
  meta*.jsonl.gz         one JSON object per line, Amazon 2023 metadata schema

Rows that fail validation go to quarantine/<source>/ with a reason code; nothing is dropped silently.
Exact duplicate events are collapsed (they are the same fact) and counted.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import re
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from reco.config import log

logger = logging.getLogger(__name__)

ASIN = re.compile(r"^[A-Z0-9]{10}$")
NUM = re.compile(r"\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?")
MAX_TITLE = 400
MAX_PRICE_CENTS = 10_000_000  # $100k; anything above is a data error in this catalog
EARLIEST = "1997-01-01"  # Amazon's first reviews; earlier timestamps are corrupt

ITEM_SCHEMA = pa.schema(
    [
        ("asin", pa.string()),
        ("title", pa.string()),
        ("store", pa.string()),
        ("main_category", pa.string()),
        ("category_path", pa.list_(pa.string())),
        ("price_cents", pa.int32()),
        ("first_available", pa.date32()),
        ("n_images", pa.int16()),
        ("filled", pa.int8()),  # count of populated content fields, used to pick among duplicate records
    ]
)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _inputs_digest(paths: list[Path]) -> str:
    return hashlib.sha256("".join(f"{p.name}:{sha256(p)}" for p in sorted(paths)).encode()).hexdigest()


def parse_price(v: Any) -> int | None:
    """Amazon 2023 prices are floats, numeric strings, ranges ("$12.99 - $15.99"), or junk ("—"). Ranges take the
    low end; junk, zero, negative and absurd values become NULL."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        x = float(v)
    elif isinstance(v, str):
        m = NUM.search(v)
        if not m:
            return None
        x = float(m.group(0).replace(",", ""))
    else:
        return None
    cents = round(x * 100)
    return cents if 0 < cents <= MAX_PRICE_CENTS else None


def parse_date(v: Any) -> date | None:
    if not isinstance(v, str):
        return None
    try:
        d = datetime.strptime(v.strip(), "%B %d, %Y").date()
    except ValueError:
        return None
    return d if date(1990, 1, 1) <= d <= date.today() else None


def clean_item(rec: Any) -> tuple[dict[str, Any] | None, str | None]:
    """One metadata record to a clean row, or (None, reason) for quarantine."""
    if not isinstance(rec, dict):
        return None, "not_an_object"
    asin = rec.get("parent_asin")
    if not isinstance(asin, str) or not ASIN.match(asin.strip()):
        return None, "bad_asin"
    title = rec.get("title")
    title = " ".join(title.split())[:MAX_TITLE] if isinstance(title, str) and title.strip() else None
    store = rec.get("store")
    store = store.strip()[:200] if isinstance(store, str) and store.strip() else None
    main = rec.get("main_category")
    main = main.strip()[:100] if isinstance(main, str) and main.strip() else None
    cats = rec.get("categories")
    cats = [c.strip()[:100] for c in cats if isinstance(c, str) and c.strip()][:8] if isinstance(cats, list) else []
    details: dict[str, Any] = rec["details"] if isinstance(rec.get("details"), dict) else {}
    images = rec.get("images")
    row = {
        "asin": asin.strip(),
        "title": title,
        "store": store,
        "main_category": main,
        "category_path": cats or None,
        "price_cents": parse_price(rec.get("price")),
        "first_available": parse_date(details.get("Date First Available")),
        "n_images": min(len(images), 100) if isinstance(images, list) else 0,
    }
    row["filled"] = sum(row[k] is not None for k in ("title", "store", "main_category", "category_path", "price_cents"))
    return row, None


def ingest_items(paths: list[Path], out_dir: Path, quarantine_dir: Path, tmp_dir: Path) -> dict[str, int]:
    """Stream every metadata file, validate per record, then keep one record per asin (the most complete; ties go
    to the later line, which is how a re-sent record supersedes an earlier one)."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    staged = tmp_dir / "items-staged.parquet"
    q_path = quarantine_dir / "items.jsonl"
    counts = {"lines": 0, "quarantined": 0}
    writer = pq.ParquetWriter(staged, ITEM_SCHEMA.append(pa.field("seq", pa.int64())))
    batch: list[dict[str, Any]] = []
    with q_path.open("w", encoding="utf-8", newline="\n") as qf:
        for path in sorted(paths):
            with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
                for line in f:
                    counts["lines"] += 1
                    try:
                        row, reason = clean_item(json.loads(line))
                    except json.JSONDecodeError:
                        row, reason = None, "invalid_json"
                    if row is None:
                        counts["quarantined"] += 1
                        counts[f"q_{reason}"] = counts.get(f"q_{reason}", 0) + 1
                        qf.write(json.dumps({"file": path.name, "reason": reason, "line": line[:2000]}) + "\n")
                        continue
                    row["seq"] = counts["lines"]
                    batch.append(row)
                    if len(batch) >= 50_000:
                        writer.write_batch(pa.RecordBatch.from_pylist(batch, schema=writer.schema))
                        batch.clear()
    if batch:
        writer.write_batch(pa.RecordBatch.from_pylist(batch, schema=writer.schema))
    writer.close()
    con = duckdb.connect()
    con.execute(
        "SET enable_progress_bar=false; SET memory_limit='1GB'; SET threads=4; SET preserve_insertion_order=false"
    )
    con.execute(f"SET temp_directory='{tmp_dir.as_posix()}'")
    final = out_dir / "items.parquet"
    con.execute(
        f"""COPY (SELECT * EXCLUDE (seq, rn) FROM (
                SELECT *, row_number() OVER (PARTITION BY asin ORDER BY filled DESC, seq DESC) rn FROM read_parquet(?))
              WHERE rn = 1 ORDER BY asin) TO '{final.as_posix()}' (FORMAT parquet, COMPRESSION zstd)""",
        [str(staged)],
    )
    counts["staged"] = con.execute("SELECT count(*) FROM read_parquet(?)", [str(staged)]).fetchone()[0]  # type: ignore[index]
    counts["items"] = con.execute("SELECT count(*) FROM read_parquet(?)", [str(final)]).fetchone()[0]  # type: ignore[index]
    counts["duplicate_records"] = counts["staged"] - counts["items"]
    staged.unlink()
    return counts


def ingest_interactions(
    paths: list[Path], out_dir: Path, quarantine_dir: Path, tmp_dir: Path, memory: str
) -> dict[str, int]:
    """Validate in SQL with explicit reason codes, quarantine the failures, collapse exact duplicates."""
    con = duckdb.connect()
    con.execute(
        f"SET enable_progress_bar=false; SET memory_limit='{memory}'; SET threads=4; SET preserve_insertion_order=false"
    )
    con.execute(f"SET temp_directory='{tmp_dir.as_posix()}'")
    files = ", ".join("'" + p.as_posix().replace("'", "''") + "'" for p in sorted(paths))
    con.execute(
        f"""CREATE TEMP VIEW raw AS
            SELECT user_id, parent_asin, rating, "timestamp" AS ts_raw, parse_filename(filename) AS arrived_in
            FROM read_csv([{files}], header=true, all_varchar=true, filename=true, null_padding=true, strict_mode=false)"""
    )
    # Epoch seconds instead of ms appear in re-exported feeds; normalise them rather than reject (counted below).
    con.execute(
        f"""CREATE TEMP VIEW checked AS
            SELECT *, CASE
                WHEN user_id IS NULL OR trim(user_id) = '' THEN 'missing_user'
                WHEN length(user_id) > 64 THEN 'bad_user'
                WHEN parent_asin IS NULL OR NOT regexp_full_match(trim(parent_asin), '[A-Z0-9]{{10}}') THEN 'bad_asin'
                WHEN try_cast(rating AS DOUBLE) IS NULL OR try_cast(rating AS DOUBLE) NOT IN (1, 2, 3, 4, 5) THEN 'bad_rating'
                WHEN ts_ms IS NULL THEN 'bad_timestamp'
                WHEN ts_ms < epoch_ms(TIMESTAMP '{EARLIEST}') THEN 'timestamp_too_early'
                WHEN ts_ms > epoch_ms(now()::TIMESTAMP + INTERVAL 1 DAY) THEN 'timestamp_in_future'
                ELSE NULL END AS reason
            FROM (SELECT *, CASE WHEN try_cast(ts_raw AS BIGINT) < 100000000000 THEN try_cast(ts_raw AS BIGINT) * 1000
                                 ELSE try_cast(ts_raw AS BIGINT) END AS ts_ms,
                         try_cast(ts_raw AS BIGINT) < 100000000000 AS was_seconds
                  FROM raw)"""
    )
    q = quarantine_dir / "interactions.parquet"
    con.execute(
        f"COPY (SELECT * EXCLUDE (ts_ms, was_seconds) FROM checked WHERE reason IS NOT NULL) TO '{q.as_posix()}' (FORMAT parquet)"
    )
    out = out_dir / "interactions.parquet"
    con.execute(
        f"""COPY (
              SELECT trim(user_id) AS user_id, trim(parent_asin) AS asin, CAST(CAST(rating AS DOUBLE) AS TINYINT) AS rating,
                     make_timestamp(ts_ms * 1000) AS event_ts, min(arrived_in) AS arrived_in
              FROM checked WHERE reason IS NULL GROUP BY ALL ORDER BY event_ts, user_id, asin)
            TO '{out.as_posix()}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 1000000)"""
    )
    counts: dict[str, int] = {}
    counts["rows"] = con.execute("SELECT count(*) FROM raw").fetchone()[0]  # type: ignore[index]
    for reason, n in con.execute(
        f"SELECT reason, count(*) FROM read_parquet('{q.as_posix()}') GROUP BY 1 ORDER BY 1"
    ).fetchall():
        counts[f"q_{reason}"] = n
    counts["quarantined"] = sum(v for k, v in counts.items() if k.startswith("q_"))
    counts["seconds_normalised"] = con.execute(
        "SELECT count(*) FROM checked WHERE reason IS NULL AND was_seconds"
    ).fetchone()[0]  # type: ignore[index]
    counts["events"] = con.execute(f"SELECT count(*) FROM read_parquet('{out.as_posix()}')").fetchone()[0]  # type: ignore[index]
    counts["exact_duplicates"] = counts["rows"] - counts["quarantined"] - counts["events"]
    return counts


def run(raw_dir: Path, parquet_dir: Path, quarantine_dir: Path, memory: str, force: bool = False) -> dict[str, Any]:
    """Idempotent: if the raw inputs hash to what the last run recorded, nothing is redone."""
    inter = sorted(raw_dir.glob("interactions*.csv.gz"))
    meta = sorted(raw_dir.glob("meta*.jsonl.gz"))
    if not inter or not meta:
        raise SystemExit(f"{raw_dir} needs interactions*.csv.gz and meta*.jsonl.gz (run `reco fetch` or `reco synth`)")
    parquet_dir.mkdir(parents=True, exist_ok=True)
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = parquet_dir / "_ingest.json"
    digest = _inputs_digest(inter + meta)
    if not force and manifest_path.exists() and json.loads(manifest_path.read_text())["inputs_sha256"] == digest:
        log(logger, "ingest: inputs unchanged, nothing to do", inputs_sha256=digest)
        return json.loads(manifest_path.read_text())
    t0 = time.time()
    tmp = parquet_dir / "_tmp"
    items = ingest_items(meta, parquet_dir, quarantine_dir, tmp)
    log(logger, "ingest: items", **items)
    events = ingest_interactions(inter, parquet_dir, quarantine_dir, tmp, memory)
    log(logger, "ingest: interactions", **events)
    manifest = {
        "inputs_sha256": digest,
        "inputs": [p.name for p in inter + meta],
        "items": items,
        "interactions": events,
        "seconds": round(time.time() - t0, 1),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    return manifest
