"""Unit tests for the business rules: validation, model-text parsing, features, evaluation, applicability, the
explanation arithmetic. No database."""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest
from hypothesis import given
from hypothesis import strategies as st

from carprice import evaluate, ingest
from carprice.domain import Applicability
from carprice.features import parse_model, tokens
from carprice.ingest import Reject, normalize
from carprice.model import FEATURES, Heuristic, frame, waterfall

GOOD = {
    "id": "7301", "price": "12500", "year": "2015.0", "manufacturer": "toyota", "model": "camry le", "condition": "good",
    "cylinders": "4 cylinders", "fuel": "gas", "odometer": "84000", "title_status": "clean", "transmission": "automatic",
    "VIN": "4T1BF1FK5FU123456", "drive": "fwd", "size": "mid-size", "type": "sedan", "paint_color": "white",
    "state": "tx", "region": "houston", "lat": "29.7", "long": "-95.3", "posting_date": "2021-04-19T08:13:16-0600",
}  # fmt: skip


def bad(**changes: str) -> str:
    with pytest.raises(Reject) as rejected:
        normalize({**GOOD, **changes})
    return str(rejected.value)


# ---------------------------------------------------------------- validation contract


def test_a_clean_row_is_normalised() -> None:
    out = normalize(GOOD)
    assert out["price"] == 12500 and out["year"] == 2015 and out["cylinders"] == 4 and out["odometer"] == 84000
    assert out["posted_at"] == datetime(2021, 4, 19, 14, 13, 16, tzinfo=UTC)
    assert out["vehicle_key"] == "vin:4T1BF1FK5FU123456"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"price": "0"}, "price_placeholder"),
        ({"price": "123"}, "price_placeholder"),
        ({"price": "3736928711"}, "price_out_of_scope"),
        ({"price": "call"}, "invalid_price"),
        ({"price": ""}, "missing_price"),
        ({"year": ""}, "missing_year"),
        ({"year": "1972"}, "year_out_of_scope"),
        ({"year": "2023"}, "invalid_year"),  # posted in 2021: a 2023 model did not exist yet
        ({"manufacturer": "", "model": "thing"}, "missing_make"),
        ({"manufacturer": "yugo"}, "invalid_manufacturer"),
        ({"model": "unknown"}, "missing_model"),
        ({"posting_date": ""}, "missing_posting_date"),
        ({"posting_date": "yesterday"}, "invalid_posting_date"),
        ({"odometer": "-5"}, "invalid_odometer"),
        ({"condition": "mint-ish"}, "invalid_condition"),
        ({"cylinders": "20 cylinders"}, "invalid_cylinders"),
        ({"id": ""}, "missing_id"),
    ],
)
def test_each_unusable_row_is_quarantined_with_its_reason(changes: dict[str, str], reason: str) -> None:
    assert bad(**changes) == reason


def test_a_row_with_the_wrong_number_of_cells_is_malformed() -> None:
    with pytest.raises(Reject, match="malformed_row"):
        normalize({**GOOD, None: ["stray"]})  # type: ignore[dict-item]  # what csv.DictReader produces for an extra cell


def test_known_format_variants_are_normalised_not_rejected() -> None:
    out = normalize(
        {
            **GOOD,
            "price": "$12,500",
            "manufacturer": "  Chevy ",
            "posting_date": "04/30/2021 18:32",
            "type": "SUV",
            "cylinders": "6",
        }
    )
    assert out["price"] == 12500 and out["make"] == "chevrolet" and out["body_type"] == "suv" and out["cylinders"] == 6
    assert out["posted_at"] == datetime(2021, 4, 30, 18, 32, tzinfo=UTC)


def test_a_make_typed_into_the_model_is_recovered() -> None:
    out = normalize({**GOOD, "manufacturer": "", "model": "Land Rover discovery sport"})
    assert out["make"] == "land rover" and out["model"] == "discovery sport"


def test_placeholder_features_become_unknown_not_rejections() -> None:
    for odometer in ("0", "1", "1111111", "9999999"):
        out = normalize({**GOOD, "odometer": odometer})
        assert out["odometer"] is None and out["odometer_suspect"]
    out = normalize({**GOOD, "VIN": "12345", "lat": "0", "long": "0", "condition": ""})
    assert out["vin"] is None and out["lat"] is None and out["condition"] is None


