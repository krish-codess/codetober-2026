"""Where observations come from: the real M4 hourly series and a synthetic fleet shaped like them.

Both feeds produce the same thing (series id, step, value) and both go through the same `Wire`, which
turns clean values into what a real telemetry feed delivers: missing points, outages, duplicates and
corrections, late arrivals, mixed timestamp and schema formats, unit errors, garbage values and the odd
malformed message. The system cannot tell which feed a message came from.

The synthetic fleet copies the shape measured in docs/data-profile.md (scale spanning four orders of
magnitude, strong daily and weekly seasonality, a spread of noise levels) and injects regime changes
during the live period with ground truth, so drift detection can be scored.
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

# The fixed end of seeded history: 2026-10-01 00:00 UTC, in hourly steps. Live data starts one step later.
T0 = 1_790_812_800 // 3600
REGIME_KINDS = ("level_shift", "amplitude", "phase", "noise")


@dataclass(frozen=True)
class Regime:
    series_id: str
    t: int
    kind: str
    magnitude: float


@dataclass
class Synthetic:
    """A fleet of hourly series advanced one step at a time. Deterministic for a given seed."""

    seed: int
    n: int
    history: int = 504  # steps of seeded history ending at T0
    regime_share: float = 0.25
    regime_window: tuple[int, int] = (36, 24 * 6)  # live steps in which a change may land
    ids: list[str] = field(init=False)
    regimes: list[Regime] = field(init=False)

    def __post_init__(self) -> None:
        r = np.random.default_rng([self.seed, 0])
        n = self.n
        self.ids = [f"syn-{i:05d}" for i in range(n)]
        # Median level ~73 with a long right tail, floored at 10 like M4's minimum.
        self.level = np.clip(np.exp(r.normal(np.log(73), 2.6, n)), 12, 7e5)
        # Five percent barely seasonal, like the M4 series whose daily strength is near zero.
        self.amp = self.level * np.where(r.random(n) < 0.05, r.uniform(0.002, 0.01, n), r.uniform(0.05, 0.35, n))
        harmonics = r.normal(0, 1, (n, 3)) / np.array([1, 2, 3])
        self.phases = r.uniform(0, 2 * np.pi, (n, 3))
        self.harm = harmonics / np.sqrt((harmonics**2).sum(1, keepdims=True) / 2)
        self.weekend = r.uniform(0.55, 1.0, n)  # Saturday and Sunday amplitude multiplier
        self.noise = np.maximum(self.amp, self.level * 0.01) * r.uniform(0.02, 0.25, n)
        self.walk = self.level * r.uniform(0.0, 0.004, n)  # random-walk drift in the level, per step
        self.shift = np.zeros(n)  # hour offset added to the daily profile (phase regime)
        self.amp_mult = np.ones(n)
        self.noise_mult = np.ones(n)
        self.drift = np.zeros(n)
        self.t = T0 - self.history + 1  # next step to emit: history covers (T0 - history, T0]
        self.rng = np.random.default_rng([self.seed, 1])
        chosen = np.flatnonzero(r.random(n) < self.regime_share)
        lo, hi = self.regime_window
        self.regimes = []
        self._pending: dict[int, list[tuple[int, str, float]]] = {}
        for i in chosen:
            t = T0 + int(r.integers(lo, hi))
            kind = REGIME_KINDS[int(r.integers(len(REGIME_KINDS)))]
            mag = {
                "level_shift": float(r.choice([-1, 1]) * r.uniform(0.3, 0.8)),  # fraction of the level
                "amplitude": float(r.choice([0.3, r.uniform(1.8, 3.0)])),  # multiplier on the daily swing
                "phase": float(r.integers(4, 11)),  # hours the daily profile moves
                "noise": float(r.uniform(2.5, 4.0)),  # multiplier on the noise
            }[kind]
            self.regimes.append(Regime(self.ids[i], t, kind, mag))
            self._pending.setdefault(t, []).append((int(i), kind, mag))

    def _profile(self, hour: np.ndarray) -> np.ndarray:
        x = 2 * np.pi * hour[:, None] * np.arange(1, 4) / 24 + self.phases
        return np.asarray((self.harm * np.sin(x)).sum(1))

    def advance(self) -> tuple[int, np.ndarray]:
        """Values for every series at the next step."""
        t = self.t
        for i, kind, mag in self._pending.pop(t, []):
            if kind == "level_shift":
                self.drift[i] += self.level[i] * mag
            elif kind == "amplitude":
                self.amp_mult[i] *= mag
            elif kind == "phase":
                self.shift[i] += mag
            else:
                self.noise_mult[i] *= mag
        self.drift += self.rng.normal(0, 1, self.n) * self.walk
        hour = (t % 24) + self.shift
        weekday = ((t // 24) + 3) % 7  # 1970-01-01 was a Thursday
        week = np.where(weekday >= 5, self.weekend, 1.0)
        y = (
            self.level + self.drift
            + self.amp * self.amp_mult * week * self._profile(hour)
            + self.rng.normal(0, 1, self.n) * self.noise * self.noise_mult
        )  # fmt: skip
        self.t += 1
        return t, np.maximum(y, 0.02 * self.level)  # floor, never zero: M4 has no zeros


@dataclass
class M4:
    """The real M4 hourly series, rebased so every series' history ends at T0.

    M4 series start on different dates; for a shared stream clock they are aligned on their last training
    point. Order within a series is untouched. The last `live` training points plus the 48 official test
    points are streamed live; the rest is seeded history. After its live points a series goes silent,
    which is how the system's staleness handling gets exercised by real data."""

    root: Path
    live_train: int = 120

    def __post_init__(self) -> None:
        def load(name: str) -> dict[str, np.ndarray]:
            with open(self.root / name, newline="") as f:
                rows = list(csv.reader(f))[1:]
            return {r[0]: np.array([float(x) for x in r[1:] if x], dtype=float) for r in rows}

        self.train, self.test = load("Hourly-train.csv"), load("Hourly-test.csv")
        self.ids = [f"m4-{k}" for k in self.train]
        digest = hashlib.sha256()
        for name in ("Hourly-train.csv", "Hourly-test.csv"):
            digest.update((self.root / name).read_bytes())
        self.sha256 = digest.hexdigest()

    def history(self) -> Iterator[tuple[str, int, np.ndarray]]:
        for k, y in self.train.items():
            h = y[: -self.live_train]
            yield f"m4-{k}", T0 - len(h) + 1, h

    def live(self, t: int) -> list[tuple[str, float]]:
        """Values at live step t (T0+1 is the first)."""
        k = t - T0 - 1
        out = []
        for key, y in self.train.items():
            tail = np.concatenate([y[-self.live_train :], self.test[key]])
            if 0 <= k < len(tail):
                out.append((f"m4-{key}", float(tail[k])))
        return out


