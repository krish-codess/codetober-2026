"""`mim health`: each check does real work against a real dependency, with the credential that
dependency is used with in production. Nothing here returns a constant."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from typing import Any

from alembic.script import ScriptDirectory

from mim.admin import alembic_config
from mim.config import settings
from mim.db import connect

STALE_AFTER_DAYS = 45


def _scalar(role: str, query: str) -> Any:
    with connect(role) as conn, conn.cursor() as cur:
        cur.execute(query)
        row = cur.fetchone()
        return row[0] if row else None


def _schema_at_head() -> str:
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    current = _scalar("transformer", "select version_num from public.alembic_version")
    if current != head:
        raise RuntimeError(f"database is at migration {current}, code expects {head}")
    return f"migration {current}"


def _loader_can_write() -> str:
    # an insert that is rolled back: proves the privilege and the connection without leaving a row
    with connect("loader") as conn, conn.cursor() as cur:
        cur.execute(
            "insert into ops.stage_run (run_id, stage, status, seconds)"
            " values ('health', 'health', 'ok', 0)"
        )
        conn.rollback()
    return "insert into ops.stage_run ok (rolled back)"


def _landing_writable() -> str:
    landing = settings().data_dir / "landing"
    landing.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=landing):
        pass
    return str(landing)


def _raw_fresh() -> str:
    age = _scalar(
        "transformer",
        "select extract(epoch from now() - max(loaded_at)) / 86400 from raw.landing_file",
    )
    if age is None:
        raise RuntimeError("raw.landing_file is empty: nothing has been loaded")
    if age > STALE_AFTER_DAYS:
        raise RuntimeError(f"newest raw load is {age:.0f} days old (limit {STALE_AFTER_DAYS})")
    return f"newest raw load {age:.1f} days old"


def _marts_published() -> str:
    # as the reporter: this is exactly what the report build can see
    rows = _scalar("reporter", "select count(*) from marts.fct_price_index")
    published = _scalar("transformer", "select max(published_at) from ops.publish")
    if not rows or published is None:
        raise RuntimeError("marts are empty or were never published")
    return f"{rows} index rows, published {published:%Y-%m-%d %H:%M} UTC"


def _no_late_captures() -> str:
    late = _scalar(
        "transformer",
        "select count(*) from intermediate.int_captures"
        " where is_late and capture_status <> 'partial'",
    )
    if late:
        raise RuntimeError(f"{late} late capture(s) are not in the history: mim snapshot --rebuild")
    return "no late captures"


CHECKS: dict[str, Callable[[], str]] = {
    "schema_at_head": _schema_at_head,
    "loader_can_write": _loader_can_write,
    "landing_dir_writable": _landing_writable,
    "raw_is_fresh": _raw_fresh,
    "marts_published_and_readable": _marts_published,
    "no_late_captures": _no_late_captures,
}


def check() -> dict[str, Any]:
    results: dict[str, dict[str, Any]] = {}
    for name, fn in CHECKS.items():
        try:
            results[name] = {"ok": True, "detail": fn()}
        except Exception as e:  # a failed check is a result, not a crash
            results[name] = {"ok": False, "detail": f"{type(e).__name__}: {e}".strip()}
    return {"healthy": all(r["ok"] for r in results.values()), "checks": results}
