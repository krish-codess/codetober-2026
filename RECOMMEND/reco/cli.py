"""Command line. Every pipeline stage is its own command, idempotent, and runnable on its own."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from reco import config

REPO_ROOT = Path(__file__).resolve().parent.parent


def migrate(revision: str) -> None:
    direction = "downgrade" if revision.startswith("-") or revision == "base" else "upgrade"
    subprocess.run([sys.executable, "-m", "alembic", direction, revision], check=True, cwd=REPO_ROOT)  # noqa: S603


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="reco")
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="apply (or roll back) database migrations")
    m.add_argument("revision", nargs="?", default="head")
    sub.add_parser("fetch", help="download the Amazon Reviews 2023 Sports & Outdoors files into raw/amazon")
    sy = sub.add_parser("synth", help="generate a synthetic source with the real data's shape and defects")
    sy.add_argument("--items", type=int, default=50_000)
    sy.add_argument("--users", type=int, default=60_000)
    sy.add_argument("--seed", type=int, default=7)
    sub.add_parser("profile", help="profile raw/amazon into docs/data-profile.md")
    for name, help_ in (
        ("ingest", "validate raw files into Parquet, quarantining failures"),
        ("features", "build ids, content features, the temporal split and evaluation queries"),
        ("load-db", "seed PostgreSQL from Parquet (idempotent)"),
        ("train", "train the two-tower retriever"),
        ("evaluate", "retrieval report: models vs baselines on the test window"),
        ("train-ranker", "train and evaluate the LightGBM ranker on retrieved candidates"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--source", choices=["amazon", "synthetic"], default="amazon")
        p.add_argument("--force", action="store_true")
        p.add_argument("--negatives", default="mixed", choices=["inbatch", "inbatch_logq", "mixed"])
        p.add_argument("--epochs", type=int, default=3)
        p.add_argument("--max-steps", type=int, default=0, help="cap steps per epoch (smoke runs)")
        p.add_argument("--model", action="append", default=[], help="model version dir name (repeatable)")
        p.add_argument("--nlist", type=int, default=4096)
    s = sub.add_parser("serve", help="run the HTTP API")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    settings = config.load()
    config.setup_logging(settings.log_level)
    if args.cmd == "fetch":
        from reco import fetch

        fetch.run(settings.raw_dir("amazon"))
    elif args.cmd == "synth":
        from reco import synth

        synth.write_source(settings.raw_dir("synthetic"), n_items=args.items, n_users=args.users, seed=args.seed)
    elif args.cmd == "profile":
        from reco import profile

        profile.run(settings.raw_dir("amazon"), REPO_ROOT / "docs" / "data-profile.md", settings.duckdb_memory_limit)
    elif args.cmd == "ingest":
        from reco import ingest

        out = ingest.run(
            settings.raw_dir(args.source),
            settings.parquet_dir(args.source),
            settings.quarantine_dir(args.source),
            settings.duckdb_memory_limit,
            force=args.force,
        )
        print(json.dumps(out, indent=2))
    elif args.cmd == "features":
        from reco import features

        out = features.build(
            settings.parquet_dir(args.source), settings.data_dir / "ids" / args.source,
            settings.data_dir / "features" / args.source, features.DEFAULT_SPLIT, settings.duckdb_memory_limit,
        )  # fmt: skip
        print(json.dumps(out, indent=2))
    elif args.cmd == "load-db":
        from reco import load

        out = load.run(
            args.source, settings.parquet_dir(args.source), settings.data_dir / "ids" / args.source,
            settings.data_dir / "tmp", settings.ingest_database_url, settings.duckdb_memory_limit,
        )  # fmt: skip
        print(json.dumps(out, indent=2))
    elif args.cmd == "train":
        from reco import train

        cfg = train.TrainConfig(negatives=args.negatives, epochs=args.epochs, max_steps_per_epoch=args.max_steps)
        print(train.train(settings.data_dir / "features" / args.source, settings.artifact_dir, cfg,
                          settings.torch_threads))  # fmt: skip
    elif args.cmd == "evaluate":
        from reco import evaluate

        report = evaluate.retrieval_report(
            settings.data_dir / "features" / args.source, [settings.artifact_dir / "models" / m for m in args.model]
        )
        out_path = settings.artifact_dir / "reports" / f"retrieval-{args.source}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8", newline="\n")
        print(json.dumps(report, indent=2))
    elif args.cmd == "train-ranker":
        from reco import rank_train, ranker

        (model,) = args.model
        print(rank_train.run(
            settings.data_dir / "features" / args.source, settings.artifact_dir / "models" / model,
            settings.artifact_dir, settings.retrieval_k, settings.nprobe, args.nlist, ranker.RankerConfig(),
        ))  # fmt: skip
    elif args.cmd == "migrate":
        migrate(args.revision)
    elif args.cmd == "serve":
        import uvicorn

        uvicorn.run("reco.api:app", host=args.host, port=args.port, log_config=None)
