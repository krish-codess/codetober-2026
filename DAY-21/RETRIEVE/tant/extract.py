"""From a grid to typed tables, keeping what a spreadsheet means rather than what it looks like.

Per sheet:
  1. Rows are classified: empty, single (one value, or one merged range across the sheet), or multi.
  2. Runs of multi rows separated by single/empty rows are regions. A region that opens with header rows
     starts a table; one that opens with data continues the previous table, and the single row between
     them is a section label ("Nondefense:", "In millions of current dollars:") kept as a column.
     Single rows above a table are its title; single rows after it, its notes.
  3. Header rows are the leading rows whose cells, in columns that are numeric below, are text or a year.
     Merged header cells are filled across their span and the rows are joined into one name per column,
     with the full path kept ("Net Migration / Domestic").
  4. Footnote markers are split off, null codes recognised, and each column gets a type and a unit.
  5. A table whose headers are years ("2020 2021 2022" or "2025 / Median income") is unpivoted to one row
     per year, so "in 2022" is a filter instead of a column name.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from tant.cells import Parsed, clean_text, display, is_year, parse_cell, split_note
from tant.grid import Grid

MAX_HEADER_ROWS = 5
_GLUED_FOOTNOTE = re.compile(r"(?<=[a-z])\d{1,2}$")  # "Total Population Change1", "International2"
# "2024", "2024 (42)", "2024 estimate"; not "2020-21"
_YEAR_HEADER = re.compile(r"^(?:FY\s?|Fiscal\s+(?:year\s+)?)?((?:18|19|20)\d\d)\b(?!\s*[-–/]\s*\d)", re.IGNORECASE)
_LAYOUT_CAPTION = re.compile(r"^table with (row|column) headers", re.IGNORECASE)
_TOTAL = re.compile(r"^(total|grand total|all\b|sum\b|united states$|world$)|\btotal$", re.IGNORECASE)
_SCALE_WORDS = {"thousands": 1e3, "millions": 1e6, "billions": 1e9, "trillions": 1e12}
_SUPPRESSION = re.compile(r"^\[?[a-zA-Z]{1,2}\]?$")
_TABLE_UNIT = re.compile(
    r"(?:\bin\s+|\()(?P<scale>thousands|millions|billions|trillions)\s+of\s+(?:current\s+|constant\s+|nominal\s+|real\s+)?"
    r"(?:\(?FY\s*\d{4}\)?\s+)?(?P<what>dollars|usd|euros|pounds|persons|people|units|tons|barrels)",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"\b(percent|percentages?|per cent|%)", re.IGNORECASE)
_HEADER_UNIT = re.compile(
    r"\((?:in\s+)?(?P<u>%|percent|\$|usd|us\$|dollars|eur|€|£|gbp|km|m|kg|t|mw|gwh|hours|years|thousands|millions|billions)\)",
    re.IGNORECASE,
)
_UNIT_NAMES = {"%": "percent", "$": "USD", "us$": "USD", "usd": "USD", "dollars": "USD", "€": "EUR", "eur": "EUR",
               "£": "GBP", "gbp": "GBP"}  # fmt: skip
_CURRENCY_OF = {"dollars": "USD", "usd": "USD", "euros": "EUR", "pounds": "GBP"}


@dataclass
class Column:
    name: str
    header_path: list[str]
    dtype: str  # int | float | date | text
    unit: str | None = None
    scale: float = 1.0
    unit_source: str | None = None  # header | cells | title | section
    semantic: str | None = None  # year | label | section | level | flag
    null_codes: dict[str, int] = field(default_factory=dict)
    coerced: int = 0
    source_cols: list[int] = field(default_factory=list)


@dataclass
class Table:
    sheet: str
    block: int
    title: str
    notes: list[str]
    columns: list[Column]
    rows: list[list[Any]]  # typed values, aligned with columns
    raw_rows: list[list[str]]  # what was published, aligned with columns
    src_rows: list[int]  # 1-based sheet row each output row came from
    src_cols: list[str]  # source column letters each output row's values came from
    cell_range: str
    layout: str  # wide | unpivoted
    warnings: list[str] = field(default_factory=list)
    header_rows: int = 0

    def column(self, name: str) -> Column:
        return next(c for c in self.columns if c.name == name)


def col_letter(c: int) -> str:
    s = ""
    c += 1
    while c:
        c, rem = divmod(c - 1, 26)
        s = chr(65 + rem) + s
    return s


# ---------------------------------------------------------------- 1-2: rows and regions


def _single_rows(grid: Grid) -> set[int]:
    """Rows carrying one value: a lone cell, or one merged range covering most of the width."""
    width = max(grid.width, 1)
    out = set()
    wide = {r0: (c0, c1) for r0, c0, r1, c1 in grid.merges if r0 == r1 and (c1 - c0 + 1) >= max(2, 0.6 * width)}
    for r, row in enumerate(grid.cells):
        filled = [c for c, v in enumerate(row) if display(v)]
        span = wide.get(r)
        if len(filled) == 1 or (span and filled and all(span[0] <= c <= span[1] for c in filled)):
            out.add(r)
    return out


def _fill_merges(grid: Grid, rows: set[int]) -> list[list[Any]]:
    """Copy each merged range's value into every cell it covers, for the given rows only."""
    cells = [list(r) for r in grid.cells]
    for r0, c0, r1, c1 in grid.merges:
        value = cells[r0][c0]
        for r in range(r0, r1 + 1):
            if r not in rows:
                continue
            for c in range(c0, min(c1 + 1, len(cells[r]))):
                if (r, c) != (r0, c0):
                    cells[r][c] = value
    return cells


