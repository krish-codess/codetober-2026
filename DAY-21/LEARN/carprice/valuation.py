"""One valuation: request -> features -> applicability verdict -> estimate, interval and the drivers behind it.

Everything the API returns about a car is computed here, so it can be tested without HTTP. The SHAP values come from
the exact model that made the estimate, and they add up to it: base value x every driver's multiplier = the estimate.
"""

from __future__ import annotations

import dataclasses
import functools
import math
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from carprice.features import Reference, featurize
from carprice.model import waterfall


@functools.lru_cache(maxsize=4)
def _explainer(model_id: str, booster: Any) -> Any:
    import shap

    return shap.TreeExplainer(booster)


def explainer(artifact: dict[str, Any]) -> Any:
    return _explainer(artifact["model_id"], artifact["xgboost"])


def as_listing(request: dict[str, Any], posted_at: datetime) -> dict[str, Any]:
    """A valuation request is a listing that has not been posted yet: posted when the model's market data ends."""
    return {
        "posted_at": posted_at,
        "make": request["make"],
        "model": request["model"],
        "year": request["year"],
        "odometer": request.get("odometer"),
        "cylinders": request.get("cylinders"),
        "condition": request.get("condition"),
    }


def row(request: dict[str, Any], posted_at: datetime, ref: Reference) -> pd.DataFrame:
    listing = as_listing(request, posted_at)
    f = featurize(listing, ref)
    out = {
        **{
            k: request.get(k)
            for k in (
                "fuel",
                "title_status",
                "transmission",
                "drive",
                "size",
                "body_type",
                "paint_color",
                "state",
                "lat",
                "lon",
            )
        },
        **f,
        "make": request["make"],
        "odometer": request.get("odometer"),
    }
    df = pd.DataFrame([out])
    for c in (
        "lat",
        "lon",
        "odometer",
        "cylinders",
        "condition_rank",
        "spec_displacement_l",
        "spec_combined_mpg",
        "miles_per_year",
        "age_years",
    ):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


def _median_state(artifact: dict[str, Any], X: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """Every training listing has a state, so the model never learned what a missing one means: left missing, it
    takes an arbitrary branch (+85% on a 2015 Camry). Value the car in each known state instead and use the one in the
    middle, so the estimate and its drivers still come from one real input and still add up."""
    from carprice.model import RARE

    states = [s for s in artifact["categories"]["state"] if s != RARE]
    each = pd.concat([X] * len(states), ignore_index=True)
    each["state"] = pd.Categorical(states, categories=X["state"].cat.categories)
    preds = artifact["xgboost"].predict(each)
    middle = int(np.argsort(preds)[len(preds) // 2])
    return each.iloc[[middle]].reset_index(drop=True), states[middle]


def value(artifact: dict[str, Any], request: dict[str, Any], ref: Reference) -> dict[str, Any]:
    from carprice.model import frame

    posted_at = datetime.fromisoformat(artifact["data_end"])
    raw = row(request, posted_at, ref)
    X, _ = frame(raw, artifact["categories"])
    typical_state = None
    if pd.isna(X["state"].iloc[0]):
        X, typical_state = _median_state(artifact, X)
    verdict = artifact["domain"].assess(X)[0]
    parsed = {
        "model_base": raw["model_base"].iloc[0],
        "trim": raw["trim"].iloc[0],
        "spec_matched": bool(raw["spec_matched"].iloc[0]),
    }
    out: dict[str, Any] = {
        "market_as_of": posted_at.date().isoformat(),
        "parsed": parsed,
        "applicability": {
            "verdict": verdict["verdict"],
            "interval_widened_by": verdict["widen"],
            "reasons": [
                {
                    "code": r["code"],
                    "message": r["message"],
                    "effect": r["effect"] if r["effect"] == "refuse" else f"x{r['effect']:g}",
                }
                for r in verdict["reasons"]
            ],
        },
        "estimate": None,
        "drivers": [],
        "base_value": None,
        "baselines": None,
    }
    if verdict["verdict"] == "refused":
        return out

    pred_log = float(artifact["xgboost"].predict(X)[0])
    lo, hi = artifact["conformal"].interval(np.array([pred_log]), verdict["widen"])
    sv = explainer(artifact)(X)
    base_log = float(np.atleast_1d(sv.base_values)[0])
    contributions = np.asarray(sv.values[0], dtype=float)
    shown = X.iloc[0].copy()
    shown["odometer"] = raw["odometer"].iloc[0]  # the frame holds miles; show them as the seller typed them
    drivers = waterfall(base_log, contributions, shown)
    if typical_state:
        drivers = [
            dataclasses.replace(d, value=f"not given; valued as {typical_state.upper()}, the middle state for this car")
            if d.feature == "state"
            else d
            for d in drivers
        ]
    out["estimate"] = {
        "value": _round(math.exp(pred_log)),
        "low": _round(float(lo[0])),
        "high": _round(float(hi[0])),
        "level": artifact["conformal"].level,
    }
    out["base_value"] = _round(math.exp(base_log))
    out["drivers"] = [
        {
            "feature": d.feature,
            "value": d.value,
            "log_effect": round(d.log_effect, 5),
            "percent": round((math.exp(d.log_effect) - 1) * 100, 2),
            "dollars": round(d.dollars),
        }
        for d in drivers
        if abs(d.log_effect) >= 1e-4
    ]
    out["explanation_check"] = {
        "base_times_drivers": round(math.exp(base_log + contributions.sum()), 2),
        "estimate": round(math.exp(pred_log), 2),
    }
    out["baselines"] = {
        "linear": _round(math.exp(float(artifact["linear"].predict(X)[0]))),
        "heuristic": _round(math.exp(float(artifact["heuristic"].predict(X)[0]))),
    }
    return out


def _round(x: float) -> int:
    """Estimates are not precise to the dollar; showing $14,237 would suggest they are."""
    return int(round(x, -1 if x < 1000 else -2))
