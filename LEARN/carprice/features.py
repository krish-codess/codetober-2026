"""Feature engineering: listings + vehicle specification reference data -> one feature row per listing.

Built one posting day (partition) at a time. A partition is rebuilt only when its inputs change: the listings posted
that day, the reference spec file, or FEATURE_VERSION. A late file that adds listings to 2021-04-12 rebuilds 2021-04-12
and nothing else; a new spec file or a change to this module rebuilds everything, because everything depends on it.

Every feature here is known when a listing is posted (and when a seller asks for a valuation): nothing reads the
price, the posting's later history, or other listings.
"""

from __future__ import annotations

import csv
import hashlib
import logging
import re
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from carprice import db
from carprice.config import Settings, fault, log
from carprice.ingest import MAKES, open_text, preserve

logger = logging.getLogger("carprice.features")

FEATURE_VERSION = "4"  # bump when the logic below changes; every partition is then rebuilt

CONDITION_RANK = {"salvage": 0, "fair": 1, "good": 2, "excellent": 3, "like new": 4, "new": 5}
# Load-rating suffixes that change the vehicle (a Silverado 1500 is not a 3500), so they belong to the model.
TONNAGE = {
    "1500",
    "2500",
    "3500",
    "4500",
    "150",
    "250",
    "350",
    "450",
    "550",
    "hd",
    "1500hd",
    "2500hd",
    "3500hd",
    "superduty",
}
# Trim and package names that recur across manufacturers. A fixed list (not learned from the training data) so a
# feature row depends only on its own listing and the reference data.
TRIMS = {
    "base", "s", "se", "sel", "sle", "slt", "sl", "sv", "sr", "sr5", "le", "xle", "xse", "ce", "dx", "lx", "ex", "exl",
    "ls", "lt", "ltz", "lt1", "lt2", "rs", "ss", "z71", "zr2", "xl", "xlt", "lariat", "king", "platinum", "limited",
    "touring", "sport", "gt", "gts", "gls", "glx", "premium", "luxury", "signature", "reserve", "denali", "laramie",
    "longhorn", "bighorn", "tradesman", "rebel", "trx", "raptor", "tremor", "fx4", "titanium", "st", "sxt", "rt",
    "srt", "srt8", "hellcat", "scat", "overland", "trailhawk", "rubicon", "sahara", "latitude", "altitude", "summit",
    "trd", "pro", "nismo", "type", "si", "elite", "hybrid", "turbo", "diesel", "amg", "m",
    "quattro", "xdrive", "sdrive", "4matic", "cx", "cxl", "cxs", "essence", "preferred", "custom", "work", "wt",
    "high", "country", "crew", "quad", "double", "regular", "extended", "cab", "long", "short",
}  # fmt: skip
_DROP = {"2wd", "4wd", "awd", "fwd", "rwd", "4x4", "4x2", "pickup", "4dr", "2dr", "ffv", "cng", "van", "wagon", "conv"}
_EPA_MAKES = {"alfa romeo": "alfa-romeo", "aston martin": "aston-martin", "mclaren automotive": "mclaren"}
_POWERTRAIN = {
    "hybrid": "hybrid",
    "plug-in hybrid": "plug-in hybrid",
    "ev": "electric",
    "": "combustion",
    "diesel": "combustion",
    "ffv": "combustion",
}


def tokens(text: str) -> list[str]:
    """'F-150 SuperCrew 4x4' -> ['f150', 'supercrew', '4x4']. The same rules for listings and for the EPA names."""
    t = text.lower().replace("&", " and ").replace("+", " ")
    t = re.sub(r"(?<=[a-z0-9])-(?=[a-z0-9])", "", t)  # f-150 -> f150, cr-v -> crv, e-class -> eclass
    t = re.sub(r"[^a-z0-9. ]", " ", t)
    return [w for w in t.split() if not re.fullmatch(r"(19|20)\d\d", w)]  # a year typed into the model text


_MAKE_ECHO = {"mercedes", "benz", "alfa", "romeo", "land", "rover", "super", "duty"}  # "benz e350", "super duty f250"


def listing_words(make: str, model: str) -> list[str]:
    """Model text the way sellers type it, mapped onto the way the reference data names it."""
    words = tokens(model)
    while words and words[0] in _MAKE_ECHO:
        words = words[1:]
    if words and make == "mazda" and re.fullmatch(r"mazda\d", words[0]):  # mazda3 -> 3
        words[0] = words[0][5:]
    if words and make == "bmw" and (m := re.fullmatch(r"([1-8])\d\d[a-z]{0,3}", words[0])):  # 328i -> 3 series
        words = [m.group(1), "series", *words[1:]]
    return words


