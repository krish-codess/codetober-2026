"""The transformation stages: snapshot replay, the gated build, publish and rollback.

Each stage is idempotent and can be run on its own (`mim snapshot`, `mim build`, `mim publish`);
Dagster wires the same functions into a graph (mim/orchestration.py)."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

from mim import log
from mim.db import connect, record_stage
from mim.dbt_runner import DbtFailed, invoke

logger = log.get("pipeline")

# everything the snapshot's source needs, and the tests that guard it
SNAPSHOT_SOURCE = "+int_menu_items__as_of_cursor +int_captures"
NOT_THE_SNAPSHOT = "resource_type:snapshot"


class PublishError(RuntimeError):
    pass


def _schema_exists(cur: Any, name: str) -> bool:
    cur.execute("select to_regnamespace(%s) is not null", (name,))
    return bool(cur.fetchone()[0])


def pending_months(until: date | None = None) -> tuple[list[tuple[date, int]], list[date]]:
    """(months to apply in order with their capture counts, months holding late captures).

    A month is pending when it has usable captures and is later than every month already in the
    snapshot. Captures at or behind that high-water mark that the snapshot has not seen are late
    data: Type 2 history is forward-only, so they are reported, not applied (see
    `snapshot(rebuild=True)`)."""
    with connect("transformer") as conn, conn.cursor() as cur:
        cur.execute(
            """
            select captured_month, count(*) from intermediate.int_captures
            where capture_status = 'applied'
              and captured_month > coalesce(
                  (select max(partition_month) from ops.snapshot_partition), '-infinity')
              and (%(until)s::date is null or captured_month <= %(until)s)
            group by captured_month order by captured_month
            """,
            {"until": until},
        )
        todo = cur.fetchall()
        cur.execute(
            "select distinct captured_month from intermediate.int_captures"
            " where is_late and capture_status = 'applied' order by 1"
        )
        late = [row[0] for row in cur.fetchall()]
    return todo, late


def snapshot(
    until: date | None = None, rebuild: bool = False, prepare: bool = True
) -> dict[str, list[str]]:
    """Bring snap_menu_items up to date by replaying each pending month through `dbt snapshot`.

    Retry-safe: a month is recorded in ops.snapshot_partition only after its snapshot succeeded,
    and re-snapshotting a month that was applied but not recorded changes nothing.
    prepare=False when the caller (Dagster) has already built and tested the snapshot's source."""
    if prepare:
        invoke("build", "--select", SNAPSHOT_SOURCE)
    if rebuild:
        with connect("transformer") as conn, conn.cursor() as cur:
            cur.execute("drop table if exists snapshots.snap_menu_items")
            cur.execute("delete from ops.snapshot_partition")
        log.event(logger, "snapshot_rebuild_started", level=logging.WARNING)

    todo, late = pending_months(until)
    for month, captures in todo:
        key = month.isoformat()[:7]
        with log.timed() as t:
            try:
                with connect("transformer") as conn, conn.cursor() as cur:
                    cur.execute("update ops.snapshot_cursor set as_of_month = %s", (month,))
                invoke("snapshot", "--select", "snap_menu_items", "--quiet")
                with connect("transformer") as conn, conn.cursor() as cur:
                    cur.execute(
                        "insert into ops.snapshot_partition (partition_month, captures, run_id)"
                        " values (%s, %s, %s)",
                        (month, captures, log.run_id()),
                    )
            except Exception as e:
                record_stage("transformer", "snapshot", "failed", t["seconds"], None, key, str(e))
                raise
        record_stage("transformer", "snapshot", "ok", t["seconds"], captures, key)
        log.event(logger, "snapshot_applied", month=key, captures=captures, seconds=t["seconds"])
    if late:
        log.event(
            logger,
            "late_months_not_applied",
            logging.WARNING,
            months=[m.isoformat()[:7] for m in late],
            remedy="mim snapshot --rebuild",
        )
    return {
        "applied": [m.isoformat()[:7] for m, _ in todo],
        "late_not_applied": [m.isoformat()[:7] for m in late],
    }


def build(full_refresh: bool = False) -> None:
    """Freshness gate, then models and tests in dependency order into marts_build.

    `dbt build` skips everything downstream of a failed test, and any failure raises, so a run
    with a uniqueness or referential-integrity violation never reaches `publish`."""
    with log.timed() as t:
        try:
            invoke("source", "freshness")
            invoke("build", "--exclude", NOT_THE_SNAPSHOT, *(["--full-refresh"] * full_refresh))
        except DbtFailed as e:
            record_stage("transformer", "dbt_build", "failed", t["seconds"], detail=str(e))
            raise
    record_stage("transformer", "dbt_build", "ok", t["seconds"])


def publish() -> dict[str, object]:
    """Make the tested build visible: marts_build becomes marts in one transaction, and the
    marts it replaces are kept as marts_previous for `rollback`."""
    with log.timed() as t, connect("transformer") as conn, conn.cursor() as cur:
        # The gate. Only a complete build whose every test passed may be published, and only once.
        cur.execute(
            "select status, finished_at > coalesce((select max(published_at) from ops.publish),"
            " '-infinity') from ops.stage_run where stage = 'dbt_build' order by id desc limit 1"
        )
        last_build = cur.fetchone()
        if not last_build or last_build[0] != "ok":
            raise PublishError(
                "not publishing: the last build failed or never ran. marts are unchanged; "
                "fix the failure and run `mim build` again"
            )
        if not last_build[1] or not _schema_exists(cur, "marts_build"):
            raise PublishError("nothing new to publish: the last good build is already published")
        cur.execute("drop schema if exists marts_previous cascade")
        if _schema_exists(cur, "marts"):
            cur.execute("revoke usage on schema marts from mim_reporter")
            cur.execute("alter schema marts rename to marts_previous")
        cur.execute("alter schema marts_build rename to marts")
        cur.execute("grant usage on schema marts to mim_reporter")
        cur.execute(
            "insert into ops.publish (run_id, raw_max_loaded_at)"
            " select %s, max(loaded_at) from raw.landing_file returning published_at",
            (log.run_id(),),
        )
        published_at: Any = cur.fetchone()
    record_stage("transformer", "publish", "ok", t["seconds"])
    log.event(logger, "published", published_at=published_at[0])
    return {"published_at": published_at[0]}


def rollback() -> dict[str, object]:
    """Put the previously published marts back. The marts rolled away from become marts_build,
    where they can be inspected; the next build replaces them."""
    with log.timed() as t, connect("transformer") as conn, conn.cursor() as cur:
        if not _schema_exists(cur, "marts_previous"):
            raise PublishError("nothing to roll back to: there is no marts_previous")
        cur.execute("drop schema if exists marts_build cascade")
        cur.execute("revoke usage on schema marts from mim_reporter")
        cur.execute("alter schema marts rename to marts_build")
        cur.execute("alter schema marts_previous rename to marts")
        cur.execute("grant usage on schema marts to mim_reporter")
    record_stage("transformer", "rollback", "ok", t["seconds"])
    log.event(logger, "rolled_back", level=logging.WARNING)
    return {"rolled_back": True}


def run(full_refresh: bool = False) -> dict[str, object]:
    """snapshot -> build -> publish. Stops at the first failure; marts are left as they were."""
    result = snapshot()
    build(full_refresh)
    return {**result, **publish()}
