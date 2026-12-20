"""Read-side view of the catalog: what a table is, where its Parquet lives, and what its columns mean."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import psycopg


@dataclass
class ColumnInfo:
    name: str
    dtype: str
    unit: str | None
    scale: float
    semantic: str | None
    null_count: int
    distinct_count: int
    sample_values: list[str]
    min_value: float | None = None
    max_value: float | None = None

    @property
    def numeric(self) -> bool:
        return self.dtype in ("int", "float")


@dataclass
class TableInfo:
    id: int
    title: str
    dataset: str
    filename: str
    sheet: str
    cell_range: str
    layout: str
    n_rows: int
    parquet_path: str
    raw_parquet_path: str
    is_current: bool
    notes: list[str]
    warnings: list[str]
    columns: list[ColumnInfo] = field(default_factory=list)

    def col(self, name: str) -> ColumnInfo | None:
        for c in self.columns:
            if c.name == name:
                return c
        lowered = name.strip().lower()
        return next((c for c in self.columns if c.name.lower() == lowered), None)

    @property
    def flags(self) -> set[str]:
        return {c.name for c in self.columns if c.semantic == "flag"}


_TABLE_SQL = """
SELECT t.id, t.title, t.dataset, f.filename, t.sheet, t.cell_range, t.layout, t.n_rows, t.parquet_path,
       t.raw_parquet_path, t.is_current, t.notes, t.warnings
FROM extracted_table t JOIN source_file f ON f.id = t.source_file_id
WHERE t.id = ANY(%s)
"""


def load_tables(conn: psycopg.Connection[Any], ids: list[int]) -> dict[int, TableInfo]:
    if not ids:
        return {}
    tables = {r["id"]: TableInfo(**r) for r in conn.execute(_TABLE_SQL, (ids,)).fetchall()}
    for r in conn.execute(
        """SELECT table_id, name, dtype, unit, scale, semantic, null_count, distinct_count, sample_values,
                  min_value, max_value
           FROM table_column WHERE table_id = ANY(%s) ORDER BY table_id, ordinal""",
        (ids,),
    ).fetchall():
        tid = r.pop("table_id")
        tables[tid].columns.append(ColumnInfo(**r))
    return tables


def describe(t: TableInfo) -> dict[str, Any]:
    """The compact schema shown to a planner: never the rows themselves."""
    return {
        "table_id": t.id,
        "title": t.title,
        "rows": t.n_rows,
        "columns": [
            {
                "name": c.name,
                "type": c.dtype,
                **({"unit": c.unit} if c.unit else {}),
                **({"scale": c.scale} if c.scale != 1 else {}),
                **({"role": c.semantic} if c.semantic else {}),
                "examples": c.sample_values[:5],
            }
            for c in t.columns
        ],
    }
