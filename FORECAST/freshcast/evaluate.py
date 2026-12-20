"""Offline evaluation harness. Uses exactly the model, drift and refit-decision code the services run.

1. `m4_backtest`: the M4 hourly competition split (train -> 48 steps), every method against the
   seasonal-naive baseline, mean MASE with a bootstrap interval across series, interval coverage.
2. `simulate`: a synthetic fleet with injected regime changes streamed through the defective wire and the
   validator, under several refit policies. Scored against the clean ground truth, so a policy cannot look
   good by chasing a unit error.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from . import model as M
from .generator import M4, T0, Synthetic, Wire
from .validate import Obs, parse


def _boot(x: np.ndarray, n: int = 2000, seed: int = 0) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    means = x[rng.integers(0, len(x), (n, len(x)))].mean(1)
    return float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


def m4_backtest(root: Path, limit: int | None = None) -> dict[str, Any]:
    data = M4(root)
    keys = list(data.train)[:limit]
    h = 48
    methods: dict[str, list[float]] = {"naive": [], "snaive": [], "hw": [], "selected": []}
    cover = {80: [], 95: []}  # type: dict[int, list[float]]
    picked = 0
    started = time.perf_counter()
    for k in keys:
        y, test = data.train[k], data.test[k]
        scale = M.mase_scale(y)

        def mase(f: np.ndarray, test: np.ndarray = test, scale: float = scale) -> float:
            return float(np.mean(np.abs(test - f)) / scale)

        methods["naive"].append(mase(np.full(h, y[-1])))
        methods["snaive"].append(mase(M.seasonal_naive(y, h)))
        methods["hw"].append(mase(np.asarray(M.forecast(M.fit(y, 0).state, h)["mean"])))
        sel = M.select(y, 0)
        picked += sel.kind == "hw"
        f = M.forecast(sel.state, h)
        methods["selected"].append(mase(np.asarray(f["mean"])))
        for lvl in cover:
            cover[lvl].append(float(np.mean((np.asarray(f[f"lo{lvl}"]) <= test) & (test <= np.asarray(f[f"hi{lvl}"])))))
    base = np.asarray(methods["snaive"])
    out: dict[str, Any] = {
        "series": len(keys),
        "horizon": h,
        "seconds": round(time.perf_counter() - started, 1),
        "methods": {},
    }
    for name, vals in methods.items():
        v = np.asarray(vals)
        lo, hi = _boot(v)
        dlo, dhi = _boot(v - base)
        out["methods"][name] = {
            "mase_mean": round(float(v.mean()), 4), "mase_ci95": [round(lo, 4), round(hi, 4)],
            "mase_median": round(float(np.median(v)), 4),
            "vs_snaive_mean_diff": round(float((v - base).mean()), 4), "vs_snaive_diff_ci95": [round(dlo, 4), round(dhi, 4)],
            "wins_vs_snaive": round(float(np.mean(v < base)), 3),
        }  # fmt: skip
    out["selected_hw_share"] = round(picked / len(keys), 3)
    out["interval_coverage"] = {f"{lvl}%": round(float(np.mean(c)), 3) for lvl, c in cover.items()}
    return out


# --- policy simulation --------------------------------------------------------------------------------


@dataclass
class Series:
    state: M.HWState
    scale: float
    obs: dict[int, float] = field(default_factory=dict)  # delivered values, first write wins
    last_fit_t: int = T0
    due_t: int | None = None  # when a pending refit runs
    detected: list[int] = field(default_factory=list)
    fc24: dict[int, float] = field(default_factory=dict)  # step -> 24-step-ahead forecast issued at a day start


@dataclass(frozen=True)
class Policy:
    name: str
    trigger: str  # "never" | "schedule" | "drift"
    validate: bool = True
    delay: int = 0  # steps between detection and the refit running (queue latency or deliberate wait)
    every: int = 168
    cooldown: int = 24
    window: int = 336


POLICIES = (
    Policy("never refit", "never"),
    Policy("weekly refit, validated", "schedule"),
    Policy("drift-triggered, validated", "drift"),
    Policy("drift-triggered, validated, wait 12", "drift", delay=12),
    Policy("drift-triggered, always promote", "drift", validate=False),
)


def simulate(policy: Policy, n: int = 600, live: int = 24 * 8, seed: int = 4, defects: bool = True) -> dict[str, Any]:
    fleet = Synthetic(seed=seed, n=n)
    hist = np.stack([fleet.advance()[1] for _ in range(fleet.history)], axis=1)
    t0 = T0 - fleet.history + 1
    series: dict[str, Series] = {}
    for i, sid in enumerate(fleet.ids):
        st = M.select(hist[i], t0).state
        M.reset_monitor(st)
        ser = Series(st, M.mase_scale(hist[i]))
        ser.obs = {t0 + k: float(v) for k, v in enumerate(hist[i])}
        series[sid] = ser
    change = {r.series_id: r.t for r in fleet.regimes}
    wire = Wire(seed=seed)
    err1: dict[str, list[tuple[int, float]]] = {sid: [] for sid in series}
    err24: dict[str, list[tuple[int, float]]] = {sid: [] for sid in series}
    refits = promotions = 0
    started = time.perf_counter()

    def refit(ser: Series, t_now: int) -> None:
        nonlocal refits, promotions
        lo = t_now - policy.window - M.VALIDATE + 1
        y = np.array([ser.obs.get(t, np.nan) for t in range(lo, ser.state.last_t + 1)])
        ch = M.challenge(ser.state, y, lo)
        refits += 1
        ser.last_fit_t = t_now
        if ch.promote or (not policy.validate and ch.candidate.finite()):
            promotions += 1
            ser.state = ch.candidate
            M.reset_monitor(ser.state)
        else:
            ser.state.cusum_pos = ser.state.cusum_neg = 0.0

    for _ in range(live):
        t, ys = fleet.advance()
        truth = dict(zip(fleet.ids, ys.tolist(), strict=True))
        if defects:
            delivered = []
            for _, body in wire.messages(t, list(truth.items())):
                r = parse(body, 3600, 300)
                if isinstance(r, Obs) and r.series_id in series and r.t <= t + 2:
                    delivered.append(r)
        else:
            delivered = [Obs(sid, t, y) for sid, y in truth.items()]
        for o in delivered:
            ser = series[o.series_id]
            if o.t in ser.obs:
                continue
            ser.obs[o.t] = o.value
            res = M.update(ser.state, o.t, o.value)
            if res.pred is not None and o.t == t:
                err1[o.series_id].append((t, abs(truth[o.series_id] - res.pred) / ser.scale))
        for sid, ser in series.items():
            if t in ser.fc24:
                err24[sid].append((t, abs(truth[sid] - ser.fc24.pop(t)) / ser.scale))
            if t % 24 == 0:
                f = M.forecast(ser.state, 24 + t - ser.state.last_t)["mean"][-24:]
                ser.fc24 = {t + j + 1: v for j, v in enumerate(f)}
            if policy.trigger == "schedule" and t - ser.last_fit_t >= policy.every - int(sid[-5:]) % policy.every:
                refit(ser, t)
            elif policy.trigger == "drift":
                if ser.due_t is None and t - ser.last_fit_t >= policy.cooldown and M.drift(ser.state).degraded:
                    ser.detected.append(t)
                    ser.due_t = t + policy.delay
                if ser.due_t is not None and t >= ser.due_t:
                    ser.due_t = None
                    refit(ser, t)

    def mean_of(errs: dict[str, list[tuple[int, float]]], pick: Any) -> float:
        vals = [e for sid, xs in errs.items() for t, e in xs if pick(sid, t)]
        return round(float(np.mean(vals)), 4) if vals else float("nan")

    def after(sid: str, t: int) -> bool:
        return sid in change and t >= change[sid]

    def stable(sid: str, t: int) -> bool:
        return sid not in change

    delays = [next((d - change[s] for d in series[s].detected if d >= change[s]), None) for s in change]
    caught = [d for d in delays if d is not None]
    false_alarms = sum(1 for s, ser in series.items() for d in ser.detected if s not in change or d < change[s])
    return {
        "policy": policy.name,
        "series": n,
        "with_regime_change": len(change),
        "mase_1step": {"all": mean_of(err1, lambda s, t: True), "after_change": mean_of(err1, after), "no_change": mean_of(err1, stable)},
        "mase_24step": {"all": mean_of(err24, lambda s, t: True), "after_change": mean_of(err24, after), "no_change": mean_of(err24, stable)},
        "refits": refits,
        "promotions": promotions,
        "changes_detected": f"{len(caught)}/{len(change)}",
        "detection_delay_steps_median": float(np.median(caught)) if caught else None,
        "detection_delay_steps_p90": float(np.percentile(caught, 90)) if caught else None,
        "false_alarms_per_1000_series_days": round(1000 * false_alarms / (n * live / 24), 2),
        "seconds": round(time.perf_counter() - started, 1),
    }  # fmt: skip
