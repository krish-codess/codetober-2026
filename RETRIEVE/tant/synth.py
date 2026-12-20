"""Generator for financial and statistical spreadsheets with the defects real ones have, and questions whose
answers come from the generator's own ground truth, never from the pipeline that is being tested.

Defects reproduced (each one seen in the real Census/OMB files or WikiTableQuestions):
  * title and unit rows above the header: "(in thousands of USD, except per-share data)"
  * two-row headers with merged cells: "FY2023" across Q1..Q4
  * section rows inside the body: "Operating expenses:"; indented line items
  * accounting negatives "(1,234)", dashes for zero/none, "n/a", footnote markers "(p)", "x" suppression
  * a totals row inside the data, which a naive sum would double count
  * the same rows twice in a CSV export, inconsistent number formats and label casing
  * a restated statement that arrives after the original, and an older vintage that arrives last
Deterministic for a given seed, to the byte: a rerun produces the same SHA-256s, so re-ingesting is a no-op.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import random
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Alignment

SECTORS = ["Software", "Semiconductors", "Retail", "Logistics", "Energy", "Healthcare"]
COUNTRIES = ["Germany", "France", "Japan", "Canada", "United Kingdom", "Brazil", "India"]
REGIONS = ["North America", "EMEA", "APAC", "LATAM"]
INDUSTRIES = ["Manufacturing", "Construction", "Retail trade", "Health care", "Finance", "Education"]
STAT_REGIONS = ["Northland", "Eastvale", "Southmere", "Westfold", "Midreach"]
YEARS = [2021, 2022, 2023, 2024]
SYLL = ["ar", "bel", "cor", "dan", "el", "fen", "gar", "hol", "ix", "jor", "kal", "lum", "mor", "nex", "or", "pra",
        "qu", "rin", "sol", "tor", "ul", "vex", "wyn", "zel"]  # fmt: skip
SUFFIX = ["Systems", "Holdings", "Industries", "Labs", "Group", "Works", "Dynamics", "Partners"]


FIXED_TIME = dt.datetime(2026, 1, 1)


def _save(wb: openpyxl.Workbook, path: Path) -> None:
    """openpyxl stamps docProps/core.xml (modified is rewritten at save) and every zip entry with the current
    time; pin both."""
    wb.properties.created = FIXED_TIME
    buf = io.BytesIO()
    wb.save(buf)
    stamp = FIXED_TIME.strftime("%Y-%m-%dT%H:%M:%SZ").encode()
    with zipfile.ZipFile(buf) as src, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            data = src.read(info.filename)
            if info.filename == "docProps/core.xml":
                data = re.sub(rb"(<dcterms:modified[^>]*>)[^<]*", rb"\g<1>" + stamp, data)
            dst.writestr(zipfile.ZipInfo(info.filename, FIXED_TIME.timetuple()[:6]), data, zipfile.ZIP_DEFLATED)


@dataclass
class Company:
    name: str
    ticker: str
    sector: str
    country: str
    founded: int
    employees: int | None


def _company_names(rng: random.Random, n: int) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen = set()
    while len(out) < n:
        stem = "".join(rng.choice(SYLL) for _ in range(rng.choice([2, 3]))).capitalize()
        ticker = (stem[:3] + rng.choice("ABCDEFGHJKLMNPRSTVWXZ")).upper()
        if stem in seen or ticker in {t for _, t in out}:
            continue
        seen.add(stem)
        out.append((f"{stem} {rng.choice(SUFFIX)}", ticker))
    return out


def _acct(v: int, rng: random.Random) -> str:
    """Accounting presentation: thousands separators, parentheses for negatives, a dash for zero."""
    if v == 0:
        return rng.choice(["—", "-"])
    s = f"{abs(v):,}"
    return f"({s})" if v < 0 else s


LINE_ITEMS = [
    ("Revenue", None),
    ("Cost of revenue", None),
    ("Gross profit", None),
    ("Operating expenses:", "section"),
    ("Research and development", "indent"),
    ("Selling, general and administrative", "indent"),
    ("Total operating expenses", "indent"),
    ("Operating income (loss)", None),
    ("Net income (loss)", None),
]


def _statement(rng: random.Random, base: int) -> dict[str, dict[int, list[int]]]:
    """Quarterly income statement lines per year, internally consistent (gross = revenue - cost, ...)."""
    out: dict[str, dict[int, list[int]]] = {name: {} for name, kind in LINE_ITEMS if kind != "section"}
    level = base
    for y in YEARS:
        level = int(level * rng.uniform(0.92, 1.25))
        rev = [int(level * rng.uniform(0.85, 1.15)) for _ in range(4)]
        cost = [int(r * rng.uniform(0.35, 0.7)) for r in rev]
        gross = [r - c for r, c in zip(rev, cost, strict=True)]
        rd = [int(r * rng.uniform(0.05, 0.25)) for r in rev]
        sga = [int(r * rng.uniform(0.1, 0.3)) for r in rev]
        if rng.random() < 0.15:
            rd = [0] * 4  # some companies report no R&D at all: shown as a dash
        opex = [a + b for a, b in zip(rd, sga, strict=True)]
        op = [g - o for g, o in zip(gross, opex, strict=True)]
        net = [int(o * rng.uniform(0.6, 0.85)) if o > 0 else int(o * 1.1) for o in op]
        for name, vals in [("Revenue", rev), ("Cost of revenue", cost), ("Gross profit", gross),
                           ("Research and development", rd), ("Selling, general and administrative", sga),
                           ("Total operating expenses", opex), ("Operating income (loss)", op),
                           ("Net income (loss)", net)]:  # fmt: skip
            out[name][y] = vals
    return out


def _write_statement(path: Path, c: Company, st: dict[str, dict[int, list[int]]], years: list[int],
                     rng: random.Random, restated: bool = False) -> None:  # fmt: skip
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Income statement"
    width = 1 + 5 * len(years)
    title = f"{c.name} — Consolidated Statements of Operations" + (" (restated)" if restated else "")
    ws.append([title] + [None] * (width - 1))
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=width)
    ws.append(["(in thousands of USD, except per-share data)"] + [None] * (width - 1))
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=width)
    ws.append([None] * width)
    top: list[Any] = ["Line item"]
    sub: list[Any] = [None]
    for y in years:
        top += [f"FY{y}"] + [None] * 4
        sub += ["Q1", "Q2", "Q3", "Q4 (1)", "Full year"]
    ws.append(top)
    ws.append(sub)
    ws.merge_cells(start_row=4, start_column=1, end_row=5, end_column=1)
    for i, _ in enumerate(years):
        ws.merge_cells(start_row=4, start_column=2 + 5 * i, end_row=4, end_column=6 + 5 * i)
    for name, kind in LINE_ITEMS:
        if kind == "section":
            ws.append([name] + [None] * (width - 1))
            continue
        row: list[Any] = [name]
        for y in years:
            q = st[name][y]
            row += [_acct(v, rng) if rng.random() < 0.7 else v for v in q] + [_acct(sum(q), rng)]
        ws.append(row)
        if kind == "indent":
            ws.cell(ws.max_row, 1).alignment = Alignment(indent=1)
    ws.append([None] * width)
    ws.append(["(1) Fourth quarter figures are unaudited."] + [None] * (width - 1))
    _save(wb, path)


def _write_companies(path: Path, companies: list[Company], rng: random.Random) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Companies"
    ws.append(["Reference: listed companies covered by this report"])
    ws.append([])
    ws.append(["Company", "Ticker", "Sector", "HQ country", "Founded", "Employees"])
    rows = []
    for c in companies:
        emp: Any = "n/a" if c.employees is None else (f"{c.employees:,}" if rng.random() < 0.5 else c.employees)
        rows.append([c.name, c.ticker, c.sector, c.country, c.founded, emp])
    rows.insert(rng.randrange(len(rows)), list(rows[rng.randrange(len(rows))]))  # an exact duplicate row
    for r in rows:
        ws.append(r)
    _save(wb, path)


def _write_segments(path: Path, seg: dict[tuple[str, str, int], int], rng: random.Random) -> None:
    """A long CSV export: mixed number formats, inconsistent label casing, some rows exported twice."""
    keys = sorted(seg)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["ticker", "region", "fiscal_year", "segment_revenue_usd_thousands"])
        for k in keys:
            ticker, region, year = k
            v = seg[k]
            shown = rng.choice([f"{v}", f"{v:,}", f"{v}.0", f"${v:,}"])
            label = region if rng.random() < 0.85 else rng.choice([region.upper(), region.lower(), f" {region} "])
            w.writerow([ticker, label, year, shown])
            if rng.random() < 0.03:
                w.writerow([ticker, label, year, shown])  # duplicated by the exporting system


def _write_employment(path: Path, emp: dict[tuple[str, str, int], int | None], rng: random.Random) -> None:
    """Statistical publication layout: region merged down its industries, years across, (p) provisional."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Table 3"
    width = 2 + len(YEARS)
    ws.append(["Table 3. Employment by region and industry, 2021–2024"] + [None] * (width - 1))
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=width)
    ws.append(["(thousands of persons; annual averages)"] + [None] * (width - 1))
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=width)
    ws.append(["Region", "Industry", "Employment (thousands)"] + [None] * (len(YEARS) - 1))
    ws.append([None, None] + [f"{y} (p)" if y == YEARS[-1] else y for y in YEARS])
    ws.merge_cells(start_row=3, start_column=3, end_row=3, end_column=width)
    ws.merge_cells(start_row=3, start_column=1, end_row=4, end_column=1)
    ws.merge_cells(start_row=3, start_column=2, end_row=4, end_column=2)
    for region in STAT_REGIONS:
        start = ws.max_row + 1
        for ind in INDUSTRIES:
            vals = [emp[(region, ind, y)] for y in YEARS]
            ws.append([region if ind == INDUSTRIES[0] else None, ind] + [("x" if v is None else v) for v in vals])
        totals = [sum(emp[(region, i, y)] or 0 for i in INDUSTRIES) for y in YEARS]
        ws.append([None, "Total, all industries"] + totals)
        ws.merge_cells(start_row=start, start_column=1, end_row=ws.max_row, end_column=1)
    ws.append([])
    ws.append(["x  Suppressed to protect confidentiality."])
    ws.append(["(p) Provisional."])
    _save(wb, path)


