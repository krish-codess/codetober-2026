"""Archived menu page -> menu lines. Written against what the captures actually contain
(docs/DATA_PROFILE.md): bodies that are sometimes still gzip-encoded, cp1252 bytes in pages that
claim UTF-8, and three table layouts over the years:

  2013-2022  one table, Food | Size | Price, section names as full-width rows
  2023-2024  one table per section, FOOD | PRICE | CAL, section name in the heading above
  2025-      one table per section, Food | Size | Calories | Price ($), prices without '$'

Columns are found by header text, never by position, so a fourth layout either maps or yields a
skipped table that the collector reports."""

from __future__ import annotations

import gzip
from dataclasses import dataclass, field
from html.parser import HTMLParser

HEADINGS = {"h1", "h2", "h3", "h4"}


def decode(body: bytes) -> str:
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return body.decode("cp1252", errors="replace")


@dataclass
class _Table:
    heading: str
    header: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)


class _TableReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[_Table] = []
        self._table: _Table | None = None
        self._row: list[str] | None = None
        self._row_is_header = False
        self._cell: list[str] | None = None
        self._heading: list[str] | None = None
        self._last_heading = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table" and self._table is None:  # nested tables are read as text of the outer
            self._table = _Table(self._last_heading)
        elif self._table is None:
            if tag in HEADINGS:
                self._heading = []
        elif tag == "tr":
            self._row, self._row_is_header = [], False
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
            self._row_is_header |= tag == "th"

    def handle_endtag(self, tag: str) -> None:
        if tag in HEADINGS and self._heading is not None and self._table is None:
            self._last_heading = " ".join("".join(self._heading).split())
            self._heading = None
        elif self._table is None:
            return
        elif tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row_is_header and not self._table.header:
                self._table.header = self._row
            elif self._row:
                self._table.rows.append(self._row)
            self._row = None
        elif tag == "table":
            self.tables.append(self._table)
            self._table = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)
        elif self._heading is not None:
            self._heading.append(data)


def _column(header: list[str], *needles: str) -> int | None:
    for i, h in enumerate(header):
        if any(h.lower().startswith(n) for n in needles):
            return i
    return None


@dataclass(frozen=True)
class ParsedPage:
    lines: list[dict[str, str | None]]  # section, item_name, size, description, price_text
    tables: int
    tables_skipped: int  # no recognisable name and price column


def extract_menu_lines(body: bytes) -> ParsedPage:
    reader = _TableReader()
    reader.feed(decode(body))
    lines: list[dict[str, str | None]] = []
    skipped = 0
    for table in reader.tables:
        name_i = _column(table.header, "food", "item", "menu")
        price_i = _column(table.header, "price")
        if name_i is None or price_i is None:
            skipped += 1
            continue
        size_i = _column(table.header, "size")
        cal_i = _column(table.header, "cal")
        section = table.heading
        for row in table.rows:
            if len(row) == 1:  # full-width row: a section name
                section = row[0]
                continue
            if len(row) <= max(name_i, price_i) or not row[name_i] or not row[price_i]:
                continue
            calories = row[cal_i] if cal_i is not None and cal_i < len(row) else ""
            if calories and "cal" not in calories.lower():
                calories += " Cal."
            lines.append(
                {
                    "section": section or None,
                    "item_name": row[name_i],
                    "size": (row[size_i] if size_i is not None and size_i < len(row) else "")
                    or None,
                    "description": calories or None,
                    "price_text": row[price_i],
                }
            )
    return ParsedPage(lines, len(reader.tables), skipped)
