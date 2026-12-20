"""Two-stage retrieval.

Stage 1, tables: the question against every current table's summary, two ways at once: cosine distance on the
summary embedding (pgvector HNSW) and full-text rank (GIN), fused by reciprocal rank.

Stage 2, rows: inside each candidate, the question's words and numbers are matched against the actual cell
values (DuckDB over the table's Parquet) and its column names. A table whose cells contain "Italy" and "1940"
outranks one whose summary merely sounds similar, and the matched rows are the evidence the planner gets.
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb
import psycopg

from tant import catalog, compute
from tant.catalog import TableInfo

RRF_K = 60
STOPWORDS = frozenset(
    "a an the of in on at to for by with from and or is was were are be been what which who whom whose how many much "
    "did do does that this these those it its as than then there their has have had per each all any most least more "
    "less number total sum average mean between during after before over under into out up down not no".split()
)
_TOKEN = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")
_NUMBER = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{3})+(?:\.\d+)?(?![\w])|(?<![\w.])-?\d+(?:\.\d+)?(?![\w])")


def tokens(text: str) -> list[str]:
    text = re.sub(r"['’]s\b", "", text.lower())
    return _TOKEN.findall(text)


def stem(t: str) -> str:
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


@dataclass
class Link:
    column: str
    value: Any
    kind: str  # exact | contains | number
    rows: int
    span: tuple[int, int]  # token positions in the question


@dataclass
class Candidate:
    table: TableInfo
    stage1: float
    links: list[Link] = field(default_factory=list)
    column_hits: dict[str, float] = field(default_factory=dict)
    score: float = 0.0
    evidence_rows: list[int] = field(default_factory=list)
    title_hits: int = 0


def table_query(question: str) -> str:
    """An OR of the question's content words, for to_tsquery. Only [a-z0-9] reaches the query syntax."""
    words = [t for t in tokens(question) if t not in STOPWORDS and not t.replace(".", "").isdigit()]
    return " | ".join(dict.fromkeys(words)) or "x"


def stage1(conn: psycopg.Connection[Any], question: str, qvec: str | None, k: int = 8,
           dataset: str | None = None, pool: int = 40) -> list[tuple[int, float]]:  # fmt: skip
    """Top-k current tables by reciprocal-rank fusion of vector and full-text rankings. qvec None: lexical only."""
    lex = conn.execute(
        """SELECT id FROM extracted_table, to_tsquery('english', %(q)s) query
           WHERE is_current AND summary_tsv @@ query AND (%(ds)s::text IS NULL OR dataset = %(ds)s)
           ORDER BY ts_rank_cd(summary_tsv, query) DESC, id LIMIT %(n)s""",
        {"q": table_query(question), "ds": dataset, "n": pool},
    ).fetchall()
    scores: dict[int, float] = {}
    for rank, r in enumerate(lex):
        scores[r["id"]] = scores.get(r["id"], 0.0) + 1.0 / (RRF_K + rank + 1)
    if qvec is not None:
        vec = conn.execute(
            """SELECT id FROM extracted_table
               WHERE is_current AND (%(ds)s::text IS NULL OR dataset = %(ds)s)
               ORDER BY embedding <=> %(v)s::vector LIMIT %(n)s""",
            {"v": qvec, "ds": dataset, "n": pool},
        ).fetchall()
        for rank, r in enumerate(vec):
            scores[r["id"]] = scores.get(r["id"], 0.0) + 1.0 / (RRF_K + rank + 1)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:k]


@functools.lru_cache(maxsize=512)
def _distinct(path: str, column: str, parquet_dir: str, memory_limit: str) -> tuple[tuple[str, int], ...]:
    """Distinct text values of one column with their row counts. Parquet files never change, so this caches."""
    con = compute.connect(Path(parquet_dir), memory_limit)
    try:
        q = '"' + column.replace('"', '""') + '"'
        rows = con.execute(
            f"SELECT {q}, count(*) FROM read_parquet(?) WHERE {q} IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 20000",  # noqa: S608 - quoted catalog identifier
            [path],
        ).fetchall()
    finally:
        con.close()
    return tuple((str(v), int(n)) for v, n in rows)


def _ngrams(toks: list[str], max_n: int = 6) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for n in range(max_n, 0, -1):
        for i in range(len(toks) - n + 1):
            out.setdefault(" ".join(toks[i : i + n]), (i, i + n))
    return out


