"""The learners, the frame they read, and the explanation every prediction carries.

Three learners, all predicting log price (errors in a $3,000 car and a $60,000 car are both about proportions):
  heuristic   median price of the same model and year in training, backing off to model, then make, then everything
  linear      ridge regression on one-hot categories, splines of age and mileage, and per-make depreciation slopes;
              its strength, interactions and spline knots are tuned on the validation split
  xgboost     gradient boosted trees with native categorical splits, early-stopped on the validation split
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
import scipy.sparse as sp
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline, make_pipeline
from sklearn.preprocessing import FunctionTransformer, OneHotEncoder, SplineTransformer, StandardScaler

NUMERIC = [
    "age_years", "odometer", "miles_per_year", "condition_rank", "cylinders", "lat", "lon", "spec_displacement_l",
    "spec_combined_mpg",
]  # fmt: skip
CATEGORICAL = [
    "make", "model", "trim", "fuel", "title_status", "transmission", "drive", "size", "body_type", "paint_color",
    "state", "spec_class", "powertrain",
]  # fmt: skip
FEATURES = NUMERIC + CATEGORICAL
RARE = "__rare__"
MIN_CATEGORY_COUNT = 5  # categories seen fewer times in training share one level


def frame(
    df: pd.DataFrame, categories: dict[str, list[str]] | None = None
) -> tuple[pd.DataFrame, dict[str, list[str]]]:
    """Listings (+ features) -> the model's input frame. Category levels are fixed by the training split: a level
    first seen later becomes missing, exactly what happens to a never-seen model at prediction time."""
    X = pd.DataFrame(index=df.index)
    for c in NUMERIC:
        X[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
    model = df["make"].astype(str) + " " + df["model_base"].astype(str)
    raw = {c: (model if c == "model" else df[c]).astype("object") for c in CATEGORICAL}
    if categories is None:
        categories = {}
        for c, s in raw.items():
            counts = s.value_counts()
            categories[c] = sorted(counts[counts >= MIN_CATEGORY_COUNT].index.astype(str)) + [RARE]
    for c, s in raw.items():
        known = set(categories[c])
        values = s.where(s.isna(), s.astype(str))
        values = values.where(values.isna() | values.isin(known), RARE)
        X[c] = pd.Categorical(values, categories=categories[c])
    return X, categories


# ---------------------------------------------------------------- heuristic baseline


@dataclass
class Heuristic:
    """Median log price by (model, year) -> model -> make -> global, each level used only with >= 5 examples."""

    tables: list[tuple[list[str], dict[tuple[Any, ...], float]]] = field(default_factory=list)
    overall: float = 0.0

    def fit(self, X: pd.DataFrame, y: np.ndarray) -> Heuristic:
        df = X[["make", "model", "age_years"]].astype({"make": "object", "model": "object"}).copy()
        df["age"] = np.floor(df["age_years"]).clip(-1, 40)
        df["y"] = y
        self.tables = []
        for keys in (["model", "age"], ["model"], ["make"]):
            g = df.dropna(subset=keys).groupby(keys)["y"].agg(["median", "size"])
            g = g[g["size"] >= 5]
            self.tables.append(
                (keys, {(k if isinstance(k, tuple) else (k,)): float(v) for k, v in g["median"].items()})
            )
        self.overall = float(np.median(y))
        return self

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        df = X[["make", "model", "age_years"]].astype({"make": "object", "model": "object"}).copy()
        df["age"] = np.floor(df["age_years"]).clip(-1, 40)
        out = np.full(len(df), np.nan)
        for keys, table in self.tables:
            vals = np.array([table.get(tuple(r), np.nan) for r in df[keys].itertuples(index=False, name=None)])
            out = np.where(np.isnan(out), vals, out)
        return np.where(np.isnan(out), self.overall, out)


# ---------------------------------------------------------------- linear baseline


class MakeSlopes(BaseEstimator, TransformerMixin):  # type: ignore[misc]
    """One depreciation slope and one mileage slope per make: a Porsche and a Nissan do not lose value alike."""

    def fit(self, X: pd.DataFrame, y: Any = None) -> MakeSlopes:
        self.makes_ = pd.Index(sorted(X["make"].dropna().unique()))
        return self

    def transform(self, X: pd.DataFrame) -> sp.csr_matrix:
        codes = self.makes_.get_indexer(X["make"])
        n, k = len(X), len(self.makes_)
        ok = codes >= 0
        rows = np.arange(n)[ok]
        age = np.nan_to_num(X["age_years"].to_numpy(float), nan=8.0)[ok] / 10
        miles = np.nan_to_num(X["odometer"].to_numpy(float), nan=11.4)[ok] / 12  # already log1p
        return sp.hstack(
            [
                sp.csr_matrix((age, (rows, codes[ok])), shape=(n, k)),
                sp.csr_matrix((miles, (rows, codes[ok])), shape=(n, k)),
            ]
        ).tocsr()


def _prepare(X: pd.DataFrame) -> pd.DataFrame:
    """log mileage; categories as plain strings with 'missing' as its own level, which is what OneHotEncoder wants."""
    out = X.copy()
    out["odometer"] = np.log1p(out["odometer"])
    for c in CATEGORICAL:
        out[c] = out[c].astype("object").where(out[c].notna(), "__missing__")
    return out


def linear(alpha: float, knots: int, slopes: bool) -> Pipeline:
    """Ridge on log price. Missing numerics are imputed with a missing-indicator, so 'unknown mileage' is a signal."""
    smooth = make_pipeline(
        SimpleImputer(strategy="median", add_indicator=True),
        SplineTransformer(n_knots=knots, degree=3, extrapolation="linear"),
    )
    plain = make_pipeline(SimpleImputer(strategy="median", add_indicator=True), StandardScaler())
    parts: list[tuple[str, Any, Any]] = [
        ("splines", smooth, ["age_years", "odometer", "miles_per_year"]),
        ("numeric", plain, ["condition_rank", "cylinders", "lat", "lon", "spec_displacement_l", "spec_combined_mpg"]),
        ("onehot", OneHotEncoder(handle_unknown="ignore", min_frequency=MIN_CATEGORY_COUNT), CATEGORICAL),
    ]
    if slopes:
        parts.append(("make_slopes", MakeSlopes(), ["make", "age_years", "odometer"]))
    return Pipeline(
        [
            ("prepare", FunctionTransformer(_prepare)),
            ("columns", ColumnTransformer(parts, sparse_threshold=1.0)),
            ("ridge", Ridge(alpha=alpha, solver="sparse_cg", max_iter=3000, tol=1e-5)),
        ]
    )


# ---------------------------------------------------------------- explanation


@dataclass(frozen=True)
class Driver:
    feature: str
    value: str
    log_effect: float  # SHAP value, in log price
    dollars: float  # this feature's step in the waterfall, in dollars


def readable(feature: str, value: Any) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "not given"
    if feature == "age_years":
        return f"{value:.1f} years"
    if feature in ("odometer",):
        return f"{value:,.0f} miles"
    if feature == "miles_per_year":
        return f"{value:,.0f} miles/year"
    if feature == "condition_rank":
        return ["salvage", "fair", "good", "excellent", "like new", "new"][int(value)]
    if isinstance(value, float):
        return f"{value:g}"
    return "a rare value" if value == RARE else str(value)


def waterfall(base_log: float, contributions: np.ndarray, row: pd.Series) -> list[Driver]:
    """SHAP values are additive in log price: base + sum = prediction. In dollars they are multiplicative, so a dollar
    amount depends on the order the effects are applied in. Largest first: the biggest effects get the cleanest
    dollar figures, and the steps still add up exactly to the estimate."""
    order = np.argsort(-np.abs(contributions))
    out, level = [], base_log
    for i in order:
        feature = FEATURES[i]
        step = math.exp(level + contributions[i]) - math.exp(level)
        level += contributions[i]
        out.append(Driver(feature, readable(feature, row[feature]), float(contributions[i]), float(step)))
    return out
