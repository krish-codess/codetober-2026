"""Landed files -> raw tables. A file is identified by the sha256 of its bytes and loaded in one
transaction, so loading is idempotent and safe to retry: a file is in raw completely or not at
all, and a second delivery of the same bytes under another name is recognised and skipped."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import logging
import zlib
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from psycopg2.extensions import connection as Connection

from mim import log
from mim.config import settings
from mim.contract import Rejected, validate_line
from mim.db import connect, record_stage

logger = log.get("load")

MENU_COLUMNS = (
    "file_sha256, line_no, source_system, restaurant_key, restaurant_name, restaurant_type, city,"
    " cuisine, captured_at, source_url, section, item_name, description, size, price_text,"
    " price_cents"
)
MAX_PAYLOAD = 10_000


class LoadError(RuntimeError):
    pass


def _claim(conn: Connection, sha: str, kind: str, path: Path, counts: tuple[int, int, int]) -> bool:
    """Register the file; False when these bytes were loaded before."""
    loaded, quarantined, skipped = counts
    with conn.cursor() as cur:
        cur.execute(
            "insert into raw.landing_file (file_sha256, kind, path, line_count, loaded_count,"
            " quarantined_count, skipped_count, run_id) values (%s, %s, %s, %s, %s, %s, %s, %s)"
            " on conflict (file_sha256) do nothing",
            (sha, kind, path.as_posix(), sum(counts), loaded, quarantined, skipped, log.run_id()),
        )
        return bool(cur.rowcount)


def _copy(conn: Connection, table_and_columns: str, rows: list[tuple[object, ...]]) -> None:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    buf.seek(0)
    with conn.cursor() as cur:
        cur.copy_expert(f"copy {table_and_columns} from stdin with (format csv)", buf)  # noqa: S608


def _already_loaded(conn: Connection, sha: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("select 1 from raw.landing_file where file_sha256 = %s", (sha,))
        return cur.fetchone() is not None


def load_menu_file(conn: Connection, path: Path) -> tuple[int, int] | None:
    """Returns (loaded, quarantined), or None when the file was already loaded."""
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if _already_loaded(conn, sha):
        return None
    now = datetime.now(UTC)
    good: list[tuple[object, ...]] = []
    bad: list[tuple[object, ...]] = []
    for line_no, line in enumerate(gzip.decompress(data).decode("utf-8").splitlines(), 1):
        try:
            rec, cents = validate_line(line, now)
        except Rejected as e:
            bad.append((sha, line_no, e.reason, line[:MAX_PAYLOAD]))
            continue
        good.append(
            (
                sha,
                line_no,
                rec.source_system,
                rec.restaurant_key,
                rec.restaurant_name,
                rec.restaurant_type,
                rec.city,
                rec.cuisine,
                rec.captured_at.isoformat(),
                rec.source_url,
                rec.section,
                rec.item_name,
                rec.description,
                rec.size,
                rec.price_text,
                cents,
            )
        )
    if not _claim(conn, sha, "menu", path, (len(good), len(bad), 0)):
        return None  # another loader got there between the check and the insert
    _copy(conn, f"raw.menu_item_capture ({MENU_COLUMNS})", good)
    _copy(conn, "raw.quarantine (file_sha256, line_no, reason, payload)", bad)
    return len(good), len(bad)


def load_cpi_file(conn: Connection, path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if _already_loaded(conn, sha):
        return None
    reader = csv.reader(io.StringIO(data.decode("utf-8")))
    header = next(reader, [])
    if len(header) != 2 or header[0] != "observation_date" or header[1] != path.parent.name:
        raise LoadError(f"{path}: not a FRED CSV for series {path.parent.name}")
    good: list[tuple[object, ...]] = []
    bad: list[tuple[object, ...]] = []
    blank = 0
    for line_no, row in enumerate(reader, 2):
        if len(row) == 2 and row[1] in ("", "."):  # FRED's two spellings of "not published"
            blank += 1
            continue
        try:
            month = date.fromisoformat(row[0])
            value = Decimal(row[1])
            if month.day != 1 or not value > 0:
                raise ValueError
        except (ValueError, InvalidOperation, IndexError):
            bad.append((sha, line_no, "cpi_row_unparseable", ",".join(row)[:MAX_PAYLOAD]))
            continue
        good.append((sha, header[1], month.isoformat(), str(value)))
    if not _claim(conn, sha, "cpi", path, (len(good), len(bad), blank + 1)):  # +1: the header
        return None
    _copy(conn, "raw.cpi_observation (file_sha256, series_id, obs_month, value)", good)
    _copy(conn, "raw.quarantine (file_sha256, line_no, reason, payload)", bad)
    return len(good), len(bad)


def _load(stage: str, files: list[Path], partition_key: str | None) -> dict[str, int]:
    one = load_menu_file if stage == "load_menus" else load_cpi_file
    stats = {"files": len(files), "new_files": 0, "loaded": 0, "quarantined": 0, "failed_files": 0}
    with log.timed() as t, connect("loader") as conn:
        for path in files:
            try:
                result = one(conn, path)
                conn.commit()  # one transaction per file
            except (OSError, EOFError, zlib.error, UnicodeDecodeError, LoadError) as e:
                conn.rollback()
                # a truncated or foreign file: leave it unregistered so a fixed redelivery loads
                log.event(logger, "file_unreadable", logging.ERROR, path=str(path), error=str(e))
                stats["failed_files"] += 1
                continue
            if result:
                stats["new_files"] += 1
                stats["loaded"] += result[0]
                stats["quarantined"] += result[1]
    ok = not stats["failed_files"]
    record_stage(
        "loader",
        stage,
        "ok" if ok else "failed",
        t["seconds"],
        stats["loaded"],
        partition_key,
        None if ok else f"{stats['failed_files']} unreadable file(s)",
    )
    log.event(logger, stage, seconds=t["seconds"], partition=partition_key, **stats)
    if not ok:
        raise LoadError(
            f"{stats['failed_files']} file(s) could not be read and were not loaded; "
            "the rest were. See the file_unreadable log lines."
        )
    return stats


def load_menus(month: str | None = None) -> dict[str, int]:
    """month is 'YYYY-MM' (one partition) or None for everything landed."""
    root = settings().data_dir / "landing" / "menus"
    return _load("load_menus", sorted(root.glob(f"*/{month or '*'}/*.jsonl.gz")), month)


def load_cpi() -> dict[str, int]:
    root = settings().data_dir / "landing" / "cpi"
    return _load("load_cpi", sorted(root.glob("*/*.csv")), None)
