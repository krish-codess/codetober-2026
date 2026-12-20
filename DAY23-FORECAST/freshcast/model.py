"""Forecasting core: additive Holt-Winters (ETS(A,Ad,A)) with state that updates in O(1) per observation.

Time is an integer step index t = epoch_seconds // step_s. The seasonal vector is anchored to phase
t % m rather than rotated, so a gap of k missing steps needs no bookkeeping beyond "coasting" the level
and trend forward k steps, which has a closed form.

Error-correction form, with e = y - (l + phi*b + s[t % m]):
    l <- l + phi*b + alpha*e
    b <- phi*b + beta*e
    s[t % m] <- s[t % m] + gamma*e

Online updates clip e at `clip` sigmas before it touches the state, so a single unit-error spike (x1000)
cannot wreck the level. Accuracy is always computed on the unclipped error.

Everything here is pure (numpy + floats), shared verbatim by the ingest worker, the refit worker, the
API and the offline evaluation, so the numbers the evaluation reports are the numbers the system serves.
"""

from __future__ import annotations

import hashlib
import json
import math
import warnings
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

# Prediction-interval z scores. 80% and 95% are what callers ask for; anything else is not offered.
Z = {80: 1.2815515655446004, 95: 1.959963984540054}
SCALE_LAG = 24  # MASE denominator: in-sample mean |y_t - y_{t-24}|, as the M4 competition scores hourly data
RING = 168  # recent one-step errors kept per series: one week, so a weekend never looks like drift

# Smoothing grid. Small enough to search exhaustively (vectorised across the grid and across series),
# wide enough that the evaluation could not find a better point on the held-out M4 set (docs/evaluation.md).
ALPHAS = (0.02, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7, 0.9)
BETAS = (0.0, 0.005, 0.02)
GAMMAS = (0.01, 0.05, 0.1, 0.2, 0.35, 0.5, 0.7)
PHIS = (0.9, 0.98)


@dataclass(frozen=True)
class Params:
    alpha: float
    beta: float
    gamma: float
    phi: float
    m: int


@dataclass
class HWState:
    """Everything needed to forecast and to absorb the next observation. Serialised as JSON."""

    params: Params
    level: float
    trend: float
    season: list[float]
    last_t: int  # step index of the last applied observation
    sigma2: float  # one-step error variance at fit time (drives clipping and the interval floor)
    scale: float  # MASE denominator from the training window
    mase_ref: float  # one-step MASE the model achieved when it was fitted: the bar drift is measured against
    n: int = 0  # observations applied since fit
    ring_t: list[int] = field(default_factory=list)  # step index of each recent error
    ring_e: list[float] = field(default_factory=list)  # recent unclipped one-step errors
    cusum_pos: float = 0.0
    cusum_neg: float = 0.0
    gaps: int = 0  # missing steps coasted over since fit
    outlier_side: int = 0  # sign of the previous error if it was beyond the clip, else 0

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> HWState:
        return cls(**{**d, "params": Params(**d["params"])})

    def finite(self) -> bool:
        return all(math.isfinite(v) for v in (self.level, self.trend, self.sigma2, *self.season))


def _damp_sum(phi: float, k: int) -> float:
    """phi + phi^2 + ... + phi^k."""
    if k <= 0:
        return 0.0
    return k if phi == 1.0 else phi * (1 - phi**k) / (1 - phi)


@dataclass(frozen=True)
class Applied:
    t: int
    y: float
    pred: float | None  # one-step forecast made before this observation was absorbed (None if not applied)
    status: str  # "applied" | "late"


