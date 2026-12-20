"""Where data enters. Every response is written once, as received, to the raw store; nothing here parses it.

Raw files are immutable and content-addressed: `<delivered-at>_<description>_<sha12>.<ext>` under
`<data_dir>/raw/<source>/<kind>/`. The loader reads them in delivery order, so a later delivery of the same day
revises the earlier one, and any derived number can be rebuilt from these files alone.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from whymoved.config import Settings, log, warn

logger = logging.getLogger("whymoved.sources")

PROJECTS = ("en", "de", "ja", "es", "fr", "ru", "it", "zh")
ACCESS = ("desktop", "mobile-web", "mobile-app")
AGENTS = ("user", "automated")
EDITOR_TYPES = ("anonymous", "user")
# Wikimedia's own annotation pages: the historical record of why their numbers moved.
ANNOTATION_PAGES = ("totalPageViews", "edits")

API = "https://wikimedia.org/api/rest_v1/metrics"
META = "https://meta.wikimedia.org/w/index.php?action=raw&title=Config:Dashiki:Annotations/Wikistats/"
RETRY_DELAYS = (
    1.0,
    2.0,
    4.0,
    8.0,
)  # 504s from the edits API are routine; give each request 15 s of retries, then move on


def stamp(at: dt.datetime) -> str:
    return at.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def delivered_at(path: Path) -> dt.datetime:
    return dt.datetime.strptime(path.name.split("_", 1)[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)


def store(raw_dir: Path, source: str, kind: str, description: str, ext: str, content: bytes, at: dt.datetime) -> Path:
    """Write one delivery to the raw store. Never overwrites: identical content is already there under its own name."""
    sha = hashlib.sha256(content).hexdigest()
    folder = raw_dir / source / kind
    folder.mkdir(parents=True, exist_ok=True)
    for existing in folder.glob(f"*_{sha[:12]}.{ext}"):
        if hashlib.sha256(existing.read_bytes()).hexdigest() == sha:
            return existing
    path = folder / f"{stamp(at)}_{description}_{sha[:12]}.{ext}"
    tmp = path.with_suffix(".partial")
    tmp.write_bytes(content)
    os.replace(tmp, path)
    return path


class FetchError(Exception):
    pass


def get(url: str, user_agent: str, delays: tuple[float, ...] = RETRY_DELAYS) -> bytes | None:
    """GET with capped exponential backoff on 429/5xx/network errors. None means the source has no data (404)."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})  # noqa: S310 - https only, fixed host
    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                body: bytes = response.read()
                return body
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            retryable = exc.code == 429 or exc.code >= 500
            reason = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            retryable, reason = True, type(exc).__name__
        if not retryable or delay is None:
            raise FetchError(f"{reason} after {attempt} attempt(s): {url}")
        warn(logger, "fetch failed, retrying", url=url, reason=reason, attempt=attempt, retry_in_seconds=delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


@dataclass
class FetchReport:
    files: list[str] = field(default_factory=list)
    unchanged: int = 0
    no_data: int = 0
    failed: list[str] = field(default_factory=list)


def _chunks(start: dt.date, end: dt.date, days: int) -> list[tuple[dt.date, dt.date]]:
    out, cursor = [], start
    while cursor <= end:
        stop = min(cursor + dt.timedelta(days=days - 1), end)
        out.append((cursor, stop))
        cursor = stop + dt.timedelta(days=1)
    return out


def fetch_wikimedia(settings: Settings, since: dt.date | None = None, until: dt.date | None = None) -> FetchReport:
    """Daily pageviews and content edits for eight Wikipedias, plus Wikimedia's annotation pages.

    A request that still fails after its retries is recorded and skipped: the rest of the fetch is still useful, and
    the series it would have refreshed simply shows as stale on its card.
    """
    since = since or dt.date.fromisoformat(settings.wikimedia_start)
    until = until or (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1))
    report = FetchReport()
    raw, ua = settings.raw_dir, settings.wikimedia_user_agent

    def one(url: str, kind: str, description: str, ext: str = "json") -> None:
        before = (
            {p.name for p in (raw / "wikimedia" / kind).glob("*")} if (raw / "wikimedia" / kind).exists() else set()
        )
        try:
            body = get(url, ua)
        except FetchError as exc:
            report.failed.append(str(exc))
            warn(logger, "fetch gave up", url=url, error=str(exc))
            return
        if body is None:
            report.no_data += 1
            return
        path = store(raw, "wikimedia", kind, description, ext, body, dt.datetime.now(dt.UTC))
        if path.name in before:
            report.unchanged += 1
        else:
            report.files.append(str(path.relative_to(raw)))
        time.sleep(0.05)  # well inside Wikimedia's published rate limit

    for project in PROJECTS:
        for access in ACCESS:
            for agent in AGENTS:
                url = f"{API}/pageviews/aggregate/{project}.wikipedia/{access}/{agent}/daily/{since:%Y%m%d}00/{until:%Y%m%d}00"
                one(url, "pageviews", f"{project}-{access}-{agent}-{since:%Y%m%d}-{until:%Y%m%d}")
        for editor in EDITOR_TYPES:
            # The edits API times out on long ranges; a year per request is reliable.
            for lo, hi in _chunks(since, until, 366):
                url = f"{API}/edits/aggregate/{project}.wikipedia/{editor}/content/daily/{lo:%Y%m%d}/{hi + dt.timedelta(days=1):%Y%m%d}"
                one(url, "edits", f"{project}-{editor}-{lo:%Y%m%d}-{hi:%Y%m%d}")
    for page in ANNOTATION_PAGES:
        one(META + page, "annotations", page)
    log(
        logger,
        "fetched",
        new_files=len(report.files),
        unchanged=report.unchanged,
        no_data=report.no_data,
        failed=len(report.failed),
    )
    return report
