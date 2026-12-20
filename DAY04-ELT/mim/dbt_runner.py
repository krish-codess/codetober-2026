"""Run dbt in-process with the transformer credential. This is the only way dbt is invoked, on a
laptop, in Dagster and in CI, so there is one place that decides how dbt connects."""

from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

from dbt.cli.main import dbtRunner, dbtRunnerResult

from mim.config import DBT_DIR, db_url


class DbtFailed(RuntimeError):
    pass


def dbt_env() -> None:
    url = urlsplit(db_url("transformer"))
    os.environ.update(
        MIM_DBT_HOST=url.hostname or "localhost",
        MIM_DBT_PORT=str(url.port or 5432),
        MIM_DBT_USER=unquote(url.username or ""),
        MIM_DBT_PASSWORD=unquote(url.password or ""),
        MIM_DBT_DBNAME=url.path.lstrip("/"),
        PGTZ="UTC",  # month boundaries must not depend on the machine dbt runs on
        DBT_PROJECT_DIR=str(DBT_DIR),
        DBT_PROFILES_DIR=str(DBT_DIR),
    )


def invoke(*args: str, check: bool = True) -> dbtRunnerResult:
    """Run `dbt <args>`. With check, a failed run (including any failed test) raises DbtFailed."""
    dbt_env()
    result = dbtRunner().invoke(list(args))
    if check and not result.success:
        raise DbtFailed(f"dbt {' '.join(args)} failed") from result.exception
    return result
