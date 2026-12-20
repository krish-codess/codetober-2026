"""PostgreSQL access. Every statement in this package is parameterized; identifiers go through psycopg.sql."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from whymoved.config import correlation_id, log, warn

logger = logging.getLogger("whymoved.db")

RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0)  # capped exponential backoff: at most 15.5 s, then give up loudly


def connect(
    url: str, delays: tuple[float, ...] = RETRY_DELAYS, autocommit: bool = False
) -> psycopg.Connection[dict[str, Any]]:
    """Connect for a batch job, riding out a database that is still starting. Rows come back as dicts."""
    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            return psycopg.connect(url, row_factory=dict_row, connect_timeout=5, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            if delay is None:
                raise SystemExit(
                    f"database unreachable after {attempt} attempts: {str(exc).strip().splitlines()[0]}"
                ) from exc
            warn(logger, "database not reachable, retrying", attempt=attempt, retry_in_seconds=delay)
            time.sleep(delay)
    raise AssertionError("unreachable")


@contextmanager
def job(url: str, name: str) -> Iterator[dict[str, Any]]:
    """Record one pipeline stage in job_run, on its own autocommit connection so a failure is recorded too.

    Yields a dict the stage fills with whatever is worth keeping (counts, timings); it is stored as the run's detail.
    """
    run_id = uuid.uuid4().hex[:16]
    token = correlation_id.set(run_id) if correlation_id.get() == "-" else None
    detail: dict[str, Any] = {}
    started = time.perf_counter()
    with connect(url, autocommit=True) as conn:
        row = conn.execute(
            "INSERT INTO job_run (job, correlation_id) VALUES (%s, %s) RETURNING id", [name, correlation_id.get()]
        ).fetchone()
        assert row is not None
        try:
            yield detail
        except BaseException as exc:
            detail["error"] = f"{type(exc).__name__}: {exc}"[:500]
            detail["seconds"] = round(time.perf_counter() - started, 2)
            conn.execute(
                "UPDATE job_run SET status = 'failed', finished_at = now(), detail = %s WHERE id = %s",
                [json.dumps(detail, default=str), row["id"]],
            )
            raise
        else:
            detail["seconds"] = round(time.perf_counter() - started, 2)
            conn.execute(
                "UPDATE job_run SET status = 'ok', finished_at = now(), detail = %s WHERE id = %s",
                [json.dumps(detail, default=str), row["id"]],
            )
            log(logger, f"{name} finished", **detail)
        finally:
            if token is not None:
                correlation_id.reset(token)
