"""Ingestion: raw file -> immutable copy -> extracted tables -> Parquet + catalog + embeddings, or quarantine.

Stages, each safe to repeat:
  receive   hash the bytes; a file already seen (same sha256) is skipped, so re-running is a no-op
  store     copy to raw/<sha[:2]>/<sha><ext>, write-once; every derived output can be rebuilt from it
  extract   grids -> typed tables (tant.extract); a table that fails validation goes to quarantine with why
  write     one typed and one as-published Parquet file per table, written to a temp name then renamed
  catalog   one transaction per file: file, tables, columns, baseline text chunks, quarantine, supersession
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq

from tant import db, embed, extract, grid
from tant.config import Settings, log

logger = logging.getLogger("tant.ingest")

MEDIA = {".xlsx": "xlsx", ".xlsm": "xlsx", ".csv": "csv", ".tsv": "tsv", ".txt": "csv", ".html": "html", ".htm": "html"}
MAX_FILE_BYTES = 50 * 1024 * 1024
ROW_GROUP_ROWS = 64_000  # small tables are one row group; the ledger seed gets several, so pushdown can skip some
CHUNK_ROWS = 8
ARROW = {"int": pa.int64(), "float": pa.float64(), "date": pa.date32(), "text": pa.string(), "bool": pa.bool_()}
_MONTHS = r"january|february|march|april|may|june|july|august|september|october|november|december"


@dataclass
class FileResult:
    filename: str
    sha256: str
    status: str  # extracted | partially_extracted | quarantined | duplicate
    tables: list[int]
    quarantined: int
    source_file_id: int | None = None


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def table_key(t: extract.Table, filename: str) -> tuple[str, int | None, bool]:
    """Logical identity across vintages and restatements: the title without its dates, plus the first year covered.

    "Annual Estimates ... July 1, 2023" and "... July 1, 2024" are one table in two vintages; a statement for
    FY2021-22 and one for FY2023-24 share a title but cover different years, so they are two tables."""
    restated = bool(re.search(r"\brestated\b|\brevised\b", t.title, re.IGNORECASE))
    base = re.sub(r"\((restated|revised)\)|\brestated\b|\brevised\b", " ", t.title.lower())
    base = re.sub(rf"\b(1[89]|2[01])\d\d\b|\b({_MONTHS})\b|\b\d{{1,2}}\b", " ", base)
    base = re.sub(r"[^a-z0-9]+", " ", base).strip()
    title_years = [int(y) for y in re.findall(r"\b((?:18|19|20|21)\d\d)\b", t.title)]
    years = _years(t)
    vintage = max(title_years) if title_years else (max(years) if years else None)
    first = min(years) if years else None
    if not base:
        base = f"{filename}#{t.sheet}#{t.block}".lower()
    return (f"{base}|{first}" if first is not None else base), vintage, restated


def _years(t: extract.Table) -> list[int]:
    for i, c in enumerate(t.columns):
        if c.semantic == "year" and c.dtype == "int":
            # A "Season" column of 1..7 can look like years to the extractor; only calendar years count here
            # (the schema's CHECK on vintage is 1800..2200).
            return [v for row in t.rows if isinstance(v := row[i], int) and 1800 <= v <= 2200]
    return []


def summary(t: extract.Table, filename: str, title: str) -> str:
    """What stage-1 retrieval matches against: names, units, labels and ranges, never the whole table."""
    parts = [title, f"Source: {filename}" + (f", sheet {t.sheet}" if t.sheet else "")]
    cols = []
    for c in t.columns:
        if c.semantic in ("flag", "scale", "level"):
            continue
        unit = f" ({c.unit}{'' if c.scale == 1 else f' x{c.scale:g}'})" if c.unit or c.scale != 1 else ""
        cols.append(f"{c.name}{unit}")
    parts.append("Columns: " + "; ".join(cols))
    for i, c in enumerate(t.columns):
        if c.dtype == "text" and c.semantic not in ("unit",):
            values = [v for v in (row[i] for row in t.rows) if isinstance(v, str)]
            top = [v for v, _ in Counter(values).most_common(40 if c.semantic == "label" else 12)]
            if top:
                parts.append(f"{c.name}: " + ", ".join(top))
        elif c.semantic == "year":
            years = [v for v in (row[i] for row in t.rows) if isinstance(v, int)]
            if years:
                parts.append(f"{c.name}: {min(years)} to {max(years)}")
    if t.notes:
        parts.append("Notes: " + " ".join(n[:200] for n in t.notes[:3]))
    return "\n".join(parts)


def text_chunks(t: extract.Table, title: str) -> list[tuple[int, int, str]]:
    """The baseline's view of a table: rows flattened to sentences, CHUNK_ROWS rows per chunk."""
    out = []
    names = [c.name for c in t.columns]
    for start in range(0, len(t.raw_rows), CHUNK_ROWS):
        lines = [f"Table: {title}"]
        for raw in t.raw_rows[start : start + CHUNK_ROWS]:
            lines.append("; ".join(f"{n}: {v}" for n, v in zip(names, raw, strict=True) if v))
        out.append((start, min(start + CHUNK_ROWS, len(t.raw_rows)) - 1, "\n".join(lines)))
    return out


