"""The whole pipeline against a real PostgreSQL, in the order an operator would meet it:
migrate, load, build history, publish, then the failures (bad file, failed test, late data) and
the recoveries. Tests share one database and run in file order."""

from __future__ import annotations

import gzip
import json
import shutil
from datetime import date
from pathlib import Path

import psycopg2
import pytest

from mim import health, load, pipeline
from mim.config import DBT_DIR
from mim.dbt_runner import DbtFailed
from mim.generate import generate
from tests.integration.conftest import query, scalar

pytestmark = pytest.mark.integration


def _write_cpi(data_dir: Path, series: str, every: int = 1, first: float = 250.0) -> None:
    lines = ["observation_date," + series]
    value = first
    for i, year_month in enumerate((y, m) for y in (2018, 2019, 2020) for m in range(1, 13)):
        value *= 1.003
        lines.append(f"{year_month[0]}-{year_month[1]:02d}-01,{value:.3f}" if i % every == 0
                     else f"{year_month[0]}-{year_month[1]:02d}-01,")  # fmt: skip
    path = data_dir / "landing" / "cpi" / series / "fixture.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


def test_migrations_roll_back_to_nothing_and_forward_again(warehouse: str) -> None:
    from alembic import command

    from mim.admin import alembic_config, set_passwords

    command.downgrade(alembic_config(), "base")
    assert scalar("admin", "select count(*) from pg_namespace where nspname in ('raw', 'ops')") == 0
    command.upgrade(alembic_config(), "head")
    set_passwords()
    assert scalar("admin", "select version_num from public.alembic_version") == "0003"


def test_dagster_materializes_one_month_end_to_end(warehouse: str, data_dir: Path) -> None:
    import dagster as dg

    from mim import orchestration as o

    stats = generate(data_dir, seed=4, per_city=2, start=date(2019, 1, 1), end=date(2019, 12, 1))
    assert stats["files"] >= 12
    _write_cpi(data_dir, "CUURA207SEFV")  # Chicago, monthly
    _write_cpi(data_dir, "CUURA318SEFV", every=2)  # Houston, bimonthly: every other month blank

    result = dg.materialize(
        [o.raw_menu_item_capture, o.raw_cpi_observation, o.dbt_snapshot_source,
         o.snap_menu_items, o.dbt_models, o.published_marts],
        partition_key="2019-01-01",
        resources=o.defs.resources,
    )  # fmt: skip
    assert result.success
    # only the requested partition was loaded and applied
    assert query("transformer", "select partition_month from ops.snapshot_partition") == [
        (date(2019, 1, 1),)
    ]
    assert 0 < scalar("reporter", "select count(*) from marts.dim_restaurant") <= 12
    assert scalar("transformer", "select count(*) from ops.publish") == 1


def test_load_accounts_for_every_line_and_is_idempotent(warehouse: str, data_dir: Path) -> None:
    first = load.load_menus()
    assert first["new_files"] == 11  # 12 months landed, January already loaded by Dagster
    assert first["quarantined"] > 0

    lines, loaded, quarantined = query(
        "loader",
        "select sum(line_count), sum(loaded_count), sum(quarantined_count)"
        " from raw.landing_file where kind = 'menu'",
    )[0]
    assert lines == loaded + quarantined
    assert scalar("loader", "select count(*) from raw.menu_item_capture") == loaded
    assert scalar("loader", "select count(*) from raw.quarantine") == quarantined
    assert {r[0].split(":")[0] for r in query("loader", "select reason from raw.quarantine")} >= {
        "price_unparseable"
    }

    # the same bytes delivered again under another name are recognised by content
    march = data_dir / "landing" / "menus" / "synthetic" / "2019-03"
    shutil.copyfile(march / "captures.jsonl.gz", march / "captures-redelivered.jsonl.gz")
    again = load.load_menus()
    assert again["files"] == 13 and again["new_files"] == 0 and again["loaded"] == 0
    assert scalar("loader", "select count(*) from raw.menu_item_capture") == loaded


def test_raw_is_append_only_and_each_role_sees_only_its_own_layer(warehouse: str) -> None:
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        query("loader", "delete from raw.menu_item_capture")
    with pytest.raises(psycopg2.errors.RestrictViolation):  # even the owner cannot rewrite raw
        query("admin", "update raw.menu_item_capture set price_cents = 1")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        query("transformer", "insert into raw.quarantine values (repeat('0', 64), 1, 'x', 'x')")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        query("reporter", "select 1 from raw.menu_item_capture limit 1")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        query("reporter", "select 1 from snapshots.snap_menu_items limit 1")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        query("loader", "select 1 from marts.dim_item limit 1")


