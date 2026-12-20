"""Evaluation: error by price band and age band, intervals that are checked rather than assumed, a leakage audit,
and how stable the feature ranking is across time folds. Nothing in here trains a model."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

INF = math.inf
PRICE_BANDS: list[tuple[float, float, str]] = [(0, 5_000, "under $5k"), (5_000, 10_000, "$5k-10k"), (10_000, 20_000, "$10k-20k"),
               (20_000, 35_000, "$20k-35k"), (35_000, 60_000, "$35k-60k"), (60_000, INF, "$60k and up")]  # fmt: skip
AGE_BANDS: list[tuple[float, float, str]] = [(-INF, 3, "under 3 years"), (3, 6, "3-6 years"), (6, 10, "6-10 years"), (10, 15, "10-15 years"),
             (15, INF, "15 years and up")]  # fmt: skip
LEVEL = 0.8  # the interval every estimate carries: 80% of cars like this one should sell inside it


def band_of(values: np.ndarray, bands: list[tuple[float, float, str]]) -> np.ndarray:
    out = np.empty(len(values), dtype=object)
    for lo, hi, name in bands:
        out[(values >= lo) & (values < hi)] = name
    return out


def errors(price: np.ndarray, predicted: np.ndarray) -> dict[str, float]:
    ape = np.abs(predicted - price) / price
    return {
        "n": len(price),
        "mae": float(np.mean(np.abs(predicted - price))),
        "mape": float(np.mean(ape)),
        "median_ape": float(np.median(ape)),
        "rmse_log": float(np.sqrt(np.mean((np.log(predicted) - np.log(price)) ** 2))),
        "within_10pct": float(np.mean(ape <= 0.10)),
        "within_20pct": float(np.mean(ape <= 0.20)),
        "bias_log": float(np.median(np.log(predicted) - np.log(price))),
    }


def _boot_index(n: int, rounds: int, seed: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, n, size=(rounds, n))


def band_table(
    price: np.ndarray, predicted: np.ndarray, groups: np.ndarray, order: list[str],
    lo: np.ndarray | None = None, hi: np.ndarray | None = None, rounds: int = 200, seed: int = 0,
) -> list[dict[str, Any]]:  # fmt: skip
    """Error per band with a bootstrap 95% interval on the MAE. A band with fewer than 30 cars is reported with its
    count and no pretence of precision (the interval is just very wide)."""
    rows = []
    for i, name in enumerate(order):
        m = groups == name
        n = int(m.sum())
        if n == 0:
            continue
        abs_err = np.abs(predicted[m] - price[m])
        boot = abs_err[_boot_index(n, rounds, seed + i)].mean(axis=1)
        e = errors(price[m], predicted[m])
        rows.append(
            {
                "band": name,
                "band_order": i,
                "n": n,
                "mae": e["mae"],
                "mae_ci_low": float(min(np.percentile(boot, 2.5), e["mae"])),
                "mae_ci_high": float(max(np.percentile(boot, 97.5), e["mae"])),
                "mape": e["mape"],
                "median_ape": e["median_ape"],
                "interval_coverage": None
                if lo is None or hi is None
                else float(np.mean((price[m] >= lo[m]) & (price[m] <= hi[m]))),
            }
        )
    return rows


def paired_bootstrap(
    price: np.ndarray, a: np.ndarray, b: np.ndarray, rounds: int = 500, seed: int = 0
) -> dict[str, Any]:
    """How sure are we that predictions `a` have a lower median absolute percentage error than `b` on these cars?
    Resample the same cars for both, so the comparison is not swamped by which cars happen to be in the test set."""
    ape_a, ape_b = np.abs(a - price) / price, np.abs(b - price) / price
    idx = _boot_index(len(price), rounds, seed)
    diff = np.median(ape_b[idx], axis=1) - np.median(ape_a[idx], axis=1)
    return {
        "median_ape_improvement": float(np.median(ape_b) - np.median(ape_a)),
        "ci95": [float(np.percentile(diff, 2.5)), float(np.percentile(diff, 97.5))],
        "p_better": float(np.mean(diff > 0)),
    }


# ---------------------------------------------------------------- intervals


@dataclass
class Conformal:
    """Split-conformal interval on log price, calibrated separately per predicted-price band (cheap cars miss by
    more, in proportion, than expensive ones). Calibrated on the validation split; coverage is then *measured* on
    the test split, never assumed."""

    level: float = LEVEL
    bands: dict[str, tuple[float, float]] = field(default_factory=dict)

    def fit(self, predicted_log: np.ndarray, actual_log: np.ndarray) -> Conformal:
        residual = actual_log - predicted_log
        groups = band_of(np.exp(predicted_log), PRICE_BANDS)
        alpha = 1 - self.level

        def q(r: np.ndarray) -> tuple[float, float]:
            n = len(r)
            lo = np.quantile(r, max(alpha / 2 * (n + 1) / n - 1 / n, 0))
            hi = np.quantile(r, min((1 - alpha / 2) * (n + 1) / n, 1))
            return float(lo), float(hi)

        everything = q(residual)
        for _, _, name in PRICE_BANDS:
            r = residual[groups == name]
            self.bands[name] = q(r) if len(r) >= 200 else everything
        return self

    def interval(self, predicted_log: np.ndarray, widen: np.ndarray | float = 1.0) -> tuple[np.ndarray, np.ndarray]:
        groups = band_of(np.exp(predicted_log), PRICE_BANDS)
        lo = np.array([self.bands[g][0] for g in groups])
        hi = np.array([self.bands[g][1] for g in groups])
        return np.exp(predicted_log + lo * widen), np.exp(predicted_log + hi * widen)


# ---------------------------------------------------------------- leakage audit


def leakage_audit(
    splits: pd.Series,
    posted_at: pd.Series,
    vehicle_key: pd.Series,
    X_train: pd.DataFrame,
    y_train: np.ndarray,
    features: list[str],
) -> dict[str, Any]:
    """What was checked, and what it found. `problems` non-empty stops training."""
    problems: list[str] = []
    order = ["train", "val", "test"]
    spans = {s: (posted_at[splits == s].min(), posted_at[splits == s].max()) for s in order}
    for a, b in zip(order, order[1:], strict=False):
        if not spans[a][1] <= spans[b][0]:
            problems.append(f"{a} contains listings posted after the first {b} listing")
    shared = {
        f"{a}/{b}": int(len(set(vehicle_key[splits == a]) & set(vehicle_key[splits == b])))
        for a, b in (("train", "val"), ("train", "test"), ("val", "test"))
    }
    for pair, n in shared.items():
        if n:
            problems.append(f"{n} vehicles appear in both {pair}")
    forbidden = {"price", "listing_id", "vin", "vehicle_key", "posted_at", "posted_day", "raw_sha", "line_no", "region"}
    if leaked := forbidden & set(features):
        problems.append(f"identifier or target columns used as features: {sorted(leaked)}")

    # A feature that predicts the price almost perfectly on its own is a proxy for it, not a cause of it.
    proxies = {}
    for c in (f for f in features if f in X_train.columns):
        s = X_train[c]
        if isinstance(s.dtype, pd.CategoricalDtype):
            g = pd.DataFrame({"k": s, "y": y_train}).dropna().groupby("k", observed=True)["y"]
            big = g.size() >= 50
            share = float((g.std()[big] < 0.02).sum() / max(big.sum(), 1))
            proxies[c] = {"levels_with_near_constant_price": round(share, 4)}
            if share > 0.2:
                problems.append(f"{c}: {share:.0%} of its common levels fix the price almost exactly")
        else:
            ok = s.notna().to_numpy()
            rho = float(spearmanr(s[ok], y_train[ok]).statistic) if ok.sum() > 10 else 0.0
            proxies[c] = {"spearman_with_log_price": round(rho, 4)}
            if abs(rho) > 0.95:
                problems.append(f"{c} correlates {rho:.3f} with log price on its own")
    return {
        "split_spans": {s: [str(v[0]), str(v[1])] for s, v in spans.items()},
        "vehicles_shared_between_splits": shared,
        "features": features,
        "available_at_listing_time": "every feature is entered by the seller or derived from those entries and the reference specs; none reads the price, the listing's later history or other listings",
        "excluded_on_purpose": {
            "posting date": "the model would learn the calendar of one export, which does not exist for a new valuation",
            "VIN, listing id": "identify a car; with relistings they would let the model memorise prices",
            "description text": "often states the price ('$12,500 firm')",
            "region": "kept as state and coordinates instead; 404 regions would mostly memorise",
        },
        "proxy_checks": proxies,
        "problems": problems,
    }


# ---------------------------------------------------------------- importance stability


def stability(importances: list[dict[str, float]]) -> dict[str, Any]:
    """Feature importance per fold -> does the ranking hold still? Spearman between every pair of folds, and the
    best and worst rank each feature took."""
    features = sorted(importances[0])
    mat = np.array([[imp[f] for f in features] for imp in importances])
    ranks = (-mat).argsort(axis=1).argsort(axis=1) + 1
    pairs = [float(spearmanr(mat[i], mat[j]).statistic) for i in range(len(mat)) for j in range(i + 1, len(mat))]
    per_feature = {
        f: {"mean_abs_shap": float(mat[:, k].mean()), "cv": float(mat[:, k].std() / mat[:, k].mean()) if mat[:, k].mean() else 0.0,
            "best_rank": int(ranks[:, k].min()), "worst_rank": int(ranks[:, k].max())}
        for k, f in enumerate(features)
    }  # fmt: skip
    return {
        "folds": len(importances),
        "rank_correlation_min": min(pairs) if pairs else 1.0,
        "rank_correlation_mean": float(np.mean(pairs)) if pairs else 1.0,
        "features": dict(sorted(per_feature.items(), key=lambda kv: -kv[1]["mean_abs_shap"])),
    }
