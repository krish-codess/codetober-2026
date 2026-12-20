"""Things only the database owner does: migrations and role passwords."""

from __future__ import annotations

from urllib.parse import unquote, urlsplit

from alembic.config import Config
from psycopg2 import sql

from mim.config import REPO, db_url
from mim.db import connect

ROLES = {"loader": "mim_loader", "transformer": "mim_transformer", "reporter": "mim_reporter"}


def alembic_config() -> Config:
    cfg = Config(str(REPO / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO / "migrations"))
    return cfg


def set_passwords() -> None:
    with connect("admin") as conn, conn.cursor() as cur:
        for job, role in ROLES.items():
            url = urlsplit(db_url(job))
            if url.username != role:
                raise ValueError(f"MIM_{job.upper()}_URL must log in as {role}, not {url.username}")
            # with no password in the URL (trust or peer auth) the role just gets LOGIN
            password = sql.Literal(unquote(url.password)) if url.password else sql.SQL("null")
            cur.execute(
                sql.SQL("alter role {} login password {}").format(sql.Identifier(role), password)
            )
