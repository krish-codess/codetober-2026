"""Metric definitions -> computed points -> tested changes -> attribution. Each stage is idempotent and re-derives its
whole output from its input, so running it twice, or after a late delivery, simply converges.

Connections: `compute` reads the warehouse through the read-only warehouse login and writes through the engine
login; `detect` touches only the console's own tables.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import tomllib
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from whymoved import load, narrate, stats
from whymoved.config import Settings, log

logger = logging.getLogger("whymoved.engine")

ALPHA = 0.01  # false-discovery rate across every metric and period tested in a run
REQUIRED = {"name", "title", "description", "unit", "dataset", "dimensions", "grain", "owner", "higher_is_better",
            "freshness_hours", "min_effect"}  # fmt: skip
OPTIONAL = {"filter", "target"}


class DefinitionError(Exception):
    pass


def read_definitions(path: Path) -> list[dict[str, Any]]:
    """Parse and validate metrics.toml. Any problem stops the run with the metric and the reason."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise DefinitionError(f"{path}: {exc}") from exc
    out, names = [], set()
    for i, m in enumerate(doc.get("metric", [])):
        where = f"{path} metric #{i + 1} ({m.get('name', '?')})"
        if missing := REQUIRED - m.keys():
            raise DefinitionError(f"{where}: missing {sorted(missing)}")
        if extra := m.keys() - REQUIRED - OPTIONAL:
            raise DefinitionError(f"{where}: unknown keys {sorted(extra)}")
        spec = load.DATASETS.get(m["dataset"])
        if spec is None:
            raise DefinitionError(f"{where}: unknown dataset {m['dataset']!r}; known: {sorted(load.DATASETS)}")
        dims = m["dimensions"]
        if not (
            isinstance(dims, list)
            and 1 <= len(dims) <= 4
            and set(dims) <= spec.dimensions.keys()
            and len(set(dims)) == len(dims)
        ):
            raise DefinitionError(f"{where}: dimensions must be 1-4 distinct of {sorted(spec.dimensions)}")
        flt = m.get("filter", {})
        if not (
            isinstance(flt, dict)
            and set(flt) <= spec.dimensions.keys()
            and all(isinstance(v, str) for v in flt.values())
        ):
            raise DefinitionError(f"{where}: filter keys must be dimensions of {m['dataset']} with string values")
        if m["grain"] not in ("day", "week"):
            raise DefinitionError(f"{where}: grain must be day or week")
        target = m.get("target")
        if target is not None and not (isinstance(target, dict) and target.get("kind") in ("at_least", "at_most")
                                       and isinstance(target.get("value"), int | float) and target["value"] > 0):  # fmt: skip
            raise DefinitionError(f"{where}: target must be {{ kind = at_least|at_most, value > 0 }}")
        if not (isinstance(m["freshness_hours"], int) and m["freshness_hours"] > 0):
            raise DefinitionError(f"{where}: freshness_hours must be a positive whole number")
        if not (isinstance(m["min_effect"], int | float) and 0 <= m["min_effect"] < 1):
            raise DefinitionError(f"{where}: min_effect must be in [0, 1)")
        if m["name"] in names:
            raise DefinitionError(f"{where}: duplicate name")
        names.add(m["name"])
        out.append(m)
    if not out:
        raise DefinitionError(f"{path}: no [[metric]] entries")
    return out


def seed_users(conn: psycopg.Connection[Any], settings: Settings) -> None:
    """The three bootstrap users. Re-running rotates their tokens to whatever the environment now says."""
    users = (("admin", "Console admin", "admin", settings.admin_token),
             ("owner", "Growth analytics", "owner", settings.owner_token),
             ("viewer", "Read-only viewer", "viewer", settings.viewer_token))  # fmt: skip
    for name, display, role, token in users:
        conn.execute(
            "INSERT INTO app_user (name, display_name, role, token_sha256) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (name) DO UPDATE SET token_sha256 = EXCLUDED.token_sha256, role = EXCLUDED.role",
            [name, display, role, hashlib.sha256(token.encode()).hexdigest()],
        )


