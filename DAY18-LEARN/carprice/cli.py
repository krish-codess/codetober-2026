"""Command line. Every pipeline stage is its own command, idempotent, and runnable on its own."""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from carprice import config
from carprice.config import Settings

logger = logging.getLogger("carprice.cli")
REPO_ROOT = Path(__file__).resolve().parent.parent


def migrate(settings: Settings, revision: str = "head") -> None:
    direction = "downgrade" if revision.startswith("-") or revision == "base" else "upgrade"
    subprocess.run([sys.executable, "-m", "alembic", direction, revision], check=True, cwd=REPO_ROOT)  # noqa: S603 - fixed argv


def seed(settings: Settings, source: str, listings: int, seed_value: int, quick: bool) -> dict[str, Any]:
    """Everything a fresh stack needs, safe to re-run: files already ingested are skipped, partitions already built are
    not rebuilt, and a model is trained only if none is served for exactly this data."""
    from carprice import db, features, ingest, synth, train
    from carprice.config import LISTINGS_MD5, warn

    out: dict[str, Any] = {"source": source}
    if source == "synthetic":
        gen = settings.data_dir / "generated"
        synth.generate(gen, listings, seed_value)
        out["specs"] = features.load_specs(settings, gen / "specs.csv")
        files = [gen / "listings.csv", gen / "listings_late.csv"]
        # listings_next.csv (the market after a move) is left for the scheduler's inbox: see the README's drift demo
    else:
        dl = settings.data_dir / "download"
        try:
            out["specs"] = features.load_specs(settings, ingest.download(settings.specs_url, dl / "epa-vehicles.zip"))
        except SystemExit as unavailable:  # reference data improves the model; its absence does not stop it
            warn(logger, "continuing without reference specs", reason=str(unavailable))
        try:
            files = [ingest.download(settings.listings_url, dl / "craigslist-vehicles.zip", LISTINGS_MD5)]
        except SystemExit as unavailable:
            warn(logger, "listings source unavailable; nothing to train on", reason=str(unavailable),
                 hint="retry later (the download resumes), or set CARPRICE_SOURCE=synthetic")  # fmt: skip
            return out | {"error": str(unavailable)}
    out["ingested"] = [
        ingest.ingest(settings, f, source, "synthetic" if source == "synthetic" else "real") for f in files
    ]
    out["features"] = {k: v for k, v in features.build(settings, source).items() if k != "rebuilt"}
    with db.connect(settings.batch_database_url) as conn:
        src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
        assert src is not None
        served = conn.execute(
            "SELECT data_version FROM model_version WHERE source_id = %s AND status = 'complete' ORDER BY finished_at DESC LIMIT 1",
            [src["id"]],
        ).fetchone()
        fresh = served is not None and served["data_version"] == train.data_version(conn, src["id"])
    out["trained"] = "already current" if fresh else train.train(settings, source, trigger="seed", quick=quick)
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="carprice", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("migrate", help="apply database migrations (alembic upgrade head), or downgrade with e.g. -1")
    p.add_argument("revision", nargs="?", default="head")

    p = sub.add_parser(
        "generate", help="write synthetic listings with the real file's shape and defects, and a known price"
    )
    p.add_argument("--listings", type=int, default=30_000)
    p.add_argument("--seed", type=int, default=17)
    p.add_argument("--out", type=Path)

    p = sub.add_parser("ingest", help="validate a raw listings file (.csv or .zip) into listings and quarantine")
    p.add_argument("file", type=Path)
    p.add_argument("--source", required=True, help="e.g. craigslist, synthetic")
    p.add_argument("--kind", default="real", choices=["real", "synthetic"])

    p = sub.add_parser("specs", help="load the EPA vehicle specification file (.csv or .zip) as reference data")
    p.add_argument("file", type=Path)

    p = sub.add_parser("features", help="rebuild the feature partitions whose inputs changed")
    p.add_argument("--source", required=True)
    p.add_argument("--full", action="store_true", help="rebuild every partition")

    p = sub.add_parser("train", help="train, evaluate and version a model; promoted only if it passes the gate")
    p.add_argument("--source", required=True)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--quick", action="store_true", help="smaller grids and folds (tests, CI)")

    p = sub.add_parser("retire", help="stop serving a model; the previous complete one is served again")
    p.add_argument("model")

    p = sub.add_parser("drift", help="score the served model on cars listed after its data, record a drift check")
    p.add_argument("--source", required=True)

    p = sub.add_parser("schedule", help="ingest the inbox, rebuild features, check drift, retrain when due (loops)")
    p.add_argument("--source", required=True)
    p.add_argument("--inbox", type=Path, help="directory new listing files are dropped into")
    p.add_argument("--every-hours", type=float, default=24.0)
    p.add_argument("--retrain-after-days", type=float, default=7.0, help="retrain a model this old even without drift")
    p.add_argument("--once", action="store_true", help="one tick, then exit (cron, tests)")

    p = sub.add_parser("seed", help="download or generate data, load specs, ingest, build features, train (idempotent)")
    p.add_argument(
        "--source", default=None, help="craigslist (real, ~275 MB download) or synthetic; default CARPRICE_SOURCE"
    )
    p.add_argument("--listings", type=int, default=30_000, help="synthetic only")
    p.add_argument("--seed", type=int, default=17)
    p.add_argument("--quick", action="store_true")

    p = sub.add_parser("serve", help="run the API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    p = sub.add_parser("openapi", help="write the API reference generated from the code")
    p.add_argument("out", type=Path)

    args = parser.parse_args(argv)
    settings = config.load()
    config.setup_logging(settings.log_level)
    config.correlation_id.set(f"{args.command}-{uuid.uuid4().hex[:8]}")

    result: Any = None
    if args.command == "migrate":
        migrate(settings, args.revision)
    elif args.command == "generate":
        from carprice import synth

        result = synth.generate(args.out or settings.data_dir / "generated", args.listings, args.seed)
    elif args.command == "ingest":
        from carprice import ingest

        result = ingest.ingest(settings, args.file, args.source, args.kind)
    elif args.command == "specs":
        from carprice import features

        result = features.load_specs(settings, args.file)
    elif args.command == "features":
        from carprice import features

        result = features.build(settings, args.source, args.full)
    elif args.command == "train":
        from carprice import train

        result = train.train(settings, args.source, args.seed, quick=args.quick)
    elif args.command == "retire":
        from carprice import db

        with db.connect(settings.batch_database_url) as conn:
            done = conn.execute(
                "UPDATE model_version SET status = 'retired' WHERE id = %s AND status = 'complete'", [args.model]
            ).rowcount
        if not done:
            raise SystemExit("no complete model with that id")
        result = {"retired": args.model}
    elif args.command == "drift":
        from carprice import monitor

        result = monitor.check(settings, args.source)
    elif args.command == "schedule":
        from datetime import timedelta

        from carprice import monitor

        result = monitor.run(
            settings, args.source, args.inbox, timedelta(hours=args.every_hours),
            timedelta(days=args.retrain_after_days), args.once,
        )  # fmt: skip
    elif args.command == "seed":
        result = seed(settings, args.source or settings.source, args.listings, args.seed, args.quick)
    elif args.command == "serve":
        import uvicorn

        uvicorn.run("carprice.api:app", host=args.host, port=args.port, log_config=None)
    elif args.command == "openapi":
        from carprice.api import app

        args.out.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n")
    if result is not None:
        print(json.dumps(result, indent=2, default=str))
