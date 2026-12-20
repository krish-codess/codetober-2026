"""The pipeline against a real PostgreSQL: data tests (counts, uniqueness, integrity, distributions), model tests
(training smoke, inference contract, regression gate), drift and retraining, failure injection, least privilege,
migrations. Seeded: every number below reproduces exactly."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pytest

from carprice import db, features, ingest, monitor, train
from carprice.config import Settings
from carprice.model import FEATURES, frame
from tests.conftest import ROOT, alembic, make_settings, temporary_database

pytestmark = pytest.mark.integration


def one(conn: psycopg.Connection[Any], sql: str, *params: Any) -> Any:
    row = conn.execute(sql, list(params)).fetchone()
    assert row is not None
    return next(iter(row.values()))


# ---------------------------------------------------------------- data tests


def test_every_raw_line_is_loaded_or_quarantined_with_the_planted_reason(
    pipeline: dict[str, Any], owner: psycopg.Connection[Any]
) -> None:
    m = pipeline["manifest"]
    assert pipeline["main"]["rows_total"] == m["listings"]["main"]
    assert pipeline["main"]["rows_loaded"] == m["loaded_main"]
    assert pipeline["main"]["quarantine_reasons"] == {k: v for k, v in m["planted_main"].items() if v}
    assert pipeline["late"]["quarantine_reasons"] == m["planted_late"]
    for f in owner.execute("SELECT * FROM raw_file").fetchall():
        loaded = one(owner, "SELECT count(*) FROM listing WHERE raw_sha = %s", f["sha256"])
        quarantined = one(owner, "SELECT count(*) FROM quarantine WHERE raw_sha = %s", f["sha256"])
        assert (loaded, quarantined) == (f["rows_loaded"], f["rows_quarantined"])
        assert f["rows_total"] == loaded + quarantined


def test_listings_are_unique_and_every_listing_has_exactly_one_feature_row(
    pipeline: dict[str, Any], owner: psycopg.Connection[Any]
) -> None:
    assert one(owner, "SELECT count(*) - count(DISTINCT (source_id, listing_id)) FROM listing") == 0
    assert (
        one(
            owner,
            "SELECT count(*) FROM listing l LEFT JOIN listing_features f USING (source_id, listing_id) WHERE f.listing_id IS NULL",
        )
        == 0
    )
    assert (
        one(
            owner,
            "SELECT count(*) FROM listing_features f LEFT JOIN listing l USING (source_id, listing_id) WHERE l.listing_id IS NULL",
        )
        == 0
    )
    assert (
        one(
            owner,
            "SELECT count(*) FROM listing_features f JOIN listing l USING (source_id, listing_id) WHERE f.posted_day <> l.posted_day",
        )
        == 0
    )
    # quarantined rows never leak into listings
    assert (
        one(
            owner, "SELECT count(*) FROM quarantine q JOIN listing l ON l.raw_sha = q.raw_sha AND l.line_no = q.line_no"
        )
        == 0
    )


def test_distribution_invariants(pipeline: dict[str, Any], owner: psycopg.Connection[Any]) -> None:
    s = owner.execute(
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY price) AS median_price, avg((condition IS NULL)::int) AS no_condition,"
        " avg((odometer IS NULL)::int) AS no_odometer, avg(spec_matched::int) AS spec_matched, avg((vin IS NULL)::int) AS no_vin,"
        " min(age_years) AS min_age, max(age_years) AS max_age"
        " FROM listing JOIN listing_features USING (source_id, listing_id)"
    ).fetchone()
    assert s is not None
    assert 8_000 < s["median_price"] < 30_000
    assert 0.35 < s["no_condition"] < 0.47  # planted at 41%
    assert s["no_odometer"] < 0.03
    assert s["spec_matched"] > 0.85
    assert 0.3 < s["no_vin"] < 0.45
    assert s["min_age"] >= -1 and s["max_age"] < 33
    # relistings collapse into vehicles: the generator posts ~45% of cars more than once
    listings, vehicles = (
        one(owner, "SELECT count(*) FROM listing"),
        one(owner, "SELECT count(DISTINCT vehicle_key) FROM listing"),
    )
    assert 0.55 < vehicles / listings < 0.85


def test_reingesting_the_same_bytes_is_a_no_op(
    pipeline: dict[str, Any], settings: Settings, owner: psycopg.Connection[Any]
) -> None:
    before = one(owner, "SELECT count(*) FROM listing")
    again = ingest.ingest(settings, pipeline["dir"] / "listings.csv", "synthetic", "synthetic")
    assert again["skipped"] and one(owner, "SELECT count(*) FROM listing") == before


def test_raw_files_are_preserved_immutably_by_content_hash(pipeline: dict[str, Any], settings: Settings) -> None:
    for result in (pipeline["main"], pipeline["late"]):
        kept = settings.raw_dir / f"{result['sha256']}.csv"
        assert ingest.sha256_file(kept) == result["sha256"]
        assert not os.access(kept, os.W_OK)


def test_a_late_file_rebuilds_only_the_partitions_it_touched(
    pipeline: dict[str, Any], settings: Settings, tmp_path: Path, owner: psycopg.Connection[Any]
) -> None:
    assert features.build(settings, "synthetic")["rebuilt"] == []  # nothing changed, nothing rebuilt
    late = tmp_path / "two_days_late.csv"
    with (pipeline["dir"] / "listings_next.csv").open(encoding="utf-8") as src, late.open("w", encoding="utf-8") as dst:
        header = src.readline()
        dst.write(header)
        rows = [line for line in src if "2021-05-04T" in line or "2021-05-06T" in line][:40]
        dst.writelines(rows)
    ingest.ingest(settings, late, "synthetic", "synthetic")
    rebuilt = features.build(settings, "synthetic")["rebuilt"]
    assert set(rebuilt) <= {"2021-05-04", "2021-05-06"} and rebuilt
    assert (
        one(
            owner,
            "SELECT count(*) FROM listing l LEFT JOIN listing_features f USING (source_id, listing_id) WHERE f.listing_id IS NULL",
        )
        == 0
    )


# ---------------------------------------------------------------- model tests


@pytest.fixture(scope="module")
def model(pipeline: dict[str, Any], owner_module: psycopg.Connection[Any]) -> dict[str, Any]:
    row = owner_module.execute("SELECT * FROM model_version WHERE id = %s", [pipeline["trained"]["model"]]).fetchone()
    assert row is not None
    return dict(row)


@pytest.fixture(scope="module")
def owner_module(database: dict[str, str]) -> Any:
    with psycopg.connect(database["owner"], row_factory=psycopg.rows.dict_row, autocommit=True) as conn:
        yield conn


def test_training_smoke_split_is_temporal_and_vehicles_never_cross_splits(model: dict[str, Any]) -> None:
    assert model["status"] == "complete"
    split, audit = model["split"], model["audit"]
    assert split["train"]["to"] <= split["val"]["from"] and split["val"]["to"] <= split["test"]["from"]
    n = split["train"]["n"] + split["val"]["n"] + split["test"]["n"]
    assert abs(split["train"]["n"] / n - 0.6) < 0.01 and abs(split["test"]["n"] / n - 0.2) < 0.01
    assert audit["problems"] == [] and set(audit["vehicles_shared_between_splits"].values()) == {0}
    assert split["listings_collapsed_into_vehicles"] > 0


def test_evaluation_regression_gate(model: dict[str, Any]) -> None:
    """Fails on a meaningful metric drop. The generator's noise alone puts the floor near 9.4% median error."""
    test = model["metrics"]["test"]
    assert test["xgboost"]["median_ape"] < 0.13, test["xgboost"]  # measured 0.117 at seed 23; noise floor 0.094
    assert test["xgboost"]["median_ape"] < test["linear"]["median_ape"] < test["heuristic"]["median_ape"]
    assert model["metrics"]["xgboost_vs_linear"]["p_better"] >= 0.95
    assert 0.74 <= model["metrics"]["interval"]["coverage_test"] <= 0.86  # an 80% interval, measured
    assert model["gate"]["passed"]