# --- the wire -----------------------------------------------------------------------------------------

_OFFSET = timezone(timedelta(hours=5, minutes=30))


@dataclass
class Wire:
    """Turns clean (series, step, value) into the messages a real feed sends, defects included."""

    seed: int
    step_s: int = 3600
    p_drop: float = 0.01
    p_outage: float = 0.0003  # per series per step: go silent for 3..30 steps
    p_dup: float = 0.01
    p_correction: float = 0.002
    p_late: float = 0.01
    p_jitter: float = 0.05  # timestamp a few seconds/minutes off the hour (snapped at ingest)
    p_off_grid: float = 0.0005  # 20-40 minutes off the hour (quarantined)
    p_unit: float = 0.0005  # value x1000
    p_null: float = 0.001
    p_garbage: float = 0.0005
    p_malformed: float = 0.0005
    p_bad_id: float = 0.0002
    p_future: float = 0.0002
    rng: np.random.Generator = field(init=False)
    _late: dict[int, list[tuple[str, bytes]]] = field(init=False, default_factory=dict)
    _outage_until: dict[str, int] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.rng = np.random.default_rng([self.seed, 2])

    def _ts(self, t: int) -> object:
        secs = t * self.step_s
        r = self.rng.random()
        if self.rng.random() < self.p_jitter:
            secs += int(self.rng.integers(-120, 121))
        dt = datetime.fromtimestamp(secs, UTC)
        if r < 0.55:
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        if r < 0.7:
            return secs
        if r < 0.8:
            return secs * 1000
        if r < 0.9:
            return dt.astimezone(_OFFSET).isoformat()
        return dt.strftime("%Y-%m-%d %H:%M:%S")  # naive: documented as UTC

    def _encode(self, sid: str, t: int, value: object) -> bytes:
        ts = self._ts(t)
        if self.rng.random() < 0.15:  # the legacy producer's schema
            msg: dict[str, object] = {"sid": sid, "t": ts, "v": value}
        else:
            msg = {"series_id": sid, "ts": ts, "value": value}
        if isinstance(value, float) and self.rng.random() < 0.1:
            msg["value" if "value" in msg else "v"] = repr(value)  # numbers as strings
        return json.dumps(msg).encode()

    def messages(self, t: int, values: list[tuple[str, float]]) -> list[tuple[str, bytes]]:
        """Everything to send at step t: this step's messages (with defects) plus late ones now due."""
        out = self._late.pop(t, [])
        rng = self.rng
        for sid, y in values:
            if self._outage_until.get(sid, -1) >= t:
                continue
            u = rng.random(14)
            if u[0] < self.p_outage:
                self._outage_until[sid] = t + int(rng.integers(3, 31))
                continue
            if u[1] < self.p_drop:
                continue
            value: object = round(float(y), 4)
            if u[2] < self.p_unit:
                value = round(float(y) * 1000, 4)
            elif u[3] < self.p_null:
                value = None
            elif u[4] < self.p_garbage:
                value = str(rng.choice(["NaN", "n/a", "", "1,234.5", "Infinity"]))
            key, ts_t = sid, t
            if u[5] < self.p_bad_id:
                key = sid + " ;DROP TABLE observations"
            if u[6] < self.p_future:
                ts_t = t + 24 * 5
            body = self._encode(key, ts_t, value)
            if u[7] < self.p_off_grid:
                body = json.dumps(
                    {"series_id": key, "ts": (t * self.step_s) + int(rng.integers(1200, 2400)), "value": value}
                ).encode()
            if u[8] < self.p_malformed:
                body = body[: max(1, len(body) // 2)]
            if u[9] < self.p_late:
                self._late.setdefault(t + int(rng.integers(1, 13)), []).append((sid, body))
            else:
                out.append((sid, body))
            if u[10] < self.p_dup:
                out.append((sid, body))
            if u[11] < self.p_correction and isinstance(value, float):
                out.append((sid, self._encode(sid, t, round(value * 1.01, 4))))
        return out
