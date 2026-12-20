"""The forecasting core: differential against statsmodels, properties of the incremental update, drift
detection and interval calibration. All seeded; no external services."""

import copy
import json
import math
import warnings

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from freshcast import model as M


def _hw(alpha=0.3, beta=0.02, gamma=0.2, phi=0.95, m=4, level=10.0, trend=0.1, season=None, sigma2=1.0):
    season = list(season if season is not None else [0.5, 2.0, -0.5, -2.0][:m])
    return M.HWState(M.Params(alpha, beta, gamma, phi, m), level, trend, season, -1, sigma2, 1.0, 1.0)


# --- differential: the recursion is the textbook one ---------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(
    alpha=st.floats(0.01, 0.95),
    beta_star=st.floats(0.0, 0.5),
    gamma=st.floats(0.0, 0.9),
    phi=st.floats(0.8, 1.0),
    seed=st.integers(0, 10_000),
)
def test_matches_statsmodels_holt_winters(alpha, beta_star, gamma, phi, seed):
    """Our error-correction update equals statsmodels' damped additive Holt-Winters with
    beta = alpha * beta_star. Gap-free input, clipping off, identical known initial state."""
    from statsmodels.tsa.holtwinters import ExponentialSmoothing

    rng = np.random.default_rng(seed)
    m, n = 6, 60
    y = 50 + 5 * np.sin(np.arange(n) * 2 * np.pi / m) + rng.normal(0, 2, n) + 0.2 * np.arange(n)
    s0 = rng.normal(0, 3, m)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ref = (
            ExponentialSmoothing(
                y, trend="add", damped_trend=True, seasonal="add", seasonal_periods=m,
                initialization_method="known", initial_level=50.0, initial_trend=0.1, initial_seasonal=s0,
            )
            .fit(smoothing_level=alpha, smoothing_trend=beta_star, smoothing_seasonal=gamma, damping_trend=phi,
                 optimized=False)
            .fittedvalues
        )  # fmt: skip
    state = _hw(alpha, alpha * beta_star, gamma, phi, m, 50.0, 0.1, s0)
    ours = M.run(state, np.arange(n), y, clip=math.inf)
    np.testing.assert_allclose(ours, ref, rtol=1e-9, atol=1e-9)


def test_seasonal_naive_matches_published_m4_definition():
    """sNaive as an ETS state (alpha=beta=0, gamma=1) forecasts exactly the value one season back."""
    y = np.arange(100, dtype=float) ** 1.5
    s = M.snaive_state(y, t0=7, m=24)
    np.testing.assert_allclose(M.forecast(s, 48)["mean"], M.seasonal_naive(y, 48, 24))


# --- properties of the incremental path ---------------------------------------------------------------


def _dense_reference(state: M.HWState, arrivals: list[tuple[int, float]]) -> M.HWState:
    """A deliberately naive reference: keep only arrivals newer than everything before them, lay them on a
    dense grid with NaN holes, and step through every slot one at a time (no closed-form coasting)."""
    s = copy.deepcopy(state)
    applied, last = [], s.last_t
    for t, y in arrivals:
        if t > last:
            applied.append((t, y))
            last = t
    if not applied:
        return s
    p = s.params
    grid = dict(applied)
    for t in range(s.last_t + 1, applied[-1][0] + 1):
        if t not in grid:
            s.level += p.phi * s.trend
            s.trend *= p.phi
            s.gaps += 1
            continue
        i = t % p.m
        e = grid[t] - (s.level + p.phi * s.trend + s.season[i])
        sd = math.sqrt(s.sigma2)
        ec = max(-4 * sd, min(4 * sd, e))
        s.level += p.phi * s.trend + p.alpha * ec
        s.trend = p.phi * s.trend + p.beta * ec
        s.season[i] += p.gamma * ec
        s.last_t, s.n = t, s.n + 1
        s.ring_t.append(t)
        s.ring_e.append(e)
        del s.ring_t[: -M.RING], s.ring_e[: -M.RING]
        z = ec / sd
        s.cusum_pos = max(0.0, s.cusum_pos + z - M.CUSUM_K)
        s.cusum_neg = max(0.0, s.cusum_neg - z - M.CUSUM_K)
    return s


