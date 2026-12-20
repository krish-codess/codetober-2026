"""The Dagster graph. `dagster dev` (or `dagster-webserver -m mim.orchestration`) serves it.

    wayback_landing ─┐
                     ├─> raw.menu_item_capture ──> dbt: staging, int_capture_items,
    (landed files) ──┘      [monthly partitions]        int_menu_items__as_of_cursor
                                                              │
                                      snap_menu_items [monthly partitions, replayed in order]
                                                              │
    cpi_landing ──> raw.cpi_observation ──> dbt: everything downstream + every test
                                                              │
                                                       published_marts

Every dbt model is its own asset and every dbt test is an asset check, so the lineage Dagster
shows is the lineage dbt has. A failed test fails the dbt step, and `published_marts` is
downstream of it: nothing is published from a run with a failing test."""

# No `from __future__ import annotations` here: Dagster inspects the real annotation objects.
import shutil
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import dagster as dg
from dagster_dbt import DagsterDbtTranslator, DbtCliResource, dbt_assets

from mim import collect, load, log, pipeline
from mim.config import DBT_DIR, settings
from mim.db import connect, record_stage
from mim.dbt_runner import dbt_env, invoke

log.configure(settings().log_level)
dbt_env()
MANIFEST = DBT_DIR / "target" / "manifest.json"
# Always re-parse: the asset graph must match the models on disk, not the last manifest written.
invoke("parse", "--quiet")

MONTHS = dg.MonthlyPartitionsDefinition(start_date="2013-01-01")
# outside sources fail in bursts: retry with exponential backoff, a few times, then give up loudly
RETRY = dg.RetryPolicy(max_retries=3, delay=30, backoff=dg.Backoff.EXPONENTIAL)
SNAPSHOT_SOURCE = pipeline.SNAPSHOT_SOURCE


def _month(key: str) -> str:
    return key[:7]


@dg.asset(group_name="collect", retry_policy=RETRY, kinds={"python"})
def wayback_landing() -> dg.MaterializeResult:
    """New archived menu captures, landed as immutable files under their capture month."""
    return dg.MaterializeResult(metadata=dict(collect.collect_wayback()))


@dg.asset(group_name="collect", retry_policy=RETRY, kinds={"python"})
def cpi_landing() -> dg.MaterializeResult:
    """Current CPI food-away-from-home series from FRED, landed by content hash."""
    return dg.MaterializeResult(metadata=dict(collect.collect_cpi()))