def update(s: HWState, t: int, y: float, clip: float = 4.0) -> Applied:
    """Absorb one observation at step t, mutating s. Observations at or before last_t are late and are
    not applied: the state is a function of the ordered observations it has seen, never of arrival order."""
    if t <= s.last_t:
        return Applied(t, y, None, "late")
    p = s.params
    k = t - s.last_t - 1
    if k:  # coast across the gap in closed form; the season is untouched by missing steps
        s.level += _damp_sum(p.phi, k) * s.trend
        s.trend *= p.phi**k
        s.gaps += k
    i = t % p.m
    pred = s.level + p.phi * s.trend + s.season[i]
    e = y - pred
    sd = math.sqrt(s.sigma2)
    # Clip an isolated outlier; a second consecutive miss beyond the clip on the same side is not a glitch but
    # a shift, and is applied in full so the state does not crawl toward the new level. Unit errors arrive
    # one at a time; shifts do not.
    beyond = sd > 0 and abs(e) > clip * sd
    side = (e > 0) - (e < 0)
    ec = e if not beyond or s.outlier_side == side else max(-clip * sd, min(clip * sd, e))
    s.outlier_side = side if beyond else 0
    s.level += p.phi * s.trend + p.alpha * ec
    s.trend = p.phi * s.trend + p.beta * ec
    s.season[i] += p.gamma * ec
    s.last_t = t
    s.n += 1
    s.ring_t.append(t)
    s.ring_e.append(e)
    if len(s.ring_e) > RING:
        del s.ring_t[0], s.ring_e[0]
    z = ec / sd if sd > 0 else 0.0  # clipped: one x1000 unit error moves CUSUM by at most clip - k
    s.cusum_pos = max(0.0, s.cusum_pos + z - CUSUM_K)
    s.cusum_neg = max(0.0, s.cusum_neg - z - CUSUM_K)
    return Applied(t, y, pred, "applied")


def interval_var(p: Params, sigma2: float, h: int) -> np.ndarray:
    """Variance of the 1..h step forecast errors for ETS(A,Ad,A) (Hyndman et al. 2008, class 1):
    sigma^2 * (1 + sum_{j<h} c_j^2), c_j = alpha + beta*(phi + ... + phi^j) + gamma*[j % m == 0]."""
    j = np.arange(1, h)
    damp = j.astype(float) if p.phi == 1.0 else p.phi * (1 - p.phi**j) / (1 - p.phi)
    c = p.alpha + p.beta * damp + p.gamma * (j % p.m == 0)
    return sigma2 * (1 + np.concatenate([[0.0], np.cumsum(c**2)]))


def effective_sigma2(s: HWState) -> float:
    """Interval width follows the larger of the fit-time variance and what the model is doing right now,
    so a degrading model widens its bands instead of claiming confidence it no longer has."""
    if len(s.ring_e) >= RING // 2:
        return max(s.sigma2, float(np.mean(np.square(s.ring_e))))
    return s.sigma2


def forecast(s: HWState, h: int) -> dict[str, list[float]]:
    p = s.params
    j = np.arange(1, h + 1)
    damp = j.astype(float) if p.phi == 1.0 else p.phi * (1 - p.phi**j) / (1 - p.phi)
    season = np.asarray(s.season)[(s.last_t + j) % p.m]
    mean = s.level + damp * s.trend + season
    sd = np.sqrt(interval_var(p, effective_sigma2(s), h))
    out = {"mean": mean.tolist()}
    for level, z in Z.items():
        out[f"lo{level}"] = (mean - z * sd).tolist()
        out[f"hi{level}"] = (mean + z * sd).tolist()
    return out


# --- accuracy and drift -------------------------------------------------------------------------------

CUSUM_K = 1.0  # allowance, in sigmas: chosen in docs/evaluation.md (0.5 alarmed on 17% of stable series a week)
CLIP = 4.0  # sigmas: beyond this an error is treated as an outlier in state, CUSUM and rolling accuracy


def capped_abs(errors: list[float] | np.ndarray, sigma2: float, clip: float = CLIP) -> np.ndarray:
    """|e| capped at clip sigmas: a glitch counts as a bad miss, not as a thousand of them."""
    a = np.abs(np.asarray(errors, dtype=float))
    return np.minimum(a, clip * math.sqrt(sigma2)) if sigma2 > 0 else a  # type: ignore[no-any-return]


def rolling_mase(s: HWState) -> float | None:
    if not s.ring_e or s.scale <= 0:
        return None
    return float(np.mean(capped_abs(s.ring_e, s.sigma2))) / s.scale


@dataclass(frozen=True)
class Drift:
    degraded: bool
    severity: float  # >1 means worse than at fit time; drives refit queue priority
    reason: str


