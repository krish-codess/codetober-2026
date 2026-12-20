"""The boundary. Every observation, from Kafka or HTTP, passes through `parse` before anything trusts it.

Accepted shapes: {"series_id", "ts", "value"} and the legacy {"sid", "t", "v"}. Timestamps may be ISO 8601
(with Z, an offset, or naive, which is read as UTC), epoch seconds, or epoch milliseconds. Values may be
numbers or plain numeric strings. Anything else is rejected with a reason that names the problem; the
caller quarantines it with the original bytes.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime

SERIES_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_NUMERIC = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")
_MIN_S, _MAX_S = 946_684_800, 4_102_444_800  # 2000-01-01 .. 2100-01-01
MAX_ABS = 1e15


@dataclass(frozen=True)
class Obs:
    series_id: str
    t: int  # step index
    value: float


@dataclass(frozen=True)
class Rejected:
    reason: str


def _seconds(ts: object) -> float | None:
    if isinstance(ts, bool):
        return None
    if isinstance(ts, int | float):
        secs = float(ts) / 1000 if abs(ts) > 1e11 else float(ts)
        return secs if math.isfinite(secs) else None
    if isinstance(ts, str) and 10 <= len(ts) <= 40:
        try:
            dt = datetime.fromisoformat(ts)
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp()
    return None


def _value(v: object) -> float | str:
    if isinstance(v, bool) or v is None:
        return "missing_value" if v is None else "value_not_numeric"
    if isinstance(v, int | float):
        x = float(v)
    elif isinstance(v, str) and _NUMERIC.fullmatch(v.strip()):
        x = float(v)
    else:
        return "value_not_numeric"
    if not math.isfinite(x) or abs(x) >= MAX_ABS:
        return "value_out_of_range"
    return x


def parse(raw: bytes, step_s: int, snap_tolerance_s: int) -> Obs | Rejected:
    if len(raw) > 4096:
        return Rejected("too_large")
    try:
        msg = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return Rejected("malformed_json")
    if not isinstance(msg, dict):
        return Rejected("not_an_object")
    if "series_id" in msg:
        sid, ts, v = msg.get("series_id"), msg.get("ts"), msg.get("value")
    elif "sid" in msg:
        sid, ts, v = msg.get("sid"), msg.get("t"), msg.get("v")
    else:
        return Rejected("unknown_schema")
    if not isinstance(sid, str) or not SERIES_ID.fullmatch(sid):
        return Rejected("bad_series_id")
    secs = _seconds(ts)
    if secs is None:
        return Rejected("bad_timestamp")
    if not _MIN_S <= secs < _MAX_S:
        return Rejected("timestamp_out_of_range")
    t = round(secs / step_s)
    if abs(secs - t * step_s) > snap_tolerance_s:
        return Rejected("off_grid")
    value = _value(v)
    if isinstance(value, str):
        return Rejected(value)
    return Obs(sid, t, value)
