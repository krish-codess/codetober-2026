import datetime as dt

import pytest

from tant.cells import parse_cell, split_note


@pytest.mark.parametrize(
    ("raw", "kind", "value", "unit"),
    [
        ("1,234", "int", 1234, None),
        ("(1,234)", "int", -1234, None),  # accounting negative
        ("−5", "int", -5, None),  # unicode minus
        ("$1,204.50", "float", 1204.5, "USD"),
        ("45%", "int", 45, "percent"),
        ("3rd", "int", 3, None),  # ordinal is a plain integer
        ("12 km", "int", 12, "km"),
        ("..........", "null", None, None),
        ("(X)", "null", None, None),
        ("—", "null", None, None),
        ("n/a", "null", None, None),
        ("January 26, 1995", "date", dt.date(1995, 1, 26), None),
        ("Italy", "text", "Italy", None),
        (1160.0, "int", 1160, None),
        (12.5, "float", 12.5, None),
        (None, "null", None, None),
    ],
)
def test_parse_cell(raw, kind, value, unit):
    p = parse_cell(raw)
    assert (p.kind, p.value, p.unit) == (kind, value, unit)


def test_currency_with_magnitude_suffix_stays_text():
    assert parse_cell("$5 m").kind == "text"


def test_unbalanced_parenthesis_is_not_a_negative():
    assert parse_cell("(12").kind == "text"


@pytest.mark.parametrize(
    ("raw", "text", "note"),
    [("2024 (42)", "2024", "42"), ("1,204 (r)", "1,204", "r"), ("Total[3]", "Total", None), ("Value*", "Value", "*")],
)
def test_footnotes_are_split_off(raw, text, note):
    assert split_note(raw) == (text, note)


def test_footnote_marker_keeps_the_value_numeric():
    p = parse_cell("1,204 (p)")
    assert (p.kind, p.value, p.note) == ("int", 1204, "p")