def drift(s: HWState, ratio: float = 1.5, cusum_h: float = 12.0) -> Drift:
    """Two complementary detectors. CUSUM on standardised one-step errors catches a level shift within a
    few steps and may judge after one day of post-fit data; the rolling MASE ratio catches slow decay that
    CUSUM's allowance absorbs, and waits for half a week so one bad weekend is not called drift."""
    mase = rolling_mase(s)
    sev = mase / s.mase_ref if mase is not None and s.mase_ref > 0 else 1.0
    if s.n >= 24 and max(s.cusum_pos, s.cusum_neg) > cusum_h:
        return Drift(True, max(sev, max(s.cusum_pos, s.cusum_neg) / cusum_h), "cusum")
    if len(s.ring_e) >= RING // 2 and sev > ratio:
        return Drift(True, sev, "accuracy")
    return Drift(False, sev, "")


# --- fitting ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fit:
    state: HWState
    sse: float
    n_scored: int


def _grid() -> np.ndarray:
    return np.array([(a, b, g, f) for a in ALPHAS for b in BETAS for g in GAMMAS for f in PHIS])


def despike(y: np.ndarray, k: float = 10.0, w: int = 3) -> np.ndarray:
    """Hampel filter: points further than k robust sigmas from the median of their +-w neighbours become
    missing before a fit. Catches x1000 unit errors; a real daily peak is nowhere near 10 MADs out."""
    if len(y) <= 2 * w:
        return y
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN windows are fine: they stay NaN
        med = np.nanmedian(np.lib.stride_tricks.sliding_window_view(np.pad(y, w, mode="edge"), 2 * w + 1), axis=1)
        r = y - med
        mad = 1.4826 * np.nanmedian(np.abs(r - np.nanmedian(r)))
    if not mad > 0:
        return y
    out = y.copy()
    out[np.abs(r) > k * mad] = np.nan
    return out


def mase_scale(y: np.ndarray) -> float:
    d = np.abs(y[SCALE_LAG:] - y[:-SCALE_LAG])
    d = d[np.isfinite(d)]
    return float(d.mean()) if d.size and d.mean() > 0 else float(np.nanmean(np.abs(y)) or 1.0)


def fit(y: np.ndarray, t0: int, m: int = 24) -> Fit:
    """Fit one series by exhaustive search over the smoothing grid.

    y holds consecutive steps t0, t0+1, ...; NaN marks a missing step. The first season initialises the
    state, the second is burn-in, and the parameters minimise one-step SSE over the rest. Needs at least
    3*m steps. Vectorised across the grid: one pass over time, every candidate in lock-step."""
    observed = np.flatnonzero(np.isfinite(y))
    y = y[: observed[-1] + 1] if observed.size else y  # trailing gaps: the state ends at the last real value
    n = len(y)
    if n < 3 * m:
        raise ValueError(f"need at least {3 * m} steps to fit m={m}, got {n}")
    grid = _grid()
    g = len(grid)
    a, b, gm, f = (grid[:, i] for i in range(4))
    first = y[:m]
    level0 = float(np.nanmean(first))
    second = np.nanmean(y[m : 2 * m])
    trend0 = float((second - level0) / m) if np.isfinite(second) else 0.0
    season0 = np.where(np.isfinite(first), first - level0, 0.0)
    lvl = np.full(g, level0)
    tr = np.full(g, trend0)
    # Season indexed by phase (t % m): place the first-season deviations at their phases.
    phases = (t0 + np.arange(m)) % m
    sea = np.zeros((g, m))
    sea[:, phases] = season0
    sse = np.zeros(g)
    sae = np.zeros(g)
    scored = 0
    for k in range(m, n):
        ph = (t0 + k) % m
        pred = lvl + f * tr + sea[:, ph]
        yk = y[k]
        if np.isfinite(yk):
            e = yk - pred
            if k >= 2 * m:
                sse += e * e
                sae += np.abs(e)
                scored += 1
            lvl = lvl + f * tr + a * e
            tr = f * tr + b * e
            sea[:, ph] += gm * e
        else:
            lvl = lvl + f * tr
            tr = f * tr
    best = int(np.nanargmin(np.where(np.isfinite(sse), sse, np.inf)))
    params = Params(float(a[best]), float(b[best]), float(gm[best]), float(f[best]), m)
    sigma2 = float(sse[best] / max(scored, 1))
    finite = y[np.isfinite(y)]
    scale = mase_scale(y)
    state = HWState(
        params=params,
        level=float(lvl[best]),
        trend=float(tr[best]),
        season=sea[best].tolist(),
        last_t=t0 + n - 1,
        sigma2=sigma2 if sigma2 > 0 else float(np.var(finite) or 1.0),
        scale=scale,
        mase_ref=float(sae[best] / max(scored, 1)) / scale,
    )
    return Fit(state, float(sse[best]), scored)