def _numeric_columns(parsed: list[list[Parsed]]) -> set[int]:
    if not parsed:
        return set()
    # The lower two thirds decide (headers sit on top); a tiny table is judged by its last row.
    sample = parsed[len(parsed) // 3 :] if len(parsed) > 3 else parsed[-1:]
    out = set()
    for c in range(len(parsed[0])):
        kinds = [row[c].kind for row in sample if row[c].kind != "null"]
        if kinds and sum(k in ("int", "float") for k in kinds) >= 0.6 * len(kinds):
            out.add(c)
    return out


def _header_count(parsed: list[list[Parsed]], continuing: bool = False) -> int:
    if len(parsed) == 1:
        # A lone row above a section label: a header if it is all labels and years.
        cells = [p for p in parsed[0] if p.kind != "null"]
        return int(len(cells) >= 2 and all(p.kind == "text" or is_year(p) for p in cells))
    numeric = _numeric_columns(parsed)
    if not numeric:
        # An all-text table: by convention its first row names the columns, unless it continues a table
        # above (rows after a section label like "01: Ain").
        return 1 if not continuing and len(parsed) > 1 and sum(p.kind != "null" for p in parsed[0]) >= 2 else 0
    lower = parsed[len(parsed) // 3 :]
    below_years = set()
    for c in numeric:
        present = [r[c] for r in lower if r[c].kind != "null"]
        if present and sum(is_year(p) for p in present) >= 0.6 * len(present):
            below_years.add(c)
    label = min(c for c in range(len(parsed[0])) if any(r[c].kind != "null" for r in parsed))
    h = 0
    for i, row in enumerate(parsed[:MAX_HEADER_ROWS]):
        # Second and later header rows leave the row-label column blank (or repeat it, from a vertical merge).
        if i and row[label].kind != "null" and row[label].value != parsed[i - 1][label].value:
            break
        cells = [row[c] for c in numeric if row[c].kind != "null"]
        if not cells:
            break
        headerish = sum(
            p.kind in ("text", "date") or (is_year(p) and c not in below_years)
            for c, p in ((c, row[c]) for c in numeric)
            if p.kind != "null"
        )
        if headerish >= 0.5 * len(cells):
            h += 1
        else:
            break
    if h == 0 and not continuing and sum(p.kind == "text" for p in parsed[0]) >= 0.5 * len(numeric | {label}):
        h = 1  # the first row of a sheet's first table, mostly text: the conventional single header row
    return min(h, len(parsed) - 1)  # always leave at least one data row


@dataclass
class _Region:
    rows: list[int]
    before: list[int]  # single rows immediately preceding it


def _regions(grid: Grid, singles: set[int]) -> list[_Region]:
    regions: list[_Region] = []
    pending: list[int] = []
    current: list[int] = []
    before: list[int] = []
    for r, row in enumerate(grid.cells):
        empty = not any(display(v) for v in row)
        if r in singles or empty:
            if current:
                regions.append(_Region(current, before))
                current = []
            if not empty:
                pending.append(r)
            continue
        if not current:
            before, pending = pending, []
        current.append(r)
    if current:
        regions.append(_Region(current, before))
    if pending:
        regions.append(_Region([], pending))  # trailing notes
    return regions


# ---------------------------------------------------------------- 3: headers


def clean_header(text: str) -> str:
    text, note = split_note(clean_text(text))
    if note and re.fullmatch(r"\d{4}", text):
        return f"{text} ({note})"  # "2013 (38)" and "2013 (39)" are two different published series
    text = _GLUED_FOOTNOTE.sub("", text).strip()
    return text.lstrip(".").strip()


def _header_paths(cells: list[list[Any]], header_rows: list[int], width: int) -> list[list[str]]:
    paths = []
    for c in range(width):
        parts: list[str] = []
        for r in header_rows:
            part = clean_header(display(cells[r][c]))
            if part and (not parts or parts[-1] != part):
                parts.append(part)
        paths.append(parts)
    return paths


def _unique(names: list[str]) -> list[str]:
    seen: Counter[str] = Counter()
    out = []
    for n in names:
        key = n.lower()
        seen[key] += 1
        out.append(n if seen[key] == 1 else f"{n} ({seen[key]})")
    return out


# ---------------------------------------------------------------- 4: units and types


def table_unit(texts: list[str]) -> tuple[str | None, float]:
    for t in texts:
        m = _TABLE_UNIT.search(t)
        if m:
            what = m.group("what").lower()
            return _CURRENCY_OF.get(what, what), _SCALE_WORDS[m.group("scale").lower()]
    for t in texts:
        if _PERCENT.search(t):
            return "percent", 1.0
    for t in texts:
        if re.search(r"\bdollars\b", t, re.IGNORECASE):
            return "USD", 1.0
    return None, 1.0


def header_unit(path: list[str]) -> tuple[str | None, float]:
    text = " / ".join(path).replace("_", " ")  # "segment_revenue_usd_thousands"
    scale = 1.0
    for word, factor in _SCALE_WORDS.items():
        if re.search(rf"\b{word}\b", text, re.IGNORECASE):
            scale = factor
    m = _HEADER_UNIT.search(text)
    if m:
        u = m.group("u").lower()
        if u in _SCALE_WORDS:
            return None, _SCALE_WORDS[u]
        return _UNIT_NAMES.get(u, u), scale
    if re.search(r"\bpercent(age)?\b|%", text, re.IGNORECASE):
        return "percent", 1.0
    if re.search(r"\bdollars?\b|\bincome\b.*\$|\bUSD\b", text, re.IGNORECASE):
        return "USD", scale
    return None, scale


def _infer(cells: list[Parsed], is_label: bool) -> tuple[str, str | None, int]:
    """Column type, majority cell unit, and how many cells the type would turn to null."""
    present = [p for p in cells if p.kind != "null"]
    if not present:
        return "text", None, 0
    kinds = Counter(p.kind for p in present)
    numeric = kinds["int"] + kinds["float"]
    if numeric >= 0.8 * len(present) and not (is_label and numeric < len(present)):
        units = Counter(p.unit for p in present if p.kind in ("int", "float"))
        distinct = [u for u, n in units.items() if u is not None and n >= 0.1 * numeric]
        if len(distinct) > 1:
            return "text", None, 0  # "5 km" next to "300 m": never do arithmetic across mixed units
        unit = distinct[0] if distinct else None
        return ("int" if kinds["float"] == 0 else "float"), unit, len(present) - numeric
    if kinds["date"] >= 0.8 * len(present) and not is_label:
        return "date", None, len(present) - kinds["date"]
    return "text", None, 0


def canonical_case(values: list[Any]) -> tuple[list[Any], int]:
    """ "EMEA", "emea" and "Emea" in one column are one label: map each to its most frequent spelling."""
    forms: dict[str, Counter[str]] = {}
    for v in values:
        if isinstance(v, str):
            forms.setdefault(v.casefold(), Counter())[v] += 1
    best = {k: c.most_common(1)[0][0] for k, c in forms.items() if len(c) > 1}
    if not best:
        return values, 0
    out = [best.get(v.casefold(), v) if isinstance(v, str) else v for v in values]
    return out, sum(1 for a, b in zip(values, out, strict=True) if a != b)


def _typed(p: Parsed, dtype: str, raw: Any) -> Any:
    if p.kind == "null":
        return None
    if dtype == "text":
        return display(raw) if p.kind != "text" else p.value
    if dtype == "int":
        return p.value if p.kind == "int" else None
    if dtype == "float":
        return float(p.value) if p.kind in ("int", "float") else None
    if dtype == "date":
        return p.value if p.kind == "date" else None
    return None


# ---------------------------------------------------------------- 5: assemble one table


def _section_unit(label: str) -> tuple[str | None, float]:
    unit, scale = table_unit([label])
    return unit, scale


def _build(
    grid: Grid,
    cells: list[list[Any]],
    block: int,
    title_rows: list[int],
    header_rows: list[int],
    body: list[tuple[int, str | None]],  # (row, section label)
    note_rows: list[int],
    sheet_title: str,
) -> Table:
    width = grid.width
    used = [c for c in range(width) if any(display(cells[r][c]) for r in header_rows + [b for b, _ in body])]
    paths = _header_paths(cells, header_rows, width)
    texts = [clean_text(display(next(v for v in grid.cells[r] if display(v)))) for r in title_rows]
    # Accessibility captions ("Table with row headers in column A ...") describe layout, not content.
    titles = [t for t in texts if not _LAYOUT_CAPTION.match(t)]
    notes = [t for t in texts if _LAYOUT_CAPTION.match(t)]
    if len(titles) > 2:
        # Title, then subtitles/sources, then the block's own heading: keep the first and last as the name.
        notes += titles[1:-1]
        titles = [titles[0], titles[-1]]
    if block > 0 and sheet_title and sheet_title not in titles:
        titles.insert(0, sheet_title)
    notes += [clean_text(display(next(v for v in grid.cells[r] if display(v)))) for r in note_rows]
    t_unit, t_scale = table_unit(titles)
    warnings = list(grid.warnings)

    parsed = {r: [parse_cell(cells[r][c]) for c in range(width)] for r, _ in body}
    label_col = used[0] if used else 0

    # Hierarchy: leading dots (Census) or cell indentation (xlsx) in the label column.
    dots = {r: len(s) - len(s.lstrip(".")) for r, s in ((r, display(cells[r][label_col])) for r, _ in body)}
    levels = {r: d for r, d in dots.items() if d} or {r: grid.indents[r] for r, _ in body if grid.indents.get(r)}

    columns: list[Column] = []
    values: dict[int, list[Any]] = {}  # source col -> typed values per body row
    for c in used:
        path = paths[c] or [f"column_{c + 1}"]
        col_cells = [parsed[r][c] for r, _ in body]
        dtype, cell_unit, coerced = _infer(col_cells, is_label=(c == label_col))
        if dtype in ("int", "float") and coerced:
            # Statistical suppression codes ("x", "c", "[x]") in a numeric column are missing values, not text.
            col_cells = [
                Parsed("null", None, null_code=p.value) if p.kind == "text" and _SUPPRESSION.match(p.value) else p
                for p in col_cells
            ]
            coerced = sum(p.kind not in ("int", "float", "null") for p in col_cells)
        h_unit, h_scale = header_unit(path)
        col = Column(name=" / ".join(path), header_path=path, dtype=dtype, source_cols=[c], coerced=coerced)
        if dtype in ("int", "float"):
            if h_unit:
                col.unit, col.scale, col.unit_source = h_unit, h_scale, "header"
            elif cell_unit:
                col.unit, col.scale, col.unit_source = cell_unit, h_scale, "cells"
            elif t_unit and not all(is_year(p) for p in col_cells if p.kind != "null"):
                col.unit, col.scale, col.unit_source = t_unit, h_scale if h_scale != 1.0 else t_scale, "title"
            elif h_scale != 1.0:
                col.scale, col.unit_source = h_scale, "header"
            if all(is_year(p) for p in col_cells if p.kind != "null"):
                col.semantic = "year"
        if re.fullmatch(r"(fiscal |calendar )?(year|season|yr)", col.name.lower().replace("_", " ")):
            col.semantic = "year"
        if c == label_col:
            col.semantic = col.semantic or "label"
        codes = Counter(p.null_code for p in col_cells if p.null_code)
        col.null_codes = dict(codes)
        if coerced:
            warnings.append(f"{coerced} cells in {col.name!r} do not match its type {dtype}; null in the typed column")
        typed = []
        for (r, _), p in zip(body, col_cells, strict=True):
            v = _typed(p, dtype, cells[r][c])
            if c == label_col and isinstance(v, str):
                v = v.lstrip(".").strip()
            typed.append(v)
        if dtype == "text":
            typed, changed = canonical_case(typed)
            if changed:
                warnings.append(f"{changed} labels in {col.name!r} differed only in case; unified to the common form")
        values[c] = typed
        columns.append(col)
    names = _unique([c.name for c in columns])
    for col, n in zip(columns, names, strict=True):
        col.name = n

    rows = [[values[c][i] for c in used] for i in range(len(body))]
    raw_rows = [[display(cells[r][c]) for c in used] for r, _ in body]
    src_rows = [r + 1 for r, _ in body]
    src_cols = [",".join(col_letter(c) for c in used)] * len(body)

    extra: list[tuple[Column, list[Any]]] = []
    if any(s for _, s in body):
        sec = Column("section", ["section"], "text", semantic="section")
        extra.append((sec, [s for _, s in body]))
        units = {s: _section_unit(s.split(" > ")[0]) for _, s in body if s}
        if any(u for u, _ in units.values()):
            ucol = Column("unit", ["unit"], "text", semantic="unit")
            scol = Column("scale", ["scale"], "float", semantic="scale")
            extra.append((ucol, [units[s][0] if s else t_unit for _, s in body]))
            extra.append((scol, [units[s][1] if s else t_scale for _, s in body]))
            for col in columns:
                if col.unit_source == "title":
                    col.unit, col.scale, col.unit_source = None, 1.0, "section"
    if levels:
        extra.append((Column("level", ["level"], "int", semantic="level"), [levels.get(r, 0) for r, _ in body]))
    label_values = [row[0] for row in rows]
    if columns and columns[0].dtype == "text":
        flags = [bool(isinstance(v, str) and _TOTAL.search(v)) for v in label_values]
        if any(flags):
            extra.append((Column("is_total", ["is_total"], "bool", semantic="flag"), flags))
    seen: set[tuple[Any, ...]] = set()
    dups = []
    for row in rows:
        key = tuple(row)
        dups.append(key in seen)
        seen.add(key)
    if any(dups):
        # Exported twice by the source system: kept (raw is immutable) but flagged, and excluded from computation.
        extra.append((Column("is_duplicate", ["is_duplicate"], "bool", semantic="flag"), dups))
        warnings.append(f"{sum(dups)} rows repeat an earlier row exactly; flagged is_duplicate")
    for col, vals in extra:
        col.name = _unique([c.name for c in columns] + [col.name])[-1]
        columns.append(col)
        for row, raw_row, v in zip(rows, raw_rows, vals, strict=True):
            row.append(v)
            raw_row.append("" if v is None else str(v))

    r0 = min([*header_rows, *(b for b, _ in body)])
    r1 = max(b for b, _ in body)
    table = Table(
        sheet=grid.name,
        block=block,
        title=" — ".join(titles) if titles else "",
        notes=notes,
        columns=columns,
        rows=rows,
        raw_rows=raw_rows,
        src_rows=src_rows,
        src_cols=src_cols,
        cell_range=f"{col_letter(used[0] if used else 0)}{r0 + 1}:{col_letter(used[-1] if used else 0)}{r1 + 1}",
        layout="wide",
        warnings=warnings,
        header_rows=len(header_rows),
    )
    return unpivot_years(table)


def unpivot_years(t: Table) -> Table:
    """Years across the top become rows: (labels..., year, measure...), one output row per (input row, year)."""
    depth = max((len(c.header_path) for c in t.columns), default=0)
    best: tuple[int, dict[int, int | None]] | None = None
    for level in range(depth):
        years: dict[int, int | None] = {}
        for i, col in enumerate(t.columns):
            if level < len(col.header_path) and col.dtype in ("int", "float"):
                ym = _YEAR_HEADER.match(col.header_path[level])
                if ym:
                    years[i] = int(ym.group(1))
        distinct = set(years.values())
        # Three years across; or years that each head a group of measures ("FY2023 / Q1..Q4"); or two or more
        # years under one shared parent ("Population Estimate / 2021, 2022").
        grouped = bool(distinct) and len(years) >= 2 * len(distinct) and level + 1 < depth
        parents = {tuple(t.columns[i].header_path[:level]) for i in years}
        siblings = len(distinct) >= 2 and level > 0 and len(parents) == 1
        if (len(distinct) >= 3 or grouped or siblings) and (best is None or len(years) > len(best[1])):
            # A numeric column between two year columns is a period too ("TQ", the 1976 transition quarter).
            lo, hi = min(years), max(years)
            for i in range(lo, hi):
                if i not in years and t.columns[i].dtype in ("int", "float") and level < len(t.columns[i].header_path):
                    years[i] = None
            best = (level, years)
    if best is None:
        return unpivot_periods(t)
    level, years = best
    id_cols = [i for i in range(len(t.columns)) if i not in years]
    groups: dict[tuple[int | None, str], dict[str, int]] = {}  # (year, note) -> measure name -> column index
    order: list[tuple[int | None, str]] = []
    for i, year in years.items():
        col = t.columns[i]
        label = col.header_path[level]
        _, note = split_note(label)
        if year is None:
            note = label
        elif note is None:
            ym = _YEAR_HEADER.match(label)
            note = label[ym.end() :].strip() or None if ym else None  # "2024 estimate"
        key = (year, note or "")
        rest = [p for j, p in enumerate(col.header_path) if j != level]
        measure = " / ".join(rest) if rest else "value"
        while key in groups and measure in groups[key]:
            key = (year, key[1] + "+")  # the same year published twice with no marker: keep both, distinguishable
        if key not in groups:
            groups[key] = {}
            order.append(key)
        groups[key][measure] = i
    measures: list[str] = []
    for g in groups.values():
        for m in g:
            if m not in measures:
                measures.append(m)
    has_note = any(n for _, n in order)

    out_cols = [t.columns[i] for i in id_cols]
    year_col = Column("year", ["year"], "int", semantic="year")
    out_cols.append(year_col)
    if has_note:
        out_cols.append(Column("year note", ["year note"], "text"))
    for m in measures:
        sources = [g[m] for g in groups.values() if m in g]
        dtypes = {t.columns[i].dtype for i in sources}
        first = t.columns[sources[0]]
        units = {(t.columns[i].unit, t.columns[i].scale) for i in sources}
        col = Column(
            name=m,
            header_path=[m],
            dtype="float" if "float" in dtypes else "int",
            unit=first.unit if len(units) == 1 else None,
            scale=first.scale if len(units) == 1 else 1.0,
            unit_source=first.unit_source,
            source_cols=[c for i in sources for c in t.columns[i].source_cols],
            coerced=sum(t.columns[i].coerced for i in sources),
        )
        if len(units) > 1:
            t.warnings.append(f"measure {m!r} has different units across years; left without a unit")
        out_cols.append(col)
    names = _unique([c.name for c in out_cols])
    for c, n in zip(out_cols, names, strict=True):
        c.name = n

    rows, raw_rows, src_rows, src_cols = [], [], [], []
    for row, raw, sr in zip(t.rows, t.raw_rows, t.src_rows, strict=True):
        for year, note in order:
            g = groups[(year, note)]
            vals = [row[i] for i in id_cols] + [year] + ([note or None] if has_note else [])
            raws = [raw[i] for i in id_cols] + ["" if year is None else str(year)] + ([note] if has_note else [])
            for m in measures:
                j = g.get(m)
                vals.append(row[j] if j is not None else None)
                raws.append(raw[j] if j is not None else "")
            if all(v is None for v in vals[len(id_cols) + 1 + has_note :]):
                continue  # this row has no value for this year at all
            rows.append(vals)
            raw_rows.append(raws)
            src_rows.append(sr)
            src_cols.append(",".join(col_letter(c) for i in g.values() for c in t.columns[i].source_cols))
    t.columns, t.rows, t.raw_rows, t.src_rows, t.src_cols = out_cols, rows, raw_rows, src_rows, src_cols
    t.layout = "unpivoted"
    return unpivot_periods(t)


_PERIOD = re.compile(r"^(q[1-4]|h[12]|full year|fy|annual|total|year total)$", re.IGNORECASE)
_PERIOD_TOTAL = re.compile(r"^(full year|fy|annual|total|year total)$", re.IGNORECASE)


def unpivot_periods(t: Table) -> Table:
    """Quarter columns ("Q1".."Q4", "Full year") become rows of a `period` column, so "the best quarter" is a max
    over rows. The full-year row is flagged is_period_total and left out of sums over quarters."""
    idx = [i for i, c in enumerate(t.columns) if c.dtype in ("int", "float") and _PERIOD.match(c.name)]
    if sum(1 for i in idx if t.columns[i].name.lower().startswith("q")) < 2:
        return t
    keep = [i for i in range(len(t.columns)) if i not in idx]
    first = t.columns[idx[0]]
    cols = [t.columns[i] for i in keep] + [
        Column("period", ["period"], "text"),
        Column(
            "value",
            ["value"],
            "float" if any(t.columns[i].dtype == "float" for i in idx) else "int",
            unit=first.unit,
            scale=first.scale,
            unit_source=first.unit_source,
            source_cols=[c for i in idx for c in t.columns[i].source_cols],
        ),  # fmt: skip
        Column("is_period_total", ["is_period_total"], "bool", semantic="flag"),
    ]
    rows, raw_rows, src_rows, src_cols = [], [], [], []
    for row, raw, sr, sc in zip(t.rows, t.raw_rows, t.src_rows, t.src_cols, strict=True):
        for i in idx:
            if row[i] is None:
                continue
            name = t.columns[i].name
            total = bool(_PERIOD_TOTAL.match(name))
            rows.append([row[k] for k in keep] + [name, row[i], total])
            raw_rows.append([raw[k] for k in keep] + [name, raw[i], str(total)])
            src_rows.append(sr)
            src_cols.append(sc)
    t.columns, t.rows, t.raw_rows, t.src_rows, t.src_cols = cols, rows, raw_rows, src_rows, src_cols
    t.layout = "unpivoted"
    return t


# ---------------------------------------------------------------- sheet -> tables


@dataclass
class Rejected:
    sheet: str
    block: int
    reason: str
    detail: dict[str, Any]


def extract(grid: Grid) -> tuple[list[Table], list[Rejected]]:
    singles = _single_rows(grid)
    regions = _regions(grid, singles)
    multi_rows = {r for reg in regions for r in reg.rows}
    cells = _fill_merges(grid, multi_rows)
    width = grid.width

    plans: list[dict[str, Any]] = []
    for reg in regions:
        if not reg.rows:
            if plans:
                plans[-1]["notes"].extend(reg.before)
            continue
        parsed = [[parse_cell(cells[r][c]) for c in range(width)] for r in reg.rows]
        h = _header_count(parsed, continuing=bool(plans))
        if h == 0 and plans:
            # Continues the table above; the single rows in between are section labels.
            label = None
            if reg.before:
                labels = [clean_text(display(next(v for v in grid.cells[r] if display(v)))) for r in reg.before]
                label = " > ".join(labels)
                prev = plans[-1]["section"]
                if prev and not table_unit([labels[0]])[0] and table_unit([prev.split(" > ")[0]])[0]:
                    label = f"{prev.split(' > ')[0]} > {label}"  # keep the unit section above a group section
            plans[-1]["section"] = label
            plans[-1]["body"].extend((r, label) for r in reg.rows)
            continue
        plans.append(
            {
                "titles": reg.before,
                "header": reg.rows[:h],
                "body": [(r, None) for r in reg.rows[h:]],
                "notes": [],
                "section": None,
            }  # fmt: skip
        )

    tables: list[Table] = []
    rejected: list[Rejected] = []
    for i, p in enumerate(plans):
        if not p["body"]:
            rejected.append(Rejected(grid.name, i, "no data rows under the header", {"header_rows": p["header"]}))
            continue
        # A trailing note that the next table did not claim as its title stays with this table.
        sheet_title = tables[0].title.split(" — ")[0] if tables else ""
        t = _build(grid, cells, i, p["titles"], p["header"], p["body"], p["notes"], sheet_title)
        problem = validate(t)
        if problem:
            rejected.append(Rejected(grid.name, i, problem, {"cell_range": t.cell_range, "columns": len(t.columns)}))
        else:
            tables.append(t)
    if not plans:
        rejected.append(Rejected(grid.name, 0, "no table found on the sheet", {"rows": len(grid.cells)}))
    return tables, rejected


def validate(t: Table) -> str | None:
    """Reasons a table must not be served. Returning a reason sends it to quarantine, never to the bin."""
    data_cols = [c for c in t.columns if c.semantic not in ("section", "unit", "scale", "level", "flag")]
    if len(data_cols) < 2:
        return "fewer than two columns"
    if not t.rows:
        return "no data rows"
    if all(v is None for row in t.rows for v in row):
        return "every cell is empty"
    if all(c.name.startswith("column_") for c in data_cols):
        return "no header row could be identified"
    for c in data_cols:
        if c.dtype in ("int", "float") and c.coerced > 0.2 * len(t.rows):
            return f"column {c.name!r}: {c.coerced} of {len(t.rows)} cells do not match its type"
    return None