def parse_model(make: str, model: str, bases: set[tuple[str, ...]]) -> tuple[str, str | None, str | None]:
    """(model_base, spec_base, trim). spec_base is the EPA base model it matched, or None.

    The longest EPA base name that starts the listing's model text wins ('grand cherokee' over 'grand'). Without a
    match the first word is the model: that keeps 'wrangler unlimited sahara' and 'wrangler' together either way.
    """
    words = listing_words(make, model)
    if not words:
        return "unknown", None, None
    spec_base = None
    n = 1
    for k in (3, 2, 1):
        if tuple(words[:k]) in bases:
            spec_base, n = " ".join(words[:k]), k
            break
    base = words[:n]
    rest = words[n:]
    if rest and rest[0] in TONNAGE and rest[0] not in base:
        base.append(rest.pop(0))
    trim = next((w for w in rest if w in TRIMS), None)
    return " ".join(base)[:40], spec_base, trim


# ---------------------------------------------------------------- reference data


def load_specs(settings: Settings, path: Path) -> dict[str, Any]:
    """EPA vehicles.csv (or the .zip it ships in) -> vehicle_spec, aggregated per make/base model/year.
    The newest loaded file becomes current; loading the same bytes again is a no-op."""
    started = time.perf_counter()
    sha, kept = preserve(settings, path)
    groups: dict[tuple[str, str, int], list[dict[str, str]]] = defaultdict(list)
    total = 0
    with open_text(kept) as fh:
        for row in csv.DictReader(fh):
            total += 1
            make = " ".join(row["make"].lower().split())
            make = _EPA_MAKES.get(make, make)
            words = [w for w in tokens(row.get("baseModel") or row["model"]) if w not in _DROP]
            if make not in MAKES or not words or not row["year"].isdigit():
                continue
            groups[(make, " ".join(words[:3]), int(row["year"]))].append(row)

    def median(rows: list[dict[str, str]], col: str, positive: bool = True) -> float | None:
        values = []
        for r in rows:
            try:
                v = float(r[col])
            except (ValueError, KeyError):
                continue
            if v > 0 or not positive:
                values.append(v)
        return statistics.median(values) if values else None

    with db.connect(settings.batch_database_url) as conn:
        if conn.execute("SELECT 1 FROM spec_file WHERE sha256 = %s", [sha]).fetchone() is None:
            conn.execute(
                "INSERT INTO spec_file (sha256, filename, rows_total, rows_loaded) VALUES (%s, %s, %s, %s)",
                [sha, path.name, total, sum(len(v) for v in groups.values())],
            )
            with conn.cursor().copy(
                "COPY vehicle_spec (spec_sha, make, base_model, year, variants, cylinders, displacement_l, combined_mpg,"
                " vehicle_class, powertrain) FROM STDIN"
            ) as copy:
                for (make, base, year), rows in groups.items():
                    vclass = Counter(re.sub(r"\s+[24]WD$", "", r["VClass"]) for r in rows).most_common(1)[0][0]
                    atv = Counter((r.get("atvType") or "").lower() for r in rows).most_common(1)[0][0]
                    copy.write_row(
                        [sha, make, base, year, len(rows), median(rows, "cylinders"), median(rows, "displ"),
                         median(rows, "comb08"), vclass or None, _POWERTRAIN.get(atv, "other")]
                    )  # fmt: skip
        conn.execute("UPDATE spec_file SET is_current = false WHERE is_current AND sha256 <> %s", [sha])
        conn.execute("UPDATE spec_file SET is_current = true WHERE sha256 = %s", [sha])
    result = {
        "file": path.name,
        "sha256": sha,
        "rows": total,
        "spec_keys": len(groups),
        "seconds": round(time.perf_counter() - started, 2),
    }
    log(logger, "specs loaded", **result)
    return result


class Reference:
    """The current spec file, indexed for parsing model names and looking up specs by make/base/year."""

    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        current = conn.execute("SELECT sha256 FROM spec_file WHERE is_current").fetchone()
        self.sha: str = current["sha256"] if current else "none"
        self.bases: dict[str, set[tuple[str, ...]]] = defaultdict(set)
        self.specs: dict[tuple[str, str, int], dict[str, Any]] = {}
        for r in conn.execute("SELECT * FROM vehicle_spec WHERE spec_sha = %s", [self.sha]).fetchall():
            self.bases[r["make"]].add(tuple(r["base_model"].split(" ")))
            self.specs[(r["make"], r["base_model"], r["year"])] = r

    def spec(self, make: str, spec_base: str | None, year: int) -> dict[str, Any] | None:
        if spec_base is None:
            return None
        for y in (year, year - 1, year + 1, year - 2, year + 2):  # model years the EPA skipped or listed late
            if (s := self.specs.get((make, spec_base, y))) is not None:
                return s
        return None