def _yearlike(x: float) -> bool:
    return x.is_integer() and 1800 <= x <= 2200


def numbers(question: str) -> list[float]:
    return [float(m.group().replace(",", "")) for m in _NUMBER.finditer(question)]


def stage2(question: str, cands: list[Candidate], parquet_dir: Path, memory_limit: str) -> list[Candidate]:
    q_toks = tokens(question)
    grams = _ngrams(q_toks)
    # Partial matches ("italy" inside "Italy (ITA)") only from n-grams that carry content, indexed by first word.
    by_first: dict[str, list[tuple[str, tuple[int, int]]]] = {}
    for g, span in grams.items():
        g_toks = g.split()
        if len(g) >= 4 and not all(x in STOPWORDS or x.isdigit() for x in g_toks):
            by_first.setdefault(g_toks[0], []).append((g, span))
    content = {stem(t) for t in q_toks if t not in STOPWORDS}
    nums = numbers(question)
    for cand in cands:
        t = cand.table
        has_year = any(c.semantic == "year" for c in t.columns)
        title_toks = {stem(x) for x in tokens(t.title) if x not in STOPWORDS and not x.isdigit()}
        cand.title_hits = len(title_toks & content)
        for c in t.columns:
            if c.semantic in ("flag", "scale", "level"):
                continue
            name_toks = {stem(x) for x in tokens(c.name) if x not in STOPWORDS}
            if name_toks:
                hit = len(name_toks & content) / len(name_toks)
                if hit:
                    cand.column_hits[c.name] = round(hit, 3)
            if c.dtype == "text":
                for value, n in _distinct(t.parquet_path, c.name, str(parquet_dir), memory_limit):
                    norm = " ".join(tokens(value))
                    if not norm or (norm in STOPWORDS):
                        continue
                    if norm in grams:
                        cand.links.append(Link(c.name, value, "exact", n, grams[norm]))
                    else:
                        v_toks = norm.split()
                        best = None
                        for g, span in (gs for tok in set(v_toks) for gs in by_first.get(tok, ())):
                            g_len = span[1] - span[0]
                            if f" {g} " in f" {norm} " and g_len * 2 >= len(v_toks):
                                if best is None or g_len > best[1][1] - best[1][0]:
                                    best = (g, span)
                        if best:
                            cand.links.append(Link(c.name, value, "contains", n, best[1]))
            elif c.numeric and nums and c.min_value is not None and c.max_value is not None:
                for x in nums:
                    # "2024" in a question is a year: in a table with a year column it links only there, not to
                    # every measure whose range happens to contain 2024.
                    if has_year and _yearlike(x) and c.semantic != "year":
                        continue
                    if c.min_value <= x <= c.max_value and (c.semantic == "year" or c.distinct_count <= 5000):
                        cand.links.append(Link(c.name, int(x) if x.is_integer() else x, "number", 0, (-1, -1)))
        # Prefer the longest match for each span of the question; drop contains-matches shadowed by exact ones.
        exact_spans = [lk.span for lk in cand.links if lk.kind == "exact"]
        cand.links = [
            lk
            for lk in cand.links
            if lk.kind != "contains" or not any(a <= lk.span[0] and lk.span[1] <= b for a, b in exact_spans)
        ][:60]
        covered = {i for lk in cand.links if lk.kind != "number" for i in range(*lk.span)}
        exact_cols = {lk.column for lk in cand.links if lk.kind == "exact"}
        # Each kind of evidence counts once per distinct thing matched, so a wide table with fifty columns that all
        # contain "2024" in their header does not outscore the narrow table that actually holds the answer.
        cand.score = (
            cand.stage1 * 40
            + 1.0 * len(exact_cols)
            + 0.15 * len(covered)
            + 0.3 * len({lk.value for lk in cand.links if lk.kind == "number"})
            + 0.5 * max(cand.column_hits.values(), default=0.0)
            + 0.5 * cand.title_hits
        )
    return sorted(cands, key=lambda c: (-c.score, c.table.id))