def test_the_same_car_gets_the_same_key_and_round_odometers_identify_nothing() -> None:
    no_vin = {**GOOD, "VIN": "", "odometer": "84213"}
    a = normalize({**no_vin, "id": "1"})
    b = normalize({**no_vin, "id": "2", "region": "dallas"})
    assert a["vehicle_key"] == b["vehicle_key"] and a["vehicle_key"].startswith("fp:")
    c = normalize({**no_vin, "id": "3", "odometer": "100000"})
    d = normalize({**no_vin, "id": "4", "odometer": "100000"})
    assert c["vehicle_key"] != d["vehicle_key"]


@given(st.dictionaries(st.sampled_from(list(GOOD)), st.text(max_size=30)))
def test_any_row_either_loads_or_is_rejected_with_a_reason(changes: dict[str, str]) -> None:
    try:
        out = normalize({**GOOD, **changes})
    except Reject as rejected:
        assert str(rejected)
    else:
        assert 500 <= out["price"] <= 250_000 and out["year"] >= 1990 and out["make"] in ingest.MAKES


# ---------------------------------------------------------------- model text


def test_model_text_is_read_against_the_reference_names() -> None:
    bases = {("grand", "cherokee"), ("silverado",), ("f150",), ("3", "series"), ("crv",)}
    assert parse_model("jeep", "Grand Cherokee Limited 4x4", bases) == ("grand cherokee", "grand cherokee", "limited")
    assert parse_model("chevrolet", "silverado 1500 lt crew", bases) == ("silverado 1500", "silverado", "lt")
    assert parse_model("ford", "F-150 XLT SuperCrew", bases) == ("f150", "f150", "xlt")
    assert parse_model("bmw", "328i xDrive", bases) == ("3 series", "3 series", "xdrive")
    assert parse_model("honda", "CR-V EX-L", bases)[0] == "crv"
    assert parse_model("ford", "super duty f-250", bases)[0] == "f250"
    assert parse_model("nissan", "2014 altima s", set()) == ("altima", None, "s")
    assert tokens("Town & Country") == ["town", "and", "country"]


# ---------------------------------------------------------------- evaluation


def test_bands_cover_every_price_and_errors_are_per_band() -> None:
    price = np.array([3000, 7000, 15000, 25000, 50000, 90000], float)
    groups = evaluate.band_of(price, evaluate.PRICE_BANDS)
    assert list(groups) == [b[2] for b in evaluate.PRICE_BANDS]
    rows = evaluate.band_table(price, price * 1.1, groups, [b[2] for b in evaluate.PRICE_BANDS])
    assert [round(r["median_ape"], 6) for r in rows] == [0.1] * 6
    assert rows[0]["mae"] == pytest.approx(300) and rows[-1]["mae"] == pytest.approx(9000)


def test_conformal_intervals_cover_what_they_claim_on_fresh_data() -> None:
    rng = np.random.default_rng(1)
    truth = rng.normal(9.5, 0.6, 40_000)
    predicted = truth + rng.normal(0, 0.2, 40_000)  # unbiased model, 20% log error
    c = evaluate.Conformal().fit(predicted[:20_000], truth[:20_000])
    lo, hi = c.interval(predicted[20_000:])
    coverage = np.mean((np.exp(truth[20_000:]) >= lo) & (np.exp(truth[20_000:]) <= hi))
    assert 0.78 <= coverage <= 0.82
    wlo, whi = c.interval(predicted[20_000:], 2.0)
    assert np.all(wlo <= lo) and np.all(whi >= hi)


def test_paired_bootstrap_prefers_the_better_predictions() -> None:
    rng = np.random.default_rng(2)
    price = rng.uniform(2000, 40000, 3000)
    good, worse = price * rng.lognormal(0, 0.1, 3000), price * rng.lognormal(0, 0.2, 3000)
    out = evaluate.paired_bootstrap(price, good, worse)
    assert out["p_better"] > 0.99 and out["ci95"][0] > 0


def test_the_leakage_audit_catches_a_car_in_two_splits_and_time_travel() -> None:
    n = 100
    splits = pd.Series(["train"] * 60 + ["val"] * 20 + ["test"] * 20)
    posted = pd.Series(pd.date_range("2021-04-01", periods=n, freq="h", tz="UTC"))
    keys = pd.Series([f"vin:{i}" for i in range(n)])
    X = pd.DataFrame({"age_years": np.arange(n, dtype=float)})
    y = np.random.default_rng(0).normal(size=n)
    assert evaluate.leakage_audit(splits, posted, keys, X, y, ["age_years"])["problems"] == []
    keys[90] = "vin:3"
    posted[10] = posted[95]
    problems = evaluate.leakage_audit(splits, posted, keys, X, y, ["age_years", "price"])["problems"]
    assert any("train/test" in p for p in problems) and any("posted after" in p for p in problems)
    assert any("identifier or target" in p for p in problems)
    proxy = evaluate.leakage_audit(
        splits.iloc[:60], posted.iloc[:60], keys.iloc[:60], pd.DataFrame({"leak": y[:60] * 2}), y[:60], ["leak"]
    )
    assert any("correlates" in p for p in proxy["problems"])