@dg.asset(
    key=["raw", "menu_item_capture"],
    deps=[wayback_landing],
    partitions_def=MONTHS,
    group_name="load",
    retry_policy=RETRY,
    kinds={"postgres"},
)
def raw_menu_item_capture(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Load the landed files of one capture month. Idempotent: files already loaded are skipped,
    so re-running or backfilling a partition touches only what is new in it."""
    return dg.MaterializeResult(metadata=dict(load.load_menus(_month(context.partition_key))))


@dg.asset(key=["raw", "cpi_observation"], deps=[cpi_landing], group_name="load", kinds={"postgres"})
def raw_cpi_observation() -> dg.MaterializeResult:
    return dg.MaterializeResult(metadata=dict(load.load_cpi()))


class _Translator(DagsterDbtTranslator):
    def get_group_name(self, dbt_resource_props: Mapping[str, Any]) -> str:
        return "dbt_" + str(dbt_resource_props["fqn"][1])


@dbt_assets(
    manifest=MANIFEST,
    select=SNAPSHOT_SOURCE,
    dagster_dbt_translator=_Translator(),
    name="dbt_snapshot_source",
)
def dbt_snapshot_source(context: dg.AssetExecutionContext, dbt: DbtCliResource) -> Iterator[Any]:
    yield from dbt.cli(["build"], context=context).stream()


@dg.asset(
    key=["snap_menu_items"],
    # dagster-dbt keys models as <schema>/<name>
    deps=[
        dg.AssetKey(["intermediate", "int_menu_items__as_of_cursor"]),
        dg.AssetKey(["intermediate", "int_captures"]),
    ],
    partitions_def=MONTHS,
    # One run for a whole range: months must be applied in order, which separate runs per
    # partition would not guarantee.
    backfill_policy=dg.BackfillPolicy.single_run(),
    group_name="dbt_snapshots",
    kinds={"dbt", "postgres"},
)
def snap_menu_items(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    """Type 2 history. Applies every pending month up to the end of the requested partition
    range, oldest first, through `dbt snapshot`. Months already applied are skipped."""
    last = context.partition_time_window.end.date().replace(day=1)
    until = last.replace(year=last.year - (last.month == 1), month=(last.month - 2) % 12 + 1)
    result = pipeline.snapshot(until=until, prepare=False)
    return dg.MaterializeResult(metadata={k: dg.MetadataValue.json(v) for k, v in result.items()})


@dbt_assets(
    manifest=MANIFEST,
    exclude=f"{SNAPSHOT_SOURCE} resource_type:snapshot",
    dagster_dbt_translator=_Translator(),
    name="dbt_models",
)
def dbt_models(context: dg.AssetExecutionContext, dbt: DbtCliResource) -> Iterator[Any]:
    # Freshness gate first: a stale source fails the step before any model is rebuilt.
    with log.timed() as t:
        dbt.cli(["source", "freshness"]).wait()
        yield from dbt.cli(["build"], context=context).stream()
    # reached only if every model built and every test passed; `publish` requires this row
    record_stage("transformer", "dbt_build", "ok", t["seconds"])


@dg.asset(
    deps=[dbt_models],
    group_name="publish",
    kinds={"postgres"},
)
def published_marts() -> dg.MaterializeResult:
    """marts_build -> marts, in one transaction. Runs only when every upstream model built and
    every test passed."""
    return dg.MaterializeResult(metadata={k: str(v) for k, v in pipeline.publish().items()})


monthly_refresh = dg.define_asset_job(
    "monthly_refresh",
    selection=dg.AssetSelection.all(),
    partitions_def=MONTHS,
    description="Collect, load one month, advance the snapshot, rebuild and test, publish.",
)

# BLS publishes the CPI for a month around the middle of the next one: run on the 16th for the
# month that just closed.
monthly_schedule = dg.build_schedule_from_partitioned_job(
    monthly_refresh, day_of_month=16, hour_of_day=6
)


@dg.sensor(
    target=dg.AssetSelection.assets(raw_menu_item_capture),
    minimum_interval_seconds=3600,
    default_status=dg.DefaultSensorStatus.STOPPED,
)
def unloaded_landing_files(context: dg.SensorEvaluationContext) -> dg.SensorResult:
    """Late arrivals: a file landed under a month that was already loaded. Requests a load of
    exactly the affected partitions, nothing else."""
    root = settings().data_dir / "landing" / "menus"
    landed = {p.as_posix(): p.parent.name for p in root.glob("*/*/*.jsonl.gz")}
    with connect("loader") as conn, conn.cursor() as cur:
        cur.execute("select path from raw.landing_file where kind = 'menu'")
        loaded = {row[0] for row in cur.fetchall()}
    months = sorted({month for path, month in landed.items() if path not in loaded})
    return dg.SensorResult(
        run_requests=[dg.RunRequest(partition_key=f"{m}-01", run_key=f"late-{m}") for m in months]
    )


defs = dg.Definitions(
    assets=[
        wayback_landing,
        cpi_landing,
        raw_menu_item_capture,
        raw_cpi_observation,
        dbt_snapshot_source,
        snap_menu_items,
        dbt_models,
        published_marts,
    ],
    jobs=[monthly_refresh],
    schedules=[monthly_schedule],
    sensors=[unloaded_landing_files],
    resources={
        "dbt": DbtCliResource(
            project_dir=str(DBT_DIR),
            profiles_dir=str(DBT_DIR),
            # the dbt next to this interpreter, whether or not the venv is on PATH
            dbt_executable=shutil.which("dbt", path=str(Path(sys.executable).parent)) or "dbt",
        ),
    },
)
