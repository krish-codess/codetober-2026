"""The boundary. Raw files in, validated observations and annotations out; everything that fails is quarantined with
a reason, never dropped.

Both sources take the same path: an adapter turns a raw file into (locator, record) pairs, `parse_observation`
validates one record against its dataset's specification, and `load_file` writes the survivors in one transaction.
Files load in delivery order and each file loads once (keyed on its SHA-256), so running this again is a no-op and a
later delivery of the same day revises the earlier value, with the revision counted.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import psycopg

from whymoved import sources
from whymoved.config import Settings, log

logger = logging.getLogger("whymoved.load")

WIKI_PROJECT = re.compile(r"^[a-z]{2,3}\.wikipedia$")


@dataclass(frozen=True)
class Dataset:
    """What a valid observation of a dataset looks like."""

    dimensions: dict[str, frozenset[str] | re.Pattern[str]]
    integer: bool


DATASETS = {
    "wiki_pageviews": Dataset(
        {"project": WIKI_PROJECT, "access": frozenset(sources.ACCESS), "agent": frozenset(sources.AGENTS)}, True
    ),
    "wiki_edits": Dataset({"project": WIKI_PROJECT, "editor_type": frozenset(sources.EDITOR_TYPES)}, True),
    "shop_orders": Dataset(
        {
            "region": frozenset(("na-east", "na-west", "eu-north", "eu-south", "apac", "latam", "mea", "oceania")),
            "channel": frozenset(("web", "ios", "android", "partner")),
        },
        True,
    ),  # fmt: skip
    "shop_revenue": Dataset(
        {
            "region": frozenset(("na-east", "na-west", "eu-north", "eu-south", "apac", "latam", "mea", "oceania")),
            "channel": frozenset(("web", "ios", "android", "partner")),
        },
        False,
    ),  # fmt: skip
}
# Which datasets an annotation page speaks for. Its annotations attach to every metric computed from them.
ANNOTATION_DATASETS = {
    "totalPageViews": ("wiki_pageviews",),
    "edits": ("wiki_edits",),
    "shop": ("shop_orders", "shop_revenue"),
}
EARLIEST = dt.date(2001, 1, 15)  # nothing in either source predates Wikipedia


class Invalid(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason, self.detail = reason, detail


@dataclass(frozen=True)
class Observation:
    dataset: str
    day: dt.date
    dims: tuple[tuple[str, str], ...]
    value: Decimal


def parse_day(text: Any, today: dt.date) -> dt.date:
    if not isinstance(text, str) or not text.strip():
        raise Invalid("missing_date", "no date")
    s = text.strip()
    try:
        if re.fullmatch(r"\d{10}", s):  # Wikimedia pageviews: YYYYMMDDHH
            day = dt.datetime.strptime(s[:8], "%Y%m%d").date()
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            day = dt.date.fromisoformat(s)
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}T00:00:00(\.000)?Z", s):
            day = dt.date.fromisoformat(s[:10])
        elif re.fullmatch(r"\d{2}/\d{2}/\d{4}", s):  # the one exporter that writes day/month/year
            day = dt.datetime.strptime(s, "%d/%m/%Y").date()
        else:
            raise Invalid("bad_date", f"unrecognised date format {s!r}")
    except ValueError as exc:
        raise Invalid("bad_date", f"not a real date: {s!r}") from exc
    if day > today:
        raise Invalid("future_date", f"{day} is after {today}")
    if day < EARLIEST:
        raise Invalid("bad_date", f"{day} predates both sources")
    return day


def parse_value(text: Any, integer: bool) -> Decimal:
    if isinstance(text, int):
        text = str(text)
    if not isinstance(text, str) or not text.strip():
        raise Invalid("missing_value", "no value")
    s = text.strip()
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", s):
        s = s.replace(",", "")  # thousands separators
    try:
        value = Decimal(s)
    except InvalidOperation as exc:
        raise Invalid("bad_value", f"not a number: {text!r}") from exc
    if not value.is_finite():
        raise Invalid("bad_value", f"not a number: {text!r}")
    if value < 0:
        raise Invalid("negative_value", f"{value} is negative")
    if integer and value != value.to_integral_value():
        raise Invalid("bad_value", f"{value} should be a whole number")
    return value


def normalise_label(text: Any) -> str:
    if not isinstance(text, str):
        raise Invalid("missing_dimension", "dimension value missing")
    return re.sub(r"[\s_]+", "-", text.strip().lower())


def parse_observation(dataset: str, day: Any, dims: dict[str, Any], value: Any, today: dt.date) -> Observation:
    spec = DATASETS[dataset]
    clean: dict[str, str] = {}
    for name, allowed in spec.dimensions.items():
        label = normalise_label(dims.get(name))
        ok = label in allowed if isinstance(allowed, frozenset) else bool(allowed.fullmatch(label))
        if not ok:
            raise Invalid("unknown_segment", f"{name}={dims.get(name)!r} is not a known {name}")
        clean[name] = label
    return Observation(dataset, parse_day(day, today), tuple(sorted(clean.items())), parse_value(value, spec.integer))


# ---------------------------------------------------------------- adapters: raw file -> (locator, dataset, day, dims, value)

Row = tuple[str, str, Any, dict[str, Any], Any]


def _pageviews(content: bytes) -> Iterator[Row]:
    for i, item in enumerate(json.loads(content).get("items", [])):
        dims = {"project": item.get("project"), "access": item.get("access"), "agent": item.get("agent")}
        yield f"items[{i}]", "wiki_pageviews", item.get("timestamp"), dims, item.get("views")


def _edits(content: bytes) -> Iterator[Row]:
    for i, item in enumerate(json.loads(content).get("items", [])):
        dims = {"project": item.get("project"), "editor_type": item.get("editor-type")}
        for j, point in enumerate(item.get("results", [])):
            yield f"items[{i}].results[{j}]", "wiki_edits", point.get("timestamp"), dims, point.get("edits")


def _orders(content: bytes) -> Iterator[Row]:
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    header = next(reader, None)
    if header != ["date", "region", "channel", "orders", "revenue"]:
        raise Invalid("bad_header", f"unexpected header {header!r}")
    for n, row in enumerate(reader, start=2):
        if len(row) != 5:
            yield f"line {n}", "", None, {"raw": row}, None
            continue
        date, region, channel, orders, revenue = row
        dims = {"region": region, "channel": channel}
        yield f"line {n}:orders", "shop_orders", date, dims, orders
        yield f"line {n}:revenue", "shop_revenue", date, dims, revenue


ADAPTERS = {"pageviews": _pageviews, "edits": _edits, "orders": _orders}


@dataclass
class FileResult:
    path: str
    rows_in: int = 0
    loaded: int = 0
    revised: int = 0
    duplicate: int = 0
    quarantined: dict[str, int] = field(default_factory=dict)
    skipped: bool = False


def _quarantine(
    cur: psycopg.Cursor[Any], file_id: int, locator: str, reason: str, detail: str, record: Any, result: FileResult
) -> None:
    cur.execute(
        "INSERT INTO warehouse.quarantine (raw_file_id, locator, reason, detail, record) VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (raw_file_id, locator) DO NOTHING",
        [file_id, locator, reason, detail, json.dumps(record, default=str)],
    )
    result.quarantined[reason] = result.quarantined.get(reason, 0) + 1


def _register(cur: psycopg.Cursor[Any], settings: Settings, path: Path, content: bytes) -> tuple[int, bool]:
    rel = path.relative_to(settings.raw_dir).as_posix()
    source, kind = rel.split("/")[:2]
    sha = hashlib.sha256(content).hexdigest()
    row = cur.execute(
        "INSERT INTO warehouse.raw_file (source, kind, path, sha256, bytes, fetched_at) VALUES (%s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (sha256) DO UPDATE SET sha256 = EXCLUDED.sha256 RETURNING id, loaded_at",
        [source, kind, rel, sha, len(content), sources.delivered_at(path)],
    ).fetchone()
    assert row is not None
    return row["id"], row["loaded_at"] is not None


def load_file(conn: psycopg.Connection[Any], settings: Settings, path: Path, today: dt.date) -> FileResult:
    content = path.read_bytes()
    result = FileResult(path.relative_to(settings.raw_dir).as_posix())
    kind = path.parent.name
    with conn.transaction(), conn.cursor() as cur:
        file_id, done = _register(cur, settings, path, content)
        if done and kind != "annotations":  # annotation pages are re-read so metrics defined later get their history
            result.skipped = True
            return result
        if kind == "annotations":
            _load_annotations(cur, file_id, path, content, today, result)
        else:
            _load_observations(cur, file_id, kind, content, today, result)
        q = sum(result.quarantined.values())
        cur.execute(
            "UPDATE warehouse.raw_file SET loaded_at = now(), rows_in = %s, rows_loaded = %s, rows_revised = %s,"
            " rows_duplicate = %s, rows_quarantined = %s WHERE id = %s",
            [result.rows_in, result.loaded, result.revised, result.duplicate, q, file_id],
        )
    return result


def _load_observations(
    cur: psycopg.Cursor[Any], file_id: int, kind: str, content: bytes, today: dt.date, result: FileResult
) -> None:
    seen: dict[tuple[str, dt.date, tuple[tuple[str, str], ...]], Decimal] = {}
    try:
        rows = list(ADAPTERS[kind](content))
    except (
        Invalid,
        ValueError,
        UnicodeDecodeError,
    ) as exc:  # the whole file is unreadable: quarantine it as one record
        reason, detail = (exc.reason, exc.detail) if isinstance(exc, Invalid) else ("unreadable_file", str(exc)[:300])
        _quarantine(cur, file_id, "file", reason, detail, {"bytes": len(content)}, result)
        return
    for locator, dataset, day, dims, value in rows:
        result.rows_in += 1
        record = {"day": day, "dims": dims, "value": value}
        if not dataset:
            _quarantine(cur, file_id, locator, "malformed_line", "wrong number of fields", record, result)
            continue
        try:
            obs = parse_observation(dataset, day, dims, value, today)
        except Invalid as exc:
            _quarantine(cur, file_id, locator, exc.reason, exc.detail, record, result)
            continue
        key = (obs.dataset, obs.day, obs.dims)
        if key in seen:
            if seen[key] == obs.value:
                result.duplicate += 1
            else:  # two different values for one key in one delivery: neither is trustworthy over the other
                _quarantine(
                    cur, file_id, locator, "conflicting_duplicate", f"also delivered as {seen[key]}", record, result
                )
            continue
        seen[key] = obs.value

    if not seen:
        return
    cur.execute("CREATE TEMP TABLE incoming (dataset text, day date, dims jsonb, value numeric) ON COMMIT DROP")
    with cur.copy("COPY incoming (dataset, day, dims, value) FROM STDIN") as copy:
        for (dataset, day_, dims_), value_ in seen.items():
            copy.write_row((dataset, day_, json.dumps(dict(dims_)), value_))
    outcome = cur.execute(
        """
        INSERT INTO warehouse.observation AS o (dataset, day, dims, value, raw_file_id)
        SELECT dataset, day, dims, value, %(file)s FROM incoming
        ON CONFLICT (dataset, day, dims) DO UPDATE
            SET value = EXCLUDED.value, raw_file_id = EXCLUDED.raw_file_id,
                revisions = o.revisions + 1, revised_at = now()
            WHERE o.value IS DISTINCT FROM EXCLUDED.value
        RETURNING (xmax = 0) AS inserted
        """,
        {"file": file_id},
    ).fetchall()
    result.loaded = sum(1 for r in outcome if r["inserted"])
    result.revised = len(outcome) - result.loaded
    result.duplicate += len(seen) - len(outcome)  # identical to what an earlier delivery already said


DATA_ISSUE = re.compile(
    r"bug|outage|data loss|not collecting|detect|misclassif|inflated|under ?report|tracking|stopped sending|dropped",
    re.I,
)


def _load_annotations(
    cur: psycopg.Cursor[Any], file_id: int, path: Path, content: bytes, today: dt.date, result: FileResult
) -> None:
    page = path.name.split("_")[1]
    datasets = ANNOTATION_DATASETS.get(page)
    metrics = [
        r["name"]
        for r in cur.execute(
            "SELECT name FROM metric WHERE dataset = ANY(%s) AND retired_at IS NULL", [list(datasets or ())]
        )
    ]
    try:
        entries = json.loads(content).get("annotations", [])
    except (ValueError, AttributeError) as exc:
        _quarantine(cur, file_id, "file", "unreadable_file", str(exc)[:300], {"bytes": len(content)}, result)
        return
    source = path.relative_to(path.parents[2]).parts[0]
    for i, entry in enumerate(entries):
        result.rows_in += 1
        locator = f"annotations[{i}]"
        try:
            if not isinstance(entry, dict):
                raise Invalid("malformed_entry", "not an object")
            title = (entry.get("title") or "").strip()
            if not title:
                raise Invalid("missing_title", "an annotation needs a title")
            starts = parse_day(entry.get("start") or entry.get("date"), today)
            ends = parse_day(entry.get("end"), today) if entry.get("end") else starts
            if ends < starts:
                raise Invalid("bad_range", f"ends {ends} before it starts {starts}")
            note = str(entry.get("note") or "")[:4000]
            kind = entry.get("kind")
            if kind not in ("data_issue", "real_change", "event"):  # Wikimedia's pages do not say; infer from the words
                kind = "data_issue" if DATA_ISSUE.search(f"{title} {note}") else "event"
        except Invalid as exc:
            _quarantine(cur, file_id, locator, exc.reason, exc.detail, entry, result)
            continue
        ref = f"{page}:{starts}:{hashlib.sha256(title.encode()).hexdigest()[:12]}"
        for metric in metrics:
            inserted = cur.execute(
                "INSERT INTO annotation (metric, starts_on, ends_on, title, note, kind, source, external_ref)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (metric, source, external_ref) DO NOTHING RETURNING id",
                [metric, starts, ends, title[:120], note, kind, source, ref],
            ).fetchone()
            if inserted:
                result.loaded += 1
            else:
                result.duplicate += 1


def pending(settings: Settings) -> list[Path]:
    """Every raw file, in delivery order. Already-loaded files are skipped cheaply by hash inside load_file."""
    files = [p for p in settings.raw_dir.glob("*/*/*") if p.suffix in (".json", ".csv")]
    return sorted(files, key=lambda p: (sources.delivered_at(p), p.name))


def load_all(conn: psycopg.Connection[Any], settings: Settings, today: dt.date | None = None) -> list[FileResult]:
    today = today or dt.datetime.now(dt.UTC).date()
    results = []
    for path in pending(settings):
        r = load_file(conn, settings, path, today)
        results.append(r)
        if not r.skipped:
            log(logger, "loaded file", path=r.path, rows_in=r.rows_in, loaded=r.loaded, revised=r.revised,
                duplicate=r.duplicate, quarantined=r.quarantined)  # fmt: skip
    return results
