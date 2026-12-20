"""The rule-based planner: the deterministic fallback when Claude is not configured, unavailable, or wrong.

It reads intent from fixed phrases (how many, total, average, highest, which, difference ...), takes the
measure column from column-name matches, and turns stage-2 value links into filters. It produces the same
QueryPlan a model would, so everything after planning is shared. Its ceiling is the phrasing it knows.
"""

from __future__ import annotations

import re
from typing import Any

from tant.catalog import ColumnInfo, TableInfo
from tant.plan import ColRef, Filter, Join, Measure, Op, Part, QueryPlan
from tant.retrieve import STOPWORDS, Candidate, Link, stem, tokens

_COMPARE = re.compile(
    r"\b(difference|differ|how (much|many) (more|less|fewer|higher|lower|greater)|change[ds]? (from|between)|"
    r"compared? (to|with)|more than|less than|fewer than)\b"
)
_COUNT = re.compile(r"^\s*(how many|what is the number of|number of|count)\b|\bcount the\b")
_SUM = re.compile(r"\b(total|sum|combined|altogether|in all|overall|all of|across all|cumulative)\b")
_AVG = re.compile(r"\b(average|mean)\b")
_MAX = re.compile(r"\b(highest|most|largest|biggest|greatest|maximum|max|top|best|longest|latest|peak|record)\b")
_MIN = re.compile(r"\b(lowest|least|smallest|fewest|minimum|min|worst|shortest|earliest)\b")
# "which region ...", "who ...", "what team ..."; not "what was the highest ...", which asks for the number.
_WHICH = re.compile(r"^\s*(which|who)\b|^\s*what\s+(?!(is|was|were|are|did|does|do|has|had)\b)\w+")
_THRESHOLD = re.compile(
    r"\b(more than|over|greater than|above|at least|less than|under|below|fewer than|at most)\s+\$?(\d[\d,]*(?:\.\d+)?)"
)
_THRESHOLD_OP: dict[str, Op] = {"more than": ">", "over": ">", "greater than": ">", "above": ">", "at least": ">=",
                 "less than": "<", "under": "<", "below": "<", "fewer than": "<", "at most": "<="}  # fmt: skip
_QUARTER = {"first": "q1", "second": "q2", "third": "q3", "fourth": "q4", "1st": "q1", "2nd": "q2", "3rd": "q3",
            "4th": "q4"}  # fmt: skip
_SKIP = ("flag", "scale", "level", "unit")


class NoPlan(Exception):
    """The rules cannot express this question; the message says why."""


def normalize_question(q: str) -> str:
    """Shared by retrieval and both planners: "the third quarter of 2023" -> "Q3 of 2023"."""
    q = re.sub(r"\b(first|second|third|fourth|1st|2nd|3rd|4th) quarter\b", lambda m: _QUARTER[m.group(1).lower()].upper(),
               q, flags=re.IGNORECASE)  # fmt: skip
    return re.sub(r"\s+", " ", q).strip()


def _measures(t: TableInfo) -> list[ColumnInfo]:
    return [c for c in t.columns if c.numeric and c.semantic not in (*_SKIP, "year") and c.name != "_row"]


def _measure(cand: Candidate, need_numeric: bool) -> ColumnInfo | None:
    t = cand.table
    pool = _measures(t) if need_numeric else [c for c in t.columns if c.semantic not in _SKIP]
    hits = sorted(((cand.column_hits.get(c.name, 0.0), c) for c in pool), key=lambda x: -x[0])
    if hits and hits[0][0] > 0:
        best = hits[0][0]
        tied = [c for h, c in hits if h == best]
        return next((c for c in tied if c.numeric), tied[0])
    numeric = _measures(t)
    by_name = next((c for c in numeric if c.name.lower() == "value"), None)
    if by_name:
        return by_name
    return numeric[0] if len(numeric) == 1 else None


def _choose_links(links: list[Link], exclude: set[str]) -> list[Link]:
    """One link per column, longest and exact first, no two covering the same words of the question."""
    chosen: list[Link] = []
    used: set[int] = set()
    order = sorted(
        (lk for lk in links if lk.kind != "number" and lk.column not in exclude),
        key=lambda lk: (lk.kind != "exact", -(lk.span[1] - lk.span[0]), -lk.rows),
    )
    for lk in order:
        span = set(range(*lk.span))
        if span & used or any(c.column == lk.column for c in chosen):
            continue
        chosen.append(lk)
        used |= span
    return chosen


def _year_col(t: TableInfo) -> ColumnInfo | None:
    return next((c for c in t.columns if c.semantic == "year" and c.dtype in ("int", "text")), None)


