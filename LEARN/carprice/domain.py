"""Applicability domain: is this car like the cars the model learned from? If not, say so, and widen or refuse.

Three questions, each answered from the training split only:
  support   how many training cars share this make, this model, this model year, and each category value?
  range     is each number (age, mileage) inside what training covered?
  density   how far is it from its nearest training neighbours, compared with how far ordinary held-out cars are?

Verdicts: `in_domain` (normal interval), `widened` (the interval is multiplied by a stated factor, with reasons), or
`refused` (no estimate: a number here would be a guess dressed up as an answer).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from sklearn.neighbors import NearestNeighbors
from sklearn.preprocessing import StandardScaler

from carprice.model import CATEGORICAL, RARE

DENSITY = ["age_years", "odometer", "condition_rank", "cylinders", "spec_displacement_l", "model_level", "make_level"]
MAX_WIDEN = 3.0


def flag(reasons: list[dict[str, Any]], code: str, message: str, effect: float | str) -> None:
    reasons.append({"code": code, "message": message, "effect": effect})


@dataclass
class Applicability:
    sample: int = 40_000
    k: int = 10
    model_counts: dict[str, int] = field(default_factory=dict)
    make_counts: dict[str, int] = field(default_factory=dict)
    model_years: dict[str, tuple[float, float]] = field(default_factory=dict)
    level_counts: dict[str, dict[str, int]] = field(default_factory=dict)
    ranges: dict[str, dict[str, float]] = field(default_factory=dict)
    model_level: dict[str, float] = field(default_factory=dict)
    make_level: dict[str, float] = field(default_factory=dict)
    medians: dict[str, float] = field(default_factory=dict)
    thresholds: dict[str, float] = field(default_factory=dict)

    def fit(self, X: pd.DataFrame, y_log: np.ndarray, X_holdout: pd.DataFrame, seed: int = 0) -> Applicability:
        model = X["model"].astype("object")
        make = X["make"].astype("object")
        self.model_counts = {str(k): int(v) for k, v in model.value_counts().items() if k != RARE}
        self.make_counts = {str(k): int(v) for k, v in make.value_counts().items() if k != RARE}
        ages = pd.DataFrame({"m": model, "a": X["age_years"]}).dropna().groupby("m")["a"]
        self.model_years = {str(k): (float(v.min()), float(v.max())) for k, v in ages}
        self.level_counts = {
            c: {str(k): int(v) for k, v in X[c].value_counts().items()}
            for c in CATEGORICAL
            if c not in ("model", "make")
        }
        for c in ("age_years", "odometer", "miles_per_year"):
            s = X[c].dropna()
            self.ranges[c] = {
                "min": float(s.min()),
                "max": float(s.max()),
                "p001": float(s.quantile(0.001)),
                "p999": float(s.quantile(0.999)),
            }
        frame = pd.DataFrame({"m": model, "mk": make, "y": y_log})
        self.model_level = {str(k): float(v) for k, v in frame.groupby("m")["y"].median().items()}
        self.make_level = {str(k): float(v) for k, v in frame.groupby("mk")["y"].median().items()}
        D = self._design(X)
        self.medians = {c: float(np.nanmedian(D[c])) for c in DENSITY}
        rng = np.random.default_rng(seed)
        idx = rng.choice(len(D), min(self.sample, len(D)), replace=False)
        self._scaler = StandardScaler().fit(D.iloc[idx].fillna(self.medians))
        self._nn = NearestNeighbors(n_neighbors=self.k).fit(self._scaler.transform(D.iloc[idx].fillna(self.medians)))
        hold = self._distance(X_holdout.iloc[rng.choice(len(X_holdout), min(5_000, len(X_holdout)), replace=False)])
        self.thresholds = {"widen": float(np.quantile(hold, 0.99)), "refuse": float(np.quantile(hold, 0.999)) * 1.5}
        return self

    def _design(self, X: pd.DataFrame) -> pd.DataFrame:
        D = X[["age_years", "condition_rank", "cylinders", "spec_displacement_l"]].astype(float).copy()
        D["odometer"] = np.log1p(X["odometer"].astype(float))
        D["model_level"] = X["model"].astype("object").map(self.model_level).astype(float)
        D["make_level"] = X["make"].astype("object").map(self.make_level).astype(float)
        # A model never seen in training is placed at its make's level, which is also all the estimate can lean on.
        D["model_level"] = D["model_level"].fillna(D["make_level"])
        return D[DENSITY]

    def _distance(self, X: pd.DataFrame) -> np.ndarray:
        D = self._design(X).fillna(self.medians)
        dist, _ = self._nn.kneighbors(self._scaler.transform(D))
        return dist.mean(axis=1)

    def assess(self, X: pd.DataFrame) -> list[dict[str, Any]]:
        """One verdict per row: {verdict, widen, reasons: [{code, message, effect}], distance}."""
        distance = self._distance(X)
        out = []
        for i, (_, row) in enumerate(X.iterrows()):
            reasons: list[dict[str, Any]] = []
            make, model = str(row["make"]), str(row["model"])
            if pd.isna(row["make"]) or make == RARE or self.make_counts.get(make, 0) < 20:
                flag(reasons, "unknown_make", "Too few cars of this make in training to price it.", "refuse")
            n_model = self.model_counts.get(model, 0) if model != RARE and not pd.isna(row["model"]) else 0
            if n_model == 0:
                flag(
                    reasons,
                    "unknown_model",
                    "This model never appeared in training; the estimate leans on the make alone.",
                    2.0,
                )
            elif n_model < 30:
                flag(reasons, "rare_model", f"Only {n_model} cars of this model in training.", 1.5)
            age = row["age_years"]
            if model in self.model_years and not pd.isna(age):
                lo, hi = self.model_years[model]
                if age < lo - 2 or age > hi + 2:
                    flag(
                        reasons,
                        "model_year_unseen",
                        f"Training saw this model only between {lo:.0f} and {hi:.0f} years old.",
                        1.5,
                    )
            for c, label in (("age_years", "age"), ("odometer", "mileage"), ("miles_per_year", "miles per year")):
                v, r = row[c], self.ranges[c]
                if pd.isna(v):
                    continue
                if v < r["min"] or v > r["max"]:
                    flag(reasons, f"{c}_out_of_range", f"The {label} is outside anything in training.", "refuse")
                elif v < r["p001"] or v > r["p999"]:
                    flag(reasons, f"{c}_extreme", f"The {label} is more extreme than 99.9% of training cars.", 1.5)
            for c, counts in self.level_counts.items():
                v = row[c]
                if not pd.isna(v) and (v == RARE or counts.get(str(v), 0) < 20):
                    flag(reasons, f"rare_{c}", f"Very few training cars have {c.replace('_', ' ')} '{v}'.", 1.25)
            if distance[i] > self.thresholds["refuse"]:
                flag(
                    reasons,
                    "far_from_training",
                    "This combination of age, mileage and model is unlike any car in training.",
                    "refuse",
                )
            elif distance[i] > self.thresholds["widen"]:
                flag(reasons, "sparse_neighbourhood", "Few training cars combine this age, mileage and model.", 1.5)
            refused = any(r["effect"] == "refuse" for r in reasons)
            widen = float(min(np.prod([r["effect"] for r in reasons if r["effect"] != "refuse"] or [1.0]), MAX_WIDEN))
            out.append(
                {
                    "verdict": "refused" if refused else ("widened" if widen > 1 else "in_domain"),
                    "widen": 1.0 if refused else widen,
                    "reasons": reasons,
                    "distance": round(float(distance[i]), 4),
                    "distance_widen_threshold": round(self.thresholds["widen"], 4),
                }
            )
        return out