def _arrow(t: extract.Table) -> tuple[pa.Table, pa.Table]:
    base = {
        "_row": pa.array(range(len(t.rows)), pa.int32()),
        "_src_row": pa.array(t.src_rows, pa.int32()),
        "_src_cols": pa.array(t.src_cols, pa.string()),
    }
    typed = dict(base)
    raw = dict(base)
    for i, c in enumerate(t.columns):
        typed[c.name] = pa.array([row[i] for row in t.rows], ARROW[c.dtype])
        raw[c.name] = pa.array([row[i] for row in t.raw_rows], pa.string())
    return pa.table(typed), pa.table(raw)


def _write_parquet(table: pa.Table, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(table, tmp, row_group_size=ROW_GROUP_ROWS, compression="zstd")
    os.replace(tmp, path)


def _column_stats(t: extract.Table, i: int) -> dict[str, Any]:
    values = [row[i] for row in t.rows]
    present = [v for v in values if v is not None]
    nums = [float(v) for v in present if isinstance(v, int | float) and not isinstance(v, bool)]
    common = Counter(str(v) for v in present).most_common(8)
    return {
        "null_count": len(values) - len(present),
        "distinct_count": len({str(v) for v in present}),
        "min_value": min(nums) if nums else None,
        "max_value": max(nums) if nums else None,
        "sample_values": [v[:100] for v, _ in common],
    }


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:40] or "sheet"


