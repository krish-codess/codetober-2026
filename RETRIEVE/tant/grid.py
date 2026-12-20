"""Readers: every supported format becomes the same thing, a rectangular grid of raw cells plus its merged ranges.

xlsx keeps merges and first-column indentation; HTML keeps rowspan/colspan as merges; CSV has neither.
Nothing is typed or interpreted here.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

MAX_CELLS_PER_SHEET = 3_000_000  # a sheet bigger than this is quarantined, not half-read


class UnreadableFile(Exception):
    """The file cannot be turned into grids at all; the whole file goes to quarantine."""


@dataclass
class Grid:
    name: str
    cells: list[list[Any]]
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)  # r0, c0, r1, c1 inclusive, 0-based
    indents: dict[int, int] = field(default_factory=dict)  # row -> indent level of its first cell
    warnings: list[str] = field(default_factory=list)

    @property
    def width(self) -> int:
        return max((len(r) for r in self.cells), default=0)


def _rectangular(rows: list[list[Any]]) -> tuple[list[list[Any]], int]:
    width = max((len(r) for r in rows), default=0)
    ragged = sum(1 for r in rows if len(r) != width)
    return [list(r) + [None] * (width - len(r)) for r in rows], ragged


def read_xlsx(path: Path) -> list[Grid]:
    import openpyxl
    from openpyxl.utils.exceptions import InvalidFileException

    try:
        wb = openpyxl.load_workbook(path, data_only=True)  # cached values, never formulas
    except (InvalidFileException, KeyError, OSError, ValueError) as exc:
        raise UnreadableFile(f"not a readable xlsx workbook: {exc}") from exc
    grids = []
    for ws in wb.worksheets:
        if ws.max_row * ws.max_column > MAX_CELLS_PER_SHEET:
            size = ws.max_row * ws.max_column
            raise UnreadableFile(f"sheet {ws.title!r} has {size} cells (limit {MAX_CELLS_PER_SHEET})")
        cells = [list(r) for r in ws.iter_rows(values_only=True)]
        merges = [(m.min_row - 1, m.min_col - 1, m.max_row - 1, m.max_col - 1) for m in ws.merged_cells.ranges]
        indents = {}
        for row in ws.iter_rows(min_col=1, max_col=1):
            cell = row[0]
            level = int(getattr(cell.alignment, "indent", 0) or 0)
            if level:
                indents[cell.row - 1] = level
        grid = Grid(ws.title, cells, merges, indents)
        if ws.sheet_state != "visible":
            grid.warnings.append(f"sheet is {ws.sheet_state}")
        grids.append(grid)
    return grids


def decode(data: bytes) -> tuple[str, str | None]:
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace"), "not UTF-8; decoded as Windows-1252"


def read_delimited(path: Path) -> list[Grid]:
    text, warning = decode(path.read_bytes())
    if "\x00" in text[:4096]:
        raise UnreadableFile("binary content in a text file")
    sample = text[:20000]
    try:
        dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel_tab if path.suffix.lower() == ".tsv" else csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect)]
    if len(rows) * max((len(r) for r in rows), default=0) > MAX_CELLS_PER_SHEET:
        raise UnreadableFile(f"file has more than {MAX_CELLS_PER_SHEET} cells")
    cells, ragged = _rectangular([[c if c != "" else None for c in r] for r in rows])
    grid = Grid(path.stem, cells)
    if warning:
        grid.warnings.append(warning)
    if ragged:
        grid.warnings.append(f"{ragged} rows had a different number of fields than the widest row; padded")
    return [grid]


class _TableParser(HTMLParser):
    """Collects every <table>; rowspan/colspan become merged ranges, like a spreadsheet's."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[tuple[str, int, int]]]] = []
        self._stack: list[list[list[tuple[str, int, int]]]] = []
        self._cell: list[str] | None = None
        self._span = (1, 1)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack:
            if not self._stack[-1]:
                self._stack[-1].append([])
            self._cell = []
            self._span = (_int(a.get("rowspan")), _int(a.get("colspan")))
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cell is not None and self._stack:
            self._stack[-1][-1].append(("".join(self._cell).strip(), *self._span))
            self._cell = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _int(v: str | None) -> int:
    try:
        return max(1, min(int(v or 1), 1000))
    except ValueError:
        return 1


def read_html(path: Path) -> list[Grid]:
    text, warning = decode(path.read_bytes())
    parser = _TableParser()
    parser.feed(text)
    grids = []
    for i, table in enumerate(parser.tables):
        placed: dict[tuple[int, int], str] = {}
        merges = []
        for r, row in enumerate(table):
            c = 0
            for value, rowspan, colspan in row:
                while (r, c) in placed:
                    c += 1
                for dr in range(rowspan):
                    for dc in range(colspan):
                        placed[(r + dr, c + dc)] = value if (dr, dc) == (0, 0) else ""
                if rowspan > 1 or colspan > 1:
                    merges.append((r, c, r + rowspan - 1, c + colspan - 1))
                c += colspan
        if not placed:
            continue
        height = max(r for r, _ in placed) + 1
        width = max(c for _, c in placed) + 1
        cells = [[placed.get((r, c)) or None for c in range(width)] for r in range(height)]
        grid = Grid(f"table {i + 1}", cells, merges)
        if warning:
            grid.warnings.append(warning)
        grids.append(grid)
    return grids


READERS = {".xlsx": read_xlsx, ".xlsm": read_xlsx, ".csv": read_delimited, ".tsv": read_delimited,
           ".txt": read_delimited, ".html": read_html, ".htm": read_html}  # fmt: skip


def read(path: Path) -> list[Grid]:
    reader = READERS.get(path.suffix.lower())
    if reader is None:
        raise UnreadableFile(f"unsupported file type {path.suffix!r}; supported: {', '.join(sorted(READERS))}")
    return reader(path)
