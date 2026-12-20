"""Shared fixtures. Unit tests build tables through the real extractor and Parquet writer, with no database."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tant import extract, ingest
from tant.catalog import ColumnInfo, TableInfo
from tant.grid import Grid


def make_table(tmp: Path, tid: int, cells: list[list[object]], title: str = "", merges=None) -> TableInfo:
    """Grid -> extracted table -> Parquet -> the catalog view the planners and compiler see."""
    tables, rejected = extract.extract(Grid("Sheet", cells, merges or []))
    assert not rejected and len(tables) == 1, rejected
    t = tables[0]
    typed, raw = ingest._arrow(t)
    p, rp = tmp / f"t{tid}.parquet", tmp / f"t{tid}.raw.parquet"
    ingest._write_parquet(typed, p)
    ingest._write_parquet(raw, rp)
    cols = []
    for i, c in enumerate(t.columns):
        s = ingest._column_stats(t, i)
        cols.append(ColumnInfo(c.name, c.dtype, c.unit, c.scale, c.semantic, s["null_count"], s["distinct_count"],
                               s["sample_values"], s["min_value"], s["max_value"]))  # fmt: skip
    return TableInfo(tid, title or t.title or f"table {tid}", "test", f"t{tid}.csv", "Sheet", t.cell_range, t.layout,
                     len(t.rows), str(p), str(rp), True, t.notes, t.warnings, cols)  # fmt: skip


COMPANIES = [
    ["Company", "Ticker", "Sector", "HQ country", "Employees"],
    ["Alpha Labs", "ALP", "Software", "Germany", "1,200"],
    ["Beta Works", "BET", "Software", "France", "800"],
    ["Gamma Group", "GAM", "Energy", "Germany", "n/a"],
    ["Delta Systems", "DEL", "Software", "Germany", "400"],
]
SEGMENTS = [
    ["ticker", "region", "fiscal_year", "segment_revenue_usd_thousands"],
    ["ALP", "EMEA", "2023", "100"],
    ["ALP", "APAC", "2023", "$50"],
    ["ALP", "EMEA", "2023", "100"],  # exported twice
    ["BET", "EMEA", "2023", "70"],
    ["GAM", "emea", "2023", "30"],
    ["GAM", "APAC", "2024", "1,000"],
    ["DEL", "APAC", "2023", "5"],
]
STATEMENT = [
    ["Alpha Labs — Statement of Operations", None, None, None, None, None, None, None, None, None, None],
    ["(in thousands of USD)", None, None, None, None, None, None, None, None, None, None],
    ["Line item", "FY2023", None, None, None, None, "FY2024", None, None, None, None],
    [None, "Q1", "Q2", "Q3", "Q4", "Full year", "Q1", "Q2", "Q3", "Q4", "Full year"],
    ["Revenue", 10, 20, 30, 40, 100, 15, 25, 35, 45, 120],
    ["Operating expenses:", None, None, None, None, None, None, None, None, None, None],
    ["Research and development", 1, 2, 3, "—", 6, 2, 2, 2, 2, 8],
    ["Total operating expenses", 5, 6, 7, 8, 26, 6, 6, 6, 6, 24],
]
STATEMENT_MERGES = [(0, 0, 0, 10), (1, 0, 1, 10), (2, 1, 2, 5), (2, 6, 2, 10), (2, 0, 3, 0)]


@pytest.fixture
def parquet_dir(tmp_path: Path) -> Path:
    return tmp_path


@pytest.fixture
def corpus(tmp_path: Path) -> dict[str, TableInfo]:
    return {
        "companies": make_table(tmp_path, 1, COMPANIES, "Reference: listed companies"),
        "segments": make_table(tmp_path, 2, SEGMENTS, "segment_revenue"),
        "statement": make_table(tmp_path, 3, STATEMENT, merges=STATEMENT_MERGES),
    }


def pytest_configure() -> None:
    os.environ.setdefault("TANT_PLANNER", "rules")
