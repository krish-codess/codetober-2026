"""Command line. Every pipeline stage is its own command, idempotent, and runnable on its own:

    fetch / generate -> load -> define -> compute -> detect -> brief
    (raw store)        (warehouse)  (metrics)  (points)  (changes + attribution)  (email)

`pipeline` runs the middle of that chain once, `schedule` runs it on a timer and delivers the daily briefing,
`seed` brings an empty database to a working console in one go.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from whymoved import config, db, engine, load, narrate, sources, synth
from whymoved.config import Settings, log, warn

logger = logging.getLogger("whymoved.cli")
REPO_ROOT = Path(__file__).resolve().parent.parent


def migrate(settings: Settings, revision: str = "head") -> None:
    direction = "downgrade" if revision.startswith("-") or revision == "base" else "upgrade"
    subprocess.run([sys.executable, "-m", "alembic", direction, revision], check=True, cwd=REPO_ROOT)  # noqa: S603 - fixed argv


def yesterday() -> dt.date:
    return dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)


def fetch(settings: Settings, since: dt.date | None = None, until: dt.date | None = None) -> dict[str, Any]:
    with db.job(settings.loader_database_url, "fetch") as detail:
        report = sources.fetch_wikimedia(settings, since, until)
        detail.update(
            new_files=len(report.files), unchanged=report.unchanged, no_data=report.no_data, failed=report.failed[:20]
        )
    return detail


def generate(settings: Settings, until: dt.date | None = None) -> dict[str, Any]:
    with db.job(settings.loader_database_url, "generate") as detail:
        manifest = synth.generate(
            settings.raw_dir,
            dt.date.fromisoformat(settings.synthetic_start),
            until or yesterday(),
            settings.synthetic_seed,
        )
        (settings.data_dir / "synthetic-truth.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        detail.update(files=len(manifest["files"]), events=len(manifest["events"]), gaps=manifest["gaps"])  # type: ignore[arg-type]
    return detail


def load_stage(settings: Settings) -> dict[str, Any]:
    with (
        db.job(settings.loader_database_url, "load") as detail,
        db.connect(settings.loader_database_url, autocommit=True) as conn,
    ):
        results = [r for r in load.load_all(conn, settings) if not r.skipped]
        quarantined: dict[str, int] = {}
        for r in results:
            for reason, n in r.quarantined.items():
                quarantined[reason] = quarantined.get(reason, 0) + n
        detail.update(files=len(results), rows_in=sum(r.rows_in for r in results), loaded=sum(r.loaded for r in results),
                      revised=sum(r.revised for r in results), duplicate=sum(r.duplicate for r in results), quarantined=quarantined)  # fmt: skip
    return detail


def define(settings: Settings) -> dict[str, Any]:
    with (
        db.job(settings.engine_database_url, "define") as detail,
        db.connect(settings.engine_database_url, autocommit=True) as conn,
    ):
        detail.update(engine.define(conn, engine.read_definitions(settings.metrics_file)))
    return detail


def compute(settings: Settings) -> dict[str, Any]:
    with (
        db.job(settings.engine_database_url, "compute") as detail,
        db.connect(settings.warehouse_url, autocommit=True) as reader,
        db.connect(settings.engine_database_url, autocommit=True) as conn,
    ):
        for m in engine.active_metrics(conn):
            detail[m["name"]] = engine.compute(reader, conn, m)
    return detail


def detect(settings: Settings) -> dict[str, Any]:
    with (
        db.job(settings.engine_database_url, "detect") as detail,
        db.connect(settings.engine_database_url, autocommit=True) as conn,
    ):
        detail.update(engine.detect(conn))
    return detail


def brief(settings: Settings, for_date: dt.date | None = None) -> dict[str, Any]:
    from whymoved import briefing

    with (
        db.job(settings.engine_database_url, "brief") as detail,
        db.connect(settings.engine_database_url, autocommit=True) as conn,
    ):
        detail.update(briefing.deliver(conn, settings, for_date or dt.datetime.now(dt.UTC).date()))
    return detail


def pipeline(settings: Settings, fetch_days: int | None) -> None:
    """One pass. A stage that fails is recorded and the later stages still run on what is there: a console showing
    yesterday's numbers marked stale beats a console showing nothing."""
    stages: list[tuple[str, Any]] = [("define", lambda: define(settings))]
    if "wikimedia" in settings.sources and fetch_days is not None:
        since = yesterday() - dt.timedelta(days=fetch_days) if fetch_days else None
        stages.append(("fetch", lambda: fetch(settings, since)))
    if "synthetic" in settings.sources:
        stages.append(("generate", lambda: generate(settings)))
    stages += [("load", lambda: load_stage(settings)), ("define", lambda: define(settings)),
               ("compute", lambda: compute(settings)), ("detect", lambda: detect(settings))]  # fmt: skip
    for name, run in stages:
        try:
            run()
        except Exception as exc:  # recorded in job_run by the stage itself
            warn(logger, "stage failed, continuing", stage=name, error=f"{type(exc).__name__}: {exc}"[:300])


