import json
from datetime import UTC, datetime

import pytest

from mim.contract import Rejected, parse_price_cents, validate_line

NOW = datetime(2026, 10, 1, tzinfo=UTC)
GOOD = {
    "source_system": "synthetic",
    "restaurant_key": "chicago-el-sol-00",
    "restaurant_name": "El Sol",
    "restaurant_type": "independent",
    "city": "Chicago",
    "cuisine": "mexican",
    "captured_at": "2020-03-14T10:00:00+00:00",
    "item_name": "Carne Asada Burrito",
    "price_text": "$8.95",
}


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("$8.95", 895),
        ("8.95", 895),
        ("8,95", 895),
        ("USD 8.95", 895),
        ("$ 8.95", 895),
        ("$8.95+", 895),
        ("9", 900),
        ("11.20", 1120),
        ("  $0.99 ", 99),
        ("$500.00", 50000),
    ],
)
def test_prices_that_are_prices(text: str, cents: int) -> None:
    assert parse_price_cents(text) == cents


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Market Price", "price_unparseable"),
        ("", "price_unparseable"),
        ("$-1.00", "price_unparseable"),
        ("8.9.5", "price_unparseable"),
        ("$4.00 - $6.00", "price_unparseable"),  # a range is not a price
        ("$8.5", "price_unparseable"),  # one decimal: 8.50 or a typo for 8.05? not ours to guess
        ("$0.00", "price_out_of_range"),
        ("$500.01", "price_out_of_range"),
    ],
)
def test_prices_that_are_not(text: str, reason: str) -> None:
    with pytest.raises(Rejected) as e:
        parse_price_cents(text)
    assert e.value.reason == reason


def test_a_good_line_passes_with_optional_fields_absent() -> None:
    rec, cents = validate_line(json.dumps(GOOD), NOW)
    assert cents == 895
    assert rec.description is None and rec.size is None and rec.section is None


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"item_name": "   "}, "schema:item_name:string_pattern_mismatch"),
        ({"city": None}, "schema:city:string_type"),
        ({"captured_at": "1999-12-31T00:00:00+00:00"}, "captured_at_out_of_range"),
        ({"captured_at": "2027-01-01T00:00:00+00:00"}, "captured_at_out_of_range"),
        ({"captured_at": "2020-03-14T10:00:00"}, "schema:captured_at:timezone_aware"),
        ({"source_system": "doordash"}, "schema:source_system:literal_error"),
        ({"restaurant_key": "Has Spaces"}, "schema:restaurant_key:string_pattern_mismatch"),
        ({"surprise": 1}, "schema:surprise:extra_forbidden"),
        ({"price_text": "Market Price"}, "price_unparseable"),
    ],
)
def test_bad_lines_are_rejected_with_a_stable_reason(change: dict, reason: str) -> None:
    with pytest.raises(Rejected) as e:
        validate_line(json.dumps({**GOOD, **change}), NOW)
    assert e.value.reason == reason


def test_a_missing_field_and_broken_json_are_rejected_not_raised() -> None:
    line = {k: v for k, v in GOOD.items() if k != "city"}
    with pytest.raises(Rejected) as e:
        validate_line(json.dumps(line), NOW)
    assert e.value.reason == "schema:city:missing"
    with pytest.raises(Rejected) as e:
        validate_line('{"truncated": ', NOW)
    assert e.value.reason == "invalid_json"
