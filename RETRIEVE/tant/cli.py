"""Command line. Every pipeline stage is its own command, idempotent, and runnable on its own.

tant migrate [rev]          schema up (or down: base, -1)
tant generate               write the synthetic corpus and its questions (deterministic)
tant fetch                  download the real files and WikiTableQuestions, checked against pinned SHA-256s
tant ingest PATH --dataset  ingest a file or every file under a directory (already-seen files are skipped)
tant seed                   all of the above, in order: what a fresh stack runs once
tant eval                   the evaluation harness; --gate fails on a regression
tant serve                  the HTTP API
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

from tant import config
from tant.config import Settings, log

REPO_ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger("tant.cli")


def migrate(revision: str) -> None:
    direction = "downgrade" if revision.startswith("-") or revision == "base" else "upgrade"
    subprocess.run([sys.executable, "-m", "alembic", direction, revision], check=True, cwd=REPO_ROOT)  # noqa: S603


def _connect(url: str) -> psycopg.Connection[Any]:
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=10)


def ingest(settings: Settings, path: Path, dataset: str, pattern: str = "*") -> dict[str, int]:
    from tant import ingest as ing

    with _connect(settings.ingest_database_url) as conn:
        if path.is_file():
            res = ing.ingest_file(settings, conn, path, dataset)
            conn.commit()
            out = {"files_seen": 1, res.status: 1, "tables": len(res.tables), "quarantined": res.quarantined}
        else:
            out = ing.ingest_paths(settings, conn, path, dataset, pattern)
    log(logger, "ingest finished", dataset=dataset, **out)
    return out


def generate(settings: Settings, seed: int) -> dict[str, object]:
    from tant import synth

    return synth.generate(settings.data_dir / "generated", seed=seed)


def fetch(settings: Settings, wtq: bool) -> Path | None:
    from tant import sources

    real = settings.data_dir / "sources" / "real"
    for src in sources.REAL:
        sources.fetch(src, real / src.dataset)
    return sources.wtq_tables(settings.data_dir / "sources") if wtq else None


def seed(settings: Settings, seed_value: int, wtq: bool, offline: bool) -> None:
    """A fresh stack's one-time setup. Order matters for the late-arrival demonstration: the synthetic corpus,
    then its late restatement; the 2024 Census vintage, then (late) the older 2023 one."""
    generate(settings, seed_value)
    gen = settings.data_dir / "generated"
    ingest(settings, gen / "files", "synthetic")
    ingest(settings, gen / "late", "synthetic")
    if offline:
        return
    root = fetch(settings, wtq)
    real = settings.data_dir / "sources" / "real"
    ingest(settings, real / "census", "census", "NST-EST2024-*")
    ingest(settings, real / "census", "census")  # h08, then the 2023 vintage arriving after the 2024 one
    ingest(settings, real / "omb", "omb")
    if root is not None:
        ingest(settings, root, "wtq", "*.csv")  # names like csv/203-csv/733.csv, as the benchmark cites them


def evaluate(settings: Settings, sets: list[str], planner: str, n: int, gate_file: Path | None, reader: bool) -> int:
    from tant import evaluate as ev
    from tant import sources

    out_dir = REPO_ROOT / "docs" / "evidence"
    out_dir.mkdir(parents=True, exist_ok=True)
    results = {}
    with _connect(settings.api_database_url) as conn:
        for name in sets:
            wtq_root = sources.wtq_tables(settings.data_dir / "sources") if name == "wtq" else None
            qs = ev.load(settings, name, wtq_root, n=n)
            dataset = {"synthetic": "synthetic", "wtq": "wtq"}.get(name)
            if name == "real":
                # The real set spans two datasets (census, omb); evaluate each question against its own.
                by_ds: dict[str, list] = {}
                for q in qs:
                    by_ds.setdefault("omb" if q["files"][0].startswith("omb") else "census", []).append(q)
                rows: list = []
                read = ev.claude_reader(settings) if reader else None
                for ds, sub in by_ds.items():
                    rows += ev.run(settings, conn, sub, ds, planner, read)["questions"]
                res = ev.summarize(rows) | {"questions": rows}
            else:
                assert dataset is not None
                res = ev.run(settings, conn, qs, dataset, planner, ev.claude_reader(settings) if reader else None)
            key = f"{name}-{planner}"
            results[key] = res
            (out_dir / f"eval-{key}.json").write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
            print(json.dumps({key: {k: v for k, v in res.items() if k != "questions"}}, indent=2))
    if gate_file:
        problems = ev.gate(results, gate_file)
        for p in problems:
            print(f"GATE: {p}", file=sys.stderr)
        return 1 if problems else 0
    return 0


def main(argv: list[str] | None = None) -> None:
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(prog="tant", description=__doc__, formatter_class=fmt)
    sub = parser.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="apply (or roll back) database migrations")
    m.add_argument("revision", nargs="?", default="head")
    g = sub.add_parser("generate", help="write the synthetic corpus and questions")
    g.add_argument("--seed", type=int, default=7)
    f = sub.add_parser("fetch", help="download the pinned real sources")
    f.add_argument("--no-wtq", action="store_true")
    i = sub.add_parser("ingest", help="ingest a file or a directory")
    i.add_argument("path", type=Path)
    i.add_argument("--dataset", required=True)
    i.add_argument("--pattern", default="*")
    s = sub.add_parser("seed", help="generate, fetch and ingest everything a fresh stack needs")
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--no-wtq", action="store_true", help="skip WikiTableQuestions (2,108 tables)")
    s.add_argument("--offline", action="store_true", help="synthetic corpus only, no downloads")
    e = sub.add_parser("eval", help="run the evaluation harness")
    e.add_argument("--sets", default="synthetic,real,wtq")
    e.add_argument("--planner", choices=["rules", "claude"], default="rules")
    e.add_argument("--n", type=int, default=200, help="WikiTableQuestions sample size")
    e.add_argument("--gate", type=Path, help="fail if a metric falls below the floors in this file")
    e.add_argument("--reader", action="store_true", help="also run Claude as the text-only baseline's reader")
    v = sub.add_parser("serve", help="run the HTTP API")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    settings = config.load()
    config.setup_logging(settings.log_level)
    if args.cmd == "migrate":
        migrate(args.revision)
    elif args.cmd == "generate":
        print(json.dumps(generate(settings, args.seed)))
    elif args.cmd == "fetch":
        print(fetch(settings, not args.no_wtq))
    elif args.cmd == "ingest":
        print(json.dumps(ingest(settings, args.path, args.dataset, args.pattern)))
    elif args.cmd == "seed":
        seed(settings, args.seed, not args.no_wtq, args.offline)
    elif args.cmd == "eval":
        sys.exit(evaluate(settings, args.sets.split(","), args.planner, args.n, args.gate, args.reader))
    elif args.cmd == "serve":
        import uvicorn

        uvicorn.run("tant.api:app", host=args.host, port=args.port, log_config=None)
