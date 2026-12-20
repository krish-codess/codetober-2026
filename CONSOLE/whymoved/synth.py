"""A synthetic online shop's warehouse: daily orders and revenue by region and channel, delivered as monthly CSV
files with the defects real deliveries have, plus an annotations page in Wikimedia's format.

It exists for two reasons. It is the second source the system consumes identically to the real one (raw store ->
loader -> warehouse), and it carries ground truth: every planted movement says which day, which metric, which
segment and by how much, so the detector's recall, its false-alarm rate and attribution's accuracy can be measured
rather than eyeballed (see `whymoved evaluate`).

Seeded and byte-deterministic: the same seed and end date write identical files.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import random
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from whymoved import sources

REGIONS = {
    "na-east": 0.22, "na-west": 0.14, "eu-north": 0.12, "eu-south": 0.10,
    "apac": 0.18, "latam": 0.10, "mea": 0.06, "oceania": 0.08,
}  # fmt: skip
CHANNELS = {"web": 0.45, "ios": 0.25, "android": 0.22, "partner": 0.08}
ORDER_VALUE = {
    "na-east": 62.0, "na-west": 66.0, "eu-north": 58.0, "eu-south": 49.0,
    "apac": 44.0, "latam": 38.0, "mea": 41.0, "oceania": 55.0,
}  # fmt: skip
WEEKDAY = (1.00, 0.97, 0.96, 0.98, 1.04, 1.12, 1.08)  # Monday .. Sunday
NOISE = 0.035  # per-cell lognormal sigma: about what a real shop's daily orders do


@dataclass(frozen=True)
class Event:
    """A planted movement. `start` counts days from the first day of the series."""

    start: int
    days: int
    dimension: str
    segment: str
    multiplier: float
    metrics: tuple[str, ...]
    kind: str  # data_issue | real_change | event
    title: str
    annotated: bool


EVENTS = (
    Event(
        150,
        1,
        "channel",
        "android",
        0.35,
        ("shop_orders", "shop_revenue"),
        "data_issue",
        "Android app stopped sending purchase events",
        True,
    ),
    Event(
        260,
        4,
        "region",
        "eu-south",
        1.45,
        ("shop_orders", "shop_revenue"),
        "real_change",
        "Spring sale in Southern Europe",
        True,
    ),
    Event(
        390,
        2,
        "channel",
        "partner",
        2.20,
        ("shop_orders", "shop_revenue"),
        "event",
        "Partner newsletter feature",
        False,
    ),
    Event(
        520,
        1,
        "region",
        "apac",
        0.55,
        ("shop_orders", "shop_revenue"),
        "event",
        "Payment provider outage in APAC",
        True,
    ),
    Event(
        640, 3, "region", "na-west", 0.80, ("shop_revenue",), "real_change", "Price test in North America West", False
    ),
    Event(
        760,
        1,
        "channel",
        "ios",
        0.45,
        ("shop_orders", "shop_revenue"),
        "data_issue",
        "iOS release dropped the checkout event",
        True,
    ),
    Event(
        880,
        2,
        "region",
        "latam",
        1.60,
        ("shop_orders", "shop_revenue"),
        "real_change",
        "Hot Sale in Latin America",
        False,
    ),
    Event(
        1000, 1, "channel", "web", 0.82, ("shop_orders", "shop_revenue"), "event", "CDN incident on the web store", True
    ),
)
RECENT = Event(
    -3,
    2,
    "region",
    "na-east",
    0.70,
    ("shop_orders", "shop_revenue"),
    "event",
    "Storm closes warehouses in North America East",
    False,
)


def _date_text(day: dt.date, rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.05:
        return day.strftime("%d/%m/%Y")
    if roll < 0.08:
        return day.isoformat() + "T00:00:00Z"
    return day.isoformat()


def _label(value: str, rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.02:
        return value.upper()
    if roll < 0.03:
        return f" {value} "
    if roll < 0.035:
        return value.replace("-", "_")
    return value


def _number(value: float, decimals: int, rng: random.Random) -> str:
    text = f"{value:,.{decimals}f}" if rng.random() < 0.03 else f"{value:.{decimals}f}"
    return text


def generate(out: Path, first: dt.date, end: dt.date, seed: int) -> dict[str, object]:
    """Write the deliveries for `first`..`end` into `out` (a raw store root) and return the ground-truth manifest.

    Anchored on `first`: running it again a day later appends a day and re-delivers only the newest month, the
    way a real export does, instead of rewriting history.
    """
    rng = random.Random(seed)
    days = (end - first).days + 1
    events = [*EVENTS, replace(RECENT, start=days + RECENT.start)]
    truth: list[dict[str, object]] = []
    for e in events:
        if e.start + e.days > days or e.start < 0:
            continue
        truth.append(asdict(e) | {"first_day": (first + dt.timedelta(days=e.start)).isoformat(),
                                  "last_day": (first + dt.timedelta(days=e.start + e.days - 1)).isoformat()})  # fmt: skip

    by_month: dict[str, list[list[str]]] = {}
    late: list[list[str]] = []
    gaps = 0
    for i in range(days):
        day = first + dt.timedelta(days=i)
        years = i / 365.25
        level = (
            40_000
            * (1.15**years)
            * WEEKDAY[day.weekday()]
            * (1 + 0.18 * math.cos(2 * math.pi * (day.timetuple().tm_yday - 340) / 365.25))
        )
        rows = by_month.setdefault(day.strftime("%Y-%m"), [])
        for region, r_share in REGIONS.items():
            for channel, c_share in CHANNELS.items():
                orders = level * r_share * c_share * math.exp(rng.gauss(0, NOISE))
                revenue = orders * ORDER_VALUE[region] * math.exp(rng.gauss(0, 0.02))
                for e in events:
                    if (
                        e.start <= i < e.start + e.days
                        and (region if e.dimension == "region" else channel) == e.segment
                    ):
                        if "shop_orders" in e.metrics:
                            orders *= e.multiplier
                        revenue *= e.multiplier
                orders_n = max(0, round(orders))
                row = [
                    _date_text(day, rng),
                    _label(region, rng),
                    _label(channel, rng),
                    _number(orders_n, 0, rng),
                    _number(revenue, 2, rng),
                ]
                roll = rng.random()
                if roll < 0.001 and i < days - 5:  # a missing region-channel day; half of them arrive late
                    gaps += 1
                    if rng.random() < 0.5:
                        late.append([day.isoformat(), region, channel, str(orders_n), f"{revenue:.2f}"])
                    continue
                if roll < 0.0015:
                    row[3] = ""  # missing value
                elif roll < 0.0017:
                    row[3] = f"-{orders_n}"  # negative count
                elif roll < 0.0020:
                    row[1] = rng.choice(["test-region", "unknown", "eu-west"])  # a segment that does not exist
                elif roll < 0.0022:
                    row = row[:3]  # truncated line
                elif roll < 0.0024:
                    row[0] = f"{day.year}-{day.month:02d}-{day.day + 40:02d}"  # impossible date
                rows.append(row)
                if rng.random() < 0.01:
                    rows.append(list(row))  # the same line delivered twice
                elif rng.random() < 0.002 and len(row) == 5 and row[3]:
                    rows.append([*row[:3], str(int(float(row[3].replace(",", "")) + 7)), row[4]])  # a conflicting twin
                if day > end - dt.timedelta(days=4) and rng.random() < 0.3:
                    # the last few days are restated a day later: late, slightly higher counts
                    late.append(
                        [day.isoformat(), region, channel, str(round(orders_n * 1.02)), f"{revenue * 1.02:.2f}"]
                    )

    header = ["date", "region", "channel", "orders", "revenue"]
    written: list[str] = []
    for month, rows in by_month.items():
        y, m = map(int, month.split("-"))
        delivered = dt.datetime(y + (m == 12), m % 12 + 1, 1, 6, tzinfo=dt.UTC)
        if month == end.strftime("%Y-%m"):
            delivered = dt.datetime.combine(end + dt.timedelta(days=1), dt.time(5), tzinfo=dt.UTC)
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\r\n" if m % 4 == 0 else "\n")
        writer.writerow(header)
        writer.writerows(rows)
        content = buf.getvalue().encode("utf-8-sig" if m == 7 else "utf-8")  # one export a year arrives with a BOM
        written.append(str(sources.store(out, "synthetic", "orders", f"orders-{month}", "csv", content, delivered)))
    buf = io.StringIO(newline="")
    csv.writer(buf, lineterminator="\n").writerows([header, *late])
    late_at = dt.datetime.combine(end + dt.timedelta(days=2), dt.time(5), tzinfo=dt.UTC)
    written.append(
        str(sources.store(out, "synthetic", "orders", "orders-late", "csv", buf.getvalue().encode(), late_at))
    )

    notes = [
        {"date": t["first_day"], "start": t["first_day"], "end": t["last_day"], "title": t["title"],
         "note": f"{t['segment']} {t['dimension']}: about {abs(float(t['multiplier']) - 1):.0%} {'up' if float(t['multiplier']) > 1 else 'down'}.",  # type: ignore[arg-type]
         "kind": t["kind"]}
        for t in truth if t["annotated"]
    ]  # fmt: skip
    notes += [
        {"date": "2024-13-01", "title": "Quarterly planning", "note": "A date that cannot exist."},
        {"date": first.isoformat(), "start": (first + dt.timedelta(days=9)).isoformat(), "end": (first + dt.timedelta(days=3)).isoformat(),
         "title": "Range written backwards", "note": "Ends before it starts."},
        {"date": (first + dt.timedelta(days=30)).isoformat(), "title": "", "note": "No title."},
    ]  # fmt: skip
    page = {"description": "Annotations for the shop's order metrics.", "annotations": notes}
    written.append(
        str(
            sources.store(out, "synthetic", "annotations", "shop", "json", json.dumps(page, indent=1).encode(), late_at)
        )
    )
    return {"seed": seed, "first_day": first.isoformat(), "last_day": end.isoformat(), "days": days,
            "gaps": gaps, "events": truth, "files": written}  # fmt: skip