def featurize(listing: dict[str, Any], ref: Reference) -> dict[str, Any]:
    """One listing (or one valuation request) -> its engineered features. Pure given the reference data."""
    model_base, spec_base, trim = parse_model(listing["make"], listing["model"], ref.bases.get(listing["make"], set()))
    posted: datetime = listing["posted_at"]
    posted_years = posted.year + (posted.astimezone(UTC).timetuple().tm_yday - 1) / 365.25
    # A model year goes on sale the autumn before; a "2021" posted in April 2021 has been out about half a year.
    age = round(posted_years - listing["year"] + 0.25, 3)
    odometer = listing.get("odometer")
    spec = ref.spec(listing["make"], spec_base, listing["year"])
    cylinders = listing.get("cylinders") or (spec and spec["cylinders"])
    return {
        "model_base": model_base,
        "trim": trim,
        "age_years": max(age, -1.0),
        "miles_per_year": None if odometer is None else round(odometer / max(age, 0.5), 1),
        "condition_rank": CONDITION_RANK.get(listing.get("condition") or ""),
        "cylinders": cylinders,
        "spec_matched": spec is not None,
        "spec_displacement_l": spec and spec["displacement_l"],
        "spec_combined_mpg": spec and spec["combined_mpg"],
        "spec_class": spec and spec["vehicle_class"],
        "powertrain": spec and spec["powertrain"],
    }


FEATURE_COLUMNS = [
    "model_base", "trim", "age_years", "miles_per_year", "condition_rank", "cylinders", "spec_matched",
    "spec_displacement_l", "spec_combined_mpg", "spec_class", "powertrain",
]  # fmt: skip
_LISTING_FIELDS = "listing_id, posted_at, year, make, model, odometer, cylinders, condition"


def build(settings: Settings, source: str, full: bool = False) -> dict[str, Any]:
    """Rebuild the feature partitions whose inputs changed (all of them with full=True). Each partition is replaced
    in its own transaction, so a crash leaves every partition either old-and-consistent or new."""
    started = time.perf_counter()
    rebuilt: list[str] = []
    rows = 0
    with db.connect(settings.batch_database_url) as conn:
        src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
        if src is None:
            raise SystemExit(f"no source named {source!r}; ingest it first")
        ref = Reference(conn)
        # A partition's inputs: which listings, from which raw files, plus the reference data and this code.
        digests = conn.execute(
            "SELECT posted_day, md5(string_agg(listing_id || ':' || raw_sha, ',' ORDER BY listing_id)) AS digest"
            " FROM listing WHERE source_id = %s GROUP BY posted_day ORDER BY posted_day",
            [src["id"]],
        ).fetchall()
        built = {
            r["posted_day"]: r["input_digest"]
            for r in conn.execute(
                "SELECT posted_day, input_digest FROM partition_build WHERE source_id = %s", [src["id"]]
            ).fetchall()
        }
        conn.commit()
        for d in digests:
            digest = hashlib.sha256(f"{d['digest']}|{ref.sha}|{FEATURE_VERSION}".encode()).hexdigest()
            if not full and built.get(d["posted_day"]) == digest:
                continue
            with conn.transaction():
                listings = conn.execute(
                    f"SELECT {_LISTING_FIELDS} FROM listing WHERE source_id = %s AND posted_day = %s",  # noqa: S608 - constant column list
                    [src["id"], d["posted_day"]],
                ).fetchall()
                conn.execute(
                    "DELETE FROM listing_features WHERE source_id = %s AND posted_day = %s",
                    [src["id"], d["posted_day"]],
                )
                _write(conn, src["id"], d["posted_day"], listings, ref)
                conn.execute(
                    "INSERT INTO partition_build (source_id, posted_day, input_digest, rows) VALUES (%s, %s, %s, %s)"
                    " ON CONFLICT (source_id, posted_day) DO UPDATE SET input_digest = EXCLUDED.input_digest,"
                    " rows = EXCLUDED.rows, built_at = now()",
                    [src["id"], d["posted_day"], digest, len(listings)],
                )
            rebuilt.append(d["posted_day"].isoformat())
            fault("features:after-first-partition")
            rows += len(listings)
        if rebuilt:
            conn.execute("ANALYZE listing_features")
        matched = conn.execute(
            "SELECT avg(spec_matched::int)::float8 AS share FROM listing_features WHERE source_id = %s", [src["id"]]
        ).fetchone()
    seconds = time.perf_counter() - started
    result = {
        "source": source,
        "partitions": len(digests),
        "rebuilt": rebuilt,
        "rows": rows,
        "spec_match_share": round(matched["share"] or 0, 4) if matched else None,
        "seconds": round(seconds, 2),
        "rows_per_second": round(rows / seconds) if rows else None,
    }
    log(
        logger, "features built", **{k: v for k, v in result.items() if k != "rebuilt"}, partitions_rebuilt=len(rebuilt)
    )
    return result


def _write(
    conn: psycopg.Connection[Any], source_id: int, day: Any, listings: Iterable[dict[str, Any]], ref: Reference
) -> None:
    with conn.cursor().copy(
        f"COPY listing_features (source_id, listing_id, posted_day, {', '.join(FEATURE_COLUMNS)}) FROM STDIN"  # noqa: S608 - constant column list
    ) as copy:
        for listing in listings:
            f = featurize(listing, ref)
            copy.write_row([source_id, listing["listing_id"], day, *[f[c] for c in FEATURE_COLUMNS]])
