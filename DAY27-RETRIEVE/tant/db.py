"""PostgreSQL access: one small pool per process, parameterized statements only."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


class Database:
    def __init__(self, url: str, min_size: int = 1, max_size: int = 8, timeout: float = 5.0) -> None:
        # open=False so a process can start (and report not-ready) while the database is down.
        self.pool = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            open=False,
            kwargs={"row_factory": dict_row, "connect_timeout": 5},
        )

    def open(self) -> None:
        self.pool.open(wait=False)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def conn(self) -> Iterator[psycopg.Connection[Any]]:
        with self.pool.connection() as c:
            yield c

    def ping(self) -> None:
        with self.conn() as c:
            c.execute("select 1").fetchone()


def scalar(conn: psycopg.Connection[Any], sql: str, params: Any = None) -> Any:
    """The first column of the single row a statement returns (INSERT ... RETURNING id)."""
    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise LookupError("statement returned no row")
    return next(iter(row.values())) if isinstance(row, dict) else row[0]