def _years(question: str, t: TableInfo) -> list[str]:
    yc = _year_col(t)
    if yc is None or yc.min_value is None and yc.dtype == "int":
        return []
    out = []
    for y in re.findall(r"\b(1[89]\d\d|20\d\d)\b", question):
        if yc.dtype == "text" or (
            yc.min_value is not None and yc.max_value is not None and yc.min_value <= int(y) <= yc.max_value
        ):
            out.append(y)
    return list(dict.fromkeys(out))


def _join(a: TableInfo, b: TableInfo) -> tuple[ColumnInfo, ColumnInfo] | None:
    """A key two tables share: same name ignoring case and punctuation, or overlapping example values."""

    def norm(s: str) -> str:
        return re.sub(r"[^a-z0-9]", "", s.lower())

    for ca in a.columns:
        for cb in b.columns:
            if ca.semantic in _SKIP or cb.semantic in _SKIP or ca.dtype != cb.dtype:
                continue
            if norm(ca.name) == norm(cb.name) and ca.semantic != "year":
                return ca, cb
    for ca in a.columns:
        for cb in b.columns:
            if ca.dtype == cb.dtype == "text" and set(ca.sample_values) & set(cb.sample_values):
                return ca, cb
    return None


def _group_column(question: str, t: TableInfo, cand: Candidate) -> ColumnInfo | None:
    m = re.match(r"^\s*(?:which|what)\s+(\w+)", question.lower())
    if m:
        word = stem(m.group(1))
        for c in t.columns:
            if c.dtype == "text" and c.semantic not in _SKIP and word in {stem(x) for x in tokens(c.name)}:
                return c
    labels = [c for c in t.columns if c.semantic == "label" and c.dtype == "text"]
    if labels:
        return labels[0]
    return next((c for c in t.columns if c.dtype == "text" and c.semantic not in _SKIP), None)


def _filters(tid: int, links: list[Link], t: TableInfo) -> list[Filter]:
    out = []
    for lk in links:
        c = t.col(lk.column)
        if c is None:
            continue
        # A partial match ("italy" in "Italy (ITA)") filters on the whole cell it matched.
        out.append(Filter(table=tid, column=c.name, op="=", value=str(lk.value)))
    return out


