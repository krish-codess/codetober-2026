"""Integration tests run against a real PostgreSQL: a throwaway database created on the server
MIM_ADMIN_URL points at, migrated from scratch, used by the three real roles, and dropped."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg2
import pytest
from psycopg2 import sql

from mim import log
from mim.config import ConfigError, db_url

ROLES = ("admin", "loader", "transformer", "reporter")


@pytest.fixture(scope="session")
def data_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("mim-data")


@pytest.fixture(scope="session")
def warehouse(data_dir: Path) -> Iterator[str]:
    try:
        original = {role: db_url(role) for role in ROLES}
        server = psycopg2.connect(original["admin"], connect_timeout=5)
    except (ConfigError, psycopg2.OperationalError) as e:
        pytest.skip(f"no PostgreSQL for integration tests: {e}")
    server.autocommit = True
    name = f"mim_test_{os.getpid()}"
    with server.cursor() as cur:
        cur.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
    saved = dict(os.environ)
    for role, url in original.items():
        os.environ[f"MIM_{role.upper()}_URL"] = urlunsplit(urlsplit(url)._replace(path=f"/{name}"))
    os.environ["MIM_DATA_DIR"] = str(data_dir)
    log.configure("WARNING")

    from alembic import command

    from mim.admin import alembic_config, set_passwords

    command.upgrade(alembic_config(), "head")
    set_passwords()
    try:
        yield name
    finally:
        os.environ.clear()
        os.environ.update(saved)
        with server.cursor() as cur:
            cur.execute(sql.SQL("drop database {} with (force)").format(sql.Identifier(name)))
        server.close()


def query(role: str, statement: str, params: tuple[object, ...] = ()) -> list[tuple]:
    from mim.db import connect

    with connect(role) as conn, conn.cursor() as cur:
        cur.execute(statement, params)
        return cur.fetchall() if cur.description else []


def scalar(role: str, statement: str, params: tuple[object, ...] = ()) -> object:
    return query(role, statement, params)[0][0]
