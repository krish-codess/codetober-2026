"""The structure rules, on small grids shaped like the real files (Census, OMB, a quarterly statement)."""

from tant.extract import canonical_case, extract
from tant.grid import Grid


def one(grid: Grid):
    tables, rejected = extract(grid)
    assert not rejected, rejected
    assert len(tables) == 1
    return tables[0]


def census_like() -> Grid:
    # Title rows, two-row header with merged cells, leading dots for sub-parts, a footnote, a null code.
    cells = [
        ["Annual Estimates of the Resident Population: April 1, 2020 to July 1, 2022", None, None, None],
        ["Geographic Area", "Estimates Base", "Population Estimate (as of July 1)", None],
        [None, None, 2021, 2022],
        ["United States", 331000000, 332000000, 333000000],
        [".Alabama", 5024000, 5050000, 5073000],
        [".Alaska", 733000, 734000, "(X)"],
        ["(X) Not applicable.", None, None, None],
    ]
    merges = [(0, 0, 0, 3), (1, 2, 1, 3), (1, 0, 2, 0), (1, 1, 2, 1)]
    return Grid("NST", cells, merges)


def test_multi_row_header_with_merges_becomes_one_name_per_column_and_years_become_rows():
    t = one(census_like())
    names = [c.name for c in t.columns]
    assert names[:2] == ["Geographic Area", "Estimates Base"]
    assert "year" in names and "Population Estimate (as of July 1)" in names
    assert t.layout == "unpivoted" and t.header_rows == 2
    assert t.title.startswith("Annual Estimates")
    assert t.notes == ["(X) Not applicable."]
    rows = {(r[0], r[names.index("year")]): r[names.index("Population Estimate (as of July 1)")] for r in t.rows}
    assert rows[("Alabama", 2022)] == 5073000  # leading dots stripped from labels
    assert ("Alaska", 2022) not in rows or rows[("Alaska", 2022)] is None  # (X) is missing, not zero
    assert t.column("level").semantic == "level"
    assert t.column("is_total").semantic == "flag"


def test_unit_and_scale_come_from_the_title_and_are_not_applied_to_values():
    cells = [
        ["Table 1.1 - SUMMARY OF RECEIPTS", None, None],
        ["(in millions of dollars)", None, None],
        ["Year", "Receipts", "Outlays"],
        ["1901", 588.0, 525.0],
        ["1902", 562.0, "-"],
        ["TQ", 81232.0, 96011.0],
    ]
    t = one(Grid("Table", cells))
    receipts = t.column("Receipts")
    assert (receipts.dtype, receipts.unit, receipts.scale, receipts.unit_source) == ("int", "USD", 1e6, "title")
    assert t.rows[0][1] == 588  # published value, unscaled
    assert t.column("Year").dtype == "text"  # "TQ" is a label, never coerced to null
    assert t.column("Outlays").null_codes == {"-": 1}


def test_section_rows_inside_the_body_become_a_column_with_their_unit():
    cells = [
        ["Category", "1940", "1941", "1942"],
        ["In millions of current dollars:", None, None, None],
        ["Total outlays", 9468, 13653, 35137],
        ["National defense", 1660, 6435, 25658],
        ["As percentages of total outlays:", None, None, None],
        ["National defense", 17.5, 47.1, 73.0],
    ]
    t = one(Grid("T", cells))
    names = [c.name for c in t.columns]
    sec, unit, year, value = (names.index(n) for n in ("section", "unit", "year", "value"))
    defense = [r for r in t.rows if r[0] == "National defense" and r[year] == 1941]
    assert {(r[unit], r[value]) for r in defense} == {("USD", 6435), ("percent", 47.1)}
    assert all(r[sec] for r in t.rows)


def test_two_tables_on_one_sheet_are_split_and_the_second_keeps_the_sheet_title():
    cells = [
        ["Table H-8. Median Household Income by State", None, None],
        ["Current Dollars", None, None],
        ["State", "2025", "2024"],
        ["Alabama", 68410, 64840],
        ["Alaska", 102500, 89800],
        ["2025 Dollars", None, None],
        ["State", "2025", "2024"],
        ["Alabama", 68410, 66450],
        ["Alaska", 102500, 92030],
    ]
    tables, rejected = extract(Grid("h08", cells, [(5, 0, 5, 2)]))
    assert not rejected and len(tables) == 2
    assert tables[0].title.endswith("Current Dollars")
    assert tables[1].title.startswith("Table H-8") and tables[1].title.endswith("2025 Dollars")


def test_quarter_columns_under_fiscal_years_become_period_rows_with_full_year_flagged():
    cells = [
        ["Acme — Statements of Operations", None, None, None, None, None, None],
        ["(in thousands of USD)", None, None, None, None, None, None],
        ["Line item", "FY2023", None, None, None, None, None],
        [None, "Q1", "Q2", "Q3", "Q4 (1)", "Full year", None],
        ["Revenue", "100", "(20)", 30, "—", "110", None],
    ]
    cells = [r[:6] for r in cells]
    t = one(Grid("IS", cells, [(2, 1, 2, 5)]))
    names = [c.name for c in t.columns]
    assert {"period", "value", "is_period_total", "year"} <= set(names)
    got = {r[names.index("period")]: r[names.index("value")] for r in t.rows}
    assert got == {"Q1": 100, "Q2": -20, "Q3": 30, "Full year": 110}  # Q4 "—" is missing, so no row
    assert t.column("value").unit == "USD" and t.column("value").scale == 1e3


def test_exact_duplicate_rows_are_flagged_not_dropped():
    cells = [["ticker", "region", "revenue"], ["A", "EMEA", "10"], ["A", "EMEA", "10"], ["B", "emea", "5"]]
    t = one(Grid("seg", cells))
    names = [c.name for c in t.columns]
    assert [r[names.index("is_duplicate")] for r in t.rows] == [False, True, False]
    assert {r[1] for r in t.rows} == {"EMEA"}  # case variants unified


def test_mixed_units_in_one_column_stay_text():
    cells = [["Race", "Distance"], ["A", "5 km"], ["B", "300 m"], ["C", "10 km"]]
    assert one(Grid("x", cells)).column("Distance").dtype == "text"


def test_header_only_and_unreadable_blocks_go_to_quarantine():
    tables, rejected = extract(Grid("x", [["just a title"]]))
    assert not tables and rejected


def test_canonical_case_picks_the_common_spelling():
    assert canonical_case(["EMEA", "EMEA", "emea", None]) == (["EMEA", "EMEA", "EMEA", None], 1)


def test_small_integers_in_a_year_like_column_are_not_a_vintage():
    # WikiTableQuestions csv/203-csv/714.csv: "Season" 1..7 once failed the schema's vintage CHECK mid-ingest.
    from tant import ingest

    cells = [["Season", "Episodes", "Season Premiere"], ["1", "20", "March 4, 2006"], ["7", "52", "October 7, 2006"]]
    (t,), _ = extract(Grid("Sheet", cells, []))
    _, vintage, _ = ingest.table_key(t, "714.csv")
    assert vintage is None or 1800 <= vintage <= 2200
