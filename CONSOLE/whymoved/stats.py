"""The statistics, as pure functions over plain numbers: no database, no I/O, so every rule is unit-testable.

Change detection, for one metric and one period t:

  expected(t) = median of the value at t-7d, t-14d, ... t-56d   (same weekday for daily metrics, previous weeks for
                                                                  weekly ones; the median ignores one-off spikes)
  r(t)        = ln(actual / expected)                             (relative change, symmetric up and down)
  drift(t)    = median of r over the 26 tested periods before t   (a trend makes the baseline lag steadily)
  sigma(t)    = 1.4826 * MAD of those same residuals              (robust: past anomalies do not inflate it)
  z(t)        = (r(t) - drift(t)) / sigma(t);  p = two-sided normal tail

Then Benjamini-Hochberg across every test in the run controls the share of false alarms among everything flagged,
and a movement smaller than the metric's `min_effect` is never reported however significant it is.

Attribution splits a change along one dimension at a time: each segment's delta is its actual minus its own
expected (same baseline rule, scaled by the total's drift factor so the season is not mistaken for the news), so the deltas sum exactly to the dimension's total delta and a share says what
fraction of the move one segment carries. Shares can exceed 100% or be negative when segments move in opposite
directions; that is the truth, and the narrative says so.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

LAGS = 8  # baseline periods
MIN_LAGS = 6  # fewer present than this and the period is not tested
SCALE_WINDOW = 26  # residuals used to estimate noise
MIN_SCALE = 20
SIGMA_FLOOR = 0.002  # a series that never moves would otherwise make any wobble infinitely significant
STEP = timedelta(days=7)
NORMAL = statistics.NormalDist()


def baseline(values: Mapping[date, float], period: date) -> float | None:
    past = [values[p] for k in range(1, LAGS + 1) if (p := period - k * STEP) in values]
    if len(past) < MIN_LAGS:
        return None
    return statistics.median(past)


def robust_sigma(residuals: Sequence[float]) -> float:
    med = statistics.median(residuals)
    mad = statistics.median(abs(r - med) for r in residuals)
    return max(1.4826 * mad, SIGMA_FLOOR)


def p_two_sided(z: float) -> float:
    return min(1.0, 2.0 * (1.0 - NORMAL.cdf(abs(z))))


def benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    """Adjusted p-values (step-up, monotone). Flagging adjusted p < q keeps the expected false-discovery share <= q."""
    n = len(p_values)
    order = sorted(range(n), key=lambda i: p_values[i])
    adjusted = [1.0] * n
    running = 1.0
    for rank in range(n, 0, -1):
        i = order[rank - 1]
        running = min(running, p_values[i] * n / rank)
        adjusted[i] = max(min(running, 1.0), p_values[i])
    return adjusted


@dataclass(frozen=True)
class Test:
    period: date
    actual: float
    expected: float  # the baseline adjusted for recent drift: what the period would have been without news
    z: float
    p_value: float
    baseline: float  # the plain median of the lagged periods

    @property
    def relative(self) -> float:
        return self.actual / self.expected - 1.0


def test_series(values: Mapping[date, float], testable: set[date]) -> list[Test]:
    """Test every testable period that has a baseline and enough residual history before it.

    Only testable periods (complete data) contribute residuals, so a partial day never sets the noise level.
    """
    residuals: list[tuple[date, float]] = []
    tests: list[Test] = []
    for period in sorted(values):
        if period not in testable:
            continue
        expected = baseline(values, period)
        actual = values[period]
        if expected is None or expected <= 0:
            continue
        r = math.log(max(actual, 0.5) / expected)  # an actual of 0 is a real (huge) drop, not a domain error
        history = [x for _, x in residuals[-SCALE_WINDOW:]]
        if len(history) >= MIN_SCALE:
            # Centre on the recent median residual: a trend makes the trailing baseline lag by a steady amount, and
            # that steady amount is drift, not news.
            drift = statistics.median(history)
            z = (r - drift) / robust_sigma(history)
            tests.append(Test(period, actual, expected * math.exp(drift), z, p_two_sided(z), expected))
        residuals.append((period, r))
    return tests


@dataclass(frozen=True)
class Contribution:
    dimension: str
    segment: str
    actual: float
    expected: float
    delta: float
    share: float
    z: float | None


def attribute(
    period: date,
    dimension: str,
    segments: Mapping[str, Mapping[date, float]],
    tested: set[date],
    cadence: timedelta,
    drift: float = 1.0,
) -> list[Contribution]:
    """Decompose one period's move along one dimension. A segment absent in a baseline period counts as 0 there.

    Each segment also gets its own z (its residual against its own recent noise), so a reader can tell a segment
    that genuinely broke from one that merely carries a large share because it is large.
    """
    rows: list[tuple[str, float, float]] = []
    for segment, series in segments.items():
        actual = series.get(period, 0.0)
        past = [series.get(period - k * STEP, 0.0) for k in range(1, LAGS + 1)]
        rows.append((segment, actual, statistics.median(past) * drift))
    total = sum(a - e for _, a, e in rows)
    out = []
    for segment, actual, expected in rows:
        delta = actual - expected
        share = delta / total if total else 0.0
        out.append(
            Contribution(
                dimension,
                segment,
                actual,
                expected,
                delta,
                share,
                _segment_z(segments[segment], period, tested, cadence),
            )
        )
    return sorted(out, key=lambda c: -abs(c.delta))


def _segment_z(series: Mapping[date, float], period: date, tested: set[date], cadence: timedelta) -> float | None:
    residuals = []
    for k in range(1, SCALE_WINDOW + 1):
        p = period - k * cadence
        if p in tested and p in series and (b := baseline(series, p)):
            residuals.append(math.log(max(series[p], 0.5) / b))
    b = baseline(series, period)
    if len(residuals) < MIN_SCALE or not b:
        return None
    return (math.log(max(series.get(period, 0.0), 0.5) / b) - statistics.median(residuals)) / robust_sigma(residuals)


def concentration(contributions: Sequence[Contribution]) -> float:
    """How much of the move one segment carries, in [0, 1]. The dimension with the highest value explains best."""
    gross = sum(abs(c.delta) for c in contributions)
    return max((abs(c.delta) for c in contributions), default=0.0) / gross if gross else 0.0
