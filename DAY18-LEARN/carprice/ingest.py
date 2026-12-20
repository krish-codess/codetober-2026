"""Raw listing files -> validated listings in PostgreSQL, with everything that fails kept in quarantine.

One contract for every source: the Craigslist `vehicles.csv` columns. The real file and the synthetic one go through
exactly the same code, and either may arrive as a .csv or as a .zip holding one .csv.

  * A missing or implausible FEATURE (condition, odometer 0, a 9-character VIN) becomes NULL; the listing is loaded.
  * A listing that cannot be valued, or is outside what this model is for, is quarantined with a reason:
    no price or a placeholder price (0, 1, 123), no year, no make, no model, no posting date, a pre-1990 car.
  * Known format variants (" Ford ", "chevy", "$12,500", "6 cylinders", "04/30/2021 18:32") are normalised.
  * The raw file is copied, content-addressed, before anything is parsed. Ingesting the same bytes twice is a no-op.
  * A file loads in one transaction: a crash or a kill leaves nothing behind, and a re-run loads it exactly once.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import re
import shutil
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from carprice import db
from carprice.config import Settings, fault, log, warn

logger = logging.getLogger("carprice.ingest")

# Scope: what this model prices. Rows outside it are kept in quarantine with a reason, never silently dropped.
MIN_PRICE, MAX_PRICE = 500, 250_000  # below $500 is a placeholder ("call for price", 0, 1, 123); above is exotica
MIN_YEAR = 1990  # older cars are collectibles, priced on provenance rather than age and mileage
MAX_ODOMETER = 1_000_000  # 1,111,111 and 9,999,999 are keyboard fills, not readings

REQUIRED = ["id", "price", "year", "manufacturer", "model", "posting_date"]
CONDITIONS = ("salvage", "fair", "good", "excellent", "like new", "new")
FUELS = ("gas", "diesel", "hybrid", "electric", "other")
TITLES = ("clean", "rebuilt", "salvage", "lien", "missing", "parts only")
TRANSMISSIONS = ("automatic", "manual", "other")
DRIVES = ("fwd", "rwd", "4wd")
SIZES = ("sub-compact", "compact", "mid-size", "full-size")
BODY_TYPES = (
    "sedan", "suv", "pickup", "truck", "coupe", "hatchback", "wagon", "van", "convertible", "mini-van", "offroad", "bus", "other",
)  # fmt: skip
COLORS = ("white", "black", "silver", "blue", "red", "grey", "green", "custom", "brown", "yellow", "orange", "purple")
MAKES = (
    "acura", "alfa-romeo", "aston-martin", "audi", "bmw", "buick", "cadillac", "chevrolet", "chrysler", "datsun",
    "dodge", "ferrari", "fiat", "ford", "genesis", "gmc", "harley-davidson", "honda", "hyundai", "infiniti", "jaguar",
    "jeep", "kia", "land rover", "lexus", "lincoln", "mazda", "mercedes-benz", "mercury", "mini", "mitsubishi",
    "morgan", "nissan", "pontiac", "porsche", "ram", "rover", "saturn", "subaru", "tesla", "toyota", "volkswagen",
    "volvo", "lamborghini", "maserati", "bentley", "rolls-royce", "scion", "smart", "suzuki", "hummer", "saab",
    "isuzu", "oldsmobile", "plymouth", "polestar", "rivian", "lucid", "mclaren",
)  # fmt: skip
MAKE_ALIASES = {
    "chevy": "chevrolet", "vw": "volkswagen", "mercedes": "mercedes-benz", "benz": "mercedes-benz",
    "mercedesbenz": "mercedes-benz", "landrover": "land rover", "land-rover": "land rover", "alfa": "alfa-romeo",
    "alfa romeo": "alfa-romeo", "aston martin": "aston-martin", "harley": "harley-davidson", "cadilla": "cadillac",
    "toyta": "toyota", "infinity": "infiniti", "rolls royce": "rolls-royce",
}  # fmt: skip
_KNOWN_MAKES = {m: m for m in MAKES} | MAKE_ALIASES
_VIN = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")  # 17 characters, never I, O or Q
_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_STATE = re.compile(r"^[a-z]{2}$")

LISTING_COLUMNS = [
    "source_id", "listing_id", "raw_sha", "line_no", "posted_at", "price", "year", "make", "model", "condition",
    "cylinders", "fuel", "odometer", "odometer_suspect", "title_status", "transmission", "vin", "drive", "size",
    "body_type", "paint_color", "state", "region", "lat", "lon", "vehicle_key",
]  # fmt: skip


class Reject(Exception):
    """A row that must not be loaded. The message is the quarantine reason."""


def _text(row: dict[str, str], col: str) -> str:
    return " ".join((row.get(col) or "").split()).lower()


def _choice(
    row: dict[str, str], col: str, allowed: tuple[str, ...], aliases: dict[str, str] | None = None
) -> str | None:
    v = _text(row, col)
    if v == "":
        return None
    v = (aliases or {}).get(v, v)
    if v not in allowed:
        raise Reject(f"invalid_{col}")
    return v


def _number(value: str) -> float | None:
    v = value.strip().replace("$", "").replace(",", "")
    if v == "":
        return None
    try:
        x = float(v)
    except ValueError:
        return math.nan
    return x if math.isfinite(x) else math.nan


def parse_timestamp(value: str) -> datetime:
    """ISO 8601 with an offset (the source's format), or the US format some exports use. Naive means UTC."""
    v = value.strip()
    if v == "":
        raise Reject("missing_posting_date")
    for parse in (datetime.fromisoformat, lambda s: datetime.strptime(s, "%m/%d/%Y %H:%M")):
        try:
            ts = parse(v)
            break
        except ValueError:
            continue
    else:
        raise Reject("invalid_posting_date")
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def make_of(manufacturer: str, model: str) -> tuple[str | None, str]:
    """The make, from its own column or (when that is empty) from the start of the model text: 'Cadilla SRX'."""
    if manufacturer:
        return _KNOWN_MAKES.get(manufacturer, manufacturer), model
    tokens = model.split(" ")
    for n in (2, 1):  # 'land rover discovery' before 'land'
        head = " ".join(tokens[:n])
        if len(tokens) > n and head in _KNOWN_MAKES:
            return _KNOWN_MAKES[head], " ".join(tokens[n:])
    return None, model


def vehicle_key(vin: str | None, make: str, model: str, year: int, odometer: int | None, listing_id: str) -> str:
    """One physical car. Dealers repost the same car in several regions; without this key a car posted in April and
    again in May lands in both train and test. With no VIN, the same make/model/year and an exact odometer reading is
    the same car; a round reading (100,000) is an estimate two different cars share, so it identifies nothing."""
    if vin:
        return f"vin:{vin}"
    if odometer is not None and odometer >= 1000 and odometer % 1000:
        digest = hashlib.sha256(f"{make}|{model}|{year}|{odometer}".encode()).hexdigest()[:20]
        return f"fp:{digest}"
    return f"listing:{listing_id}"


def normalize(row: dict[str, str]) -> dict[str, Any]:
    """One raw row -> one clean listing, or Reject(reason). Pure: this is the whole validation contract."""
    if None in row or any(v is None for v in row.values()):
        raise Reject("malformed_row")  # more or fewer cells than the header
    listing_id = (row.get("id") or "").strip()
    if not _ID.match(listing_id):
        raise Reject("missing_id" if not listing_id else "invalid_id")
    posted_at = parse_timestamp(row.get("posting_date") or "")

    price = _number(row.get("price") or "")
    if price is None:
        raise Reject("missing_price")
    if math.isnan(price):
        raise Reject("invalid_price")
    if price < MIN_PRICE:
        raise Reject("price_placeholder")
    if price > MAX_PRICE:
        raise Reject("price_out_of_scope")

    year_f = _number(row.get("year") or "")
    if year_f is None:
        raise Reject("missing_year")
    if math.isnan(year_f) or not year_f.is_integer():
        raise Reject("invalid_year")
    year = int(year_f)
    if year > posted_at.year + 1:  # next year's model goes on sale this year, never later
        raise Reject("invalid_year")
    if year < MIN_YEAR:
        raise Reject("year_out_of_scope")

    make, model = make_of(_text(row, "manufacturer"), _text(row, "model"))
    if make is None:
        raise Reject("missing_make")
    if make not in MAKES:
        raise Reject("invalid_manufacturer")
    if model in ("", "unknown", "other", "n/a", "na"):
        raise Reject("missing_model")

    odometer_f = _number(row.get("odometer") or "")
    if odometer_f is not None and (math.isnan(odometer_f) or odometer_f < 0):
        raise Reject("invalid_odometer")
    # 0 and 1 are "I didn't fill this in"; a reading of a million or more is a keyboard fill. Unknown, not wrong.
    suspect = odometer_f is not None and (odometer_f < 2 or odometer_f >= MAX_ODOMETER)
    odometer = None if odometer_f is None or suspect else int(odometer_f)

    cyl_text = _text(row, "cylinders")
    cylinders = None
    if cyl_text and cyl_text != "other":
        m = re.fullmatch(r"(\d{1,2})( cylinders?)?", cyl_text)
        if not m or not 2 <= int(m.group(1)) <= 16:
            raise Reject("invalid_cylinders")
        cylinders = int(m.group(1))

    vin = (row.get("VIN") or "").strip().upper()
    lat, lon = _number(row.get("lat") or ""), _number(row.get("long") or "")
    on_map = lat is not None and lon is not None and not (math.isnan(lat) or math.isnan(lon))
    on_map = on_map and 15 <= lat <= 72 and -180 <= lon <= -60  # type: ignore[operator]  # the US, roughly
    state = _text(row, "state")
    out: dict[str, Any] = {
        "listing_id": listing_id,
        "posted_at": posted_at,
        "price": int(round(price)),
        "year": year,
        "make": make,
        "model": model[:120],
        "condition": _choice(row, "condition", CONDITIONS),
        "cylinders": cylinders,
        "fuel": _choice(row, "fuel", FUELS),
        "odometer": odometer,
        "odometer_suspect": suspect,
        "title_status": _choice(row, "title_status", TITLES),
        "transmission": _choice(row, "transmission", TRANSMISSIONS),
        "vin": vin if _VIN.match(vin) else None,
        "drive": _choice(row, "drive", DRIVES),
        "size": _choice(row, "size", SIZES),
        "body_type": _choice(row, "type", BODY_TYPES),
        "paint_color": _choice(row, "paint_color", COLORS),
        "state": state if _STATE.match(state) else None,
        "region": _text(row, "region")[:80] or None,
        "lat": lat if on_map else None,
        "lon": lon if on_map else None,
    }
    out["vehicle_key"] = vehicle_key(out["vin"], make, out["model"], year, odometer, listing_id)
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


@contextmanager
def open_text(path: Path) -> Iterator[io.TextIOBase]:
    """A .csv, or the single .csv inside a .zip, as text. The zip is never unpacked to disk."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as z:
            members = [n for n in z.namelist() if n.lower().endswith(".csv")]
            if len(members) != 1:
                raise SystemExit(f"{path.name}: expected exactly one .csv inside, found {members}")
            with z.open(members[0]) as raw:
                yield io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="")
    else:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            yield fh


def _rows(path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    csv.field_size_limit(1 << 24)  # the real file carries multi-kilobyte free-text descriptions
    with open_text(path) as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path.name}: required columns missing from the header: {', '.join(missing)}")
        yield from enumerate(reader, start=2)


_NOT_RAW = {"description", "url", "image_url", "region_url"}  # long text the model never reads; the raw file keeps it


def _raw_json(row: dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in row.items() if k not in _NOT_RAW}, default=str)


def _raw_rows(path: Path, wanted: set[int]) -> dict[int, str]:
    """The raw rows at these line numbers, re-read from the file. Clean rows are not kept in memory as text."""
    if not wanted:
        return {}
    return {n: _raw_json(row) for n, row in _rows(path) if n in wanted}


def preserve(settings: Settings, path: Path) -> tuple[str, Path]:
    """Immutable, content-addressed copy of a raw file; derived rows point back at it by hash."""
    sha = sha256_file(path)
    settings.raw_dir.mkdir(parents=True, exist_ok=True)
    kept = settings.raw_dir / f"{sha}{path.suffix.lower()}"
    if not kept.exists():
        tmp = kept.with_suffix(".part")
        shutil.copyfile(path, tmp)
        tmp.replace(kept)
        kept.chmod(0o444)
    return sha, kept


def ingest(settings: Settings, path: Path, source: str, kind: str = "real") -> dict[str, Any]:
    started = time.perf_counter()
    sha, kept = preserve(settings, path)
    with db.connect(settings.batch_database_url) as conn:
        if conn.execute("SELECT 1 FROM raw_file WHERE sha256 = %s", [sha]).fetchone():
            log(logger, "file already ingested, nothing to do", file=path.name, sha256=sha)
            return {"file": path.name, "sha256": sha, "skipped": True}
        conn.execute("INSERT INTO source (name, kind) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING", [source, kind])
        src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
        assert src is not None
        conn.execute(
            "INSERT INTO raw_file (sha256, source_id, filename, bytes, rows_total, rows_loaded, rows_quarantined)"
            " VALUES (%s, %s, %s, %s, 0, 0, 0)",
            [sha, src["id"], path.name, kept.stat().st_size],
        )
        # Clean rows stream straight into a staging table; the database finds the duplicates. Memory stays flat.
        conn.execute(
            "CREATE TEMP TABLE staging (LIKE listing INCLUDING DEFAULTS INCLUDING GENERATED, row_hash text NOT NULL) ON COMMIT DROP"
        )
        bad: list[tuple[int, str | None, str, str]] = []
        total = 0
        cols = ", ".join(LISTING_COLUMNS)
        with conn.cursor().copy(f"COPY staging ({cols}, row_hash) FROM STDIN") as copy:  # noqa: S608 - constant column list
            for line_no, row in _rows(kept):
                total += 1
                try:
                    clean = normalize(row)
                except Reject as rejected:
                    bad.append((line_no, (row.get("id") or "").strip()[:40] or None, str(rejected), _raw_json(row)))
                    continue
                values = [clean[c] for c in LISTING_COLUMNS[4:]]
                # A resend is the same listing even if the export stamped a different time on it.
                content = hashlib.sha256(
                    repr([v for c, v in zip(LISTING_COLUMNS[4:], values, strict=True) if c != "posted_at"]).encode()
                ).hexdigest()
                copy.write_row([src["id"], clean["listing_id"], sha, line_no, *values, content])
                if total == 500:
                    fault("ingest:mid-copy")

        # The same listing id twice in one file: identical resends keep one copy; different contents keep none.
        repeated = conn.execute(
            "SELECT s.line_no, s.listing_id,"
            " CASE WHEN d.contents = 1 THEN 'duplicate_row' ELSE 'conflicting_duplicate' END AS reason"
            " FROM (SELECT line_no, listing_id, row_number() OVER (PARTITION BY listing_id ORDER BY line_no) AS nth"
            "       FROM staging) s"
            " JOIN (SELECT listing_id, count(DISTINCT row_hash) AS contents FROM staging GROUP BY listing_id"
            "       HAVING count(*) > 1) d USING (listing_id)"
            " WHERE d.contents > 1 OR s.nth > 1"
        ).fetchall()
        conn.execute(
            "DELETE FROM staging s USING (SELECT unnest(%s::int[]) AS line_no) d WHERE s.line_no = d.line_no",
            [[r["line_no"] for r in repeated]],
        )
        loaded = conn.execute(
            f"INSERT INTO listing ({cols}) SELECT {cols} FROM staging ON CONFLICT (source_id, listing_id) DO NOTHING"  # noqa: S608 - constant column list
        ).rowcount
        # A listing an earlier file already delivered (a late or overlapping export): keep the first, record the repeat.
        repeats = conn.execute(
            "SELECT s.line_no, s.listing_id FROM staging s JOIN listing l USING (source_id, listing_id) WHERE l.raw_sha <> s.raw_sha"
        ).fetchall()
        days = [
            r["day"]
            for r in conn.execute(
                "SELECT DISTINCT (posted_at AT TIME ZONE 'UTC')::date AS day FROM staging ORDER BY 1"
            ).fetchall()
        ]
        later = [(r["line_no"], r["listing_id"], r["reason"]) for r in repeated]
        later += [(r["line_no"], r["listing_id"], "listing_already_loaded") for r in repeats]
        raw = _raw_rows(kept, {line_no for line_no, _, _ in later})
        bad += [(line_no, listing_id, reason, raw[line_no]) for line_no, listing_id, reason in later]
        with conn.cursor().copy("COPY quarantine (raw_sha, line_no, listing_id, reason, raw) FROM STDIN") as copy:
            for q in bad:
                copy.write_row([sha, *q])
        conn.execute(
            "UPDATE raw_file SET rows_total = %s, rows_loaded = %s, rows_quarantined = %s WHERE sha256 = %s",
            [total, loaded, len(bad), sha],
        )
        # Fresh statistics after a bulk load. Without them the planner expects one row for a new source and joins
        # 27k listings to their features by nested loop: 245 s instead of 0.2 s (docs/evidence/explain/).
        conn.execute("ANALYZE listing")

    seconds = time.perf_counter() - started
    result: dict[str, Any] = {
        "file": path.name,
        "sha256": sha,
        "rows_total": total,
        "rows_loaded": loaded,
        "rows_quarantined": len(bad),
        "quarantine_reasons": dict(Counter(reason for _, _, reason, _ in bad).most_common()),
        "posting_days_touched": [d.isoformat() for d in days],
        "rows_per_second": round(total / seconds) if seconds else None,
    }
    log(logger, "file ingested", source=source, **{k: v for k, v in result.items() if k != "posting_days_touched"})
    return result


def download(url: str, dest: Path, md5: str | None = None, delays: tuple[float, ...] = (2.0, 4.0, 8.0, 16.0)) -> Path:
    """Fetch a file once, resuming a partial download. Retries with capped backoff; refuses a file with the wrong
    checksum. The caller decides what to do when the source stays unreachable."""
    if dest.exists() and (md5 is None or _md5(dest) == md5):
        return dest
    if not url.startswith(("http://", "https://")):
        raise SystemExit(f"refusing to download from a non-http(s) URL: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt, delay in enumerate((*delays, None), start=1):
        have = part.stat().st_size if part.exists() else 0
        request = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})  # noqa: S310 - scheme checked above
        try:
            with (
                urllib.request.urlopen(request, timeout=60) as resp,
                part.open("ab" if resp.status == 206 else "wb") as fh,
            ):  # noqa: S310
                shutil.copyfileobj(resp, fh, 1 << 20)
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if delay is None:
                raise SystemExit(f"could not download {url} after {attempt} attempts: {exc}") from exc
            warn(logger, "download interrupted, resuming", attempt=attempt, retry_in_seconds=delay, error=str(exc))
            time.sleep(delay)
    if md5 is not None and _md5(part) != md5:
        part.unlink()
        raise SystemExit(f"{dest.name}: downloaded file does not match the published checksum; refusing to use it")
    part.replace(dest)
    return dest


def _md5(path: Path) -> str:
    h = hashlib.md5()  # noqa: S324 - matching the checksum the publisher gives, not for security
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()
