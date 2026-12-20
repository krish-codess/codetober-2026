"""Executes compiled plans in DuckDB. This is where every number in an answer comes from.

Each request gets its own in-memory DuckDB connection: file access limited to the Parquet directory,
configuration locked, a memory cap, two threads, and a wall-clock timeout that interrupts the query.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from tant.plan import MAX_EVIDENCE_ROWS, Compiled


class ComputeTimeout(Exception):
    pass


class ComputeError(Exception):
    pass


@dataclass
class Result:
    rows: list[dict[str, Any]]  # what the statement returned: group_0.., answer
    evidence: dict[int, list[int]]  # table id -> _row ids behind the answer
    elapsed_ms: float
    evidence_truncated: bool = False
    notes: list[str] = field(default_factory=list)


def connect(parquet_dir: Path, memory_limit: str) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(":memory:", config={"threads": 2, "memory_limit": memory_limit})
    con.execute("SET allowed_directories = [$1]", [str(parquet_dir)])
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    return con


def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dt.date):
        return v.isoformat()
    return v


def _fetch(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any], timeout_s: float) -> list[dict[str, Any]]:
    timer = threading.Timer(timeout_s, con.interrupt)
    timer.start()
    try:
        cur = con.execute(sql, params)
        names = [d[0] for d in cur.description or []]
        return [dict(zip(names, map(_plain, row), strict=True)) for row in cur.fetchall()]
    except duckdb.InterruptException as exc:
        raise ComputeTimeout(f"the computation took longer than {timeout_s:g}s and was stopped") from exc
    except duckdb.Error as exc:
        raise ComputeError(f"{type(exc).__name__}: {str(exc).splitlines()[0][:300]}") from exc
    finally:
        timer.cancel()


def run(compiled: Compiled, parquet_dir: Path, memory_limit: str = "512MB", timeout_s: float = 5.0) -> Result:
    started = time.perf_counter()
    con = connect(parquet_dir, memory_limit)
    try:
        rows = _fetch(con, compiled.sql, compiled.params, timeout_s)
        ev_sql, ev_params = compiled.evidence_sql, list(compiled.evidence_params)
        if compiled.group_exprs and rows:
            # Evidence for "which X ...": the rows of the winning group only.
            conds = []
            for i, expr in enumerate(compiled.group_exprs):
                conds.append(f"{expr} IS NOT DISTINCT FROM ?")
                ev_params.append(rows[0].get(f"group_{i}"))
            ev_sql += (" AND " if " WHERE " in ev_sql else " WHERE ") + " AND ".join(conds)
        ev_rows = _fetch(con, f"{ev_sql} LIMIT {MAX_EVIDENCE_ROWS + 1}", ev_params, timeout_s)
    finally:
        con.close()
    evidence: dict[int, list[int]] = {}
    for r in ev_rows[:MAX_EVIDENCE_ROWS]:
        for k, v in r.items():
            if v is not None:
                tid = int(k.removeprefix("row_"))
                if v not in evidence.setdefault(tid, []):
                    evidence[tid].append(int(v))
    return Result(rows, evidence, (time.perf_counter() - started) * 1000, len(ev_rows) > MAX_EVIDENCE_ROWS)


def render(sql: str, params: list[Any], names: dict[str, str]) -> str:
    """The statement with its parameters shown inline, for people to read. Never executed in this form."""
    out, i = [], 0
    for ch in sql:
        if ch == "?" and i < len(params):
            p = params[i]
            i += 1
            if isinstance(p, str) and p in names:
                out.append(names[p])  # a Parquet path is shown as the table it holds
            elif isinstance(p, str):
                out.append("'" + p.replace("'", "''") + "'")
            elif isinstance(p, dt.date):
                out.append(f"DATE '{p.isoformat()}'")
            elif p is None:
                out.append("NULL")
            else:
                out.append(f"{p:g}" if isinstance(p, float) else str(p))
        else:
            out.append(ch)
    return "".join(out)