def test_error_is_reported_per_price_band_and_age_band_for_every_learner(
    model: dict[str, Any], owner: psycopg.Connection[Any]
) -> None:
    rows = owner.execute(
        "SELECT learner, dimension, sum(n) AS n, count(*) AS bands FROM band_error WHERE model_id = %s GROUP BY 1, 2",
        [model["id"]],
    ).fetchall()
    by = {(r["learner"], r["dimension"]): r for r in rows}
    total = model["split"]["test"]["n"]
    for learner in ("heuristic", "linear", "xgboost"):
        for dimension in ("overall", "price_band", "age_band"):
            assert by[(learner, dimension)]["n"] == total  # bands partition the test set: no car lost or counted twice
        assert by[(learner, "price_band")]["bands"] >= 5


def test_importance_is_recorded_per_fold_and_stable(model: dict[str, Any], owner: psycopg.Connection[Any]) -> None:
    folds = one(owner, "SELECT count(DISTINCT fold) FROM feature_importance WHERE model_id = %s", model["id"])
    assert folds == model["metrics"]["stability"]["folds"] >= 3
    assert model["metrics"]["stability"]["rank_correlation_min"] > 0.6
    top = owner.execute(
        "SELECT feature FROM feature_importance WHERE model_id = %s AND fold = 1 ORDER BY rank LIMIT 4", [model["id"]]
    ).fetchall()
    # Planted spread in log price: model 0.29 > age 0.18 > mileage 0.12. Cylinders, a proxy for the model, shares
    # some of that credit, so age and mileage are asked for in the top four rather than in fixed places.
    ranked = [r["feature"] for r in top]
    assert ranked[0] == "model" and {"age_years", "odometer"} <= set(ranked), ranked


