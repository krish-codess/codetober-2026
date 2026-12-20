"""Drift monitoring and scheduled retraining.

A tick, run on a schedule (compose's `scheduler` service, or cron calling `carprice schedule --once`):
  1. ingest any new file dropped in the inbox (already-ingested bytes are skipped)
  2. rebuild only the feature partitions those files touched
  3. score the served model on cars first listed after its data ended, and compare with its own test error
  4. retrain when that comparison says the market has moved (trigger 'drift'), or when the served model is older
     than the retrain interval (trigger 'schedule'); the new model is served only if it passes the gate

Only one tick runs at a time across every scheduler process (a PostgreSQL advisory lock), and a failed tick is
logged and retried on the next one with backoff; it never leaves a half-trained model served.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from psycopg.types.json import Jsonb

from carprice import config, db, evaluate, features, ingest, train
from carprice.config import Settings, log, warn
from carprice.model import frame

logger = logging.getLogger("carprice.monitor")

MIN_WINDOW = 200  # fewer new cars than this and a median error says more about which cars than about the market
MAX_ERROR_RATIO = 1.25  # new-car median error more than 25% above the model's own test error
MAX_BIAS = 0.05  # or prices systematically 5% off in one direction: the market moved, the model did not
LOCK = 81_342_018  # advisory lock key: one tick at a time


def psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    """Population stability index over the expected distribution's deciles. Above 0.2 is conventionally a shift."""
    expected, actual = expected[~np.isnan(expected)], actual[~np.isnan(actual)]
    if len(expected) < 10 or len(actual) < 10:
        return 0.0
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
    edges[0], edges[-1] = -np.inf, np.inf
    e = np.histogram(expected, edges)[0] / len(expected) + 1e-4
    a = np.histogram(actual, edges)[0] / len(actual) + 1e-4
    return float(np.sum((a - e) * np.log(a / e)))


def served(conn: Any, source_id: int) -> dict[str, Any] | None:
    return conn.execute(
        "SELECT * FROM model_version WHERE source_id = %s AND status = 'complete' ORDER BY finished_at DESC LIMIT 1",
        [source_id],
    ).fetchone()


def check(settings: Settings, source: str) -> dict[str, Any]:
    """Score the served model on cars first listed after its data ended. Records a drift_check row either way."""
    with db.connect(settings.batch_database_url) as conn:
        src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
        if src is None:
            raise SystemExit(f"no source named {source!r}")
        model = served(conn, src["id"])
        if model is None:
            return {"action": "none", "degraded": False, "reason": "no model is being served"}
        artifact = train.load_artifact(settings, model["artifact_file"], model["artifact_sha256"])
        data_end = pd.Timestamp(artifact["data_end"])
        everything = train.load_vehicles(conn, src["id"])
        new = everything[everything["posted_at"] > data_end]
        old = everything[everything["posted_at"] <= data_end]
        reference = float(artifact["test_metrics"]["median_ape"])
        window = (
            (new["posted_at"].min().date(), new["posted_at"].max().date())
            if len(new)
            else (data_end.date(), data_end.date())
        )
        shifts = {}
        for c in (
            "year",
            "odometer",
            "price",
        ):  # model year, not age: ages cluster at whole years and shift with the posting date
            shifts[c] = round(psi(old[c].to_numpy(float), new[c].to_numpy(float)), 4) if len(new) else 0.0
        if len(new) < MIN_WINDOW:
            result: dict[str, Any] = {
                "n": len(new),
                "median_ape": None,
                "bias": None,
                "degraded": False,
                "action": "insufficient_data",
            }
        else:
            X, _ = frame(new, artifact["categories"])
            predicted = np.exp(artifact["xgboost"].predict(X))
            e = evaluate.errors(new["price"].to_numpy(float), predicted)
            degraded = e["median_ape"] > reference * MAX_ERROR_RATIO or abs(e["bias_log"]) > MAX_BIAS
            result = {
                "n": len(new),
                "median_ape": e["median_ape"],
                "bias": e["bias_log"],
                "degraded": degraded,
                "action": "retrain" if degraded else "none",
            }
        row = conn.execute(
            "INSERT INTO drift_check (model_id, window_start, window_end, n, median_ape, reference_median_ape, bias, psi,"
            " degraded, action) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            [model["id"], window[0], window[1], result["n"], result["median_ape"], reference, result["bias"], Jsonb(shifts),
             result["degraded"], result["action"]],
        ).fetchone()  # fmt: skip
    result |= {
        "check_id": row["id"] if row else None,
        "model": str(model["id"]),
        "reference_median_ape": reference,
        "psi": shifts,
    }
    log(logger, "drift checked", source=source, **result)
    return result


def tick(settings: Settings, source: str, inbox: Path | None, retrain_after: timedelta) -> dict[str, Any]:
    out: dict[str, Any] = {"ingested": [], "features": None, "drift": None, "trained": None}
    with db.connect(settings.batch_database_url) as lock_conn:
        lock_conn.autocommit = True
        got = lock_conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", [LOCK]).fetchone()
        if not got or not got["ok"]:
            log(logger, "another tick is running; skipping")
            return {"skipped": "another tick holds the lock"}
        try:
            if inbox is not None and inbox.is_dir():
                for path in sorted(p for p in inbox.iterdir() if p.suffix.lower() in (".csv", ".zip")):
                    r = ingest.ingest(settings, path, source, "synthetic" if source == "synthetic" else "real")
                    if not r.get("skipped"):
                        out["ingested"].append(path.name)
            out["features"] = features.build(settings, source)
            drift = check(settings, source)
            out["drift"] = drift
            trigger = None
            if drift.get("degraded"):
                trigger = "drift"
            else:
                with db.connect(settings.batch_database_url) as conn:
                    src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
                    model = served(conn, src["id"]) if src else None
                if model is None or datetime.now(UTC) - model["finished_at"] > retrain_after:
                    trigger = "schedule"
            if trigger:
                out["trained"] = train.train(settings, source, trigger=trigger)
                if trigger == "drift" and drift.get("check_id"):
                    with db.connect(settings.batch_database_url) as conn:
                        conn.execute("UPDATE drift_check SET action = 'retrained' WHERE id = %s", [drift["check_id"]])
        finally:
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", [LOCK])
    return out


def run(
    settings: Settings, source: str, inbox: Path | None, every: timedelta, retrain_after: timedelta, once: bool
) -> dict[str, Any] | None:
    failures = 0
    while True:
        config.correlation_id.set(f"tick-{uuid.uuid4().hex[:8]}")
        try:
            result = tick(settings, source, inbox, retrain_after)
            failures = 0
            if once:
                return result
            wait = every.total_seconds()
        except (SystemExit, Exception) as exc:  # noqa: BLE001 - the scheduler outlives a bad tick
            if once:
                raise
            failures += 1
            wait = min(60 * 2 ** (failures - 1), every.total_seconds())  # capped exponential backoff
            warn(logger, "tick failed; retrying", error=str(exc), failures=failures, retry_in_seconds=wait)
        time.sleep(wait)
