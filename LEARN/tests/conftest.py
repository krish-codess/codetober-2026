"""Shared fixtures. Everything is seeded: a failure reproduces exactly.

Integration tests run against a real PostgreSQL, never a mock: set CARPRICE_TEST_ADMIN_URL to a superuser URL and
each session gets its own database with the migrations applied and least-privilege login roles. Without it they skip.

`pipeline` runs the real path once per session on seeded synthetic data:
generate -> load specs -> ingest (main file, then the late file) -> build features -> train (quick grids).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from carprice import features, ingest, synth, train
from carprice.config import Settings

ROOT = Path(__file__).resolve().parent.parent
LISTINGS, SEED = 25_000, 23
READ_TOKEN, ADMIN_TOKEN = "read-token-for-tests", "admin-token-for-tests"  # noqa: S105


def alembic(url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        check=True,
        cwd=ROOT,
        env=os.environ | {"CARPRICE_MIGRATE_DATABASE_URL": url},
    )


@contextmanager
def temporary_database(migrate: bool = True) -> Iterator[dict[str, str]]:
    admin_url = os.environ.get("CARPRICE_TEST_ADMIN_URL")
    if not admin_url:
        pytest.skip("set CARPRICE_TEST_ADMIN_URL to a PostgreSQL superuser URL to run integration tests")
    name = f"carprice_test_{uuid.uuid4().hex[:10]}"
    base = admin_url.rsplit("/", 1)[0]
    host = base.split("@", 1)[1]
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    owner_url = f"{base}/{name}"
    try:
        if migrate:
            alembic(owner_url, "upgrade", "head")
            with psycopg.connect(owner_url, autocommit=True) as conn:
                for login, group in (
                    ("carprice_api_login", "carprice_api_role"),
                    ("carprice_batch_login", "carprice_batch_role"),
                ):
                    if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [login]).fetchone():
                        conn.execute(f"CREATE ROLE {login} LOGIN PASSWORD 'test' IN ROLE {group}")
        yield {
            "owner": owner_url,
            "api": f"postgresql://carprice_api_login:test@{host}/{name}",
            "batch": f"postgresql://carprice_batch_login:test@{host}/{name}",
        }
    finally:
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def make_settings(urls: dict[str, str], data_dir: Path) -> Settings:
    return Settings(
        env="dev", data_dir=data_dir, api_database_url=urls["api"], batch_database_url=urls["batch"],
        migrate_database_url=urls["owner"], read_token=READ_TOKEN, admin_token=ADMIN_TOKEN,
        listings_url="http://127.0.0.1:9/unused", specs_url="http://127.0.0.1:9/unused", log_level="WARNING", source="synthetic",
    )  # fmt: skip


@pytest.fixture(scope="session")
def database() -> Iterator[dict[str, str]]:
    with temporary_database() as urls:
        yield urls


@pytest.fixture(scope="session")
def settings(database: dict[str, str], tmp_path_factory: pytest.TempPathFactory) -> Settings:
    return make_settings(database, tmp_path_factory.mktemp("carprice-data"))


@pytest.fixture(scope="session")
def pipeline(settings: Settings) -> dict[str, Any]:
    out = settings.data_dir / "generated"
    manifest = synth.generate(out, LISTINGS, SEED)
    specs = features.load_specs(settings, out / "specs.csv")
    main = ingest.ingest(settings, out / "listings.csv", "synthetic", "synthetic")
    late = ingest.ingest(settings, out / "listings_late.csv", "synthetic", "synthetic")
    built = features.build(settings, "synthetic")
    trained = train.train(settings, "synthetic", seed=7, quick=True)
    return {
        "manifest": manifest,
        "specs": specs,
        "main": main,
        "late": late,
        "built": built,
        "trained": trained,
        "dir": out,
    }


@pytest.fixture()
def owner(database: dict[str, str]) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(database["owner"], row_factory=psycopg.rows.dict_row, autocommit=True) as conn:
        yield conn