def schedule(settings: Settings, interval_minutes: int, once: bool = False) -> None:
    """The delivery loop: refresh every `interval_minutes`, and send the day's briefing once it is past
    WHYMOVED_BRIEFING_AT (UTC). Restarting it is harmless: every step is idempotent and the briefing is once a day."""
    stop = False

    def _stop(*_: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    at = dt.time.fromisoformat(settings.briefing_at)
    while not stop:
        pipeline(settings, fetch_days=14)
        now = dt.datetime.now(dt.UTC)
        if now.time() >= at:
            try:
                brief(settings, now.date())
            except Exception as exc:
                warn(logger, "briefing stage failed", error=f"{type(exc).__name__}: {exc}"[:300])
        if once:
            return
        deadline = time.monotonic() + interval_minutes * 60
        while not stop and time.monotonic() < deadline:
            time.sleep(5)


def seed(settings: Settings) -> None:
    """Empty database -> working console: users, metric definitions, data from every configured source, computed."""
    with db.connect(settings.migrate_database_url, autocommit=True) as conn:
        engine.seed_users(conn, settings)
    pipeline(settings, fetch_days=0)


def evaluate(settings: Settings, out: Path | None) -> dict[str, Any]:
    """Score detection and attribution against the synthetic shop's planted movements."""
    truth = json.loads((settings.data_dir / "synthetic-truth.json").read_text(encoding="utf-8"))
    planted: dict[tuple[str, dt.date], dict[str, Any]] = {}
    for e in truth["events"]:
        first = dt.date.fromisoformat(e["first_day"])
        for k in range(e["days"]):
            for m in e["metrics"]:
                planted[(m, first + dt.timedelta(days=k))] = e
    with db.connect(settings.engine_database_url) as conn:
        rows = conn.execute(
            "SELECT id, metric, period, significant FROM change WHERE metric IN ('shop_orders', 'shop_revenue')"
        ).fetchall()
        explained: dict[int, tuple[str | None, str | None]] = {}
        for r in rows:
            if r["significant"] and (ctx := engine.narrative_context(conn, r["id"])):
                d = narrate.driver(ctx.by_dimension)
                explained[r["id"]] = (d, ctx.by_dimension[d][0].segment if d else None)
    tested = {(r["metric"], r["period"]): r for r in rows}
    hits = [k for k in planted if k in tested and tested[k]["significant"]]
    missed = [k for k in planted if k in tested and not tested[k]["significant"]]
    untested = [k for k in planted if k not in tested]
    false = [k for k, r in tested.items() if r["significant"] and k not in planted]
    negatives = [k for k in tested if k not in planted]
    right = [k for k in hits if explained.get(tested[k]["id"]) == (planted[k]["dimension"], planted[k]["segment"])]
    report = {
        "planted_periods": len(planted), "planted_tested": len(hits) + len(missed),
        "planted_untested": [f"{m} {d}" for m, d in untested],
        "recall": round(len(hits) / max(len(hits) + len(missed), 1), 3),
        "missed": [f"{m} {d}" for m, d in missed],
        "false_alarms": len(false), "false_alarm_rate": round(len(false) / max(len(negatives), 1), 4),
        "false_alarm_periods": [f"{m} {d}" for m, d in sorted(false)],
        "attribution_accuracy": round(len(right) / max(len(hits), 1), 3),
        "attribution_wrong": [f"{m} {d}" for m, d in hits if (m, d) not in right],
        "alpha": engine.ALPHA,
    }  # fmt: skip
    if out:
        out.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n")
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="whymoved", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("migrate", help="apply (or with a revision like -1 / base, roll back) schema migrations")
    p.add_argument("revision", nargs="?", default="head")
    sub.add_parser("seed-users", help="create or rotate the bootstrap users from WHYMOVED_*_TOKEN")
    p = sub.add_parser("fetch", help="download Wikimedia pageviews, edits and annotations into the raw store")
    p.add_argument("--since", type=dt.date.fromisoformat)
    p.add_argument("--until", type=dt.date.fromisoformat)
    p = sub.add_parser("generate", help="write the synthetic shop's deliveries into the raw store")
    p.add_argument("--until", type=dt.date.fromisoformat)
    sub.add_parser("load", help="validate raw files into the warehouse, quarantining what fails")
    sub.add_parser("define", help="sync metrics.toml to the database")
    sub.add_parser("compute", help="compute every metric's points from the warehouse")
    sub.add_parser("detect", help="test every period for a significant change and attribute the significant ones")
    p = sub.add_parser("brief", help="compose and send the briefing for a date (default today)")
    p.add_argument("--date", type=dt.date.fromisoformat)
    p = sub.add_parser("pipeline", help="define, fetch/generate, load, compute and detect once")
    p.add_argument("--fetch-days", type=int, help="refetch this many recent days from Wikimedia (0 = full history)")
    p = sub.add_parser("schedule", help="run the pipeline on a timer and deliver the daily briefing")
    p.add_argument("--interval-minutes", type=int, default=60)
    p.add_argument("--once", action="store_true")
    sub.add_parser("seed", help="users, definitions, data and computed results from scratch")
    p = sub.add_parser("evaluate", help="score detection and attribution on the synthetic ground truth")
    p.add_argument("--out", type=Path)
    p = sub.add_parser("serve", help="run the HTTP API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p = sub.add_parser("openapi", help="write the OpenAPI document generated from the code")
    p.add_argument("out", type=Path)
    args = parser.parse_args(argv)

    settings = config.load()
    config.setup_logging(settings.log_level)
    try:
        if args.command == "migrate":
            migrate(settings, args.revision)
        elif args.command == "seed-users":
            with db.connect(settings.migrate_database_url, autocommit=True) as conn:
                engine.seed_users(conn, settings)
        elif args.command == "fetch":
            print(json.dumps(fetch(settings, args.since, args.until), default=str))
        elif args.command == "generate":
            print(json.dumps(generate(settings, args.until)))
        elif args.command == "load":
            print(json.dumps(load_stage(settings)))
        elif args.command == "define":
            print(json.dumps(define(settings)))
        elif args.command == "compute":
            print(json.dumps(compute(settings)))
        elif args.command == "detect":
            print(json.dumps(detect(settings)))
        elif args.command == "brief":
            print(json.dumps(brief(settings, args.date), default=str))
        elif args.command == "pipeline":
            pipeline(settings, args.fetch_days)
        elif args.command == "schedule":
            schedule(settings, args.interval_minutes, args.once)
        elif args.command == "seed":
            seed(settings)
        elif args.command == "evaluate":
            print(json.dumps(evaluate(settings, args.out), indent=1))
        elif args.command == "serve":
            import uvicorn

            uvicorn.run("whymoved.api:app", host=args.host, port=args.port, access_log=False, log_config=None)
        elif args.command == "openapi":
            from whymoved.api import app

            args.out.write_text(
                json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
            )
    except engine.DefinitionError as exc:
        raise SystemExit(f"metrics definition error: {exc}") from exc
    log(logger, "done", command=args.command)