def generate(out: Path, seed: int = 7, n_companies: int = 40) -> dict[str, Any]:
    """Write the corpus under out/files and the question set to out/questions.jsonl. Returns counts."""
    rng = random.Random(seed)
    files = out / "files"
    late = out / "late"  # arrives after the first ingest: a restatement and an older vintage
    files.mkdir(parents=True, exist_ok=True)
    late.mkdir(parents=True, exist_ok=True)

    companies = [
        Company(
            name,
            ticker,
            rng.choice(SECTORS),
            rng.choice(COUNTRIES),
            rng.randint(1950, 2015),
            None if rng.random() < 0.08 else rng.randint(200, 90000),
        )  # fmt: skip
        for name, ticker in _company_names(rng, n_companies)
    ]
    statements = {c.ticker: _statement(rng, rng.randint(20_000, 900_000)) for c in companies}
    restated_ticker = companies[0].ticker
    original = json.loads(json.dumps(statements[restated_ticker]["Net income (loss)"]))
    for c in companies:
        st = statements[c.ticker]
        older = random.Random(f"{seed}-{c.ticker}")  # str seeds are stable across runs; hash() is not
        _write_statement(files / f"{c.ticker}_statement_FY2023-FY2024.xlsx", c, st, [2023, 2024], older)
        _write_statement(files / f"{c.ticker}_statement_FY2021-FY2022.xlsx", c, st, [2021, 2022], older)
    # The restatement: FY2024 net income revised down; the corrected file arrives late.
    st = statements[restated_ticker]
    st["Net income (loss)"][2024] = [int(v * 0.9) for v in st["Net income (loss)"][2024]]
    _write_statement(late / f"{restated_ticker}_statement_FY2023-FY2024_restated.xlsx", companies[0], st,
                     [2023, 2024], rng, restated=True)  # fmt: skip
    _write_companies(files / "companies.xlsx", companies, rng)

    seg: dict[tuple[str, str, int], int] = {}
    for c in companies:
        for y in YEARS:
            total = sum(statements[c.ticker]["Revenue"][y])
            shares = [rng.random() for _ in REGIONS]
            for region, s in zip(REGIONS, shares, strict=True):
                seg[(c.ticker, region, y)] = int(total * s / sum(shares))
    _write_segments(files / "segment_revenue.csv", seg, rng)

    emp: dict[tuple[str, str, int], int | None] = {}
    for region in STAT_REGIONS:
        for ind in INDUSTRIES:
            level = rng.randint(20, 400)
            for y in YEARS:
                level = int(level * rng.uniform(0.95, 1.08))
                emp[(region, ind, y)] = None if rng.random() < 0.03 else level
    _write_employment(files / "employment_by_region.xlsx", emp, rng)

    questions = _questions(rng, companies, statements, seg, emp, restated_ticker)
    with (out / "questions.jsonl").open("w", encoding="utf-8") as fh:
        for q in questions:
            fh.write(json.dumps(q) + "\n")
    return {"companies": len(companies), "files": len(list(files.iterdir())), "late_files": len(list(late.iterdir())),
            "questions": len(questions), "restated": restated_ticker, "original_net_income_2024": original["2024"]}  # fmt: skip