def test_stability_is_one_for_identical_folds_and_drops_when_ranks_swap() -> None:
    same = evaluate.stability([{"a": 3.0, "b": 2.0, "c": 1.0}] * 3)
    assert same["rank_correlation_min"] == pytest.approx(1.0)
    swapped = evaluate.stability([{"a": 3.0, "b": 2.0, "c": 1.0}, {"a": 1.0, "b": 2.0, "c": 3.0}])
    assert swapped["rank_correlation_min"] == pytest.approx(-1.0) and swapped["features"]["a"]["worst_rank"] == 3


# ---------------------------------------------------------------- learners, applicability, explanation


def _cars(n: int, seed: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    makes = rng.choice(["toyota", "honda", "ford"], n)
    return pd.DataFrame(
        {
            "make": makes, "model_base": np.where(makes == "ford", "f150", "camry"), "age_years": rng.uniform(0, 15, n),
            "odometer": rng.uniform(5_000, 200_000, n), "miles_per_year": rng.uniform(5_000, 15_000, n),
            "condition_rank": rng.integers(0, 6, n).astype(float), "cylinders": 4.0, "lat": 30.0, "lon": -95.0,
            "spec_displacement_l": 2.5, "spec_combined_mpg": 30.0, "trim": None, "fuel": "gas", "title_status": "clean",
            "transmission": "automatic", "drive": "fwd", "size": None, "body_type": "sedan", "paint_color": None,
            "state": "tx", "spec_class": "Midsize Cars", "powertrain": "combustion",
        }
    )  # fmt: skip


def test_categories_unseen_in_training_become_the_rare_level() -> None:
    X, cats = frame(_cars(200))
    other = _cars(5)
    other["make"] = "tesla"
    X2, _ = frame(other, cats)
    assert list(X.columns) == FEATURES
    assert set(X2["make"].astype(str)) == {"__rare__"}


def test_the_heuristic_backs_off_from_model_and_year_to_make_to_everything() -> None:
    X, cats = frame(_cars(600))
    y = np.log(np.full(600, 10_000.0))
    h = Heuristic().fit(X, y)
    unseen = _cars(1)
    unseen["make"], unseen["model_base"] = "tesla", "model 3"
    assert np.exp(h.predict(frame(unseen, cats)[0]))[0] == pytest.approx(10_000)


def test_applicability_refuses_unknown_makes_and_widens_rare_models() -> None:
    train = _cars(3000)
    X, cats = frame(train)
    y = np.log(20_000 * np.exp(-0.1 * train["age_years"].to_numpy()))
    domain = Applicability(sample=2000).fit(X, y, frame(_cars(500, 1), cats)[0])
    ordinary = domain.assess(frame(_cars(20, 2), cats)[0])
    assert sum(v["verdict"] == "in_domain" for v in ordinary) >= 18
    odd = _cars(3, 3)
    odd.loc[0, "make"] = "ferrari"
    odd.loc[1, "odometer"] = 900_000
    odd.loc[2, "model_base"] = "corolla"  # a make it knows, a model it does not
    v = domain.assess(frame(odd, cats)[0])
    assert v[0]["verdict"] == "refused" and v[1]["verdict"] == "refused"
    assert (
        v[2]["verdict"] == "widened"
        and v[2]["widen"] >= 2.0
        and {r["code"] for r in v[2]["reasons"]} >= {"unknown_model"}
    )


def test_the_waterfall_adds_up_to_the_estimate_in_dollars() -> None:
    row = pd.Series({f: None for f in FEATURES} | {"age_years": 6.0, "odometer": 90_000.0, "make": "toyota"})
    contributions = np.zeros(len(FEATURES))
    contributions[FEATURES.index("age_years")] = -0.3
    contributions[FEATURES.index("odometer")] = -0.1
    contributions[FEATURES.index("make")] = 0.05
    base = math.log(15_000)
    drivers = waterfall(base, contributions, row)
    assert drivers[0].feature == "age_years" and drivers[0].value == "6.0 years"
    assert 15_000 + sum(d.dollars for d in drivers) == pytest.approx(math.exp(base + contributions.sum()))