def test_an_unreadable_file_fails_the_stage_without_blocking_the_others(
    warehouse: str, data_dir: Path
) -> None:
    month = data_dir / "landing" / "menus" / "synthetic" / "2019-12"
    good = gzip.decompress((month / "captures.jsonl.gz").read_bytes()).splitlines()[:5]
    (month / "extra.jsonl.gz").write_bytes(gzip.compress(b"\n".join(good) + b"\n", mtime=0))
    (month / "truncated.jsonl.gz").write_bytes((month / "captures.jsonl.gz").read_bytes()[:200])
    before = scalar("loader", "select count(*) from raw.menu_item_capture")
    with pytest.raises(load.LoadError, match="1 file"):
        load.load_menus("2019-12")
    assert scalar("loader", "select count(*) from raw.menu_item_capture") == before + 5
    assert scalar("loader", "select status from ops.stage_run order by id desc limit 1") == "failed"
    (month / "truncated.jsonl.gz").unlink()


def test_run_builds_type_2_history_and_publishes_tested_marts(warehouse: str) -> None:
    result = pipeline.run()
    assert result["applied"] == [f"2019-{m:02d}" for m in range(2, 13)]
    assert result["late_not_applied"] == []

    # FR1: effective and expiry timestamps, dated by the captures, one current row per key
    keys, versions, current, earliest, latest = query(
        "transformer",
        "select count(distinct item_key_id), count(*),"
        " count(*) filter (where dbt_valid_to is null),"
        " min(dbt_valid_from), max(dbt_valid_from) from snapshots.snap_menu_items",
    )[0]
    assert versions > keys == current
    assert earliest.year == 2019 and latest.year == 2019  # not the day the test ran
    assert scalar(
        "transformer",
        "select count(*) from snapshots.snap_menu_items where dbt_valid_to <= dbt_valid_from",
    ) == 0  # fmt: skip

    # FR3: a portion change is its own event, here with the price untouched
    kinds = dict(
        query("reporter", "select change_type, count(*) from marts.fct_item_changes group by 1")
    )
    assert kinds["price_increase"] > 0 and kinds["item_added"] > 0
    # FR4: the index exists for every city, equals 100 in its base month
    assert scalar("reporter", "select count(distinct city) from marts.fct_price_index") == 6
    assert query(
        "reporter",
        "select distinct price_index from marts.fct_price_index where price_month = base_month",
    ) == [(100,)]
    # bimonthly CPI stays missing where it was not published
    assert scalar(
        "reporter",
        "select count(*) filter (where cpi_index is null) > 0 and count(cpi_index) > 0"
        " from marts.fct_inflation_vs_cpi where city = 'Houston'",
    )
    assert health.check()["healthy"]


def test_a_second_run_changes_nothing(warehouse: str) -> None:
    before = scalar("transformer", "select count(*) from snapshots.snap_menu_items")
    assert pipeline.snapshot()["applied"] == []
    assert scalar("transformer", "select count(*) from snapshots.snap_menu_items") == before


def test_identity_survives_a_rename_and_a_reformat(warehouse: str, data_dir: Path) -> None:
    """A January 2020 capture of one restaurant: one item renamed with a new price, the rest
    restyled in capitals. Only the rename and the price may register."""
    key, captured_at = query(
        "transformer",
        "select restaurant_key, max(captured_at) from intermediate.int_capture_items"
        " where capture_status = 'applied' group by 1 order by 1 limit 1",
    )[0]
    rows = query(
        "transformer",
        "select item_name_raw, description_raw, price_cents, restaurant_name, restaurant_type,"
        " city, cuisine, item_key_id from intermediate.int_capture_items"
        " where restaurant_key = %s and captured_at = %s order by item_key",
        (key, captured_at),
    )
    item_id = scalar(
        "transformer",
        "select item_id from intermediate.int_item_identity where item_key_id = %s",
        (rows[0][7],),
    )
    lines = []
    for i, (name, description, cents, r_name, r_type, city, cuisine, _) in enumerate(rows):
        lines.append({
            "source_system": "synthetic", "restaurant_key": key, "restaurant_name": r_name,
            "restaurant_type": r_type, "city": city, "cuisine": cuisine,
            "captured_at": "2020-01-15T12:00:00+00:00",
            "item_name": f"Classic {name}" if i == 0 else f"  {name.upper()}  ",
            "description": description,
            "price_text": f"${(cents + 50 if i == 0 else cents) / 100:.2f}",
        })  # fmt: skip
    path = data_dir / "landing" / "menus" / "synthetic" / "2020-01" / "captures.jsonl.gz"
    path.parent.mkdir(parents=True)
    path.write_bytes(gzip.compress("\n".join(json.dumps(x) for x in lines).encode(), mtime=0))
    load.load_menus("2020-01")
    assert pipeline.run()["applied"] == ["2020-01"]

    changes = query(
        "reporter",
        "select c.change_type, c.item_id from marts.fct_item_changes c"
        " where c.restaurant_key = %s and c.changed_month = '2020-01-01' order by 1",
        (key,),
    )
    # FR2: same item_id as before the rename; no retirement, no addition, no change for the
    # items that were only reformatted
    assert changes == [("item_renamed", item_id), ("price_increase", item_id)]
    assert scalar(
        "reporter", "select rename_count >= 1 from marts.dim_item where item_id = %s", (item_id,)
    )