def _questions(rng: random.Random, companies: list[Company], statements: dict[str, Any],
               seg: dict[tuple[str, str, int], int], emp: dict[tuple[str, str, int], int | None],
               restated: str) -> list[dict[str, Any]]:  # fmt: skip
    """Each question: text, gold answer, the kind of computation, and the tables a correct answer must use."""
    qs: list[dict[str, Any]] = []
    stmt_title = "Consolidated Statements of Operations"

    def add(kind: str, text: str, answer: Any, tables: list[str], numeric: bool = True) -> None:
        qs.append({"id": f"syn-{len(qs):03d}", "kind": kind, "question": text, "answer": answer,
                   "numeric": numeric, "tables": tables})  # fmt: skip

    for c in rng.sample(companies, 12):
        st = statements[c.ticker]
        y = rng.choice(YEARS)
        q = rng.randrange(4)
        add(
            "lookup",
            rng.choice(
                [
                    f"What was {c.name}'s revenue in Q{q + 1} {y}?",
                    f"How much revenue did {c.name} report for the {['first', 'second', 'third', 'fourth'][q]} quarter of {y}?",
                    f"{c.name} Q{q + 1} {y} revenue",
                ]
            ),
            st["Revenue"][y][q],
            [f"{c.name} — {stmt_title}"],
        )
        y = rng.choice(YEARS)
        add(
            "sum",
            rng.choice(
                [
                    f"What was {c.name}'s total research and development spending in {y}?",
                    f"How much did {c.name} spend on research and development over all of {y}?",
                ]
            ),
            sum(st["Research and development"][y]),
            [f"{c.name} — {stmt_title}"],
        )
        y1, y2 = sorted(rng.sample(YEARS, 2))
        add(
            "difference",
            rng.choice(
                [
                    f"How much did {c.name}'s full-year revenue change from {y1} to {y2}?",
                    f"What is the difference between {c.name}'s {y2} revenue and its {y1} revenue?",
                ]
            ),
            sum(st["Revenue"][y2]) - sum(st["Revenue"][y1]),
            [f"{c.name} — {stmt_title}"],
        )
        y = rng.choice(YEARS)
        add(
            "max",
            rng.choice(
                [
                    f"What was the highest quarterly gross profit {c.name} reported in {y}?",
                    f"What was {c.name}'s best quarter for gross profit in {y}, in dollars?",
                ]
            ),
            max(st["Gross profit"][y]),
            [f"{c.name} — {stmt_title}"],
        )

    for _ in range(8):
        region = rng.choice(REGIONS)
        y = rng.choice(YEARS)
        add(
            "sum",
            rng.choice(
                [
                    f"What was the total {region} segment revenue across all companies in {y}?",
                    f"Sum of segment revenue in {region} for fiscal year {y}",
                ]
            ),
            sum(v for (t, r, yy), v in seg.items() if r == region and yy == y),
            ["segment_revenue"],
        )
    for _ in range(6):
        ticker = rng.choice(companies).ticker
        y = rng.choice(YEARS)
        vals = {r: seg[(ticker, r, y)] for r in REGIONS}
        add("argmax", f"Which region brought {ticker} the most segment revenue in {y}?",
            max(vals, key=lambda r: vals[r]), ["segment_revenue"], numeric=False)  # fmt: skip

    for _ in range(6):
        sector = rng.choice(SECTORS)
        country = rng.choice(COUNTRIES)
        n = sum(1 for c in companies if c.sector == sector and c.country == country)
        add(
            "count",
            rng.choice(
                [
                    f"How many {sector} companies are headquartered in {country}?",
                    f"Count the companies in the {sector} sector with headquarters in {country}.",
                ]
            ),
            n,
            ["companies"],
        )
    for _ in range(4):
        sector = rng.choice(SECTORS)
        emps = [c.employees for c in companies if c.sector == sector and c.employees is not None]
        add("avg", f"What is the average number of employees of {sector} companies?",
            round(sum(emps) / len(emps), 2) if emps else None, ["companies"])  # fmt: skip

    for _ in range(8):
        country = rng.choice(COUNTRIES)
        y = rng.choice(YEARS)
        tickers = {c.ticker for c in companies if c.country == country}
        add(
            "join",
            rng.choice(
                [
                    f"What was the combined segment revenue in {y} of companies headquartered in {country}?",
                    f"Total {y} segment revenue for all companies based in {country}",
                ]
            ),
            sum(v for (t, _, yy), v in seg.items() if t in tickers and yy == y),
            ["companies", "segment_revenue"],
        )
    for _ in range(4):
        sector = rng.choice(SECTORS)
        region = rng.choice(REGIONS)
        y = rng.choice(YEARS)
        tickers = {c.ticker for c in companies if c.sector == sector}
        add("join", f"How much {region} segment revenue did {sector} companies earn in {y}?",
            sum(v for (t, r, yy), v in seg.items() if t in tickers and r == region and yy == y),
            ["companies", "segment_revenue"])  # fmt: skip

    for _ in range(6):
        region = rng.choice(STAT_REGIONS)
        ind = rng.choice(INDUSTRIES)
        y = rng.choice(YEARS)
        add(
            "lookup",
            rng.choice(
                [
                    f"What was {ind.lower()} employment in {region} in {y}?",
                    f"Employment in {ind.lower()} in {region}, {y} (thousands)",
                ]
            ),
            emp[(region, ind, y)],
            ["Employment by region and industry"],
        )
    for _ in range(5):
        ind = rng.choice(INDUSTRIES)
        y = rng.choice(YEARS)
        vals2 = {r: v for r in STAT_REGIONS if (v := emp[(r, ind, y)]) is not None}
        add("argmax", f"Which region had the highest {ind.lower()} employment in {y}?",
            max(vals2, key=lambda r: vals2[r]), ["Employment by region and industry"], numeric=False)  # fmt: skip
    for _ in range(5):
        region = rng.choice(STAT_REGIONS)
        y = rng.choice(YEARS)
        add("sum", f"What was total employment across all industries in {region} in {y}?",
            sum(emp[(region, i, y)] or 0 for i in INDUSTRIES), ["Employment by region and industry"])  # fmt: skip

    c0 = next(c for c in companies if c.ticker == restated)
    add("lookup_restated", f"What was {c0.name}'s net income in Q2 2024?",
        statements[restated]["Net income (loss)"][2024][1], [f"{c0.name} — {stmt_title} (restated)"])  # fmt: skip
    return qs