def plan(question: str, cands: list[Candidate]) -> QueryPlan:
    if not cands:
        raise NoPlan("no table matched the question")
    q = question.lower()
    compare = bool(_COMPARE.search(q))
    count = bool(_COUNT.search(q))
    want_sum = bool(_SUM.search(q))
    avg = bool(_AVG.search(q))
    mx, mn = bool(_MAX.search(q)), bool(_MIN.search(q))
    which = bool(_WHICH.search(q))

    # "how many points did X score" asks for a numeric column, not a row count.
    count_noun = re.match(r"^\s*how many\s+(\w+)", q)
    main = cands[0]
    if count and count_noun:
        noun = stem(count_noun.group(1))
        for cand in cands[:2]:
            for c in _measures(cand.table):
                if noun in {stem(x) for x in tokens(c.name)}:
                    count, main = False, cand
                    break

    need_numeric = compare or want_sum or avg or ((mx or mn) and not count)
    # The measure's table: the best candidate that has a matching numeric column, if the question needs one.
    if need_numeric:
        scored = [(cand, _measure(cand, True)) for cand in cands]
        with_hits = [(cand, m) for cand, m in scored if m is not None and cand.column_hits.get(m.name, 0) > 0]
        fallback = [cand for cand, m in scored if m is not None] or [main]
        main = with_hits[0][0] if with_hits else fallback[0]
    t = main.table
    tid = t.id
    measure_col = _measure(main, need_numeric)

    group_col = None
    agg = "value"
    if which and (mx or mn):
        group_col = _group_column(question, t, main)
        if group_col is None:
            raise NoPlan("could not tell which column holds the things being compared")
        agg = "sum" if measure_col is not None and measure_col.numeric else "count"
    elif count:
        agg = "count"
    elif avg:
        agg = "avg"
    elif mx and measure_col is not None and measure_col.numeric:
        agg = "max"
    elif mn and measure_col is not None and measure_col.numeric:
        agg = "min"
    elif want_sum and measure_col is not None and measure_col.numeric:
        agg = "sum"

    exclude = {measure_col.name} if measure_col is not None and agg != "count" else set()
    if group_col is not None:
        exclude.add(group_col.name)
    links = _choose_links(main.links, exclude)
    filters = _filters(tid, links, t)

    tables = [tid]
    joins: list[Join] = []
    # Words matched only in another candidate table pull that table in through a shared key.
    covered = {i for lk in links for i in range(*lk.span)}
    for other in cands:
        if other is main or len(tables) >= 2:
            continue
        extra = [lk for lk in _choose_links(other.links, set()) if not set(range(*lk.span)) & covered]
        extra = [lk for lk in extra if lk.kind == "exact"]
        key = _join(t, other.table) if extra else None
        if key and extra:
            tables.append(other.table.id)
            joins.append(
                Join(left=ColRef(table=tid, column=key[0].name), right=ColRef(table=other.table.id, column=key[1].name))
            )
            filters += _filters(other.table.id, extra, other.table)

    yc = _year_col(t)
    years = _years(question, t)
    year_filters = [Filter(table=tid, column=yc.name, op="=", value=y) for y in years] if yc else []

    for m in _THRESHOLD.finditer(q):
        target = measure_col if measure_col is not None and measure_col.numeric else None
        if target is None:
            continue
        filters.append(
            Filter(table=tid, column=target.name, op=_THRESHOLD_OP[m.group(1)], value=m.group(2).replace(",", ""))
        )

    if agg != "count" and measure_col is None:
        raise NoPlan("no column of the matched table fits what is being asked for")

    def measure(a: str) -> Measure:
        if a == "count":
            return Measure(agg="count")
        assert measure_col is not None
        return Measure(agg=a, table=tid, column=measure_col.name)  # type: ignore[arg-type]

    if compare:
        part_agg = "sum" if measure_col is not None and measure_col.numeric else agg
        if len(year_filters) >= 2:
            first, second = year_filters[0], year_filters[1]
            if re.search(r"\b(change[ds]?|grow|grew|increase|decrease|rise|fall)\b", q) and int(first.value or 0) < int(
                second.value or 0
            ):
                first, second = second, first  # a change from y1 to y2 is y2 - y1
            parts = [
                Part(filters=[first], measure=measure(part_agg)),
                Part(filters=[second], measure=measure(part_agg)),
            ]
            return QueryPlan(tables=tables, joins=joins, filters=filters, parts=parts, combine="difference",
                             rationale="two years of the same quantity, subtracted")  # fmt: skip
        same_col: dict[str, list[Filter]] = {}
        for f in filters:
            same_col.setdefault(f.column, []).append(f)
        for col_name, fs in same_col.items():  # noqa: B007 - the pair found is used after the loop
            if len(fs) >= 2:
                break
        else:
            # Two values of one column: re-link allowing several per column.
            multi = [lk for lk in main.links if lk.kind == "exact" and lk.column not in exclude]
            by_col: dict[str, list[Link]] = {}
            for lk in sorted(multi, key=lambda lk: lk.span[0]):
                if not any(o.span == lk.span for o in by_col.get(lk.column, [])):
                    by_col.setdefault(lk.column, []).append(lk)
            pair = next((v for v in by_col.values() if len(v) >= 2), None)
            if pair is None:
                raise NoPlan("a comparison needs two years or two named things to compare")
            fs = _filters(tid, pair[:2], t)
            col_name = fs[0].column
        shared = [f for f in filters if f.column != col_name] + year_filters
        parts = [Part(filters=[fs[0]], measure=measure(part_agg)), Part(filters=[fs[1]], measure=measure(part_agg))]
        return QueryPlan(tables=tables, joins=joins, filters=shared, parts=parts, combine="difference",
                         rationale="the same quantity for two named things, subtracted")  # fmt: skip

    filters += year_filters
    include_totals = any(_is_total_label(v) for v in (f.value for f in filters if f.table == tid))
    if group_col is not None:
        return QueryPlan(
            tables=tables, joins=joins, filters=filters, parts=[Part(measure=measure(agg))],
            group_by=[ColRef(table=tid, column=group_col.name)], order="desc" if mx else "asc", limit=1,
            answer_is="group", include_totals=include_totals,
            rationale=f"group by {group_col.name}, rank by {agg}",
        )  # fmt: skip
    if not filters and agg == "value":
        raise NoPlan("nothing in the question picks out a row")
    return QueryPlan(tables=tables, joins=joins, filters=filters, parts=[Part(measure=measure(agg))],
                     include_totals=include_totals, rationale=f"{agg} of {measure_col.name if measure_col else 'rows'}")  # fmt: skip


def _is_total_label(v: Any) -> bool:
    return isinstance(v, str) and bool(re.search(r"^(total|all)\b|\btotal$", v.strip(), re.IGNORECASE))


__all__ = ["NoPlan", "normalize_question", "plan", "STOPWORDS"]