def test_a_failed_uniqueness_test_fails_the_run_and_publishes_nothing(warehouse: str) -> None:
    seed = DBT_DIR / "seeds" / "cpi_series.csv"
    original = seed.read_text()
    published = scalar("transformer", "select count(*) from ops.publish")
    index_rows = scalar("reporter", "select count(*) from marts.fct_price_index")
    try:
        seed.write_text(original + "CUURA207SEFX,Chicago,monthly,a second series for one city\n")
        with pytest.raises(DbtFailed):
            pipeline.run()
        # and the half-built marts_build cannot be published by hand either
        with pytest.raises(pipeline.PublishError, match="last build failed"):
            pipeline.publish()
    finally:
        seed.write_text(original)
    # FR5: the run stopped, and readers still see the last good build
    assert scalar("transformer", "select count(*) from ops.publish") == published
    assert scalar("reporter", "select count(*) from marts.fct_price_index") == index_rows
    assert (
        scalar("transformer", "select status from ops.stage_run order by id desc limit 1")
        == "failed"
    )
    pipeline.run()  # with the seed restored the same command succeeds
    assert scalar("transformer", "select count(*) from ops.publish") == published + 1


def test_a_late_capture_is_reported_then_absorbed_by_a_rebuild(
    warehouse: str, data_dir: Path
) -> None:
    month = data_dir / "landing" / "menus" / "synthetic" / "2019-06"
    lines = [
        json.loads(x)
        for x in gzip.decompress((month / "captures.jsonl.gz").read_bytes()).splitlines()
    ]
    one = [x for x in lines if x.get("restaurant_key") == lines[0]["restaurant_key"]]
    for x in one:  # the same menu seen again later that month, 25 cents dearer
        x["captured_at"] = "2019-06-29T23:00:00+00:00"
        x["price_text"] = "$99.25"
    (month / "late.jsonl.gz").write_bytes(
        gzip.compress("\n".join(json.dumps(x) for x in one).encode(), mtime=0)
    )
    assert load.load_menus("2019-06")["new_files"] == 1

    result = pipeline.snapshot()
    assert result == {"applied": [], "late_not_applied": ["2019-06"]}
    report = health.check()
    assert not report["healthy"] and not report["checks"]["no_late_captures"]["ok"]
    assert (
        scalar(
            "transformer", "select count(*) from snapshots.snap_menu_items where price_cents = 9925"
        )
        == 0
    )

    pipeline.snapshot(rebuild=True)
    pipeline.build(full_refresh=True)
    pipeline.publish()
    assert (
        scalar(
            "transformer", "select count(*) from snapshots.snap_menu_items where price_cents = 9925"
        )
        > 0
    )
    assert health.check()["healthy"]


def test_publish_can_be_rolled_back_once(warehouse: str) -> None:
    current = scalar("transformer", "select 'marts.dim_item'::regclass::oid")
    previous = scalar("transformer", "select 'marts_previous.dim_item'::regclass::oid")
    pipeline.rollback()
    assert scalar("transformer", "select 'marts.dim_item'::regclass::oid") == previous
    assert scalar("transformer", "select 'marts_build.dim_item'::regclass::oid") == current
    assert scalar("reporter", "select count(*) > 0 from marts.dim_item")
    with pytest.raises(pipeline.PublishError, match="nothing to roll back"):
        pipeline.rollback()


def test_a_failed_referential_test_fails_the_run(warehouse: str, data_dir: Path) -> None:
    """Last: raw is append-only, so the orphan series loaded here stays for good."""
    _write_cpi(data_dir, "ZZZ999SEFV")  # a series no city in the seed refers to
    load.load_cpi()
    published = scalar("transformer", "select count(*) from ops.publish")
    with pytest.raises(DbtFailed):
        pipeline.run()
    assert scalar("transformer", "select count(*) from ops.publish") == published
    shutil.rmtree(data_dir / "landing" / "cpi" / "ZZZ999SEFV")