def ingest_file(
    settings: Settings, conn: psycopg.Connection[Any], path: Path, dataset: str, name: str | None = None
) -> FileResult:
    filename = (name or path.name).replace("\\", "/")
    suffix = path.suffix.lower()
    if suffix not in MEDIA:
        raise ValueError(f"unsupported file type {suffix!r}")
    data = path.read_bytes()
    if not data:
        raise ValueError("empty file")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"file is {len(data)} bytes; the limit is {MAX_FILE_BYTES}")
    sha = sha256_of(data)
    row = conn.execute("SELECT id, status FROM source_file WHERE sha256 = %s", (sha,)).fetchone()
    if row:
        return FileResult(filename, sha, "duplicate", [], 0, row["id"])

    raw_path = settings.raw_dir / sha[:2] / f"{sha}{suffix}"
    if not raw_path.exists():
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = raw_path.with_suffix(".tmp")
        shutil.copyfile(path, tmp)
        os.replace(tmp, raw_path)

    tables: list[extract.Table] = []
    rejected: list[extract.Rejected] = []
    file_error: str | None = None
    try:
        for g in grid.read(raw_path):
            ts, rj = extract.extract(g)
            tables += ts
            rejected += rj
    except grid.UnreadableFile as exc:
        file_error = str(exc)

    stem = Path(filename).stem
    titles = [t.title or (f"{stem} ({t.sheet})" if len(tables) > 1 else stem) for t in tables]
    summaries = [summary(t, filename, title) for t, title in zip(tables, titles, strict=True)]
    chunks = [text_chunks(t, title) for t, title in zip(tables, titles, strict=True)]
    flat = [c[2] for cs in chunks for c in cs]
    vectors: Any = embed.passages(summaries + flat, settings.embed_model, settings.model_dir) if tables else []

    out_dir = settings.parquet_dir / sha[:16]
    paths = []
    for t in tables:
        typed, raw = _arrow(t)
        stem = f"{_slug(t.sheet)}-{t.block}"
        _write_parquet(typed, out_dir / f"{stem}.parquet")
        _write_parquet(raw, out_dir / f"{stem}.raw.parquet")
        paths.append((out_dir / f"{stem}.parquet", out_dir / f"{stem}.raw.parquet"))

    status = "quarantined" if not tables else ("partially_extracted" if rejected else "extracted")
    table_ids: list[int] = []
    with conn.transaction():
        file_id = db.scalar(
            conn,
            """INSERT INTO source_file (sha256, filename, media_type, size_bytes, dataset, raw_path, status)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (sha, filename[:255], MEDIA[suffix], len(data), dataset, str(raw_path), status),
        )
        if file_error:
            conn.execute(
                "INSERT INTO quarantine (source_file_id, reason, detail) VALUES (%s, %s, %s)",
                (file_id, "unreadable file", json.dumps({"error": file_error})),
            )
        for r in rejected:
            conn.execute(
                "INSERT INTO quarantine (source_file_id, sheet, block, reason, detail) VALUES (%s, %s, %s, %s, %s)",
                (file_id, r.sheet, r.block, r.reason, json.dumps(r.detail, default=str)),
            )
        k = len(tables)
        offset = k
        for i, t in enumerate(tables):
            key, vintage, restated = table_key(t, filename)
            tid = db.scalar(
                conn,
                """INSERT INTO extracted_table (source_file_id, dataset, sheet, block, title, table_key, vintage,
                       restated, is_current, layout, cell_range, header_rows, n_rows, n_cols, notes, warnings,
                       parquet_path, raw_parquet_path, summary, embedding)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector)
                   RETURNING id""",
                (
                    file_id,
                    dataset,
                    t.sheet,
                    t.block,
                    titles[i],
                    key,
                    vintage,
                    restated,
                    t.layout,
                    t.cell_range,
                    t.header_rows,
                    len(t.rows),
                    len(t.columns),
                    t.notes,
                    t.warnings,
                    str(paths[i][0]),
                    str(paths[i][1]),
                    summaries[i],
                    embed.literal(vectors[i]),
                ),  # fmt: skip
            )
            _supersede(conn, tid, dataset, key, vintage, restated)
            for ordinal, c in enumerate(t.columns):
                stats = _column_stats(t, ordinal)
                conn.execute(
                    """INSERT INTO table_column (table_id, ordinal, name, header_path, dtype, unit, scale, unit_source,
                           semantic, null_count, distinct_count, null_codes, coerced, min_value, max_value,
                           sample_values)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        tid,
                        ordinal,
                        c.name,
                        c.header_path,
                        c.dtype,
                        c.unit,
                        c.scale,
                        c.unit_source if c.dtype in ("int", "float") else None,
                        c.semantic,
                        stats["null_count"],
                        stats["distinct_count"],
                        json.dumps(c.null_codes),
                        c.coerced,
                        stats["min_value"],
                        stats["max_value"],
                        stats["sample_values"],
                    ),  # fmt: skip
                )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO text_chunk (table_id, chunk_index, first_row, last_row, content, embedding)
                       VALUES (%s, %s, %s, %s, %s, %s::vector)""",
                    [
                        (tid, j, a, b, text, embed.literal(vectors[offset + j]))
                        for j, (a, b, text) in enumerate(chunks[i])
                    ],
                )
            offset += len(chunks[i])
            table_ids.append(tid)
    log(logger, "file ingested", file=filename, sha256=sha[:12], status=status, tables=len(table_ids),
        quarantined=len(rejected) + bool(file_error))  # fmt: skip
    return FileResult(filename, sha, status, table_ids, len(rejected) + bool(file_error), file_id)


def _supersede(
    conn: psycopg.Connection[Any], tid: int, dataset: str, key: str, vintage: int | None, restated: bool
) -> None:
    """Make the right table current for its key. A late older vintage stays behind the newer one it lost to."""
    cur = conn.execute(
        """SELECT id, vintage, restated FROM extracted_table
           WHERE dataset = %s AND table_key = %s AND is_current FOR UPDATE""",
        (dataset, key),
    ).fetchone()
    rank_new = (vintage or 0, restated, tid)
    if cur is None:
        conn.execute("UPDATE extracted_table SET is_current = true WHERE id = %s", (tid,))
    elif (cur["vintage"] or 0, cur["restated"], cur["id"]) < rank_new:
        conn.execute(
            "UPDATE extracted_table SET is_current = false, superseded_by = %s WHERE id = %s", (tid, cur["id"])
        )
        conn.execute("UPDATE extracted_table SET is_current = true WHERE id = %s", (tid,))
    else:
        conn.execute("UPDATE extracted_table SET superseded_by = %s WHERE id = %s", (cur["id"], tid))


def ingest_paths(
    settings: Settings, conn: psycopg.Connection[Any], root: Path, dataset: str, pattern: str = "*"
) -> dict[str, int]:
    """Every matching file under root, in a stable order. Unsupported or broken files are counted, not fatal."""
    run_id = db.scalar(conn, "INSERT INTO ingest_run (dataset) VALUES (%s) RETURNING id", (dataset,))
    conn.commit()
    counts: Counter[str] = Counter()
    try:
        files = sorted(p for p in root.rglob(pattern) if p.is_file() and p.suffix.lower() in MEDIA)
        for p in files:
            counts["files_seen"] += 1
            try:
                res = ingest_file(settings, conn, p, dataset, p.relative_to(root).as_posix())
            except ValueError as exc:
                counts["rejected_files"] += 1
                log(logger, "file rejected", level=logging.WARNING, file=str(p), error=str(exc))
                continue
            except psycopg.errors.IntegrityError as exc:
                # The schema refused what extraction produced: that file is rejected (and logged), the run goes on.
                conn.rollback()
                counts["rejected_files"] += 1
                log(
                    logger,
                    "file rejected by the schema",
                    level=logging.ERROR,
                    file=str(p),
                    error=str(exc).splitlines()[0],
                )
                continue
            # Each file is its own unit of work: a crash part-way through a directory keeps every file before it.
            conn.commit()
            counts["files_quarantined" if res.status == "quarantined" else res.status] += (
                1  # "quarantined" counts blocks
            )
            counts["tables"] += len(res.tables)
            counts["quarantined"] += res.quarantined
            if res.status != "duplicate":
                counts["files_new"] += 1
        conn.execute(
            """UPDATE ingest_run SET finished_at = now(), status = 'succeeded', files_seen = %s, files_new = %s,
                   tables = %s, quarantined = %s WHERE id = %s""",
            (counts["files_seen"], counts["files_new"], counts["tables"], counts["quarantined"], run_id),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        conn.execute(
            "UPDATE ingest_run SET finished_at = now(), status = 'failed', error = %s WHERE id = %s",
            (str(exc)[:2000], run_id),
        )
        conn.commit()
        raise
    return dict(counts)