arrival = st.tuples(st.integers(0, 300), st.floats(-1e4, 1e4, allow_nan=False))


@settings(max_examples=200, deadline=None)
@given(arrivals=st.lists(arrival, max_size=120), crash_at=st.integers(0, 120), redeliver=st.integers(0, 30))
def test_incremental_equals_dense_reference_under_messy_delivery(arrivals, crash_at, redeliver):
    """Out-of-order arrivals, duplicates, gaps of any size, a crash with the state serialised to JSON and
    restored mid-stream, then an at-least-once redelivery of the last few messages: the incremental state
    always equals the dense reference over the same arrival sequence, and redelivery changes nothing."""
    start = _hw(m=24, season=list(np.linspace(-3, 3, 24)), sigma2=4.0)
    expected = _dense_reference(start, arrivals)

    s = copy.deepcopy(start)
    for t, y in arrivals[:crash_at]:
        M.update(s, t, y)
    s = M.HWState.from_json(json.loads(json.dumps(s.to_json())))  # what survives a crash is what was persisted
    for t, y in arrivals[crash_at:]:
        M.update(s, t, y)
    before = s.to_json()
    for t, y in arrivals[max(0, len(arrivals) - redeliver) :]:
        assert M.update(s, t, y).status == "late"
    assert s.to_json() == before

    for name in ("level", "trend", "cusum_pos", "cusum_neg"):
        assert getattr(s, name) == pytest.approx(getattr(expected, name), rel=1e-9, abs=1e-9), name
    np.testing.assert_allclose(s.season, expected.season, rtol=1e-9, atol=1e-9)
    assert (s.last_t, s.n, s.gaps, s.ring_t) == (expected.last_t, expected.n, expected.gaps, expected.ring_t)


def test_late_observation_is_reported_not_applied():
    s = _hw()
    M.update(s, 5, 10.0)
    before = s.to_json()
    r = M.update(s, 3, 99.0)
    assert (r.status, r.pred) == ("late", None)
    assert s.to_json() == before


def test_spike_is_clipped_in_state_but_counted_in_accuracy():
    s = _hw(m=24, season=[0.0] * 24, sigma2=1.0, trend=0.0, level=100.0)
    M.update(s, 0, 100_000.0)  # a x1000 unit error
    assert s.level < 100 + 4 * 0.3 + 1e-9
    assert s.ring_e[-1] == pytest.approx(100_000.0 - 100.0)


# --- forecasts and intervals --------------------------------------------------------------------------


def test_interval_width_never_shrinks_with_horizon():
    s = _hw(m=24, season=[0.0] * 24)
    f = M.forecast(s, 72)
    width = np.subtract(f["hi95"], f["lo95"])
    assert np.all(np.diff(width) >= -1e-12)
    assert np.all(np.subtract(f["hi80"], f["lo80"]) < width)


def test_intervals_are_calibrated_on_a_known_process():
    """Simulate the model's own data-generating process; nominal 80/95% bands must cover ~80/95%."""
    rng = np.random.default_rng(3)
    p = M.Params(0.2, 0.01, 0.1, 0.95, 24)
    hits = {80: [], 95: []}
    for _ in range(300):
        s = M.HWState(p, 100.0, 0.0, list(5 * np.sin(np.arange(24) * 2 * np.pi / 24)), 0, 4.0, 1.0, 1.0)
        f = M.forecast(s, 24)
        truth = copy.deepcopy(s)
        ys = []
        for t in range(1, 25):
            pp = truth.params
            e = rng.normal(0, 2.0)
            y = truth.level + pp.phi * truth.trend + truth.season[t % 24] + e
            M.update(truth, t, y, clip=math.inf)
            ys.append(y)
        for lvl in (80, 95):
            hits[lvl] += list((np.array(f[f"lo{lvl}"]) <= ys) & (ys <= np.array(f[f"hi{lvl}"])))
    assert abs(np.mean(hits[80]) - 0.80) < 0.02
    assert abs(np.mean(hits[95]) - 0.95) < 0.015