def evidence_rows(cand: Candidate, parquet_dir: Path, memory_limit: str, limit: int = 30) -> list[int]:
    """Rows containing the matched values: what the planner and the user see before any computation."""
    links = [lk for lk in cand.links if lk.kind in ("exact", "contains")][:8]
    if not links:
        return []
    con = compute.connect(parquet_dir, memory_limit)
    try:
        conds, params = [], [cand.table.parquet_path]
        for lk in links:
            conds.append('"' + lk.column.replace('"', '""') + '" = ?')
            params.append(lk.value)
        sql = f"SELECT _row FROM read_parquet(?) WHERE {' OR '.join(conds)} ORDER BY _row LIMIT {int(limit)}"  # noqa: S608
        return [int(r[0]) for r in con.execute(sql, params).fetchall()]
    except duckdb.Error:
        return []
    finally:
        con.close()


def retrieve(conn: psycopg.Connection[Any], question: str, qvec: str | None, parquet_dir: Path, memory_limit: str,
             k: int = 8, keep: int = 3, dataset: str | None = None) -> list[Candidate]:  # fmt: skip
    ranked = stage1(conn, question, qvec, k=k, dataset=dataset)
    infos = catalog.load_tables(conn, [i for i, _ in ranked])
    cands = [Candidate(infos[i], s) for i, s in ranked if i in infos]
    cands = stage2(question, cands, parquet_dir, memory_limit)[:keep]
    if cands:
        partner = join_partner(conn, question, cands[0], {c.table.id for c in cands}, parquet_dir, memory_limit,
                               dataset)  # fmt: skip
        if partner is not None:
            cands.insert(1, partner)
    for c in cands:
        c.evidence_rows = evidence_rows(c, parquet_dir, memory_limit)
    return cands


def join_partner(conn: psycopg.Connection[Any], question: str, top: Candidate, seen: set[int], parquet_dir: Path,
                 memory_limit: str, dataset: str | None, pool: int = 10) -> Candidate | None:  # fmt: skip
    """A table stage 1 missed that shares a key column with the best candidate and holds question words the best
    candidate does not ("segment revenue ... of companies headquartered in India": India is in the companies table,
    joined on the ticker). Without this, a join partner whose summary does not resemble the question is never seen."""
    keys = [re.sub(r"[^a-z0-9]", "", c.name.lower()) for c in top.table.columns
            if c.dtype == "text" and c.semantic not in ("flag", "scale", "level", "section", "unit")]  # fmt: skip
    if not keys:
        return None
    rows = conn.execute(
        """SELECT t.id FROM extracted_table t, to_tsquery('english', %(q)s) query
           WHERE t.is_current AND NOT (t.id = ANY(%(seen)s)) AND (%(ds)s::text IS NULL OR t.dataset = %(ds)s)
             AND EXISTS (SELECT 1 FROM table_column c WHERE c.table_id = t.id
                         AND regexp_replace(lower(c.name), '[^a-z0-9]', '', 'g') = ANY(%(keys)s))
           ORDER BY ts_rank_cd(t.summary_tsv, query) DESC, t.id LIMIT %(n)s""",
        {"q": table_query(question), "seen": list(seen), "ds": dataset, "keys": keys, "n": pool},
    ).fetchall()
    infos = catalog.load_tables(conn, [r["id"] for r in rows])
    if not infos:
        return None
    covered = {i for lk in top.links if lk.kind != "number" for i in range(*lk.span)}
    best: Candidate | None = None
    for cand in stage2(question, [Candidate(t, 0.0) for t in infos.values()], parquet_dir, memory_limit):
        new = [lk for lk in cand.links if lk.kind == "exact" and not set(range(*lk.span)) & covered]
        if new and (best is None or cand.score > best.score):
            best = cand
    return best


def search_chunks(conn: psycopg.Connection[Any], qvec: str, k: int = 5,
                  dataset: str | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """The text-only baseline's retrieval: nearest flattened-row chunks, ignoring table structure entirely."""
    return conn.execute(
        """SELECT c.id, c.table_id, c.first_row, c.last_row, c.content
           FROM text_chunk c JOIN extracted_table t ON t.id = c.table_id
           WHERE t.is_current AND (%(ds)s::text IS NULL OR t.dataset = %(ds)s)
           ORDER BY c.embedding <=> %(v)s::vector LIMIT %(k)s""",
        {"v": qvec, "k": k, "ds": dataset},
    ).fetchall()