def test_applicability_flags_cars_the_model_gets_wrong_more_often(model: dict[str, Any]) -> None:
    by = model["domain"]["by_verdict"]
    assert by["in_domain"]["share"] > 0.9
    flagged = [by[k] for k in ("widened", "refused") if k in by]
    assert flagged and max(f["median_ape"] for f in flagged) > by["in_domain"]["median_ape"]


def test_inference_contract_and_explanations_add_up(
    pipeline: dict[str, Any], model: dict[str, Any], settings: Settings
) -> None:
    from carprice import valuation
    from carprice.features import Reference

    artifact = train.load_artifact(settings, model["artifact_file"], model["artifact_sha256"])
    assert set(artifact) >= {
        "xgboost",
        "linear",
        "heuristic",
        "categories",
        "conformal",
        "domain",
        "features",
        "data_end",
    }
    assert artifact["features"] == FEATURES
    with db.connect(settings.batch_database_url) as conn:
        ref = Reference(conn)
    out = valuation.value(
        artifact, {"make": "toyota", "model": "camry xle", "year": 2016, "odometer": 70_000, "condition": "good"}, ref
    )
    assert out["applicability"]["verdict"] == "in_domain"
    e = out["estimate"]
    assert e["low"] < e["value"] < e["high"] and 5_000 < e["value"] < 30_000
    check = out["explanation_check"]
    assert check["base_times_drivers"] == pytest.approx(check["estimate"], rel=1e-4)
    # the shown numbers are rounded (base to $100, steps to $1); unrounded they add up exactly (checked above)
    assert abs(out["base_value"] + sum(d["dollars"] for d in out["drivers"]) - check["estimate"]) < 60
    refused = valuation.value(artifact, {"make": "lamborghini", "model": "aventador", "year": 2019}, ref)
    assert refused["applicability"]["verdict"] == "refused" and refused["estimate"] is None


def test_the_model_tracks_the_planted_price(
    pipeline: dict[str, Any], model: dict[str, Any], settings: Settings
) -> None:
    """Older and higher-mileage versions of the same car must be valued lower: the direction a human would check."""
    from carprice import valuation
    from carprice.features import Reference

    artifact = train.load_artifact(settings, model["artifact_file"], model["artifact_sha256"])
    with db.connect(settings.batch_database_url) as conn:
        ref = Reference(conn)
    car = {"make": "honda", "model": "accord ex", "year": 2017, "odometer": 50_000, "condition": "excellent"}
    base = valuation.value(artifact, car, ref)["estimate"]["value"]
    older = valuation.value(artifact, {**car, "year": 2011, "odometer": 120_000}, ref)["estimate"]["value"]
    worse = valuation.value(artifact, {**car, "condition": "fair"}, ref)["estimate"]["value"]
    assert older < base * 0.8 and worse < base


