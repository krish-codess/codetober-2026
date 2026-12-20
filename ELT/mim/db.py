"""Connections and the one metrics table. Every statement in this package passes values as
parameters; identifiers are never built from input."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg2
from psycopg2.extensions import connection as Connection

from mim import log
from mim.config import db_url


@contextmanager
def connect(role: str) -> Iterator[Connection]:
    """One transaction: commits on success, rolls back on any exception."""
    conn = psycopg2.connect(
        db_url(role), connect_timeout=10, application_name=f"mim-{role}", options="-c timezone=UTC"
    )
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def record_stage(
    role: str,
    stage: str,
    status: str,
    seconds: float,
    rows: int | None = None,
    partition_key: str | None = None,
    detail: str | None = None,
) -> None:
    """Append a row to ops.stage_run in its own transaction, so a failed stage is still recorded."""
    with connect(role) as conn, conn.cursor() as cur:
        cur.execute(
            "insert into ops.stage_run"
            " (run_id, stage, partition_key, status, rows, seconds, detail)"
            " values (%s, %s, %s, %s, %s, %s, %s)",
            (log.run_id(), stage, partition_key, status, rows, seconds, detail),
        )