def define(conn: psycopg.Connection[Any], definitions: list[dict[str, Any]]) -> dict[str, list[str]]:
    report: dict[str, list[str]] = {"added": [], "changed": [], "unchanged": [], "retired": []}
    with conn.transaction():
        owners = {r["name"]: r for r in conn.execute("SELECT id, name, role FROM app_user")}
        for position, m in enumerate(definitions):
            owner = owners.get(m["owner"])
            if owner is None or owner["role"] == "viewer":
                raise DefinitionError(f"metric {m['name']}: owner {m['owner']!r} is not an existing owner or admin")
            sha = hashlib.sha256(json.dumps(m, sort_keys=True).encode()).hexdigest()
            target = m.get("target") or {}
            before = conn.execute(
                "SELECT definition_sha256, retired_at FROM metric WHERE name = %s", [m["name"]]
            ).fetchone()
            conn.execute(
                """
                INSERT INTO metric (name, title, description, unit, dataset, filter, dimensions, grain, owner_id, target,
                                    target_kind, higher_is_better, freshness_hours, min_effect, position, definition_sha256)
                VALUES (%(name)s, %(title)s, %(description)s, %(unit)s, %(dataset)s, %(filter)s, %(dimensions)s, %(grain)s,
                        %(owner)s, %(target)s, %(target_kind)s, %(hib)s, %(fresh)s, %(min_effect)s, %(position)s, %(sha)s)
                ON CONFLICT (name) DO UPDATE SET
                    title = EXCLUDED.title, description = EXCLUDED.description, unit = EXCLUDED.unit,
                    dataset = EXCLUDED.dataset, filter = EXCLUDED.filter, dimensions = EXCLUDED.dimensions,
                    grain = EXCLUDED.grain, owner_id = EXCLUDED.owner_id, target = EXCLUDED.target,
                    target_kind = EXCLUDED.target_kind, higher_is_better = EXCLUDED.higher_is_better,
                    freshness_hours = EXCLUDED.freshness_hours, min_effect = EXCLUDED.min_effect,
                    position = EXCLUDED.position, definition_sha256 = EXCLUDED.definition_sha256,
                    defined_at = now(), retired_at = NULL
                """,
                {"name": m["name"], "title": m["title"], "description": m["description"], "unit": m["unit"],
                 "dataset": m["dataset"], "filter": json.dumps(m.get("filter", {})), "dimensions": m["dimensions"],
                 "grain": m["grain"], "owner": owner["id"], "target": target.get("value"), "target_kind": target.get("kind"),
                 "hib": m["higher_is_better"], "fresh": m["freshness_hours"], "min_effect": m["min_effect"],
                 "position": position, "sha": sha},
            )  # fmt: skip
            if before is None:
                report["added"].append(m["name"])
            elif before["definition_sha256"] != sha or before["retired_at"] is not None:
                # what the number means changed: every derived point is recomputed from the warehouse
                conn.execute("DELETE FROM metric_point WHERE metric = %s", [m["name"]])
                report["changed"].append(m["name"])
            else:
                report["unchanged"].append(m["name"])
        retired = conn.execute(
            "UPDATE metric SET retired_at = now() WHERE retired_at IS NULL AND NOT name = ANY(%s) RETURNING name",
            [[m["name"] for m in definitions]],
        ).fetchall()
        report["retired"] = [r["name"] for r in retired]
    return report


