"""Profile the raw sources before anything is designed around them: nulls, cardinality, distributions, and the
values that break the obvious assumptions. Writes docs/data-profile.md; reads raw files only, never modifies them."""

from __future__ import annotations

import gzip
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb

ASIN = re.compile(r"^[A-Z0-9]{10}$")


def _q(con: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    return con.execute(sql).fetchall()


def profile_interactions(path: Path, memory: str) -> list[str]:
    con = duckdb.connect()
    con.execute(
        f"SET enable_progress_bar=false; SET memory_limit='{memory}'; SET threads=4; SET preserve_insertion_order=false"
    )
    src = path.as_posix().replace("'", "''")
    con.execute(f"CREATE VIEW r AS SELECT * FROM read_csv('{src}', header=true, all_varchar=true)")
    out = ["## Interactions (`rating_only` CSV)", ""]
    (n, nu, ni, null_u, null_i, null_r, null_t) = _q(
        con,
        """SELECT count(*), count(DISTINCT user_id), count(DISTINCT parent_asin),
                  count(*) FILTER (user_id IS NULL OR user_id = ''), count(*) FILTER (parent_asin IS NULL OR parent_asin = ''),
                  count(*) FILTER (rating IS NULL), count(*) FILTER (timestamp IS NULL) FROM r""",
    )[0]
    out += [
        f"- rows: {n:,}; distinct users: {nu:,}; distinct items: {ni:,}",
        f"- empty user_id: {null_u:,}; empty parent_asin: {null_i:,}; null rating: {null_r:,}; null timestamp: {null_t:,}",
    ]
    bad_asin = _q(con, "SELECT count(*) FROM r WHERE NOT regexp_full_match(parent_asin, '[A-Z0-9]{10}')")[0][0]
    out.append(f"- parent_asin not matching `[A-Z0-9]{{10}}`: {bad_asin:,}")
    ratings = _q(con, "SELECT rating, count(*) FROM r GROUP BY 1 ORDER BY 1")
    out.append("- rating values: " + ", ".join(f"`{v}`: {c:,}" for v, c in ratings))
    ts = _q(
        con,
        """SELECT min(try_cast(timestamp AS BIGINT)), max(try_cast(timestamp AS BIGINT)),
                  count(*) FILTER (try_cast(timestamp AS BIGINT) IS NULL),
                  count(*) FILTER (try_cast(timestamp AS BIGINT) < 1e11) FROM r""",
    )[0]
    out.append(
        f"- timestamp (epoch ms) min {ts[0]} max {ts[1]}; unparseable {ts[2]:,}; looks like seconds not ms (<1e11): {ts[3]:,}"
    )
    con.execute(
        "CREATE TEMP TABLE t AS SELECT user_id, parent_asin, rating, make_timestamp(try_cast(timestamp AS BIGINT) * 1000) AS ts FROM r"
    )
    years = _q(con, "SELECT year(ts) y, count(*) FROM t GROUP BY 1 ORDER BY 1")
    out.append("- events per year: " + ", ".join(f"{y}: {c:,}" for y, c in years))
    months = _q(con, "SELECT strftime(ts, '%Y-%m'), count(*) FROM t WHERE ts >= '2022-01-01' GROUP BY 1 ORDER BY 1")
    out.append("- events per month since 2022: " + ", ".join(f"{m}: {c:,}" for m, c in months))
    dup_exact = _q(con, "SELECT count(*) - count(DISTINCT (user_id, parent_asin, rating, ts)) FROM t")[0][0]
    dup_pair = _q(con, "SELECT count(*) - count(DISTINCT (user_id, parent_asin)) FROM t")[0][0]
    out.append(f"- exact duplicate rows: {dup_exact:,}; repeat (user, item) pairs beyond the first: {dup_pair:,}")
    for who, col in (("user", "user_id"), ("item", "parent_asin")):
        q = _q(
            con,
            f"""WITH c AS (SELECT {col}, count(*) n FROM t GROUP BY 1)
                SELECT quantile_cont(n, [0.5, 0.9, 0.99, 0.999]), max(n), avg(n),
                       count(*) FILTER (n = 1), count(*) FILTER (n >= 5), count(*) FROM c""",
        )[0]
        qs = ", ".join(f"{p}: {v:g}" for p, v in zip(("p50", "p90", "p99", "p99.9"), q[0], strict=True))
        out.append(
            f"- interactions per {who}: {qs}, max {q[1]:,}, mean {q[2]:.2f}; exactly one: {q[3]:,} of {q[5]:,} "
            f"({q[3] / q[5]:.1%}); five or more: {q[4]:,}"
        )
    top = _q(con, "SELECT parent_asin, count(*) n FROM t GROUP BY 1 ORDER BY n DESC LIMIT 1")[0]
    share = _q(
        con,
        "WITH c AS (SELECT count(*) n FROM t GROUP BY parent_asin ORDER BY n DESC LIMIT 1000) SELECT sum(n) FROM c",
    )[0][0]
    out.append(f"- most reviewed item {top[0]} with {top[1]:,}; top 1,000 items hold {share / n:.1%} of all events")
    for cut in ("2022-07-01", "2023-01-01"):
        warm = _q(
            con,
            f"""WITH after AS (SELECT DISTINCT user_id FROM t WHERE ts >= '{cut}'),
                     before AS (SELECT DISTINCT user_id FROM t WHERE ts < '{cut}')
                SELECT count(*), count(*) FILTER (user_id IN (SELECT user_id FROM before)) FROM after""",
        )[0]
        out.append(
            f"- users active on/after {cut}: {warm[0]:,}, of whom {warm[1]:,} ({warm[1] / max(warm[0], 1):.1%}) have history before it"
        )
    return out


def profile_items(path: Path, interaction_items: set[str] | None = None) -> list[str]:
    n = bad_json = 0
    nulls: Counter[str] = Counter()
    types: dict[str, Counter[str]] = {}
    price_kinds: Counter[str] = Counter()
    price_examples: dict[str, str] = {}
    asins: Counter[str] = Counter()
    stores: Counter[str] = Counter()
    top_cat: Counter[str] = Counter()
    depth: Counter[int] = Counter()
    main_cat: Counter[str] = Counter()
    title_len: list[int] = []
    date_ok = date_present = 0
    odd_asin = 0
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            n += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad_json += 1
                continue
            for k, v in rec.items():
                types.setdefault(k, Counter())[type(v).__name__] += 1
                if v is None or v == "" or v == [] or v == {}:
                    nulls[k] += 1
            a = rec.get("parent_asin") or ""
            asins[a] += 1
            odd_asin += not ASIN.match(a)
            p = rec.get("price")
            kind = (
                "null"
                if p is None
                else type(p).__name__
                if not isinstance(p, str)
                else "numeric string"
                if re.fullmatch(r"\d+(\.\d+)?", p.strip())
                else "other string"
            )
            price_kinds[kind] += 1
            price_examples.setdefault(kind, repr(p)[:40])
            stores[rec.get("store") or "<none>"] += 1
            cats = rec.get("categories") or []
            depth[len(cats)] += 1
            top_cat[cats[0] if cats else "<none>"] += 1
            main_cat[rec.get("main_category") or "<none>"] += 1
            title_len.append(len(rec.get("title") or ""))
            d = (rec.get("details") or {}).get("Date First Available")
            if d:
                date_present += 1
                date_ok += bool(re.fullmatch(r"[A-Z][a-z]+ \d{1,2}, \d{4}", d.strip()))
    title_len.sort()
    dup = sum(c - 1 for c in asins.values() if c > 1)
    out = ["## Item metadata (`meta_*.jsonl.gz`)", ""]
    out.append(
        f"- lines: {n:,}; invalid JSON: {bad_json:,}; distinct parent_asin: {len(asins):,}; duplicate asins: {dup:,}"
    )
    out.append(f"- parent_asin not matching `[A-Z0-9]{{10}}`: {odd_asin:,}")
    out.append("- empty/null by field: " + ", ".join(f"{k} {v / n:.1%}" for k, v in sorted(nulls.items())))
    mixed = {k: dict(c) for k, c in types.items() if len(c) > 1}
    out.append(f"- fields with more than one JSON type: {mixed}")
    out.append(
        "- price kinds: " + ", ".join(f"{k} {v:,} (e.g. {price_examples[k]})" for k, v in price_kinds.most_common())
    )
    out.append(
        f"- stores: {len(stores):,} distinct; top: "
        + ", ".join(f"{s} {c:,}" for s, c in stores.most_common(6))
        + f"; stores with one item: {sum(1 for c in stores.values() if c == 1):,}"
    )
    out.append("- main_category: " + ", ".join(f"{s} {c:,}" for s, c in main_cat.most_common(8)))
    out.append("- categories[0]: " + ", ".join(f"{s} {c:,}" for s, c in top_cat.most_common(8)))
    out.append("- category path depth: " + ", ".join(f"{d}: {c:,}" for d, c in sorted(depth.items())))
    out.append(
        f"- title length chars p50 {title_len[len(title_len) // 2]}, p99 {title_len[int(len(title_len) * 0.99)]}, "
        f"max {title_len[-1]}, empty {sum(1 for x in title_len if x == 0):,}"
    )
    out.append(
        f"- details['Date First Available'] present {date_present:,} ({date_present / n:.1%}); "
        f"parses as 'Month D, YYYY': {date_ok:,}"
    )
    if interaction_items is not None:
        meta = set(asins)
        out.append(
            f"- interaction items without metadata: {len(interaction_items - meta):,}; "
            f"metadata items never interacted with: {len(meta - interaction_items):,}"
        )
    return out


def run(raw_dir: Path, out_path: Path, memory: str) -> None:
    ratings = next(raw_dir.glob("interactions*.csv.gz"))
    meta = next(raw_dir.glob("meta*.jsonl.gz"))
    lines = ["# Data profile", "", "Generated by `python -m reco profile` from the untouched raw files.", ""]
    lines += profile_interactions(ratings, memory) + [""]
    con = duckdb.connect()
    con.execute(f"SET enable_progress_bar=false; SET memory_limit='{memory}'")
    items = {
        r[0]
        for r in con.execute(
            "SELECT DISTINCT parent_asin FROM read_csv(?, header=true, all_varchar=true)", [str(ratings)]
        ).fetchall()
    }
    lines += profile_items(meta, items) + [""]
    out_path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
