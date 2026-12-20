"""Synthetic listings with the real file's columns, statistical shape and defects, and a price we know.

Used where the real source is unavailable (CI, an offline laptop) and by the tests. The system consumes these files
exactly as it consumes the real export: same columns, same ingestion, same features.

Written per run:
  listings.csv        the main export (posting days 0..N-1)
  listings_late.csv   late arrivals: listings posted on days the main export already covered, plus resends
  listings_next.csv   the following two weeks, after a planted market move (trucks +12%, everything else +4%)
  specs.csv           reference specs for the catalogue, in the EPA file's columns
  manifest.json       what was planted: row counts per defect, so the data tests can demand exact numbers

Each defective row carries exactly one defect, so the quarantine reason for every planted row is known in advance.
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

COLUMNS = [
    "id", "url", "region", "region_url", "price", "year", "manufacturer", "model", "condition", "cylinders", "fuel",
    "odometer", "title_status", "transmission", "VIN", "drive", "size", "type", "paint_color", "image_url",
    "description", "county", "state", "lat", "long", "posting_date",
]  # fmt: skip
START = datetime(2021, 4, 4, tzinfo=UTC)
DRIFT = {"truck": 0.12, "other": 0.04}  # log-price shift in listings_next.csv


@dataclass(frozen=True)
class Model:
    make: str
    model: str
    msrp: int  # new price, dollars
    depreciation: float  # per year, in log price
    body: str
    size: str
    cylinders: int
    fuel: str
    drive: str
    trims: tuple[tuple[str, float], ...]  # (name, log-price premium)
    weight: float  # share of listings
    first_year: int = 1995
    epa_class: str = "Midsize Cars"
    mpg: int = 25

    @property
    def truck(self) -> bool:
        return self.body in ("pickup", "truck")


CATALOGUE = [
    Model("ford", "f-150", 52000, 0.085, "pickup", "full-size", 8, "gas", "4wd", (("xl", -0.15), ("xlt", 0.0), ("lariat", 0.15), ("platinum", 0.3)), 9, epa_class="Standard Pickup Trucks", mpg=19),
    Model("chevrolet", "silverado 1500", 50000, 0.085, "pickup", "full-size", 8, "gas", "4wd", (("wt", -0.15), ("lt", 0.0), ("ltz", 0.18)), 7, epa_class="Standard Pickup Trucks", mpg=18),
    Model("ram", "1500", 49000, 0.09, "pickup", "full-size", 8, "gas", "4wd", (("tradesman", -0.15), ("big horn", 0.0), ("laramie", 0.18)), 6, epa_class="Standard Pickup Trucks", mpg=19),
    Model("toyota", "tacoma", 38000, 0.06, "pickup", "mid-size", 6, "gas", "4wd", (("sr", -0.1), ("sr5", 0.0), ("trd", 0.12)), 5, epa_class="Small Pickup Trucks", mpg=20),
    Model("toyota", "camry", 28000, 0.08, "sedan", "mid-size", 4, "gas", "fwd", (("le", 0.0), ("se", 0.04), ("xle", 0.12)), 5, mpg=32),
    Model("toyota", "corolla", 22000, 0.08, "sedan", "compact", 4, "gas", "fwd", (("le", 0.0), ("s", 0.04)), 4, epa_class="Compact Cars", mpg=33),
    Model("toyota", "rav4", 30000, 0.075, "SUV", "mid-size", 4, "gas", "4wd", (("le", 0.0), ("xle", 0.08), ("limited", 0.18)), 4, epa_class="Small Sport Utility Vehicles", mpg=29),
    Model("honda", "civic", 23000, 0.08, "sedan", "compact", 4, "gas", "fwd", (("lx", 0.0), ("ex", 0.07), ("si", 0.12)), 5, epa_class="Compact Cars", mpg=34),
    Model("honda", "accord", 28000, 0.085, "sedan", "mid-size", 4, "gas", "fwd", (("lx", 0.0), ("ex", 0.06), ("touring", 0.16)), 5, mpg=31),
    Model("honda", "cr-v", 29000, 0.08, "SUV", "mid-size", 4, "gas", "4wd", (("lx", 0.0), ("ex", 0.07), ("touring", 0.15)), 4, epa_class="Small Sport Utility Vehicles", mpg=29),
    Model("nissan", "altima", 26000, 0.11, "sedan", "mid-size", 4, "gas", "fwd", (("s", 0.0), ("sv", 0.05), ("sl", 0.1)), 4, mpg=31),
    Model("jeep", "wrangler", 36000, 0.05, "SUV", "mid-size", 6, "gas", "4wd", (("sport", 0.0), ("sahara", 0.12), ("rubicon", 0.22)), 5, epa_class="Small Sport Utility Vehicles", mpg=19),
    Model("jeep", "grand cherokee", 40000, 0.11, "SUV", "mid-size", 6, "gas", "4wd", (("laredo", 0.0), ("limited", 0.12), ("overland", 0.2)), 4, epa_class="Standard Sport Utility Vehicles", mpg=21),
    Model("ford", "escape", 27000, 0.12, "SUV", "compact", 4, "gas", "fwd", (("s", 0.0), ("se", 0.05), ("titanium", 0.14)), 4, epa_class="Small Sport Utility Vehicles", mpg=27),
    Model("ford", "mustang", 33000, 0.08, "coupe", "mid-size", 8, "gas", "rwd", (("ecoboost", 0.0), ("gt", 0.25)), 3, epa_class="Subcompact Cars", mpg=21),
    Model("chevrolet", "malibu", 25000, 0.13, "sedan", "mid-size", 4, "gas", "fwd", (("ls", 0.0), ("lt", 0.05)), 3, mpg=29),
    Model("chevrolet", "tahoe", 55000, 0.09, "SUV", "full-size", 8, "gas", "4wd", (("ls", 0.0), ("lt", 0.07), ("premier", 0.17)), 3, epa_class="Standard Sport Utility Vehicles", mpg=17),
    Model("gmc", "sierra 1500", 52000, 0.085, "pickup", "full-size", 8, "gas", "4wd", (("sle", 0.0), ("slt", 0.1), ("denali", 0.25)), 4, epa_class="Standard Pickup Trucks", mpg=18),
    Model("bmw", "3 series", 43000, 0.13, "sedan", "compact", 4, "gas", "rwd", (("base", 0.0), ("sport", 0.05)), 3, epa_class="Compact Cars", mpg=28),
    Model("mercedes-benz", "e-class", 56000, 0.14, "sedan", "mid-size", 4, "gas", "rwd", (("base", 0.0), ("amg", 0.3)), 2, mpg=26),
    Model("hyundai", "elantra", 20000, 0.12, "sedan", "compact", 4, "gas", "fwd", (("se", 0.0), ("sel", 0.05), ("limited", 0.1)), 3, epa_class="Compact Cars", mpg=34),
    Model("subaru", "outback", 30000, 0.08, "wagon", "mid-size", 4, "gas", "4wd", (("base", 0.0), ("premium", 0.05), ("limited", 0.12)), 3, epa_class="Small Sport Utility Vehicles", mpg=28),
    Model("tesla", "model 3", 45000, 0.09, "sedan", "mid-size", 0, "electric", "rwd", (("standard", 0.0), ("long range", 0.12), ("performance", 0.2)), 2, first_year=2017, mpg=130),
    Model("toyota", "prius", 26000, 0.09, "hatchback", "mid-size", 4, "hybrid", "fwd", (("two", 0.0), ("four", 0.08)), 2, epa_class="Midsize Cars", mpg=52),
    Model("porsche", "911", 105000, 0.06, "coupe", "compact", 6, "gas", "rwd", (("carrera", 0.0), ("carrera s", 0.12)), 0.6, epa_class="Minicompact Cars", mpg=20),
    # Rare on purpose: the applicability check should flag these, not price them confidently.
    Model("ferrari", "458 italia", 240000, 0.07, "coupe", "compact", 8, "gas", "rwd", (("base", 0.0),), 0.05, first_year=2010, epa_class="Two Seaters", mpg=16),
]  # fmt: skip
REGIONS = [
    ("sf bay area", "ca", 37.77, -122.42, 0.08), ("los angeles", "ca", 34.05, -118.24, 0.06),
    ("houston", "tx", 29.76, -95.37, 0.0), ("dallas / fort worth", "tx", 32.78, -96.8, 0.0),
    ("new york city", "ny", 40.71, -74.01, 0.03), ("chicago", "il", 41.88, -87.63, -0.02),
    ("seattle-tacoma", "wa", 47.61, -122.33, 0.06), ("denver", "co", 39.74, -104.99, 0.04),
    ("atlanta", "ga", 33.75, -84.39, -0.03), ("orlando", "fl", 28.54, -81.38, -0.02),
    ("detroit metro", "mi", 42.33, -83.05, -0.05), ("phoenix", "az", 33.45, -112.07, 0.01),
]  # fmt: skip
CONDITIONS = [
    ("excellent", 0.0, 0.40),
    ("good", -0.06, 0.40),
    ("like new", 0.05, 0.08),
    ("fair", -0.3, 0.07),
    ("new", 0.1, 0.02),
    ("salvage", -0.6, 0.03),
]
TITLES = [
    ("clean", 0.0, 0.95),
    ("rebuilt", -0.25, 0.025),
    ("salvage", -0.45, 0.012),
    ("lien", 0.0, 0.008),
    ("missing", -0.2, 0.004),
    ("parts only", -0.8, 0.001),
]
COLORS = ["white", "black", "silver", "blue", "red", "grey", "green", "custom", "brown"]
_VIN_CHARS = "ABCDEFGHJKLMNPRSTUVWXYZ0123456789"
PLANTED = {  # defect -> share of listings, each producing exactly the quarantine reason named
    "price_placeholder": 0.075,
    "year_out_of_scope": 0.025,
    "missing_make": 0.012,  # no make anywhere; another 2% carry the make inside the model text and load fine
    "missing_model": 0.008,
    "missing_year": 0.003,
    "price_out_of_scope": 0.0003,
    "missing_posting_date": 0.0005,
    "invalid_odometer": 0.0005,
    "invalid_condition": 0.0005,
    "malformed_row": 0.0005,
}


def _pick(rng: np.random.Generator, options: list[tuple[str, float, float]]) -> tuple[str, float]:
    i = rng.choice(len(options), p=np.array([o[2] for o in options]) / sum(o[2] for o in options))
    return options[i][0], options[i][1]


def true_log_price(
    m: Model,
    trim_premium: float,
    year: int,
    odometer: int,
    condition: float,
    title: float,
    region: float,
    posted: datetime,
    drift: bool,
    state: str = "",
    diesel: bool = False,
) -> float:
    """The generating price, before noise. Tests compare the model against this; nothing at runtime reads it.

    Not log-linear, because real markets are not: depreciation flattens with age, luxury cars lose value fastest in
    their first years, a trim premium fades as the car ages, damage costs more on a newer car, and trucks fetch more
    in truck country and more again with a diesel. On the real export boosted trees beat the tuned linear baseline by
    about 16% in log error on validation; these interactions give the synthetic data the same character."""
    age = max(posted.year + posted.timetuple().tm_yday / 365.25 - year + 0.25, 0)
    expected = 12_000 * max(age, 0.3)
    mileage = -0.18 * odometer / 100_000 - 0.10 * math.tanh((odometer - expected) / 60_000)
    depreciation = -m.depreciation * age + 0.0035 * min(age, 25) ** 2
    if m.msrp >= 45_000 and not m.truck:  # luxury: steep early, then the same slope as everything else
        depreciation -= 0.35 * (1 - math.exp(-age / 2.5))
    trim = trim_premium * math.exp(-age / 8)
    damage = condition * (1 + 0.6 * math.exp(-age / 5)) if condition < 0 else condition
    local = (0.15 if state in ("tx", "co", "mi") else -0.08 if state in ("ny", "ca") else 0.0) if m.truck else 0.0
    torque = 0.15 if diesel and m.truck else 0.0
    shift = (DRIFT["truck"] if m.truck else DRIFT["other"]) if drift else 0.0
    return math.log(m.msrp) + trim + depreciation + mileage + damage + title + region + local + torque + shift


def _vin(rng: np.random.Generator) -> str:
    return "".join(rng.choice(list(_VIN_CHARS), 17))


def _vehicle(rng: np.random.Generator, posted: datetime) -> dict[str, Any]:
    weights = np.array([m.weight for m in CATALOGUE])
    m = CATALOGUE[rng.choice(len(CATALOGUE), p=weights / weights.sum())]
    newest = posted.year + (1 if posted.month >= 9 else 0)
    age = min(int(rng.gamma(2.2, 3.2)), newest - max(m.first_year, 1990))
    year = newest - max(age, 0)
    trim, premium = m.trims[rng.integers(len(m.trims))]
    years_on_road = max(posted.year - year + 0.5, 0.2)
    odometer = int(max(rng.normal(12_000, 4_500), 1_500) * years_on_road * rng.lognormal(0, 0.25))
    condition, cond_effect = _pick(rng, CONDITIONS)
    title, title_effect = _pick(rng, TITLES)
    region = REGIONS[rng.integers(len(REGIONS))]
    return {
        "m": m, "trim": trim, "premium": premium, "year": year, "odometer": odometer, "condition": condition,
        "cond_effect": cond_effect, "title": title, "title_effect": title_effect, "region": region,
        "vin": _vin(rng) if rng.random() < 0.62 else "", "noise": rng.normal(0, 0.14),
        "color": COLORS[rng.integers(len(COLORS))],
        "fuel": "diesel" if m.truck and m.fuel == "gas" and rng.random() < 0.2 else m.fuel,
    }  # fmt: skip


def _price(rng: np.random.Generator, v: dict[str, Any], posted: datetime, drift: bool) -> int:
    lp = true_log_price(
        v["m"],
        v["premium"],
        v["year"],
        v["odometer"],
        v["cond_effect"],
        v["title_effect"],
        v["region"][4],
        posted,
        drift,
        v["region"][1],
        v["fuel"] == "diesel",
    )
    price = math.exp(lp + v["noise"])
    if rng.random() < 0.5:  # dealers price at x,995
        price = math.floor(price / 1000) * 1000 + 995
    return int(min(max(price, 600), 240_000))


def _row(rng: np.random.Generator, listing_id: int, v: dict[str, Any], posted: datetime, price: int) -> dict[str, str]:
    m: Model = v["m"]
    region, state, lat, lon, _ = v["region"]
    hidden = rng.random(8)
    make = m.make
    # The messy, legal variants the real file has: case and spacing, nicknames, currency formatting, US dates.
    if hidden[0] < 0.03:
        make = {"chevrolet": "Chevy", "volkswagen": "VW", "mercedes-benz": "mercedes"}.get(make, f"  {make.title()} ")
    model_text = m.model + (f" {v['trim']}" if hidden[1] < 0.6 else "")
    if hidden[2] < 0.02:  # make typed into the model and the make column left empty: loads, with the make recovered
        make, model_text = "", f"{m.make} {model_text}"
    return {
        "id": str(listing_id),
        "url": f"https://example.invalid/{listing_id}.html",
        "region": region,
        "region_url": "",
        "price": f"${price:,}" if hidden[3] < 0.05 else str(price),
        "year": f"{v['year']}.0",
        "manufacturer": make,
        "model": model_text,
        "condition": v["condition"] if hidden[4] > 0.41 else "",
        "cylinders": "" if hidden[5] < 0.42 or m.cylinders == 0 else f"{m.cylinders} cylinders",
        "fuel": v["fuel"],
        "odometer": str(v["odometer"]) if hidden[6] > 0.01 else "",
        "title_status": v["title"],
        "transmission": "automatic" if rng.random() < 0.85 else "manual",
        "VIN": v["vin"],
        "drive": m.drive if hidden[7] > 0.3 else "",
        "size": m.size if rng.random() < 0.3 else "",
        "type": m.body if rng.random() < 0.8 else "",
        "paint_color": v["color"] if rng.random() < 0.7 else "",
        "image_url": "",
        "description": "",
        "county": "",
        "state": state,
        "lat": f"{lat + rng.normal(0, 0.3):.4f}",
        "long": f"{lon + rng.normal(0, 0.3):.4f}",
        "posting_date": posted.strftime("%m/%d/%Y %H:%M")
        if rng.random() < 0.02
        else posted.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S%z"),
    }


_DEFECTS: dict[str, Any] = {
    "price_placeholder": lambda r, rng: r.update(price=str(rng.choice([0, 1, 10, 123, 1234 // 10]))),
    "year_out_of_scope": lambda r, rng: r.update(year=str(int(rng.integers(1960, 1990)))),
    "missing_make": lambda r, rng: r.update(
        manufacturer="", model=r["model"].split(" ")[-1] if r["manufacturer"] else "thing"
    ),
    "missing_model": lambda r, rng: r.update(
        manufacturer=r["manufacturer"] or "ford", model=str(rng.choice(["", "unknown", "other"]))
    ),
    "missing_year": lambda r, rng: r.update(year=""),
    "price_out_of_scope": lambda r, rng: r.update(price=str(int(rng.integers(300_000, 3_000_000_000)))),
    "missing_posting_date": lambda r, rng: r.update(posting_date=""),
    "invalid_odometer": lambda r, rng: r.update(odometer="-500"),
    "invalid_condition": lambda r, rng: r.update(condition="mint-ish"),
    "malformed_row": None,  # an extra cell; handled when the line is written
}


def _days_weights(days: int) -> np.ndarray:
    w = np.linspace(1, 4, days)  # older listings have expired by the time of an export, so volume rises to the end
    return w / w.sum()


def generate(out: Path, listings: int = 30_000, seed: int = 17, days: int = 30) -> dict[str, Any]:
    rng = np.random.default_rng(seed)
    out.mkdir(parents=True, exist_ok=True)
    next_id = 7_300_000_000
    planted: dict[str, int] = dict.fromkeys(PLANTED, 0)
    main: list[tuple[datetime, dict[str, str], str | None]] = []
    late: list[tuple[datetime, dict[str, str], str | None]] = []
    nxt: list[tuple[datetime, dict[str, str], str | None]] = []
    late_reasons: dict[str, int] = {"listing_already_loaded": 0, "duplicate_row": 0}
    relisted = vehicles = 0
    names, shares = list(PLANTED), np.array(list(PLANTED.values()))

    def emit(bucket: list, day_from: int, day_to: int, drift: bool, n: int, defects: bool) -> None:
        nonlocal next_id, relisted, vehicles
        weights = _days_weights(day_to - day_from)
        while n > 0:
            day = day_from + int(rng.choice(day_to - day_from, p=weights))
            posted = START + timedelta(days=day, seconds=int(rng.integers(0, 86_400)))
            v = _vehicle(rng, posted)
            vehicles += 1
            # About 45% of cars are posted more than once: another region, a few days later, sometimes cheaper.
            copies = 1 + (int(rng.integers(1, 4)) if rng.random() < 0.3 else 0)
            for c in range(copies):
                when = posted + timedelta(
                    days=int(rng.integers(0, 6)) * (c > 0), seconds=int(rng.integers(0, 3600)) * (c > 0)
                )
                if c and (when - START).days >= day_to:
                    continue
                if c:
                    relisted += 1
                    v = {**v, "region": REGIONS[rng.integers(len(REGIONS))]}
                price = _price(rng, v, when, drift)
                if c and rng.random() < 0.3:
                    price = max(600, int(price * 0.95))
                row = _row(rng, next_id, v, when, price)
                defect = None
                if defects:
                    u = rng.random()
                    cum = np.cumsum(shares)
                    if u < cum[-1]:
                        defect = names[int(np.searchsorted(cum, u, side="right"))]
                        if _DEFECTS[defect] is not None:
                            _DEFECTS[defect](row, rng)
                        planted[defect] += 1
                bucket.append((when, row, defect))
                next_id += 1
                n -= 1

    emit(main, 0, days, False, listings, True)
    emit(late, 0, days, False, max(listings // 30, 20), False)  # posted inside the main window, delivered later
    emit(nxt, days, days + 14, True, listings // 3, False)

    # Resends inside the late file: one identical copy of a late row, and repeats of rows the main file delivered.
    clean_main = [r for r in main if r[2] is None]
    for k, i in enumerate(rng.choice(len(clean_main), max(listings // 300, 3), replace=False)):
        when, row, _ = clean_main[int(i)]
        late.append((when, dict(row), "listing_already_loaded"))
        late_reasons["listing_already_loaded"] += 1
        if k < 3:
            twin = late[k]
            late.append((twin[0], dict(twin[1]), "duplicate_row"))
            late_reasons["duplicate_row"] += 1

    for name, bucket in (("listings.csv", main), ("listings_late.csv", late), ("listings_next.csv", nxt)):
        with (out / name).open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(COLUMNS)
            for _, row, defect in sorted(bucket, key=lambda r: (r[0], r[1]["id"])):
                cells = [row[c] for c in COLUMNS]
                writer.writerow(cells + ["stray"] if defect == "malformed_row" else cells)
    _write_specs(out / "specs.csv")

    manifest = {
        "seed": seed,
        "listings": {"main": len(main), "late": len(late), "next": len(nxt)},
        "planted_main": planted,
        "loaded_main": len(main) - sum(planted.values()),
        "planted_late": late_reasons,
        "vehicles": vehicles,
        "relisted": relisted,
        "start": START.date().isoformat(),
        "days": days,
        "drift": DRIFT,
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def _write_specs(path: Path) -> None:
    """The catalogue in the EPA file's columns (one row per model year), so the reference loader has one code path."""
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["make", "model", "baseModel", "year", "cylinders", "displ", "comb08", "VClass", "atvType"])
        epa_make = {"mercedes-benz": "Mercedes-Benz", "gmc": "GMC", "bmw": "BMW"}
        for m in CATALOGUE:
            if m.model in ("1500",):  # the EPA lists Ram pickups without a base model this parser can match
                continue
            for year in range(max(m.first_year, 1990), 2022):
                atv = {"electric": "EV", "hybrid": "Hybrid"}.get(m.fuel, "")
                displ = 0 if m.fuel == "electric" else round(m.cylinders * 0.6, 1)
                writer.writerow(
                    [
                        epa_make.get(m.make, m.make.title()),
                        m.model.title(),
                        m.model.title(),
                        year,
                        m.cylinders,
                        displ,
                        m.mpg,
                        m.epa_class,
                        atv,
                    ]
                )
