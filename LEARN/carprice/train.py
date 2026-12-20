"""Train, evaluate, and version a valuation model. Baselines first, the same rows for every learner, test touched once.

  train  the earliest 60% of vehicles by first posting time: fits every learner
  val    the next 20%: tunes the linear baseline, early-stops and tunes XGBoost, calibrates the interval
  test   the latest 20%: every reported number. A model is used to price cars listed after it was trained, so it is
         evaluated on cars listed after its training data.

A car is counted once, at its first listing (dealers repost the same car across regions and weeks), so no car can be
in two splits. A model that does not beat the tuned linear baseline on test is recorded but not served.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import psycopg
from psycopg.types.json import Jsonb

from carprice import db, evaluate, features
from carprice.config import Settings, fault, log
from carprice.domain import Applicability
from carprice.evaluate import AGE_BANDS, PRICE_BANDS, Conformal
from carprice.ingest import sha256_file
from carprice.model import FEATURES, Heuristic, frame, linear

logger = logging.getLogger("carprice.train")

MIN_VEHICLES = 3_000
LINEAR_GRID = [{"alpha": a, "knots": 8, "slopes": s} for s in (True, False) for a in (0.1, 0.3, 1.0, 3.0, 10.0)]
XGB_GRID = [{"max_depth": d, "min_child_weight": w} for d, w in ((6, 5), (8, 5), (10, 10))]
XGB_FIXED = {
    "learning_rate": 0.05, "subsample": 0.8, "colsample_bytree": 0.8, "reg_lambda": 1.0, "tree_method": "hist",
    "enable_categorical": True, "max_cat_to_onehot": 1, "max_bin": 256, "n_jobs": 4,
}  # fmt: skip
GATE = {"min_p_better_than_linear": 0.95, "max_regression_vs_served": 0.05}


HALF_LIFE_DAYS = 14.0


def recency(posted_at: pd.Series) -> np.ndarray:
    """Weight 1 for the newest listing, 0.5 for one posted HALF_LIFE_DAYS earlier, and so on."""
    days = (posted_at.max() - posted_at).dt.total_seconds().to_numpy() / 86_400
    return np.power(0.5, days / HALF_LIFE_DAYS)


class TrainingRefused(Exception):
    """The data cannot support a model (too little of it, or the leakage audit failed). The message says why."""


def code_version() -> str:
    if v := os.environ.get("CARPRICE_CODE_VERSION"):
        return v
    try:
        return subprocess.run(  # noqa: S603, S607 - fixed argv
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def abandon_stale(conn: psycopg.Connection[Any], source_id: int, older_than_hours: int = 6) -> int:
    """A trainer that was killed leaves its row 'running' forever. Nothing serves it, but say what happened."""
    return conn.execute(
        "UPDATE model_version SET status = 'failed', finished_at = now(), error = 'abandoned: the training process died'"
        " WHERE source_id = %s AND status = 'running' AND started_at < now() - make_interval(hours => %s)",
        [source_id, older_than_hours],
    ).rowcount


def data_version(conn: psycopg.Connection[Any], source_id: int) -> str:
    """One hash for 'exactly these raw files, this reference data, this feature code'. Different inputs, different model."""
    files = conn.execute("SELECT sha256 FROM raw_file WHERE source_id = %s ORDER BY sha256", [source_id]).fetchall()
    spec = conn.execute("SELECT sha256 FROM spec_file WHERE is_current").fetchone()
    parts = [r["sha256"] for r in files] + [spec["sha256"] if spec else "none", features.FEATURE_VERSION]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


LOAD = """
SELECT * FROM (
    SELECT l.listing_id, l.posted_at, l.price, l.year, l.make, l.odometer, l.fuel, l.title_status, l.transmission,
           l.drive, l.size, l.body_type, l.paint_color, l.state, l.lat, l.lon, l.vehicle_key, l.condition,
           f.model_base, f.trim, f.age_years, f.miles_per_year, f.condition_rank, f.cylinders, f.spec_displacement_l,
           f.spec_combined_mpg, f.spec_class, f.powertrain,
           row_number() OVER (PARTITION BY l.vehicle_key ORDER BY l.posted_at, l.listing_id) AS nth
    FROM listing l JOIN listing_features f USING (source_id, listing_id)
    WHERE l.source_id = %s AND l.posted_at < %s
) v WHERE nth = 1 ORDER BY posted_at, listing_id
"""


def load_vehicles(conn: psycopg.Connection[Any], source_id: int, before: Any = "infinity") -> pd.DataFrame:
    """Every vehicle once, at its first listing, in posting order."""
    df = pd.DataFrame(conn.execute(LOAD, [source_id, before]).fetchall())
    if df.empty:
        return df
    df["posted_at"] = pd.to_datetime(df["posted_at"], utc=True)
    for c in (
        "lat",
        "lon",
        "age_years",
        "miles_per_year",
        "cylinders",
        "spec_displacement_l",
        "spec_combined_mpg",
        "odometer",
        "condition_rank",
    ):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df.drop(columns="nth")


def temporal_split(df: pd.DataFrame) -> pd.Series:
    """60/20/20 by posting order. df must already be sorted by (posted_at, listing_id)."""
    position = np.arange(len(df)) / len(df)
    labels = np.where(position < 0.6, "train", np.where(position < 0.8, "val", "test"))
    return pd.Series(labels, index=df.index)


def _xgb(params: dict[str, Any], seed: int, n_estimators: int = 4000, early: bool = True) -> Any:
    from xgboost import XGBRegressor

    return XGBRegressor(
        **XGB_FIXED,
        **params,
        n_estimators=n_estimators,
        random_state=seed,
        early_stopping_rounds=100 if early else None,
        eval_metric="rmse",
    )


def train(
    settings: Settings, source: str, seed: int = 7, trigger: str = "manual", quick: bool = False
) -> dict[str, Any]:
    """quick=True: smaller grids and folds, for tests and CI. Recorded in params, so a quick model is never mistaken
    for a full one."""
    model_id = uuid.uuid4()
    conn = db.connect(settings.batch_database_url)
    with conn:
        src = conn.execute("SELECT id FROM source WHERE name = %s", [source]).fetchone()
        if src is None:
            raise SystemExit(f"no source named {source!r}; ingest it first")
        abandon_stale(conn, src["id"])
        version = data_version(conn, src["id"])
        params = {
            "seed": seed, "quick": quick, "features": FEATURES, "linear_grid": LINEAR_GRID[:2] if quick else LINEAR_GRID,
            "xgb_grid": XGB_GRID[:1] if quick else XGB_GRID, "xgb_fixed": XGB_FIXED, "gate": GATE,
            "feature_version": features.FEATURE_VERSION, "recency_half_life_days": HALF_LIFE_DAYS, "split": "temporal 60/20/20 by first posting, one row per vehicle",
        }  # fmt: skip
        conn.execute(
            "INSERT INTO model_version (id, source_id, status, trigger, data_version, code_version, params)"
            " VALUES (%s, %s, 'running', %s, %s, %s, %s)",
            [model_id, src["id"], trigger, version, code_version(), Jsonb(params)],
        )
        conn.commit()  # visible while it runs
        try:
            return _train(settings, conn, model_id, src["id"], params, seed, quick)
        except BaseException as exc:
            conn.rollback()
            conn.execute(
                "UPDATE model_version SET status = 'failed', finished_at = now(), error = %s WHERE id = %s",
                [f"{type(exc).__name__}: {exc}"[:2000], model_id],
            )
            conn.commit()
            if isinstance(exc, TrainingRefused):
                raise SystemExit(f"training refused: {exc}") from exc
            raise


def _train(
    settings: Settings,
    conn: psycopg.Connection[Any],
    model_id: uuid.UUID,
    source_id: int,
    params: dict[str, Any],
    seed: int,
    quick: bool,
) -> dict[str, Any]:
    timings: dict[str, float] = {}
    clock = time.perf_counter()

    def lap(stage: str) -> None:
        nonlocal clock
        timings[stage] = round(time.perf_counter() - clock, 2)
        clock = time.perf_counter()

    df = load_vehicles(conn, source_id)
    if len(df) < MIN_VEHICLES:
        raise TrainingRefused(f"only {len(df)} vehicles; need at least {MIN_VEHICLES} to train and still hold out 40%")
    parts = temporal_split(df)
    masks = {s: (parts == s).to_numpy() for s in ("train", "val", "test")}
    y_log = np.log(df["price"].to_numpy(float))
    X_train, categories = frame(df[masks["train"]])
    X = {s: frame(df[m], categories)[0] for s, m in masks.items()}
    y = {s: y_log[m] for s, m in masks.items()}
    price = {s: df["price"].to_numpy(float)[m] for s, m in masks.items()}
    lap("load_and_frame")

    audit = evaluate.leakage_audit(parts, df["posted_at"], df["vehicle_key"], X["train"], y["train"], FEATURES)
    split: dict[str, Any] = {
        s: {"n": int(m.sum()), "from": df["posted_at"][m].min().isoformat(), "to": df["posted_at"][m].max().isoformat()}
        for s, m in masks.items()
    }
    listings = conn.execute("SELECT count(*) AS n FROM listing WHERE source_id = %s", [source_id]).fetchone()
    split["listings_collapsed_into_vehicles"] = (listings["n"] if listings else 0) - len(df)
    conn.execute(
        "UPDATE model_version SET audit = %s, split = %s WHERE id = %s", [Jsonb(audit), Jsonb(split), model_id]
    )
    conn.commit()
    if audit["problems"]:
        raise TrainingRefused("; ".join(audit["problems"]))
    lap("audit")

    # The market moves and no feature tells the model when a listing was posted, so recent listings count for more.
    w_train = recency(df["posted_at"][masks["train"]])
    experiments: list[dict[str, Any]] = []
    heuristic = Heuristic().fit(X["train"], y["train"])
    experiments.append(
        {"learner": "heuristic", "params": {}, "val_rmse_log": _rmse(heuristic.predict(X["val"]), y["val"])}
    )
    lap("heuristic")

    best_linear: tuple[float, Any, dict[str, Any]] | None = None
    for p in params["linear_grid"]:
        started = time.perf_counter()
        pipe = linear(**p).fit(X["train"], y["train"], ridge__sample_weight=w_train)
        score = _rmse(pipe.predict(X["val"]), y["val"])
        experiments.append(
            {
                "learner": "linear",
                "params": p,
                "val_rmse_log": score,
                "seconds": round(time.perf_counter() - started, 1),
            }
        )
        if best_linear is None or score < best_linear[0]:
            best_linear = (score, pipe, p)
    assert best_linear is not None
    lap("linear_grid")

    best_xgb: tuple[float, Any, dict[str, Any]] | None = None
    for p in params["xgb_grid"]:
        started = time.perf_counter()
        m = _xgb(p, seed).fit(
            X["train"], y["train"], sample_weight=w_train, eval_set=[(X["val"], y["val"])], verbose=False
        )
        score = _rmse(m.predict(X["val"]), y["val"])
        experiments.append(
            {
                "learner": "xgboost",
                "params": p,
                "val_rmse_log": score,
                "best_iteration": int(m.best_iteration),
                "seconds": round(time.perf_counter() - started, 1),
            }
        )
        if best_xgb is None or score < best_xgb[0]:
            best_xgb = (score, m, p)
    assert best_xgb is not None
    xgb_model = best_xgb[1]
    log(logger, "tuning finished", experiments=experiments)
    lap("xgboost_grid")

    # ---- the test split, once
    learners = {"heuristic": heuristic, "linear": best_linear[1], "xgboost": xgb_model}
    pred_log = {name: m.predict(X["test"]) for name, m in learners.items()}
    pred = {name: np.exp(p) for name, p in pred_log.items()}
    conformal = Conformal().fit(xgb_model.predict(X["val"]), y["val"])
    lo, hi = conformal.interval(pred_log["xgboost"])
    domain = Applicability().fit(X["train"], y["train"], X["val"], seed=seed)
    verdicts = domain.assess(X["test"])
    widen = np.array([v["widen"] for v in verdicts])
    wlo, whi = conformal.interval(pred_log["xgboost"], widen)
    lap("evaluate_test")

    test_age = X["test"]["age_years"].to_numpy(float)
    bands: list[dict[str, Any]] = []
    for name, p in pred.items():
        is_xgb = name == "xgboost"
        for dimension, groups, order in (
            ("overall", np.full(len(p), "all cars", dtype=object), ["all cars"]),
            ("price_band", evaluate.band_of(price["test"], PRICE_BANDS), [b[2] for b in PRICE_BANDS]),
            ("age_band", evaluate.band_of(test_age, AGE_BANDS), [b[2] for b in AGE_BANDS]),
        ):
            for row in evaluate.band_table(
                price["test"], p, groups, order, wlo if is_xgb else None, whi if is_xgb else None, seed=seed
            ):
                bands.append({"learner": name, "dimension": dimension, **row})

    status = np.array([v["verdict"] for v in verdicts])
    in_domain_report = {}
    for verdict in ("in_domain", "widened", "refused"):
        m = status == verdict
        if m.any():
            e = evaluate.errors(price["test"][m], pred["xgboost"][m])
            in_domain_report[verdict] = {
                "n": int(m.sum()), "share": float(m.mean()), "median_ape": e["median_ape"], "mape": e["mape"],
                "coverage_plain_interval": float(np.mean((price["test"][m] >= lo[m]) & (price["test"][m] <= hi[m]))),
                "coverage_after_widening": float(np.mean((price["test"][m] >= wlo[m]) & (price["test"][m] <= whi[m]))),
            }  # fmt: skip
    reasons: dict[str, int] = {}
    for v in verdicts:
        for r in v["reasons"]:
            reasons[r["code"]] = reasons.get(r["code"], 0) + 1

    metrics: dict[str, Any] = {
        "test": {name: evaluate.errors(price["test"], p) for name, p in pred.items()},
        "val": {"heuristic": experiments[0]["val_rmse_log"], "linear": best_linear[0], "xgboost": best_xgb[0]},
        "xgboost_vs_linear": evaluate.paired_bootstrap(price["test"], pred["xgboost"], pred["linear"], seed=seed),
        "xgboost_vs_heuristic": evaluate.paired_bootstrap(price["test"], pred["xgboost"], pred["heuristic"], seed=seed),
        "linear_vs_heuristic": evaluate.paired_bootstrap(price["test"], pred["linear"], pred["heuristic"], seed=seed),
        "interval": {
            "level": conformal.level,
            "coverage_test": float(np.mean((price["test"] >= lo) & (price["test"] <= hi))),
            "coverage_test_after_applicability": float(np.mean((price["test"] >= wlo) & (price["test"] <= whi))),
            "median_relative_width": float(np.median((hi - lo) / pred["xgboost"])),
            "calibration_bands": conformal.bands,
        },
        "chosen": {
            "linear": best_linear[2],
            "xgboost": {**best_xgb[2], "n_estimators": int(xgb_model.best_iteration) + 1},
        },
        "experiments": experiments,
    }
    domain_report = {"by_verdict": in_domain_report, "reasons": reasons, "thresholds": domain.thresholds}
    lap("report")

    folds = _stability(df, parts, categories, best_xgb[2], int(xgb_model.best_iteration) + 1, seed, quick)
    metrics["stability"] = evaluate.stability([f["importance"] for f in folds])
    metrics["backtest"] = [{k: v for k, v in f.items() if k != "importance"} for f in folds]
    lap("fold_stability")

    # Serving: the configuration chosen and measured above, refitted on every vehicle (newest weighted most), so the
    # served model knows the latest market. Its interval is the one calibrated and measured above; its applicability
    # check is fitted on train+val with the test cars as the held-out reference for "ordinary distance".
    data_end = df["posted_at"].max()
    X_all, categories_all = frame(df)
    n_trees = int(xgb_model.best_iteration) + 1
    serve_xgb = _xgb(best_xgb[2], seed, n_estimators=n_trees, early=False).fit(
        X_all, y_log, sample_weight=recency(df["posted_at"]), verbose=False
    )
    serve_linear = linear(**best_linear[2]).fit(X_all, y_log, ridge__sample_weight=recency(df["posted_at"]))
    seen = ~masks["test"]
    serve_domain = Applicability().fit(X_all[seen], y_log[seen], X_all[masks["test"]], seed=seed)
    lap("refit_for_serving")
    artifact = {
        "model_id": str(model_id), "xgboost": serve_xgb, "linear": serve_linear, "heuristic": Heuristic().fit(X_all, y_log),
        "categories": categories_all, "conformal": conformal, "domain": serve_domain, "features": FEATURES,
        "data_end": data_end.isoformat(), "train_end": split["train"]["to"], "test_metrics": metrics["test"]["xgboost"],
        "evaluated_on": {"train": split["train"], "test": split["test"]}, "half_life_days": HALF_LIFE_DAYS,
    }  # fmt: skip
    settings.artifact_dir.mkdir(parents=True, exist_ok=True)
    path = settings.artifact_dir / f"{model_id}.joblib"
    joblib.dump(artifact, path, compress=3)
    sha = sha256_file(path)
    lap("artifact")

    fault("train:before-persist")
    gate = _gate(conn, source_id, metrics)
    final = "complete" if gate["passed"] else "rejected"
    with conn.transaction():
        for b in bands:
            conn.execute(
                "INSERT INTO band_error (model_id, learner, dimension, band, band_order, n, mae, mae_ci_low, mae_ci_high, mape,"
                " median_ape, interval_coverage) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [model_id, b["learner"], b["dimension"], b["band"], b["band_order"], b["n"], b["mae"], b["mae_ci_low"],
                 b["mae_ci_high"], b["mape"], b["median_ape"], b["interval_coverage"]],
            )  # fmt: skip
        for f in folds:
            ranked = sorted(f["importance"].items(), key=lambda kv: -kv[1])
            for rank, (feature, value) in enumerate(ranked, start=1):
                conn.execute(
                    "INSERT INTO feature_importance (model_id, fold, feature, mean_abs_shap, rank) VALUES (%s, %s, %s, %s, %s)",
                    [model_id, f["fold"], feature, value, rank],
                )
        conn.execute(
            "UPDATE model_version SET status = %s, finished_at = now(), metrics = %s, domain = %s, timings = %s,"
            " artifact_file = %s, artifact_sha256 = %s, gate = %s, error = %s WHERE id = %s",
            [final, Jsonb(_jsonable(metrics)), Jsonb(_jsonable(domain_report)), Jsonb(timings), path.name, sha, Jsonb(gate),
             None if gate["passed"] else "; ".join(gate["reasons"]), model_id],
        )  # fmt: skip
    summary = {
        "model": str(model_id),
        "status": final,
        "vehicles": len(df),
        "split": split,
        "test_median_ape": {n: round(m["median_ape"], 4) for n, m in metrics["test"].items()},
        "test_mae": {n: round(m["mae"]) for n, m in metrics["test"].items()},
        "xgboost_vs_linear": metrics["xgboost_vs_linear"],
        "interval_coverage": round(metrics["interval"]["coverage_test"], 4),
        "applicability": {
            k: {"share": round(v["share"], 4), "median_ape": round(v["median_ape"], 4)}
            for k, v in in_domain_report.items()
        },
        "stability_rank_correlation_min": round(metrics["stability"]["rank_correlation_min"], 3),
        "gate": gate,
        "timings": timings,
    }
    log(logger, "model trained", **summary)
    return summary


def _rmse(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.sqrt(np.mean((a - b) ** 2)))


def _jsonable(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, list | tuple):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    return x


def _stability(
    df: pd.DataFrame,
    parts: pd.Series,
    categories: dict[str, list[str]],
    params: dict[str, Any],
    n_trees: int,
    seed: int,
    quick: bool,
) -> list[dict[str, Any]]:
    """Rolling-origin folds over the train+val period: fold k trains on blocks 0..k and is explained and scored on
    block k+1. Gives feature importance per fold (does the story hold still over time?) and a backtest."""
    import shap

    history = df[(parts != "test").to_numpy()]
    blocks = np.array_split(np.arange(len(history)), 4 if quick else 6)
    out = []
    for k in range(1, len(blocks)):
        fit_idx, eval_idx = np.concatenate(blocks[:k]), blocks[k]
        Xf, _ = frame(history.iloc[fit_idx], categories)
        Xe, _ = frame(history.iloc[eval_idx], categories)
        yf = np.log(history["price"].to_numpy(float)[fit_idx])
        m = _xgb(params, seed, n_estimators=min(n_trees, 300 if quick else 800), early=False).fit(Xf, yf, verbose=False)
        sample = Xe.iloc[np.random.default_rng(seed + k).choice(len(Xe), min(len(Xe), 2_000), replace=False)]
        values = shap.TreeExplainer(m)(sample).values
        price = history["price"].to_numpy(float)[eval_idx]
        e = evaluate.errors(price, np.exp(m.predict(Xe)))
        out.append(
            {
                "fold": k,
                "train_rows": len(fit_idx),
                "eval_from": history["posted_at"].iloc[eval_idx[0]].isoformat(),
                "eval_to": history["posted_at"].iloc[eval_idx[-1]].isoformat(),
                "median_ape": e["median_ape"],
                "mae": e["mae"],
                "importance": dict(zip(FEATURES, (float(v) for v in np.abs(values).mean(axis=0)), strict=True)),
            }
        )
    return out


def _gate(conn: psycopg.Connection[Any], source_id: int, metrics: dict[str, Any]) -> dict[str, Any]:
    """Promote only a model that (1) beats the tuned linear baseline with confidence and (2) is not worse than the
    served model is doing *now*: its latest drift-check error on cars it never saw, or, before any check, the test
    error it was promoted with. After a market move the served model's current error is the honest bar; its old
    test error describes a market that no longer exists."""
    reasons = []
    vs_linear = metrics["xgboost_vs_linear"]
    if vs_linear["p_better"] < GATE["min_p_better_than_linear"]:
        reasons.append(f"does not beat the linear baseline with confidence (p={vs_linear['p_better']:.3f})")
    served = conn.execute(
        "SELECT m.id, (m.metrics -> 'test' -> 'xgboost' ->> 'median_ape')::float8 AS promised,"
        " (SELECT d.median_ape FROM drift_check d WHERE d.model_id = m.id AND d.median_ape IS NOT NULL"
        "  ORDER BY d.checked_at DESC, d.id DESC LIMIT 1) AS current"
        " FROM model_version m WHERE m.source_id = %s AND m.status = 'complete' ORDER BY m.finished_at DESC LIMIT 1",
        [source_id],
    ).fetchone()
    comparison = None
    if served is not None:
        bar = served["current"] if served["current"] is not None else served["promised"]
        new_ape = metrics["test"]["xgboost"]["median_ape"]
        comparison = {
            "served_model": str(served["id"]),
            "served_median_ape": bar,
            "measured_by": "latest drift check" if served["current"] is not None else "its own test split",
            "candidate_median_ape": new_ape,
        }
        if new_ape > bar * (1 + GATE["max_regression_vs_served"]):
            reasons.append(f"worse than the served model ({new_ape:.4f} vs {bar:.4f})")
    return {"passed": not reasons, "reasons": reasons, "vs_served": comparison, "vs_linear": vs_linear}


def load_artifact(settings: Settings, artifact_file: str, expected_sha256: str) -> dict[str, Any]:
    """Load a model, but only the exact bytes training recorded: an artifact is a pickle, and unpickling a file someone
    swapped in is code execution."""
    path = settings.artifact_dir / artifact_file
    if not path.is_file():
        raise FileNotFoundError(f"model artifact {artifact_file} is not on this machine")
    if sha256_file(path) != expected_sha256:
        raise ValueError(f"model artifact {artifact_file} does not match its recorded SHA-256; refusing to load it")
    return joblib.load(path)
