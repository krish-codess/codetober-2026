"""`mim`: every stage of the pipeline as a command. Dagster calls the same functions."""

from __future__ import annotations

import json
import sys
from typing import Any

import click

from mim import log
from mim.config import ConfigError, settings


def _out(result: Any) -> None:
    click.echo(json.dumps(result, indent=2, default=str))


@click.group()
def cli() -> None:
    log.configure(settings().log_level)


@cli.group()
def collect() -> None:
    """Fetch from outside sources into landing files."""


@collect.command("wayback")
@click.option("--only", multiple=True, help="restaurant_key from mim/chains.csv; repeatable")
@click.option("--parse-only", is_flag=True, help="re-parse raw_html/ without any network call")
def collect_wayback_cmd(only: tuple[str, ...], parse_only: bool) -> None:
    from mim.collect import collect_wayback

    _out(collect_wayback(set(only) or None, parse_only))


@collect.command("cpi")
def collect_cpi_cmd() -> None:
    from mim.collect import collect_cpi

    _out(collect_cpi())


@cli.command()
@click.option("--seed", default=4, show_default=True)
@click.option("--per-city", default=30, show_default=True, help="restaurants in each of 6 cities")
@click.option("--start", default="2015-01-01", show_default=True, type=click.DateTime(["%Y-%m-%d"]))
@click.option("--end", default="2026-09-01", show_default=True, type=click.DateTime(["%Y-%m-%d"]))
def generate(seed: int, per_city: int, start: Any, end: Any) -> None:
    """Write synthetic city restaurants (with planted defects and a truth log) to landing files."""
    from mim.generate import generate as run

    _out(
        run(
            settings().data_dir,
            seed,
            per_city,
            start.date().replace(day=1),
            end.date().replace(day=1),
        )
    )


@cli.group()
def db() -> None:
    """Schema migrations and roles (uses MIM_ADMIN_URL)."""


@db.command()
@click.argument("revision", default="head")
def migrate(revision: str) -> None:
    from alembic import command

    from mim.admin import alembic_config

    command.upgrade(alembic_config(), revision)


@db.command()
@click.argument("revision")
def downgrade(revision: str) -> None:
    """Roll the schema back to REVISION ('base' removes everything this project created)."""
    from alembic import command

    from mim.admin import alembic_config

    command.downgrade(alembic_config(), revision)


@db.command("set-passwords")
def set_passwords_cmd() -> None:
    """Enable login for the three roles with the passwords in MIM_*_URL."""
    from mim.admin import set_passwords

    set_passwords()


@cli.command()
@click.option("--month", help="YYYY-MM; default is every landed file")
@click.option("--cpi/--no-cpi", default=True, help="also load landed CPI files")
def load(month: str | None, cpi: bool) -> None:
    """Load landed files into raw.* (idempotent)."""
    from mim.load import load_cpi, load_menus

    _out({"menus": load_menus(month), "cpi": load_cpi() if cpi else None})


@cli.command(context_settings={"ignore_unknown_options": True})
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def dbt(args: tuple[str, ...]) -> None:
    """Run any dbt command with the transformer credential, e.g. `mim dbt docs generate`."""
    from mim.dbt_runner import invoke

    invoke(*args)


@cli.command()
@click.option("--until", type=click.DateTime(["%Y-%m"]), help="apply months up to YYYY-MM")
@click.option("--rebuild", is_flag=True, help="drop the Type 2 history and replay it from raw")
def snapshot(until: Any, rebuild: bool) -> None:
    """Apply pending months to the Type 2 snapshot, oldest first."""
    from mim import pipeline

    _out(pipeline.snapshot(until.date() if until else None, rebuild))


@cli.command()
@click.option("--full-refresh", is_flag=True, help="rebuild incremental models from scratch")
def build(full_refresh: bool) -> None:
    """Freshness check, then dbt models and tests into marts_build. Fails if any test fails."""
    from mim import pipeline

    pipeline.build(full_refresh)


@cli.command()
@click.option("--rollback", is_flag=True, help="restore the previously published marts")
def publish(rollback: bool) -> None:
    """Swap the tested marts_build schema in as marts."""
    from mim import pipeline

    _out(pipeline.rollback() if rollback else pipeline.publish())


@cli.command()
@click.option("--full-refresh", is_flag=True)
def run(full_refresh: bool) -> None:
    """snapshot, build, publish: everything after loading."""
    from mim import pipeline

    _out(pipeline.run(full_refresh))


@cli.command()
def health() -> None:
    """Exercise every dependency and exit non-zero if any check fails."""
    from mim.health import check

    report = check()
    _out(report)
    if not report["healthy"]:
        sys.exit(1)


@cli.command()
@click.argument("script", type=click.Choice(["sources", "build", "build:strict", "dev", "preview"]))
def report(script: str) -> None:
    """Run an Evidence script in report/ as the reporter role, e.g. `mim report sources`."""
    import os
    import shutil
    import subprocess
    from urllib.parse import parse_qs, unquote, urlsplit

    from mim.config import REPO, db_url

    url = urlsplit(db_url("reporter"))
    tls = parse_qs(url.query).get("sslmode", ["disable"])[0] not in ("disable", "allow", "prefer")
    source = {
        "host": url.hostname or "localhost",
        "port": str(url.port or 5432),
        "database": url.path.lstrip("/"),
        "user": unquote(url.username or ""),
        "password": unquote(url.password or ""),
    }
    if tls:  # node-postgres takes any other string, "false" included, as "use TLS"
        source["ssl"] = "true"
    env = {**os.environ, **{f"EVIDENCE_SOURCE__warehouse__{k}": v for k, v in source.items()}}
    # node-postgres reads DATE columns at local midnight; outside UTC that moves every month
    # start to the last day of the month before
    env["TZ"] = "UTC"
    npm = shutil.which("npm")
    if not npm:
        raise click.ClickException("npm is not on PATH; the report needs Node.js 18 or newer")
    sys.exit(subprocess.run([npm, "run", script], cwd=REPO / "report", env=env).returncode)


@cli.command()
def measure() -> None:
    """Write docs/measurements/performance.md and the EXPLAIN ANALYZE plans."""
    from mim.measure import measure as run

    _out(run())


@cli.group()
def docs() -> None:
    """Documentation generated from code."""


@docs.command()
@click.option("--check", is_flag=True, help="exit 1 if the committed file is out of date")
def dictionary(check: bool) -> None:
    """Regenerate docs/DATA_DICTIONARY.md from the dbt manifest."""
    from mim.dictionary import write

    changed = write()
    click.echo("docs/DATA_DICTIONARY.md " + ("updated" if changed else "is up to date"))
    if check and changed:
        sys.exit(1)


@cli.command()
def evaluate() -> None:
    """Score rename matching and shrinkflation detection against the generator's truth log."""
    from mim.evaluate import evaluate as run

    _out(run())


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # dbt prints arrows; a cp1252 console cannot
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        cli(standalone_mode=False)
    except click.ClickException as e:
        e.show()
        sys.exit(2)
    except click.Abort:
        sys.exit(130)
    except Exception as e:  # one line a person can act on; the traceback goes to the JSON log
        from mim.collect import SourceDown
        from mim.dbt_runner import DbtFailed
        from mim.load import LoadError
        from mim.pipeline import PublishError

        if isinstance(e, ConfigError | SourceDown | DbtFailed | LoadError | PublishError):
            click.echo(f"error: {e}", err=True)
            sys.exit(1)
        log.get("cli").exception("unhandled")
        click.echo(f"error: {type(e).__name__}: {e}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