def test_a_tampered_artifact_is_refused(model: dict[str, Any], settings: Settings, tmp_path: Path) -> None:
    path = settings.artifact_dir / model["artifact_file"]
    backup = tmp_path / "artifact.bak"
    shutil.copyfile(path, backup)
    try:
        path.chmod(0o644)
        with path.open("ab") as fh:
            fh.write(b"tampered")
        with pytest.raises(ValueError, match="SHA-256"):
            train.load_artifact(settings, model["artifact_file"], model["artifact_sha256"])
    finally:
        shutil.copyfile(backup, path)


def test_too_little_data_is_refused_not_modelled(tmp_path: Path) -> None:
    from carprice import synth

    with temporary_database() as urls:
        s = make_settings(urls, tmp_path)
        out = tmp_path / "tiny"
        synth.generate(out, 600, seed=3)
        features.load_specs(s, out / "specs.csv")
        ingest.ingest(s, out / "listings.csv", "synthetic", "synthetic")
        features.build(s, "synthetic")
        with pytest.raises(SystemExit, match="training refused"):
            train.train(s, "synthetic", quick=True)
        with psycopg.connect(urls["owner"], row_factory=psycopg.rows.dict_row) as conn:
            assert one(conn, "SELECT status FROM model_version") == "failed"


# ---------------------------------------------------------------- drift and scheduled retraining


def test_market_drift_is_detected_and_triggers_a_retrain_that_is_then_served(
    pipeline: dict[str, Any], settings: Settings, tmp_path: Path, owner: psycopg.Connection[Any]
) -> None:
    from datetime import timedelta

    quiet = monitor.check(settings, "synthetic")
    assert not quiet["degraded"]  # only a few late listings after the data ended: nothing to act on
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    shutil.copyfile(pipeline["dir"] / "listings_next.csv", inbox / "listings_next.csv")
    served_before = monitor.served(owner, one(owner, "SELECT id FROM source WHERE name = 'synthetic'"))
    assert served_before is not None
    result = monitor.tick(settings, "synthetic", inbox, retrain_after=timedelta(days=365))
    drift = result["drift"]
    assert result["ingested"] == ["listings_next.csv"]
    assert drift["degraded"] and drift["n"] > 1000
    assert drift["bias"] < -0.04  # asking prices rose 4-12%, so the old model now prices too low
    assert drift["psi"]["price"] > 0
    assert result["trained"] is not None and result["trained"]["status"] == "complete", (
        result["trained"] and result["trained"]["gate"]
    )
    check = owner.execute("SELECT * FROM drift_check WHERE id = %s", [drift["check_id"]]).fetchone()
    assert check is not None and check["action"] == "retrained"
    now_served = monitor.served(owner, served_before["source_id"])
    assert now_served is not None and now_served["id"] != served_before["id"] and now_served["trigger"] == "drift"
    # the retrained model has seen the new market: checked again, it is not degraded
    assert not monitor.check(settings, "synthetic")["degraded"]