def active_metrics(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    return conn.execute("SELECT * FROM metric WHERE retired_at IS NULL ORDER BY position").fetchall()


# ---------------------------------------------------------------- compute


@dataclass
class Point:
    value: float
    series_present: int
    series_expected: int
    days_present: int
    segments: dict[tuple[str, str], float]

    @property
    def partial(self) -> bool:
        return self.series_present < self.series_expected  # weeks already count each missing day's series


def period_of(day: dt.date, grain: str) -> dt.date:
    return day - dt.timedelta(days=day.weekday()) if grain == "week" else day


def aggregate(daily: list[dict[str, Any]], by_dim: dict[str, list[dict[str, Any]]], grain: str) -> dict[dt.date, Point]:
    """Roll daily warehouse sums up to the metric's grain and mark incomplete periods.

    A day is complete when it has as many series (full dimension combinations) as the most seen on any day in the
    28 days up to it; a week also needs all seven days. The newest periods are therefore partial until they fill in.
    """
    series = {r["day"]: int(r["series"]) for r in daily}
    days = sorted(series)
    expected_daily: dict[dt.date, int] = {}
    window: list[dt.date] = []
    for d in days:
        window = [w for w in window if (d - w).days < 28] + [d]
        expected_daily[d] = max(series[w] for w in window)
    points: dict[dt.date, Point] = {}
    for r in daily:
        p = period_of(r["day"], grain)
        pt = points.setdefault(p, Point(0.0, 0, 0, 0, {}))
        pt.value += float(r["total"])
        pt.series_present += series[r["day"]]
        pt.series_expected += expected_daily[r["day"]]
        pt.days_present += 1
    for dim, rows in by_dim.items():
        for r in rows:
            pt = points[period_of(r["day"], grain)]
            key = (dim, r["segment"])
            pt.segments[key] = pt.segments.get(key, 0.0) + float(r["total"])
    if grain == "week":
        for p, pt in points.items():
            if pt.days_present < 7:  # a missing day counts as all its series missing
                pt.series_expected += (7 - pt.days_present) * max(
                    expected_daily[d] for d in days if period_of(d, grain) == p
                )
    return points


def compute(reader: psycopg.Connection[Any], engine: psycopg.Connection[Any], metric: dict[str, Any]) -> dict[str, int]:
    args = {"dataset": metric["dataset"], "filter": json.dumps(metric["filter"])}
    daily = reader.execute(
        "SELECT day, count(*) AS series, sum(value) AS total FROM warehouse.observation"
        " WHERE dataset = %(dataset)s AND dims @> %(filter)s::jsonb GROUP BY day ORDER BY day",
        args,
    ).fetchall()
    by_dim = {
        dim: reader.execute(
            "SELECT day, dims->>%(dim)s AS segment, sum(value) AS total FROM warehouse.observation"
            " WHERE dataset = %(dataset)s AND dims @> %(filter)s::jsonb GROUP BY 1, 2",
            args | {"dim": dim},
        ).fetchall()
        for dim in metric["dimensions"]
    }
    points = aggregate(daily, by_dim, metric["grain"])
    now = dt.datetime.now(dt.UTC)
    with engine.transaction(), engine.cursor() as cur:
        cur.execute("CREATE TEMP TABLE new_point (period date, value numeric, sp int, se int, dp int) ON COMMIT DROP")
        cur.execute(
            "CREATE TEMP TABLE new_segment (period date, dimension text, segment text, value numeric) ON COMMIT DROP"
        )
        with cur.copy("COPY new_point FROM STDIN") as copy:
            for p, pt in points.items():
                copy.write_row((p, pt.value, pt.series_present, pt.series_expected, pt.days_present))
        with cur.copy("COPY new_segment FROM STDIN") as copy:
            for p, pt in points.items():
                for (dim, seg), v in pt.segments.items():
                    copy.write_row((p, dim, seg, v))
        m = metric["name"]
        cur.execute("DELETE FROM metric_point WHERE metric = %s AND period NOT IN (SELECT period FROM new_point)", [m])
        cur.execute(
            """
            INSERT INTO metric_point (metric, period, value, series_present, series_expected, days_present, computed_at)
            SELECT %s, period, value, sp, se, dp, %s FROM new_point
            ON CONFLICT (metric, period) DO UPDATE SET value = EXCLUDED.value, series_present = EXCLUDED.series_present,
                series_expected = EXCLUDED.series_expected, days_present = EXCLUDED.days_present, computed_at = EXCLUDED.computed_at
            """,
            [m, now],
        )
        cur.execute(
            "DELETE FROM segment_point s WHERE metric = %s AND NOT EXISTS (SELECT 1 FROM new_segment n"
            " WHERE n.period = s.period AND n.dimension = s.dimension AND n.segment = s.segment)",
            [m],
        )
        cur.execute(
            "INSERT INTO segment_point (metric, period, dimension, segment, value) SELECT %s, period, dimension, segment, value"
            " FROM new_segment ON CONFLICT (metric, period, dimension, segment) DO UPDATE SET value = EXCLUDED.value",
            [m],
        )
    partial = sum(1 for pt in points.values() if pt.partial)
    return {"periods": len(points), "partial": partial, "segments": sum(len(pt.segments) for pt in points.values())}


# ---------------------------------------------------------------- detect and attribute


def _series(
    conn: psycopg.Connection[Any], metric: str
) -> tuple[dict[dt.date, float], set[dt.date], dict[str, dict[str, dict[dt.date, float]]]]:
    values: dict[dt.date, float] = {}
    testable: set[dt.date] = set()
    for r in conn.execute(
        "SELECT period, value, series_present = series_expected AS complete FROM metric_point WHERE metric = %s",
        [metric],
    ):
        values[r["period"]] = float(r["value"])
        if r["complete"]:
            testable.add(r["period"])
    segments: dict[str, dict[str, dict[dt.date, float]]] = defaultdict(lambda: defaultdict(dict))
    for r in conn.execute("SELECT period, dimension, segment, value FROM segment_point WHERE metric = %s", [metric]):
        segments[r["dimension"]][r["segment"]][r["period"]] = float(r["value"])
    return values, testable, segments


def detect(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    metrics = active_metrics(conn)
    loaded = {m["name"]: _series(conn, m["name"]) for m in metrics}
    tests = [(m, t) for m in metrics for t in stats.test_series(loaded[m["name"]][0], loaded[m["name"]][1])]
    adjusted = stats.benjamini_hochberg([t.p_value for _, t in tests])
    now = dt.datetime.now(dt.UTC)
    flagged: dict[str, int] = defaultdict(int)
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE new_change (metric text, period date, actual numeric, expected numeric, z float8,"
            " p float8, p_adj float8, significant bool) ON COMMIT DROP"
        )
        with cur.copy("COPY new_change FROM STDIN") as copy:
            drift: dict[tuple[str, dt.date], float] = {}
            for (m, t), p_adj in zip(tests, adjusted, strict=True):
                drift[(m["name"], t.period)] = t.expected / t.baseline
                significant = p_adj < ALPHA and abs(t.relative) >= float(m["min_effect"])
                flagged[m["name"]] += significant
                copy.write_row((m["name"], t.period, t.actual, t.expected, t.z, t.p_value, p_adj, significant))
        cur.execute(
            "DELETE FROM change c WHERE metric = ANY(%s) AND NOT EXISTS (SELECT 1 FROM new_change n"
            " WHERE n.metric = c.metric AND n.period = c.period)",
            [[m["name"] for m in metrics]],
        )
        rows = cur.execute(
            """
            INSERT INTO change (metric, period, actual, expected, z, p_value, p_adjusted, significant, detected_at)
            SELECT metric, period, actual, expected, z, p, p_adj, significant, %s FROM new_change
            ON CONFLICT (metric, period) DO UPDATE SET actual = EXCLUDED.actual, expected = EXCLUDED.expected,
                z = EXCLUDED.z, p_value = EXCLUDED.p_value, p_adjusted = EXCLUDED.p_adjusted,
                significant = EXCLUDED.significant, detected_at = EXCLUDED.detected_at
            RETURNING id, metric, period, significant
            """,
            [now],
        ).fetchall()
        cur.execute("DELETE FROM contribution WHERE change_id = ANY(%s)", [[r["id"] for r in rows]])
        by_name = {m["name"]: m for m in metrics}
        with cur.copy(
            "COPY contribution (change_id, dimension, segment, actual, expected, delta, share, z) FROM STDIN"
        ) as copy:
            for r in rows:
                if not r["significant"]:
                    continue
                m = by_name[r["metric"]]
                _, testable, segments = loaded[m["name"]]
                cadence = dt.timedelta(days=7 if m["grain"] == "week" else 1)
                for dim in m["dimensions"]:
                    for c in stats.attribute(
                        r["period"], dim, segments[dim], testable, cadence, drift[(r["metric"], r["period"])]
                    ):
                        copy.write_row((r["id"], c.dimension, c.segment, c.actual, c.expected, c.delta, c.share, c.z))
    report = {"tested": len(tests), "significant": sum(flagged.values()), "by_metric": dict(flagged)}
    log(logger, "detected", **report)
    return report


# ---------------------------------------------------------------- narratives, built on read from what is stored


def narrative_context(conn: psycopg.Connection[Any], change_id: int) -> narrate.Context | None:
    c = conn.execute(
        """
        SELECT c.*, m.title, m.unit, m.grain, m.higher_is_better, u.display_name AS owner
        FROM change c JOIN metric m ON m.name = c.metric JOIN app_user u ON u.id = m.owner_id
        WHERE c.id = %s AND c.significant
        """,
        [change_id],
    ).fetchone()
    if c is None:
        return None
    by_dimension: dict[str, list[stats.Contribution]] = defaultdict(list)
    for r in conn.execute(
        "SELECT * FROM contribution WHERE change_id = %s ORDER BY abs(delta) DESC, segment", [change_id]
    ):
        by_dimension[r["dimension"]].append(
            stats.Contribution(
                r["dimension"],
                r["segment"],
                float(r["actual"]),
                float(r["expected"]),
                float(r["delta"]),
                r["share"],
                r["z"],
            )
        )
    notes = [
        narrate.Note(r["title"], r["kind"], r["starts_on"], r["ends_on"], r["source"])
        for r in conn.execute(
            "SELECT title, kind, starts_on, ends_on, source FROM annotation WHERE metric = %s AND deleted_at IS NULL"
            " AND starts_on <= %s AND ends_on >= %s ORDER BY source = 'human' DESC, starts_on DESC, id",
            [c["metric"], c["period"] + dt.timedelta(days=6 if c["grain"] == "week" else 0), c["period"]],
        )
    ]
    up = c["actual"] > c["expected"]
    step = dt.timedelta(days=7 if c["grain"] == "week" else 1)
    previous = {
        r["period"]: r["up"]
        for r in conn.execute(
            "SELECT period, actual > expected AS up FROM change WHERE metric = %s AND significant AND period < %s AND period >= %s",
            [c["metric"], c["period"], c["period"] - 60 * step],
        )
    }
    streak, p = 1, c["period"] - step
    while previous.get(p) == up:
        streak, p = streak + 1, p - step
    return narrate.Context(
        title=c["title"], unit=c["unit"], grain=c["grain"], owner=c["owner"], period=c["period"],
        actual=float(c["actual"]), expected=float(c["expected"]), z=c["z"], p_adjusted=c["p_adjusted"],
        higher_is_better=c["higher_is_better"], by_dimension=dict(by_dimension), notes=notes, streak=streak,
    )  # fmt: skip