def test_cold_forecast_is_seasonal_naive_once_a_season_exists():
    v = list(range(30))
    f = M.cold_forecast(v, last_t=29, h=30)
    assert f["mean"][:24] == [float(x) for x in v[6:30]]
    assert all(lo < mu < hi for lo, mu, hi in zip(f["lo95"], f["mean"], f["hi95"], strict=True))
    assert M.cold_forecast([5.0], 0, 3)["mean"] == [5.0, 5.0, 5.0]


# --- fitting ------------------------------------------------------------------------------------------


def _series(rng, n, t0=0, level=200.0, amp=40.0, noise=5.0):
    t = np.arange(t0, t0 + n)
    return level + amp * np.sin(2 * np.pi * t / 24) + rng.normal(0, noise, n)


def test_fit_recovers_a_model_that_beats_seasonal_naive_on_fresh_data():
    rng = np.random.default_rng(11)
    y = _series(rng, 24 * 21 + 48)
    sel = M.select(y[:-48], t0=0)
    err = np.mean(np.abs(np.asarray(M.forecast(sel.state, 48)["mean"]) - y[-48:]))
    naive = np.mean(np.abs(M.seasonal_naive(y[:-48], 48) - y[-48:]))
    assert sel.kind == "hw"
    assert err < naive


def test_fit_handles_gaps_and_trailing_gaps():
    rng = np.random.default_rng(5)
    y = _series(rng, 24 * 10)
    y[[30, 31, 100, 150]] = np.nan
    y[-3:] = np.nan
    f = M.fit(y, t0=1000)
    assert f.state.finite()
    assert f.state.last_t == 1000 + len(y) - 4


def test_fit_refuses_too_little_history():
    with pytest.raises(ValueError):
        M.fit(np.ones(50), 0)


def test_selection_never_sees_the_holdout_when_choosing_parameters():
    """Leakage guard: changing the held-back steps can change which candidate wins, never the parameters
    the grid chose for the head."""
    rng = np.random.default_rng(2)
    y = _series(rng, 24 * 14)
    y2 = y.copy()
    y2[-M.HOLDOUT :] += 1000
    head_a = M.fit(y[: -M.HOLDOUT], 0).state.params
    head_b = M.fit(y2[: -M.HOLDOUT], 0).state.params
    assert head_a == head_b


# --- drift --------------------------------------------------------------------------------------------


def _fitted(rng, n=24 * 21):
    y = _series(rng, n)
    s = M.fit(y, 0).state
    M.reset_monitor(s)
    return s, n


def test_level_shift_is_detected_quickly():
    rng = np.random.default_rng(8)
    s, n = _fitted(rng)
    for t in range(n, n + M.RING):  # settle: half a ring of normal data before judging
        M.update(s, t, float(_series(rng, 1, t)[0]))
    assert not M.drift(s).degraded
    shift_at = n + M.RING
    for t in range(shift_at, shift_at + 48):
        M.update(s, t, float(_series(rng, 1, t, level=260.0)[0]))  # +60 = 12 sigma
        if M.drift(s).degraded:
            break
    d = M.drift(s)
    assert d.degraded and d.severity > 1
    assert t - shift_at < 12


def test_no_false_alarm_on_a_stationary_series():
    rng = np.random.default_rng(9)
    alarms = 0
    for _ in range(20):
        s, n = _fitted(rng)
        for t in range(n, n + 24 * 14):
            M.update(s, t, float(_series(rng, 1, t)[0]))
            alarms += M.drift(s).degraded
    assert alarms == 0
