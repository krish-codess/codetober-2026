"""Question in, answer out: retrieve -> plan -> compute -> evidence -> audit.

Every answer carries the tables it used, the executed SQL with its parameters, the rows behind the number,
and the list of things that went wrong on the way (`degraded`), so a partial failure is visible, not silent.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import psycopg
from pydantic import BaseModel

from tant import claude_planner, compute, embed, retrieve, rules
from tant.catalog import TableInfo
from tant.config import Settings, correlation_id, log
from tant.plan import PlanError, QueryPlan, compile_plan

logger = logging.getLogger("tant.answer")
MAX_EVIDENCE_SHOWN = 50
SCALE_WORDS = {1e3: "thousands", 1e6: "millions", 1e9: "billions", 1e12: "trillions"}


class Value(BaseModel):
    value: Any
    display: str
    unit: str | None = None
    scale: float = 1.0
    kind: Literal["number", "text", "list", "empty"]


class TableRef(BaseModel):
    id: int
    title: str
    filename: str
    sheet: str
    cell_range: str
    role: Literal["used", "candidate"]
    score: float
    matched: list[dict[str, Any]] = []


class EvidenceRow(BaseModel):
    row: int
    source_row: int
    cells: dict[str, str]


class Evidence(BaseModel):
    table_id: int
    columns: list[str]
    highlight_columns: list[str]
    rows: list[EvidenceRow]
    total_rows: int
    truncated: bool


class Computation(BaseModel):
    sql: str
    sql_parameterized: str
    params: list[Any]
    plan: dict[str, Any]
    planner: Literal["claude", "rules"]
    excluded: list[str]
    elapsed_ms: float


class Answer(BaseModel):
    status: Literal["answered", "no_answer"]
    question: str
    answer: Value | None = None
    computation: Computation | None = None
    tables: list[TableRef] = []
    evidence: list[Evidence] = []
    reason: str | None = None
    degraded: list[str] = []
    timings_ms: dict[str, float] = {}
    request_id: str = ""


def _fmt_number(v: float) -> str:
    if float(v).is_integer():
        return f"{int(v):,}"
    return f"{v:,.4f}".rstrip("0").rstrip(".")


def format_value(v: Any, unit: str | None, scale: float, kind_hint: str = "") -> Value:
    if v is None:
        return Value(value=None, display="no value (empty cell or no matching rows)", kind="empty")
    if isinstance(v, bool) or not isinstance(v, int | float):
        return Value(value=v, display=str(v), kind="text")
    shown = _fmt_number(v)
    if unit == "percent":
        shown += "%"
    elif unit or scale != 1:
        words = SCALE_WORDS.get(scale, f"x{scale:g}" if scale != 1 else "")
        label = " ".join(x for x in [words, "of" if words and unit else "", unit or ""] if x)
        shown += f" ({label})"
        if scale != 1 and unit == "USD":
            shown += f" = ${_fmt_number(v * scale)}"
    return Value(value=v, display=shown, unit=unit, scale=scale, kind="number")


def planner_mode(settings: Settings) -> str:
    if settings.planner != "auto":
        return settings.planner
    return "claude" if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") else "rules"


def _evidence(t: TableInfo, rows: list[int], highlight: list[str], parquet_dir: Path, memory: str) -> Evidence:
    shown = sorted(rows)[:MAX_EVIDENCE_SHOWN]
    con = compute.connect(parquet_dir, memory)
    try:
        cur = con.execute(
            "SELECT * FROM read_parquet(?) WHERE list_contains(?, _row) ORDER BY _row", [t.raw_parquet_path, shown]
        )
        names = [d[0] for d in cur.description or []]
        data = cur.fetchall()
    finally:
        con.close()
    cols = [n for n in names if not n.startswith("_")]
    out = [
        EvidenceRow(
            row=r[names.index("_row")],
            source_row=r[names.index("_src_row")],
            cells={n: r[names.index(n)] or "" for n in cols},
        )  # fmt: skip
        for r in data
    ]
    return Evidence(table_id=t.id, columns=cols, highlight_columns=[h for h in highlight if h in cols], rows=out,
                    total_rows=len(rows), truncated=len(rows) > MAX_EVIDENCE_SHOWN)  # fmt: skip


def _highlight(plan: QueryPlan, tid: int) -> list[str]:
    cols = [f.column for f in plan.filters + [f for p in plan.parts for f in p.filters] if f.table == tid]
    cols += [p.measure.column for p in plan.parts if p.measure.table == tid and p.measure.column]
    cols += [g.column for g in plan.group_by if g.table == tid]
    return list(dict.fromkeys(cols))


def ask(
    settings: Settings,
    conn: psycopg.Connection[Any],
    question: str,
    principal: str = "reader",
    dataset: str | None = None,
    planner: str | None = None,
    progress: Callable[[str, dict[str, Any]], None] | None = None,
    claude_client: Any = None,
) -> Answer:
    started = time.perf_counter()
    notify = progress or (lambda stage, info: None)
    rid = correlation_id.get()
    q = rules.normalize_question(question)
    degraded: list[str] = []
    timings: dict[str, float] = {}
    plan_obj: QueryPlan | None = None
    used_planner: str | None = None

    def done(ans: Answer, sql: str | None = None, params: list[Any] | None = None, error: str | None = None) -> Answer:
        ans.timings_ms = {**timings, "total": round((time.perf_counter() - started) * 1000, 1)}
        ans.request_id = rid
        _audit(conn, ans, principal, plan_obj, used_planner, sql, params, error, degraded)
        return ans

    # ---- stage 1 + 2: tables, then rows
    notify("retrieving", {"message": "finding the tables and rows that match"})
    t0 = time.perf_counter()
    qvec = None
    try:
        qvec = embed.literal(embed.query(q, settings.embed_model, settings.model_dir))
    except Exception as exc:  # noqa: BLE001 - the model is local; any failure means lexical-only retrieval
        degraded.append(f"semantic search unavailable ({type(exc).__name__}); tables found by keywords only")
    cands = retrieve.retrieve(conn, q, qvec, settings.parquet_dir, settings.duckdb_memory_limit, dataset=dataset)
    timings["retrieve"] = round((time.perf_counter() - t0) * 1000, 1)
    refs = [
        TableRef(
            id=c.table.id,
            title=c.table.title,
            filename=c.table.filename,
            sheet=c.table.sheet,
            cell_range=c.table.cell_range,
            role="candidate",
            score=round(c.score, 4),
            matched=[{"column": lk.column, "value": lk.value, "match": lk.kind} for lk in c.links[:12]],
        )  # fmt: skip
        for c in cands
    ]
    notify("retrieved", {"tables": [r.model_dump() for r in refs]})
    if not cands:
        return done(Answer(status="no_answer", question=question, reason="no table matches this question",
                           degraded=degraded))  # fmt: skip

    # ---- plan: Claude when configured, rules otherwise or when Claude fails
    notify("planning", {"message": "choosing columns, filters and the computation"})
    t0 = time.perf_counter()
    mode = planner or planner_mode(settings)
    reason = None
    if mode == "claude":
        try:
            plan_obj, _calls = claude_planner.plan(settings, q, cands, client=claude_client)
            used_planner = "claude"
        except claude_planner.PlannerDeclined as exc:
            reason = f"Claude: {exc}"
        except claude_planner.PlannerUnavailable as exc:
            degraded.append(f"{exc}; used the rule-based planner instead")
            mode = "rules"
    if plan_obj is None and mode == "rules":
        try:
            plan_obj = rules.plan(q, cands)
            used_planner = "rules"
        except rules.NoPlan as exc:
            reason = f"the rule-based planner could not express this question: {exc}"
    timings["plan"] = round((time.perf_counter() - t0) * 1000, 1)
    if plan_obj is None:
        return done(Answer(status="no_answer", question=question, tables=refs, reason=reason, degraded=degraded))

    # ---- compute in DuckDB
    notify("computing", {"message": "running the query", "plan": plan_obj.model_dump()})
    t0 = time.perf_counter()
    tables = {c.table.id: c.table for c in cands}
    try:
        compiled = compile_plan(plan_obj, tables)
        result = compute.run(compiled, settings.parquet_dir, settings.duckdb_memory_limit)
    except PlanError as exc:
        return done(Answer(status="no_answer", question=question, tables=refs, degraded=degraded,
                           reason=f"the plan did not fit the tables: {exc}"), error=str(exc))  # fmt: skip
    except (compute.ComputeTimeout, compute.ComputeError) as exc:
        return done(Answer(status="no_answer", question=question, tables=refs, degraded=degraded,
                           reason=f"the computation failed: {exc}"), error=str(exc))  # fmt: skip
    timings["compute"] = round((time.perf_counter() - t0) * 1000, 1)

    unit, scale = compiled.units
    if not result.rows:
        value = format_value(None, unit, scale)
    elif plan_obj.answer_is == "group":
        top = result.rows[0]
        label = " / ".join(str(top[k]) for k in top if k.startswith("group_"))
        value = Value(value=label, display=f"{label} ({format_value(top['answer'], unit, scale).display})", kind="text")
    elif len(result.rows) == 1:
        a = result.rows[0]["answer"]
        m = plan_obj.parts[0].measure
        value = format_value(a, None if m.agg in ("count", "count_distinct") else unit,
                             1.0 if m.agg in ("count", "count_distinct") else scale)  # fmt: skip
    else:
        vals = [r["answer"] for r in result.rows]
        value = Value(value=vals, display=", ".join(format_value(v, unit, scale).display for v in vals), kind="list",
                      unit=unit, scale=scale)  # fmt: skip

    names = {t.parquet_path: f"table {t.id}: {t.title[:60]!r}" for t in tables.values()}
    shown_params = [f"<table {next(t.id for t in tables.values() if t.parquet_path == p)}>" if p in names else p
                    for p in compiled.params]  # fmt: skip
    for r in refs:
        if r.id in plan_obj.tables:
            r.role = "used"
    evidence = []
    for tid in plan_obj.tables:
        rows = result.evidence.get(tid, [])
        if rows:
            evidence.append(_evidence(tables[tid], rows, _highlight(plan_obj, tid), settings.parquet_dir,
                                      settings.duckdb_memory_limit))  # fmt: skip
    if result.evidence_truncated:
        degraded.append("more than 200 rows contributed; the evidence shown is the first 200")
    assert used_planner in ("claude", "rules")
    comp = Computation(
        sql=compute.render(compiled.sql, compiled.params, names),
        sql_parameterized=compiled.sql,
        params=[str(p) if not isinstance(p, int | float) else p for p in shown_params],
        plan=plan_obj.model_dump(),
        planner="claude" if used_planner == "claude" else "rules",
        excluded=compiled.excluded,
        elapsed_ms=round(result.elapsed_ms, 1),
    )
    notify("computed", {"answer": value.model_dump()})
    ans = Answer(status="answered", question=question, answer=value, computation=comp, tables=refs,
                 evidence=evidence, degraded=degraded)  # fmt: skip
    return done(ans, compiled.sql, shown_params)


def _audit(conn: psycopg.Connection[Any], ans: Answer, principal: str, plan_obj: QueryPlan | None,
           planner: str | None, sql: str | None, params: list[Any] | None, error: str | None,
           degraded: list[str]) -> None:  # fmt: skip
    """Every question is recorded. If the audit write fails the answer is still returned, flagged as unaudited."""
    try:
        with conn.transaction():
            conn.execute(
                """INSERT INTO query_audit (request_id, principal, question, status, planner, degraded, table_ids,
                       plan, sql, params, answer, row_count, latency_ms, error)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    ans.request_id or "-",
                    principal,
                    ans.question[:1000],
                    "error" if error else ans.status,
                    planner,
                    degraded,
                    [t.id for t in ans.tables if t.role == "used"] or [t.id for t in ans.tables],
                    json.dumps(plan_obj.model_dump()) if plan_obj else None,
                    sql,
                    json.dumps(params, default=str) if params is not None else None,
                    json.dumps(ans.answer.model_dump(), default=str) if ans.answer else None,
                    sum(e.total_rows for e in ans.evidence),
                    int(ans.timings_ms.get("total", 0)),
                    error,
                ),  # fmt: skip
            )
    except psycopg.Error as exc:
        ans.degraded.append("this answer could not be written to the audit log")
        log(logger, "audit write failed", level=logging.ERROR, error=type(exc).__name__)
