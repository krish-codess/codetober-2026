"""The query plan: the only thing a planner (Claude or the rules) may produce.

A plan names tables, columns, filters and one aggregation; it never contains SQL and never contains the answer.
`validate` checks it against the catalog; `compile` turns it into one parameterized DuckDB statement whose
identifiers come from the catalog (quoted) and whose values are all bound parameters.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from tant.catalog import ColumnInfo, TableInfo

Op = Literal["=", "!=", "<", "<=", ">", ">=", "contains", "in", "is_null", "not_null"]
Agg = Literal["value", "count", "count_distinct", "sum", "avg", "min", "max", "median"]
MAX_VALUE_ROWS = 20
MAX_EVIDENCE_ROWS = 200


class ColRef(BaseModel):
    table: int = Field(description="table_id from the candidate tables")
    column: str = Field(description="exact column name from that table")


class Filter(BaseModel):
    table: int
    column: str
    op: Op
    value: str | None = Field(default=None, description="for = != < <= > >= contains; numbers and dates as text")
    values: list[str] = Field(default_factory=list, description="for op 'in'")


class Measure(BaseModel):
    agg: Agg = Field(description="'value' returns the cell(s) themselves; the rest aggregate the matching rows")
    table: int | None = None
    column: str | None = Field(default=None, description="omit only for count of rows")


class Part(BaseModel):
    filters: list[Filter] = Field(default_factory=list, description="filters for this part only")
    measure: Measure


class Join(BaseModel):
    left: ColRef
    right: ColRef


class QueryPlan(BaseModel):
    tables: list[int] = Field(description="table_ids used, 1 to 3; more than one requires joins")
    joins: list[Join] = Field(default_factory=list)
    filters: list[Filter] = Field(default_factory=list, description="filters shared by every part")
    parts: list[Part] = Field(description="one part, or two when the question compares two quantities")
    combine: Literal["none", "difference", "ratio", "percent_change", "sum"] = Field(
        default="none", description="how two parts combine: part1 - part2, part1 / part2, (part1 - part2) / part2 * 100"
    )
    group_by: list[ColRef] = Field(default_factory=list)
    order: Literal["none", "asc", "desc"] = Field(default="none", description="order groups by the measure")
    limit: int | None = Field(default=None, ge=1, le=100)
    answer_is: Literal["measure", "group"] = Field(
        default="measure", description="'group' when the question asks which/who (the winning group's label)"
    )
    include_totals: bool = Field(default=False, description="true only when a total row itself is asked about")
    rationale: str = Field(default="", description="one sentence: why these tables, columns and filters")


class PlanError(ValueError):
    """The plan does not fit the catalog. The message is written to be fed back to the planner."""


@dataclass
class Compiled:
    sql: str
    params: list[Any]
    evidence_sql: str
    evidence_params: list[Any]
    aliases: dict[int, str]
    units: tuple[str | None, float]  # of the answer
    measure_column: ColRef | None
    excluded: list[str]
    group_exprs: list[str]  # evidence for a "which ..." answer is narrowed to the winning group


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _column(tables: dict[int, TableInfo], plan_tables: list[int], table: int | None, column: str | None) -> ColumnInfo:
    if table is None or table not in plan_tables:
        raise PlanError(f"table {table} is not one of the plan's tables {plan_tables}")
    if column is None:
        raise PlanError("a column is required here")
    c = tables[table].col(column)
    if c is None:
        names = ", ".join(repr(x.name) for x in tables[table].columns)
        raise PlanError(f"table {table} has no column {column!r}; its columns are {names}")
    return c


def _coerce(c: ColumnInfo, raw: str | None, op: str) -> Any:
    if raw is None:
        raise PlanError(f"filter on {c.name!r} with op {op!r} needs a value")
    if c.dtype in ("int", "float"):
        try:
            v = float(raw.replace(",", "").replace("$", "").strip())
        except ValueError as exc:
            raise PlanError(f"column {c.name!r} is numeric; {raw!r} is not a number") from exc
        if not math.isfinite(v):
            raise PlanError(f"{raw!r} is not a finite number")
        return v
    if c.dtype == "date":
        try:
            return dt.date.fromisoformat(raw.strip())
        except ValueError as exc:
            raise PlanError(f"column {c.name!r} holds dates; give {raw!r} as YYYY-MM-DD") from exc
    if c.dtype == "bool":
        if raw.strip().lower() not in ("true", "false"):
            raise PlanError(f"column {c.name!r} is true/false")
        return raw.strip().lower() == "true"
    if len(raw) > 500:
        raise PlanError("filter value too long")
    return raw


def validate(plan: QueryPlan, tables: dict[int, TableInfo]) -> None:
    if not 1 <= len(plan.tables) <= 3 or len(set(plan.tables)) != len(plan.tables):
        raise PlanError("a plan uses one to three distinct tables")
    for t in plan.tables:
        if t not in tables:
            raise PlanError(f"table {t} is not among the candidate tables {sorted(tables)}")
    if not 1 <= len(plan.parts) <= 2:
        raise PlanError("a plan has one part, or two when comparing")
    if len(plan.parts) == 2 and plan.combine == "none":
        raise PlanError("two parts need combine: difference, ratio, percent_change or sum")
    if len(plan.parts) == 1 and plan.combine != "none":
        raise PlanError(f"combine {plan.combine!r} needs two parts")
    if len(plan.tables) > 1 and len(plan.joins) != len(plan.tables) - 1:
        raise PlanError(f"{len(plan.tables)} tables need {len(plan.tables) - 1} join(s)")
    for j in plan.joins:
        a = _column(tables, plan.tables, j.left.table, j.left.column)
        b = _column(tables, plan.tables, j.right.table, j.right.column)
        if j.left.table == j.right.table:
            raise PlanError("a join connects two different tables")
        if (a.dtype in ("int", "float")) != (b.dtype in ("int", "float")) and "text" not in (a.dtype, b.dtype):
            raise PlanError(f"cannot join {a.name!r} ({a.dtype}) to {b.name!r} ({b.dtype})")
    for f in plan.filters + [f for p in plan.parts for f in p.filters]:
        c = _column(tables, plan.tables, f.table, f.column)
        if f.op == "in":
            if not 1 <= len(f.values) <= 50:
                raise PlanError("'in' takes 1 to 50 values")
            for v in f.values:
                _coerce(c, v, f.op)
        elif f.op not in ("is_null", "not_null"):
            _coerce(c, f.value, f.op)
            if f.op == "contains" and c.dtype != "text":
                raise PlanError(f"'contains' needs a text column; {c.name!r} is {c.dtype}")
            if f.op in ("<", "<=", ">", ">=") and c.dtype in ("text", "bool"):
                raise PlanError(f"{f.op} needs a numeric or date column; {c.name!r} is {c.dtype}")
    for p in plan.parts:
        m = p.measure
        if m.agg == "count" and m.column is None:
            continue
        c = _column(tables, plan.tables, m.table, m.column)
        if m.agg in ("sum", "avg", "median") and not c.numeric:
            raise PlanError(f"{m.agg} needs a numeric column; {c.name!r} is {c.dtype}")
        if m.agg in ("min", "max") and c.dtype in ("text", "bool"):
            raise PlanError(f"{m.agg} needs a numeric or date column; {c.name!r} is {c.dtype}")
        if m.agg in ("sum", "avg", "median", "min", "max") and m.table is not None:
            _mixed_units(tables[m.table], plan, m.table)
    for g in plan.group_by:
        _column(tables, plan.tables, g.table, g.column)
    if plan.group_by and len(plan.parts) > 1:
        raise PlanError("group_by applies to single-part plans only")
    if plan.answer_is == "group" and not plan.group_by:
        raise PlanError("answer_is 'group' needs group_by")
    if plan.combine != "none" and any(p.measure.agg == "value" for p in plan.parts):
        for p in plan.parts:
            if p.measure.agg == "value" and p.measure.table is not None:
                c = _column(tables, plan.tables, p.measure.table, p.measure.column)
                if not c.numeric:
                    raise PlanError("comparing two parts needs numeric values")


def _mixed_units(t: TableInfo, plan: QueryPlan, tid: int) -> None:
    """A long table whose 'unit' column has several values must be filtered to one before aggregating."""
    unit_col = next((c for c in t.columns if c.semantic == "unit"), None)
    if unit_col is None or unit_col.distinct_count <= 1:
        return
    filtered = {f.column.lower() for f in plan.filters + [f for p in plan.parts for f in p.filters] if f.table == tid}
    if not filtered & {"unit", "section"}:
        raise PlanError(
            f"table {tid} mixes units ({', '.join(unit_col.sample_values)}); filter on 'unit' or 'section' first"
        )


def _filter_sql(f: Filter, alias: str, c: ColumnInfo, params: list[Any]) -> str:
    col = f"{alias}.{_q(c.name)}"
    if f.op == "is_null":
        return f"{col} IS NULL"
    if f.op == "not_null":
        return f"{col} IS NOT NULL"
    if c.dtype == "text":
        if f.op == "contains":
            params.append(f.value)
            return f"contains(lower({col}), lower(?))"
        if f.op == "in":
            params.extend(f.values)
            return f"lower(trim({col})) IN ({', '.join('lower(trim(?))' for _ in f.values)})"
        params.append(f.value)
        sql_op = "=" if f.op == "=" else "<>"
        return f"lower(trim({col})) {sql_op} lower(trim(?))"
    if f.op == "in":
        params.extend(_coerce(c, v, f.op) for v in f.values)
        return f"{col} IN ({', '.join('?' for _ in f.values)})"
    params.append(_coerce(c, f.value, f.op))
    return f"{col} {'<>' if f.op == '!=' else f.op} ?"


_AGG_SQL = {"count": "count({})", "count_distinct": "count(DISTINCT {})", "sum": "sum({})", "avg": "avg({})",
            "min": "min({})", "max": "max({})", "median": "median({})"}  # fmt: skip


def compile_plan(plan: QueryPlan, tables: dict[int, TableInfo]) -> Compiled:
    validate(plan, tables)
    aliases = {t: f"t{i}" for i, t in enumerate(plan.tables)}
    params: list[Any] = []
    first = plan.tables[0]
    from_sql = f"read_parquet(?) {aliases[first]}"
    params.append(tables[first].parquet_path)
    for j in plan.joins:
        joined = j.right.table if j.right.table not in [first] else j.left.table
        a = _column(tables, plan.tables, j.left.table, j.left.column)
        b = _column(tables, plan.tables, j.right.table, j.right.column)
        left = f"{aliases[j.left.table]}.{_q(a.name)}"
        right = f"{aliases[j.right.table]}.{_q(b.name)}"
        if a.dtype == "text" or b.dtype == "text":
            on = f"lower(trim(CAST({left} AS VARCHAR))) = lower(trim(CAST({right} AS VARCHAR)))"
        else:
            on = f"{left} = {right}"
        from_sql += f" JOIN read_parquet(?) {aliases[joined]} ON {on}"
        params.append(tables[joined].parquet_path)
    base_params = list(params)

    def where(extra: list[Filter], aggregate: bool, p: list[Any]) -> tuple[str, list[str]]:
        clauses, excluded = [], []
        for f in plan.filters + extra:
            clauses.append(_filter_sql(f, aliases[f.table], _column(tables, plan.tables, f.table, f.column), p))
        for t in plan.tables:
            flags = tables[t].flags
            if "is_duplicate" in flags:
                clauses.append(f"NOT coalesce({aliases[t]}.{_q('is_duplicate')}, false)")
                excluded.append("rows flagged as exact duplicates")
            if aggregate and not plan.include_totals and "is_total" in flags:
                clauses.append(f"NOT coalesce({aliases[t]}.{_q('is_total')}, false)")
                excluded.append("total rows (so they are not counted twice)")
            period_filtered = any(f.table == t and f.column.lower() == "period" for f in plan.filters + extra)
            if aggregate and "is_period_total" in flags and not period_filtered:
                clauses.append(f"NOT coalesce({aliases[t]}.{_q('is_period_total')}, false)")
                excluded.append("full-year rows (the quarters already add up to them)")
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", excluded

    def measure_sql(m: Measure) -> str:
        if m.agg == "count" and m.column is None:
            return "count(*)"
        c = _column(tables, plan.tables, m.table, m.column)
        col = f"{aliases[m.table]}.{_q(c.name)}"  # type: ignore[index]
        return col if m.agg == "value" else _AGG_SQL[m.agg].format(col)

    excluded_all: list[str] = []
    m0 = plan.parts[0].measure
    unit: tuple[str | None, float] = (None, 1.0)
    if m0.column and m0.agg not in ("count", "count_distinct"):
        c0 = _column(tables, plan.tables, m0.table, m0.column)
        unit = (c0.unit, c0.scale)

    if len(plan.parts) == 1:
        part = plan.parts[0]
        p = list(params)
        aggregate = part.measure.agg != "value"
        w, excluded_all = where(part.filters, aggregate, p)
        groups = [
            f"{aliases[g.table]}.{_q(_column(tables, plan.tables, g.table, g.column).name)}" for g in plan.group_by
        ]
        select = ", ".join(
            [
                *(f"{g} AS {_q('group_' + str(i))}" for i, g in enumerate(groups)),
                f"{measure_sql(part.measure)} AS answer",
            ]
        )
        sql = f"SELECT {select} FROM {from_sql}{w}"
        if groups:
            sql += " GROUP BY " + ", ".join(groups)
        if plan.order != "none":
            sql += f" ORDER BY answer {plan.order.upper()} NULLS LAST"
        limit = plan.limit or (1 if plan.answer_is == "group" else None)
        if not aggregate:
            limit = min(limit or MAX_VALUE_ROWS, MAX_VALUE_ROWS)
        elif groups:
            limit = min(limit or 100, 100)
        if limit:
            sql += f" LIMIT {int(limit)}"
        params = p
    else:
        subs = []
        p = list(params)
        for part in plan.parts:
            sub_p = list(base_params)
            w, ex = where(part.filters, part.measure.agg != "value", sub_p)
            excluded_all += [e for e in ex if e not in excluded_all]
            agg = measure_sql(part.measure)
            if part.measure.agg == "value":
                agg = f"any_value({agg})"  # a lookup compared with another: exactly the matched cell
            subs.append((f"(SELECT CAST({agg} AS DOUBLE) FROM {from_sql}{w})", sub_p))
        (a_sql, a_p), (b_sql, b_p) = subs
        expr = {"difference": f"{a_sql} - {b_sql}", "ratio": f"{a_sql} / nullif({b_sql}, 0)",
                "percent_change": f"({a_sql} - {b_sql}) / nullif({b_sql}, 0) * 100",
                "sum": f"{a_sql} + {b_sql}"}[plan.combine]  # fmt: skip
        sql = f"SELECT {expr} AS answer"
        params = a_p + b_p
        if plan.combine in ("ratio", "percent_change"):
            unit = ("percent", 1.0) if plan.combine == "percent_change" else (None, 1.0)

    # Evidence: the rows behind the answer, from every table involved.
    ev_p = list(base_params)
    ev_filters = (
        plan.filters + [f for part in plan.parts for f in part.filters] if len(plan.parts) == 1 else plan.filters
    )
    w, _ = where(ev_filters if len(plan.parts) == 1 else [], plan.parts[0].measure.agg != "value", ev_p)
    if len(plan.parts) > 1:
        # Rows of either part: (part1 filters) OR (part2 filters), on top of the shared filters.
        ors = []
        for part in plan.parts:
            sub = [
                _filter_sql(f, aliases[f.table], _column(tables, plan.tables, f.table, f.column), ev_p)
                for f in part.filters
            ]
            ors.append("(" + (" AND ".join(sub) or "true") + ")")
        w = (w + " AND " if w else " WHERE ") + "(" + " OR ".join(ors) + ")"
    cols = ", ".join(f"{aliases[t]}._row AS {_q(f'row_{t}')}" for t in plan.tables)
    evidence_sql = f"SELECT {cols} FROM {from_sql}{w}"
    measure_ref = ColRef(table=m0.table, column=m0.column) if m0.table is not None and m0.column else None
    group_exprs = (
        [f"{aliases[g.table]}.{_q(_column(tables, plan.tables, g.table, g.column).name)}" for g in plan.group_by]
        if len(plan.parts) == 1
        else []
    )
    return Compiled(sql, params, evidence_sql, ev_p, aliases, unit, measure_ref, excluded_all, group_exprs)
