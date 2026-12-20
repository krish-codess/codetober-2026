"""Written summaries of a change, from templates over stored numbers. Deliberately not a language model: every number
in the text is one the database holds (tests parse them back out and compare), the same inputs always give the
same words, and nothing can be invented. Trustworthy enough to read without the chart means: say what moved, by
how much against what, how sure we are, which segments carried it, what offset it, and what people already know
about it, including when the move is a data issue rather than a real one.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass

from whymoved.stats import Contribution, concentration


@dataclass(frozen=True)
class Note:
    title: str
    kind: str  # data_issue | real_change | event
    starts_on: dt.date
    ends_on: dt.date
    source: str


@dataclass(frozen=True)
class Context:
    title: str
    unit: str
    grain: str
    owner: str
    period: dt.date
    actual: float
    expected: float
    z: float
    p_adjusted: float
    higher_is_better: bool
    by_dimension: dict[str, list[Contribution]]
    notes: Sequence[Note]
    streak: int  # consecutive significant periods in the same direction, ending at this one


def amount(value: float, unit: str, signed: bool = False) -> str:
    sign = ("+" if value > 0 else "−" if value < 0 else "") if signed else ("−" if value < 0 else "")
    v = abs(value)
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if v >= size:
            text = f"{v / size:.3g}{suffix}" if v / size < 100 else f"{v / size:.0f}{suffix}"
            break
    else:
        text = f"{v:.3g}" if v < 100 else f"{v:.0f}"
    return f"{sign}${text}" if unit == "USD" else f"{sign}{text} {unit}"


def percent(value: float, signed: bool = True) -> str:
    sign = ("+" if value > 0 else "−" if value < 0 else "") if signed else ""
    v = abs(value) * 100
    return f"{sign}{v:.1f}%" if v < 10 else f"{sign}{v:.0f}%"


def when(period: dt.date, grain: str) -> str:
    return f"the week of {day(period)}" if grain == "week" else f"{period:%a} {day(period)}"


def day(d: dt.date) -> str:
    return f"{d.day} {d:%b %Y}"  # not %-d: Windows' strftime has no unpadded day


def chance(p: float) -> str:
    if p < 0.001:
        return "below 0.1%"
    return f"about {p:.1%}" if p < 0.1 else f"about {p:.0%}"


def driver(by_dimension: dict[str, list[Contribution]]) -> str | None:
    """The dimension whose single biggest segment carries the largest share of the gross movement."""
    best = max(by_dimension.items(), key=lambda kv: concentration(kv[1]), default=None)
    return best[0] if best else None


def headline(ctx: Context) -> str:
    rel = ctx.actual / ctx.expected - 1
    d = driver(ctx.by_dimension)
    top = ctx.by_dimension[d][0].segment if d and ctx.by_dimension[d] else None
    return f"{percent(rel)} vs expected" + (f", mostly {top}" if top else "")


def narrative(ctx: Context) -> str:
    rel = ctx.actual / ctx.expected - 1
    up = rel > 0
    move = "rise" if up else "drop"
    good = up == ctx.higher_is_better
    unit = ctx.unit
    lag = "the same weekday over the previous eight weeks" if ctx.grain == "day" else "the previous eight weeks"
    out = [
        f"{ctx.title} {'was' if ctx.grain == 'week' else 'were'} {amount(ctx.actual, unit)} on {when(ctx.period, ctx.grain)}, "
        f"{percent(abs(rel), signed=False)} {'above' if up else 'below'} the {amount(ctx.expected, unit)} expected from {lag}"
        f" ({'good' if good else 'bad'} news for this metric).",
        f"This is unlikely to be routine fluctuation: the chance of a move this large from noise alone, adjusted for every "
        f"metric and period tested, is {chance(ctx.p_adjusted)} (z = {ctx.z:+.1f}).",
    ]
    d = driver(ctx.by_dimension)
    if d:
        parts = ctx.by_dimension[d]
        total = sum(c.delta for c in parts)
        same = [c for c in parts if (c.delta > 0) == (total > 0) and c.delta != 0]
        named, covered = [], 0.0
        for c in same:
            named.append(c)
            covered += c.share
            if covered >= 0.6 or len(named) == 3:
                break
        label = d.replace("_", " ")
        pieces = [
            f"{c.segment} ({amount(c.delta, unit, signed=True)}, {percent(c.delta / c.expected) if c.expected else 'new'} for that {label};"
            f" {percent(c.share, signed=False)} of the {move}{'' if c.z is None or abs(c.z) >= 3 else ', within its own normal range'})"
            for c in named
        ]
        if pieces:
            out.append(f"By {label}, the {move} comes from " + _join(pieces) + ".")
        offset = [c for c in parts if c not in named and (c.delta > 0) != (total > 0) and abs(c.share) >= 0.1]
        if offset:
            c = offset[0]
            out.append(
                f"{c.segment} moved the other way ({amount(c.delta, unit, signed=True)}), offsetting {percent(abs(c.share), signed=False)} of it."
            )
        others = [k.replace("_", " ") for k in ctx.by_dimension if k != d]
        if others:
            out.append(
                f"Split by {_join(others)} the move is spread more evenly, so {label} is the better explanation."
            )
    if ctx.streak > 1:
        out.append(
            f"It is the {_ordinal(ctx.streak)} {'week' if ctx.grain == 'week' else 'day'} in a row flagged in this direction."
        )
    if ctx.notes:
        for n in ctx.notes[:2]:
            span = day(n.starts_on) + (f" to {day(n.ends_on)}" if n.ends_on != n.starts_on else "")
            who = "Wikimedia" if n.source == "wikimedia" else "The owner" if n.source == "human" else "An imported note"
            meaning = {
                "data_issue": "a data issue, so the number moved but what it measures may not have",
                "real_change": "a real change in the underlying activity",
                "event": "an event that explains the period",
            }[n.kind]
            out.append(f"{who} annotated {span} as “{n.title}”: {meaning}.")
    else:
        out.append(f"Nobody has annotated this yet; {ctx.owner}, who owns the metric, can add the reason.")
    return " ".join(out)


def _join(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
