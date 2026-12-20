"""Builds eval/real_questions.jsonl: questions about the real Census and OMB files, with gold answers read
straight from the published cells by row label and column position, never through tant's extractor.

Each question records the cell(s) its answer came from, so anyone can open the file and check.
Run: python scripts/real_questions.py <dir with the downloaded files>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import openpyxl
from openpyxl.utils import get_column_letter


def sheet(path: Path):
    return openpyxl.load_workbook(path, data_only=True).worksheets[0]


def find_row(ws, label: str, start: int = 1, end: int | None = None) -> int:
    for r in range(start, (end or ws.max_row) + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, str | int | float) and str(v).strip().lstrip(".").strip() == label:
            return r
    raise KeyError(f"{label!r} not found in {ws.title}")


def find_col(ws, header_row: int, label: str | int) -> int:
    for c in range(1, ws.max_column + 1):
        v = ws.cell(header_row, c).value
        if v is not None and str(v).strip() == str(label):
            return c
    raise KeyError(f"{label!r} not in header row {header_row}")


def cell(ws, r: int, c: int) -> tuple[float, str]:
    v = ws.cell(r, c).value
    return float(v), f"{ws.title}!{get_column_letter(c)}{r}"


def main(src: Path) -> None:
    qs: list[dict] = []

    def add(kind: str, question: str, answer, cells: list[str], file: str, numeric: bool = True) -> None:
        qs.append({"id": f"real-{len(qs):03d}", "kind": kind, "question": question, "answer": answer, "numeric": numeric,
                   "files": [file], "cells": cells})  # fmt: skip

    pop = sheet(src / "NST-EST2024-POP.xlsx")  # header rows 3-4; years in row 4
    for state, year in [("Texas", 2024), ("California", 2021), ("Vermont", 2022), ("Florida", 2023)]:
        v, ref = cell(pop, find_row(pop, state), find_col(pop, 4, year))
        add("lookup", f"What was the population estimate of {state} in {year}?", v, [ref], "NST-EST2024-POP.xlsx")
    tx = find_row(pop, "Texas")
    a, ra = cell(pop, tx, find_col(pop, 4, 2024))
    b, rb = cell(pop, tx, find_col(pop, 4, 2020))
    add(
        "difference",
        "How much did the population estimate of Texas change from 2020 to 2024?",
        a - b,
        [ra, rb],
        "NST-EST2024-POP.xlsx",
    )
    v, ref = cell(pop, find_row(pop, "Wyoming"), 2)
    add("lookup", "What was the April 1, 2020 estimates base for Wyoming?", v, [ref], "NST-EST2024-POP.xlsx")

    comp = sheet(src / "NST-EST2024-COMP.xlsx")  # annual change columns B..H, header rows 3-5
    for state, col, ask in [("Ohio", 5, "How many deaths were there in Ohio"), ("Texas", 4, "How many births were there in Texas"),
                            ("Florida", 7, "What was net international migration to Florida"),
                            ("New York", 8, "What was net domestic migration for New York")]:  # fmt: skip
        v, ref = cell(comp, find_row(comp, state), col)
        add("lookup", f"{ask} from July 1, 2023 to July 1, 2024?", v, [ref], "NST-EST2024-COMP.xlsx")

    h08 = sheet(src / "h08.xlsx")  # current-dollar block: header rows 8-9, states to row 61
    year_col = find_col(h08, 8, 2025)
    v, ref = cell(h08, find_row(h08, "Alaska", 10, 61), year_col)
    add("lookup", "What was the median household income in Alaska in 2025?", v, [ref], "h08.xlsx")
    best, best_ref, best_v = None, None, -1.0
    for r in range(10, 62):
        name = h08.cell(r, 1).value
        val = h08.cell(r, year_col).value
        if isinstance(name, str) and name.strip() != "United States" and isinstance(val, int | float) and val > best_v:
            best, best_v, best_ref = name.strip(), float(val), f"h08!{get_column_letter(year_col)}{r}"
    add(
        "argmax",
        "Which state had the highest median household income in 2025?",
        best,
        [best_ref],
        "h08.xlsx",
        numeric=False,
    )

    omb11 = sheet(src / "omb-2-1.xlsx")  # Table 1.1: header rows 3-4, years in column A
    for year, col, what in [("1950", 2, "total receipts"), ("2009", 4, "total surplus or deficit"), ("2023", 3, "total outlays"),
                            ("1980", 6, "on-budget outlays")]:  # fmt: skip
        v, ref = cell(omb11, find_row(omb11, year), col)
        add("lookup", f"What was the {what} in {year}?", v, [ref], "omb-hist-1-1.xlsx")
    r1, r2 = find_row(omb11, "2020"), find_row(omb11, "2019")
    a, ra = cell(omb11, r1, 3)
    b, rb = cell(omb11, r2, 3)
    add("difference", "How much higher were total outlays in 2020 than in 2019?", a - b, [ra, rb], "omb-hist-1-1.xlsx")

    omb21 = sheet(src / "omb-3-1.xlsx")  # Table 2.1: receipts by source
    for year, col, what in [("1990", 2, "individual income taxes"), ("2020", 3, "corporation income taxes"),
                            ("1960", 7, "excise taxes")]:  # fmt: skip
        v, ref = cell(omb21, find_row(omb21, year), col)
        add("lookup", f"How much did the government collect in {what} in {year}?", v, [ref], "omb-hist-2-1.xlsx")
    total, refs = 0.0, []
    for year in ("2015", "2016", "2017"):
        v, ref = cell(omb21, find_row(omb21, year), 3)
        total += v
        refs.append(ref)
    add("sum", "What were total corporation income taxes from 2015 to 2017 combined?", total, refs, "omb-hist-2-1.xlsx")

    omb61 = sheet(src / "omb-7-1.xlsx")  # Table 6.1: years across row 2, first section in millions
    v, ref = cell(omb61, _first_row(omb61, "National defense"), find_col(omb61, 2, "1945"))
    add("lookup", "What were national defense outlays in 1945 in millions of dollars?", v, [ref], "omb-hist-6-1.xlsx")

    out = Path(__file__).resolve().parent.parent / "eval" / "real_questions.jsonl"
    out.parent.mkdir(exist_ok=True)
    out.write_text("".join(json.dumps(q) + "\n" for q in qs), encoding="utf-8")
    print(f"{len(qs)} questions -> {out}")


def _first_row(ws, prefix: str) -> int:
    for r in range(1, ws.max_row + 1):
        v = ws.cell(r, 1).value
        if isinstance(v, str) and v.strip().startswith(prefix):
            return r
    raise KeyError(prefix)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