def test_a_second_scheduler_waits_for_the_first(settings: Settings, database: dict[str, str]) -> None:
    from datetime import timedelta

    with psycopg.connect(database["owner"], autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", [monitor.LOCK])
        try:
            assert monitor.tick(settings, "synthetic", None, timedelta(days=365)) == {
                "skipped": "another tick holds the lock"
            }
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", [monitor.LOCK])


# ---------------------------------------------------------------- failure injection: kill -9 mid-processing


def _run_killed(settings: Settings, point: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ | {
        "CARPRICE_FAULT": point, "CARPRICE_ENV": "dev", "CARPRICE_DATA_DIR": str(settings.data_dir),
        "CARPRICE_DATABASE_URL": settings.api_database_url, "CARPRICE_BATCH_DATABASE_URL": settings.batch_database_url,
        "CARPRICE_LOG_LEVEL": "WARNING",
    }  # fmt: skip
    return subprocess.run(
        [sys.executable, "-m", "carprice", *args], env=env, cwd=ROOT, capture_output=True, text=True, timeout=600
    )


def test_a_worker_killed_mid_ingest_leaves_nothing_and_a_rerun_loads_exactly_once(tmp_path: Path) -> None:
    from carprice import synth

    with temporary_database() as urls:
        s = make_settings(urls, tmp_path)
        out = tmp_path / "gen"
        manifest = synth.generate(out, 3_000, seed=5)
        killed = _run_killed(
            s, "ingest:mid-copy", "ingest", str(out / "listings.csv"), "--source", "synthetic", "--kind", "synthetic"
        )
        assert killed.returncode == 137
        with psycopg.connect(urls["owner"], row_factory=psycopg.rows.dict_row) as conn:
            assert one(conn, "SELECT count(*) FROM listing") == 0
            assert one(conn, "SELECT count(*) FROM raw_file") == 0
            assert one(conn, "SELECT count(*) FROM quarantine") == 0
        again = ingest.ingest(s, out / "listings.csv", "synthetic", "synthetic")
        assert again["rows_loaded"] == manifest["loaded_main"]
        assert ingest.ingest(s, out / "listings.csv", "synthetic", "synthetic")["skipped"]


def test_a_worker_killed_mid_feature_build_resumes_without_duplicates(tmp_path: Path) -> None:
    from carprice import synth

    with temporary_database() as urls:
        s = make_settings(urls, tmp_path)
        out = tmp_path / "gen"
        synth.generate(out, 3_000, seed=6)
        features.load_specs(s, out / "specs.csv")
        ingest.ingest(s, out / "listings.csv", "synthetic", "synthetic")
        killed = _run_killed(s, "features:after-first-partition", "features", "--source", "synthetic")
        assert killed.returncode == 137
        with psycopg.connect(urls["owner"], row_factory=psycopg.rows.dict_row) as conn:
            assert one(conn, "SELECT count(*) FROM partition_build") == 1  # one partition committed before the kill
            listings = one(conn, "SELECT count(*) FROM listing")
        resumed = features.build(s, "synthetic")
        assert len(resumed["rebuilt"]) == resumed["partitions"] - 1  # the committed partition is not redone
        with psycopg.connect(urls["owner"], row_factory=psycopg.rows.dict_row) as conn:
            assert one(conn, "SELECT count(*) FROM listing_features") == listings
            assert one(conn, "SELECT count(*) - count(DISTINCT listing_id) FROM listing_features") == 0


def test_a_trainer_killed_before_persisting_never_changes_what_is_served(
    pipeline: dict[str, Any], settings: Settings, owner: psycopg.Connection[Any]
) -> None:
    source_id = one(owner, "SELECT id FROM source WHERE name = 'synthetic'")
    before = monitor.served(owner, source_id)
    killed = _run_killed(settings, "train:before-persist", "train", "--source", "synthetic", "--quick")
    assert killed.returncode == 137
    after = monitor.served(owner, source_id)
    assert before is not None and after is not None and after["id"] == before["id"]
    stuck = owner.execute("SELECT * FROM model_version WHERE status = 'running'").fetchall()
    assert len(stuck) == 1 and one(owner, "SELECT count(*) FROM band_error WHERE model_id = %s", stuck[0]["id"]) == 0
    owner.execute("UPDATE model_version SET started_at = now() - interval '7 hours' WHERE id = %s", [stuck[0]["id"]])
    with db.connect(settings.batch_database_url) as conn:  # what the next training run does first
        assert train.abandon_stale(conn, source_id) == 1
    assert one(owner, "SELECT status FROM model_version WHERE id = %s", stuck[0]["id"]) == "failed"


def test_an_unreachable_database_is_retried_with_capped_backoff_then_fails_clearly() -> None:
    import time

    started = time.perf_counter()
    with pytest.raises(SystemExit, match="unreachable after 3 attempts"):
        db.connect("postgresql://nobody@127.0.0.1:9/none", delays=(0.1, 0.2))
    assert time.perf_counter() - started < 40  # a refused connection takes a few seconds per attempt on Windows


# ---------------------------------------------------------------- integrity held by the database itself


@pytest.mark.parametrize(
    ("sql", "constraint"),
    [
        (
            "UPDATE listing SET price = 0 WHERE listing_id = (SELECT min(listing_id) FROM listing)",
            "listing_price_check",
        ),
        (
            "UPDATE listing SET year = 1975 WHERE listing_id = (SELECT min(listing_id) FROM listing)",
            "listing_year_check",
        ),
        (
            "UPDATE listing SET vin = 'ABC' WHERE listing_id = (SELECT min(listing_id) FROM listing)",
            "listing_vin_check",
        ),
        (
            "UPDATE raw_file SET rows_loaded = rows_loaded + 1 WHERE sha256 = (SELECT min(sha256) FROM raw_file)",
            "raw_file_check",
        ),
    ],
)
def test_integrity_is_enforced_by_constraints_not_only_by_code(
    pipeline: dict[str, Any], owner: psycopg.Connection[Any], sql: str, constraint: str
) -> None:
    with pytest.raises(psycopg.errors.CheckViolation) as err:
        owner.execute(sql)
    assert constraint in str(err.value)


@pytest.mark.parametrize(
    ("role", "statement", "allowed"),
    [
        ("api", "SELECT count(*) FROM listing", True),
        (
            "api",
            "INSERT INTO valuation (id, idempotency_key, request_hash, model_id, request, response) SELECT gen_random_uuid(), 'k-' || gen_random_uuid(), repeat('a', 64), id, '{}', '{}' FROM model_version LIMIT 1",
            True,
        ),
        ("api", "UPDATE model_version SET status = status WHERE false", True),
        ("api", "UPDATE model_version SET metrics = '{}' WHERE false", False),
        ("api", "DELETE FROM listing WHERE false", False),
        ("api", "INSERT INTO source (name, kind) VALUES ('x', 'real')", False),
        ("batch", "DELETE FROM listing WHERE false", True),
        ("batch", "ANALYZE listing", True),
        ("batch", "DROP TABLE valuation", False),
        ("batch", "ALTER TABLE listing ADD COLUMN x int", False),
    ],
)
def test_least_privilege(
    pipeline: dict[str, Any], database: dict[str, str], role: str, statement: str, allowed: bool
) -> None:
    with psycopg.connect(database[role], autocommit=True) as conn:
        if allowed:
            conn.execute(statement)
        else:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_migrations_roll_back_and_forward() -> None:
    with temporary_database(migrate=False) as urls:
        alembic(urls["owner"], "upgrade", "head")
        alembic(urls["owner"], "downgrade", "base")
        with psycopg.connect(urls["owner"]) as conn:
            assert conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            ).fetchone() == (0,)
        alembic(urls["owner"], "upgrade", "head")
        with psycopg.connect(urls["owner"]) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0005",)


def test_the_frame_is_the_same_for_training_and_serving(pipeline: dict[str, Any], settings: Settings) -> None:
    """Training/serving skew check: a listing framed from the database and the same car framed from an API request
    give the model identical inputs."""
    from carprice import valuation
    from carprice.features import Reference

    with db.connect(settings.batch_database_url) as conn:
        df = train.load_vehicles(conn, one(conn, "SELECT id FROM source WHERE name = 'synthetic'"))
        ref = Reference(conn)
    row = df.dropna(subset=["odometer", "condition", "fuel"]).iloc[0]
    _, cats = frame(df)
    request = {
        k: (None if isinstance(row[k], float) and np.isnan(row[k]) else row[k])
        for k in (
            "make",
            "year",
            "odometer",
            "condition",
            "fuel",
            "title_status",
            "transmission",
            "drive",
            "size",
            "body_type",
            "paint_color",
            "state",
            "lat",
            "lon",
        )
    }
    request["model"] = row["model_base"] + (" " + row["trim"] if isinstance(row["trim"], str) else "")
    request["year"], request["odometer"] = int(row["year"]), int(row["odometer"])
    served = frame(valuation.row(request, row["posted_at"].to_pydatetime(), ref), cats)[0].iloc[0]
    stored = frame(df.iloc[[df.index.get_loc(row.name)]], cats)[0].iloc[0]
    for c in FEATURES:
        if c in ("cylinders",):  # the listing's own cylinders vs the spec's: same unless the seller typed one
            continue
        a, b = served[c], stored[c]
        assert (a == b) or (isinstance(a, float) and np.isnan(a) and np.isnan(b)) or abs(float(a) - float(b)) < 1e-6, c