HOLDOUT = 48  # steps held back to choose between the fitted model and the seasonal-naive baseline
MIN_FIT = 3 * 24 + HOLDOUT  # below this a series stays on the cold-start path


def snaive_state(y: np.ndarray, t0: int, m: int = 24) -> HWState:
    """Seasonal naive expressed as an ETS state: alpha=beta=0, gamma=1 makes each phase's seasonal term the
    last value seen at that phase, so forecasts, updates and intervals all go through the same code."""
    observed = np.flatnonzero(np.isfinite(y))
    y = y[: observed[-1] + 1]
    season = [0.0] * m
    for k, v in enumerate(y):
        if np.isfinite(v):
            season[(t0 + k) % m] = float(v)
    d = y[m:] - y[:-m]
    d = d[np.isfinite(d)]
    scale = mase_scale(y)
    sigma2 = float(np.mean(d * d)) if d.size else float(np.nanvar(y) or 1.0)
    return HWState(Params(0.0, 0.0, 1.0, 1.0, m), 0.0, 0.0, season, t0 + len(y) - 1, sigma2 or 1.0, scale,
                   float(np.mean(np.abs(d))) / scale if d.size else 1.0)  # fmt: skip


@dataclass(frozen=True)
class Selection:
    state: HWState
    kind: str  # "hw" | "snaive"
    holdout_mase: dict[str, float]  # what each candidate scored on the held-back steps


def select(y: np.ndarray, t0: int, m: int = 24, holdout: int = HOLDOUT) -> Selection:
    """Fit the grid on all but the last `holdout` steps, score it and the seasonal-naive baseline on those
    steps at horizons 1..holdout, keep the winner, and refit the winner on everything. The holdout never
    informs the parameters it judges."""
    y = despike(y)
    observed = np.flatnonzero(np.isfinite(y))
    y = y[: observed[-1] + 1]
    scale = mase_scale(y[:-holdout])
    head, tail = y[:-holdout], y[-holdout:]
    ok = np.isfinite(tail)
    scores: dict[str, float] = {}
    hw = fit(head, t0, m).state
    scores["hw"] = float(np.mean(np.abs(tail - np.asarray(forecast(hw, holdout)["mean"]))[ok])) / scale
    sn = snaive_state(head, t0, m)
    scores["snaive"] = float(np.mean(np.abs(tail - np.asarray(forecast(sn, holdout)["mean"]))[ok])) / scale
    kind = "hw" if scores["hw"] < scores["snaive"] else "snaive"
    state = fit(y, t0, m).state if kind == "hw" else snaive_state(y, t0, m)
    return Selection(state, kind, scores)


def run(s: HWState, ts: np.ndarray, ys: np.ndarray, clip: float = 4.0) -> np.ndarray:
    """Apply observations in order with online semantics; returns the one-step forecasts (NaN if late)."""
    out = np.full(len(ys), np.nan)
    for i, (t, y) in enumerate(zip(ts, ys, strict=True)):
        r = update(s, int(t), float(y), clip)
        if r.pred is not None:
            out[i] = r.pred
    return out


def reset_monitor(s: HWState) -> None:
    """Start a fresh accuracy record: used after a fit, so drift is judged only on post-fit data."""
    s.n = 0
    s.ring_t.clear()
    s.ring_e.clear()
    s.cusum_pos = s.cusum_neg = 0.0
    s.gaps = 0


# --- cold start ---------------------------------------------------------------------------------------


