"""Collect from the two outside dependencies and land what they return as immutable files.

  Wayback Machine  archived menu pages -> raw_html/ (bytes as received) -> landing/menus/wayback/
  FRED             CPI food-away-from-home CSVs -> landing/cpi/

Partial failure: every request is retried with exponential backoff (capped, honouring Retry-After).
A capture that still fails is counted and skipped; the run continues, and stops early with a clear
message after MAX_CONSECUTIVE_FAILURES, because that means the archive is down, not one page.
Re-running fetches only what is missing."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import logging
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from mim import log
from mim.config import DBT_DIR, Settings, settings
from mim.parse_html import extract_menu_lines

logger = log.get("collect")

USER_AGENT = "menu-inflation-machine/0.1 (portfolio research; github.com/krish-codess)"
CDX = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv"
MAX_CONSECUTIVE_FAILURES = 5
CHAINS = Path(__file__).with_name("chains.csv")


class SourceDown(RuntimeError):
    pass


def http_session(s: Settings) -> requests.Session:
    retry = Retry(
        total=s.http_retries,
        backoff_factor=2,  # 2s, 4s, 8s, ... between attempts
        backoff_max=60,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = USER_AGENT
    return session


def write_landing(path: Path, lines: Iterable[Mapping[str, Any]]) -> bool:
    """Write a .jsonl.gz whose bytes depend only on its content (no timestamp in the gzip header),
    so the same capture always lands with the same sha256. Never overwrites: landed files are
    immutable. Returns False when the file was already there."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        for line in lines:
            gz.write(json.dumps(line, ensure_ascii=False, sort_keys=True).encode() + b"\n")
    tmp.replace(path)
    return True


def _quarterly(timestamps: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """First capture of each calendar quarter: enough to date a price change to the quarter
    without asking the archive for hundreds of near-identical pages."""
    seen: set[tuple[str, int]] = set()
    out = []
    for ts, original in sorted(timestamps):
        quarter = (ts[:4], (int(ts[4:6]) - 1) // 3)
        if quarter not in seen:
            seen.add(quarter)
            out.append((ts, original))
    return out


def collect_wayback(only: set[str] | None = None, parse_only: bool = False) -> dict[str, int]:
    s = settings()
    session = http_session(s)
    stats = {"fetched": 0, "cached": 0, "failed": 0, "landed": 0, "unparsed": 0, "lines": 0}
    consecutive = 0
    last_request = 0.0

    def get(endpoint: str, **params: str) -> requests.Response:
        nonlocal last_request, consecutive
        wait = s.wayback_min_interval_s - (time.monotonic() - last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = session.get(endpoint, params=params, timeout=s.http_timeout_s)
            resp.raise_for_status()
        except requests.RequestException:
            consecutive += 1
            if consecutive >= MAX_CONSECUTIVE_FAILURES:
                raise SourceDown(
                    f"{consecutive} requests in a row to web.archive.org failed after retries; "
                    "the archive is unavailable. Re-run later: finished captures are kept."
                ) from None
            raise
        finally:
            last_request = time.monotonic()
        consecutive = 0
        return resp

    with open(CHAINS, newline="", encoding="utf-8") as f:
        chains = [c for c in csv.DictReader(f) if not only or c["restaurant_key"] in only]

    for chain in chains:
        key = chain["restaurant_key"]
        raw_dir = s.data_dir / "raw_html" / "wayback" / key
        if parse_only:
            captures = [(p.stem, "") for p in sorted(raw_dir.glob("*.bin"))]
        else:
            try:
                rows = get(
                    CDX,
                    url=chain["url_path"],
                    output="json",
                    filter="statuscode:200",
                    collapse="timestamp:6",
                    fl="timestamp,original",
                ).json()
            except requests.RequestException as e:
                log.event(logger, "cdx_failed", logging.WARNING, restaurant=key, error=str(e))
                stats["failed"] += 1
                continue
            captures = _quarterly([(r[0], r[1]) for r in rows[1:]])

        for ts, original in captures:
            raw_path = raw_dir / f"{ts}.bin"
            if raw_path.exists():
                stats["cached"] += 1
            else:
                try:
                    body = get(f"{WAYBACK}/{ts}id_/{original}").content
                except requests.RequestException as e:
                    log.event(
                        logger,
                        "capture_failed",
                        logging.WARNING,
                        restaurant=key,
                        capture=ts,
                        error=str(e),
                    )
                    stats["failed"] += 1
                    continue
                raw_dir.mkdir(parents=True, exist_ok=True)
                raw_path.write_bytes(body)
                stats["fetched"] += 1

            page = extract_menu_lines(raw_path.read_bytes())
            if not page.lines:
                log.event(
                    logger,
                    "capture_unparsed",
                    logging.WARNING,
                    restaurant=key,
                    capture=ts,
                    tables=page.tables,
                    tables_skipped=page.tables_skipped,
                )
                stats["unparsed"] += 1
                continue
            captured_at = datetime.strptime(ts, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
            common = {
                "source_system": "wayback",
                "restaurant_key": key,
                "restaurant_name": chain["restaurant_name"],
                "restaurant_type": "chain",
                "city": "United States",
                "cuisine": chain["cuisine"],
                "captured_at": captured_at.isoformat(),
                "source_url": f"https://web.archive.org/web/{ts}/{chain['url_path']}",
            }
            month = f"{ts[:4]}-{ts[4:6]}"
            path = s.data_dir / "landing" / "menus" / "wayback" / month / f"{key}-{ts}.jsonl.gz"
            stats["landed"] += write_landing(path, ({**common, **line} for line in page.lines))
            stats["lines"] += len(page.lines)
        log.event(logger, "chain_done", restaurant=key, captures=len(captures), **stats)
    return stats


def cpi_series() -> list[str]:
    with open(DBT_DIR / "seeds" / "cpi_series.csv", newline="", encoding="utf-8") as f:
        return [row["series_id"] for row in csv.DictReader(f)]


def collect_cpi() -> dict[str, int]:
    """One CSV per series, named by content hash: an unchanged series lands nothing new, and a
    revised one lands next to the vintage it replaces."""
    s = settings()
    session = http_session(s)
    stats = {"landed": 0, "unchanged": 0, "failed": 0}
    for series in cpi_series():
        try:
            resp = session.get(FRED, params={"id": series}, timeout=s.http_timeout_s)
            resp.raise_for_status()
            if not resp.text.startswith("observation_date,"):
                raise requests.RequestException("FRED did not return a CSV")
        except requests.RequestException as e:
            log.event(logger, "cpi_failed", logging.WARNING, series=series, error=str(e))
            stats["failed"] += 1
            continue
        sha = hashlib.sha256(resp.content).hexdigest()
        path = s.data_dir / "landing" / "cpi" / series / f"{sha[:16]}.csv"
        if path.exists():
            stats["unchanged"] += 1
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(resp.content)
            stats["landed"] += 1
    if stats["failed"] == len(cpi_series()):
        raise SourceDown("every FRED request failed after retries; CPI was not refreshed")
    log.event(logger, "cpi_done", **stats)
    return stats