def cold_forecast(values: list[float], last_t: int, h: int, m: int = 24) -> dict[str, list[float]]:
    """A series with too little history to fit: seasonal naive once a full season exists, else the last
    value. Bands come from the spread of the differences seen so far and are deliberately wide."""
    v = np.asarray(values, dtype=float)
    j = np.arange(1, h + 1)
    if len(v) >= m:
        mean = v[len(v) - m + ((j - 1) % m)]
        d = v[m:] - v[:-m] if len(v) > m else np.diff(v)
    else:
        mean = np.full(h, v[-1])
        d = np.diff(v)
    sd = float(np.std(d)) if len(d) >= 2 else float(abs(v[-1]) * 0.25 or 1.0)
    sd = max(sd, abs(float(np.mean(np.abs(v)))) * 0.05, 1e-9)
    width = sd * np.sqrt(np.ceil(j / m) if len(v) >= m else j)
    out = {"mean": mean.tolist()}
    for level, z in Z.items():
        out[f"lo{level}"] = (mean - z * width).tolist()
        out[f"hi{level}"] = (mean + z * width).tolist()
    return out


def seasonal_naive(values: np.ndarray, h: int, m: int = 24) -> np.ndarray:
    """The baseline every model is reported against."""
    return np.asarray(values[len(values) - m + ((np.arange(h)) % m)], dtype=float)


def artifact_id(payload: dict[str, Any]) -> str:
    """Content address of a model artifact: identical inputs, code and parameters give the same id."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# --- refit: challenger against incumbent --------------------------------------------------------------

VALIDATE = 24  # most recent steps on which a candidate must beat the incumbent


@dataclass(frozen=True)
class Challenge:
    candidate: HWState  # already advanced through the validation steps, ready to take over
    kind: str
    holdout: dict[str, float]  # candidate-selection scores (hw vs snaive) from inside the training window
    incumbent_mase: float | None  # one-step MASE the incumbent actually achieved on the validation steps
    candidate_mase: float | None  # same steps, candidate trained only on data before them
    overlap: int  # validation steps both were scored on
    promote: bool
    why: str


def challenge(
    incumbent: HWState | None, y: np.ndarray, t0: int, margin: float = 0.05, validate: int = VALIDATE, clip: float = 4.0
) -> Challenge:
    """Train a candidate on y[:-validate] (dense, NaN for missing steps, first step t0), run it online
    through the last `validate` steps, and compare its one-step errors there with the errors the incumbent
    actually made on the same steps (from its error ring). Promote only on a clear win.

    No incumbent (cold start) or a non-finite one (failed) means there is nothing to protect: the
    candidate is promoted if it is itself sane."""
    observed = np.flatnonzero(np.isfinite(y))
    y = y[: observed[-1] + 1]
    head, tail = y[:-validate], y[-validate:]
    if np.isfinite(head).sum() >= MIN_FIT:
        sel = select(head, t0)
        cand, kind, holdout = sel.state, sel.kind, sel.holdout_mase
    else:
        cand, kind, holdout = snaive_state(despike(head), t0), "snaive", {}
    reset_monitor(cand)
    steps = t0 + len(head) + np.arange(len(tail))
    ok = np.isfinite(tail)
    preds = run(cand, steps[ok], tail[ok], clip)
    cand_err = dict(zip(steps[ok].tolist(), (tail[ok] - preds).tolist(), strict=True))
    if not cand.finite():
        return Challenge(cand, kind, holdout, None, None, 0, False, "candidate_not_finite")
    if incumbent is None or not incumbent.finite():
        return Challenge(cand, kind, holdout, None, None, 0, True, "no_incumbent")
    inc_err = {t: e for t, e in zip(incumbent.ring_t, incumbent.ring_e, strict=True) if t in cand_err}
    if len(inc_err) < validate // 2:
        return Challenge(cand, kind, holdout, None, None, len(inc_err), False, "insufficient_overlap")
    # Both scored on the same steps, the same scale and the same outlier cap, so a glitch in the validation
    # window cannot decide the contest.
    scale, cap = incumbent.scale, incumbent.sigma2
    inc = float(np.mean(capped_abs(list(inc_err.values()), cap, clip))) / scale
    can = float(np.mean(capped_abs([cand_err[t] for t in inc_err], cap, clip))) / scale
    promote = can <= inc * (1 - margin)
    return Challenge(cand, kind, holdout, inc, can, len(inc_err), promote, "better" if promote else "not_better")
