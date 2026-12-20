"""Validated Parquet to model-ready arrays: dense ids, content features for the item tower, user sequences, the
temporal split, and the evaluation queries. Output is a versioned directory keyed by the ingest hash and the split.

Leakage rules enforced here (docs/decisions.md, "Leakage audit"):
  - The metadata fields average_rating and rating_number are a snapshot taken after the test period. They are
    never read. Ranker item statistics are recomputed from interactions strictly before each query's timestamp.
  - The item-ID vocabulary (which items get a learned ID embedding) is fitted on the training window only.
  - Every evaluation query's history is the user's events strictly before the query event.
"""

from __future__ import annotations

import json
import logging
import re
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pyarrow.parquet as pq

from reco.config import log

logger = logging.getLogger(__name__)

TITLE_TOKENS = 12
TITLE_BUCKETS = 1 << 17
HISTORY = 20  # most recent events the user tower sees
MIN_ID_COUNT = 5  # train-window interactions needed before an item earns its own ID embedding
PRICE_BUCKETS = 16
MAX_TRAIN_PER_USER = 50  # cap so a handful of very heavy reviewers do not dominate the loss
DEDUP_BUCKETS = 8
TOKEN = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class Split:
    val_start: str  # ISO date; training is strictly before this
    test_start: str


DEFAULT_SPLIT = Split(val_start="2022-07-01", test_start="2023-01-01")


def title_tokens(title: str | None) -> list[int]:
    """Stable hashed bag of up to TITLE_TOKENS distinct words; 0 is padding."""
    out: list[int] = []
    for tok in TOKEN.findall((title or "").lower()):
        if len(tok) < 2:
            continue
        h = zlib.crc32(tok.encode()) % (TITLE_BUCKETS - 1) + 1
        if h not in out:
            out.append(h)
            if len(out) == TITLE_TOKENS:
                break
    return out + [0] * (TITLE_TOKENS - len(out))


@dataclass
class Vocab:
    """Content vocabularies, saved with the features so serving encodes new items exactly as training did."""

    store: dict[str, int]
    cat_top: dict[str, int]
    cat_leaf: dict[str, int]
    price_edges: list[float]  # log-price bucket edges

    def encode(self, store: str | None, cats: list[str] | None, price_cents: int | None) -> tuple[int, int, int, int]:
        """(store, top category, leaf category, price bucket). 0 = missing, 1 = seen at serving but not in training."""
        s = 0 if not store else self.store.get(store, 1)
        top, leaf = category_keys(cats)
        t = 0 if top is None else self.cat_top.get(top, 1)
        f = 0 if leaf is None else self.cat_leaf.get(leaf, 1)
        p = 0 if not price_cents else 1 + int(np.searchsorted(self.price_edges, np.log(price_cents), side="right"))
        return s, t, f, p

    def to_json(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "cat_top": self.cat_top,
            "cat_leaf": self.cat_leaf,
            "price_edges": self.price_edges,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Vocab:
        return cls(d["store"], d["cat_top"], d["cat_leaf"], d["price_edges"])


def category_keys(cats: list[str] | None) -> tuple[str | None, str | None]:
    """The first path element is the department root for every item in a category dump, so the informative
    'top' level is the second element; the leaf is the full path (leaf names repeat under different parents)."""
    if not cats:
        return None, None
    top = cats[1] if len(cats) > 1 else cats[0]
    return top, " > ".join(cats)


def _vocab(values: list[str | None], min_count: int) -> dict[str, int]:
    counts: dict[str, int] = {}
    for v in values:
        if v is not None:
            counts[v] = counts.get(v, 0) + 1
    keep = sorted(k for k, c in counts.items() if c >= min_count)
    return {k: i + 2 for i, k in enumerate(keep)}  # 0 missing, 1 rare/unseen


def _ts(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp())


def _extend_ids(con: duckdb.DuckDBPyConnection, path: str, key: str, keys_sql: str) -> None:
    """Append ids for keys not yet in the id map at `path` (creating it on first use), in key order."""
    prev = (
        f"read_parquet('{path}')"
        if Path(path).exists()
        else f"(SELECT NULL::BIGINT AS idx, NULL::VARCHAR AS {key} WHERE false)"
    )
    con.execute(
        f"""CREATE OR REPLACE TEMP TABLE ids AS
            WITH p AS (SELECT * FROM {prev}), base AS (SELECT coalesce(max(idx), -1) AS m FROM p)
            SELECT idx, {key} FROM p
            UNION ALL
            SELECT (SELECT m FROM base) + row_number() OVER (ORDER BY k), k
            FROM ({keys_sql}) n WHERE k NOT IN (SELECT {key} FROM p)"""
    )
    tmp = path + ".tmp"
    con.execute(f"COPY (SELECT * FROM ids ORDER BY idx) TO '{tmp}' (FORMAT parquet)")
    Path(tmp).replace(path)


def build(parquet_dir: Path, ids_dir: Path, out_dir: Path, split: Split, memory: str, seed: int = 0) -> dict[str, Any]:
    ingest_manifest = json.loads((parquet_dir / "_ingest.json").read_text())
    out_dir.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(
        f"SET enable_progress_bar=false; SET memory_limit='{memory}'; SET threads=2; SET preserve_insertion_order=false"
    )
    con.execute(f"SET temp_directory='{(out_dir / '_tmp').as_posix()}'")
    items_pq = (parquet_dir / "items.parquet").as_posix()
    events_pq = (parquet_dir / "interactions.parquet").as_posix()
    t_val, t_test = _ts(split.val_start), _ts(split.test_start)

    # ---- dense ids, append-only across rebuilds: an asin or user keeps its id forever, new ones go on the end.
    # The FAISS index, the database and every feature array are indexed by these ids, so they must never shift.
    ids_dir.mkdir(parents=True, exist_ok=True)
    item_ids, user_ids = (ids_dir / "items.parquet").as_posix(), (ids_dir / "users.parquet").as_posix()
    con.execute(
        f"""CREATE TEMP TABLE cat AS
            SELECT asin, title, store, category_path, price_cents, first_available FROM read_parquet('{items_pq}')
            UNION ALL
            SELECT DISTINCT asin, NULL, NULL, NULL, NULL, NULL FROM read_parquet('{events_pq}')
            WHERE asin NOT IN (SELECT asin FROM read_parquet('{items_pq}'))"""
    )
    _extend_ids(con, item_ids, "asin", "SELECT asin AS k FROM cat")
    _extend_ids(con, user_ids, "user_id", f"SELECT DISTINCT user_id AS k FROM read_parquet('{events_pq}')")
    # items known from an earlier build but absent now keep their row, with no content
    con.execute(
        f"""CREATE TEMP TABLE item AS
            SELECT m.idx, m.asin, c.title, c.store, c.category_path, c.price_cents, c.first_available,
                   coalesce(c.title IS NOT NULL OR c.store IS NOT NULL OR c.category_path IS NOT NULL, false) AS has_meta
            FROM read_parquet('{item_ids}') m LEFT JOIN cat c USING (asin)"""
    )
    n_items = con.execute("SELECT count(*) FROM item").fetchone()[0]  # type: ignore[index]
    # ---- events: one per (user, item) - the earliest - as implicit positive feedback.
    # Joining 19M events to 10M user-id strings does not fit in this machine's memory, so the join runs on a 64-bit
    # hash of the id; a collision would silently merge two users, so it is checked rather than assumed away.
    con.execute(
        f"CREATE TEMP TABLE uh AS SELECT CAST(idx AS INTEGER) AS u, hash(user_id) AS h FROM read_parquet('{user_ids}')"
    )
    n_users_total, n_hashes = con.execute("SELECT count(*), count(DISTINCT h) FROM uh").fetchone()  # type: ignore[misc]
    if n_users_total != n_hashes:
        raise RuntimeError(f"user-id hash collision: {n_users_total} ids, {n_hashes} hashes")
    con.execute("CREATE TEMP TABLE ih AS SELECT CAST(idx AS INTEGER) AS i, asin FROM item")
    # in user-hash buckets, so each aggregation's hash table fits the memory limit without spilling to disk
    con.execute("CREATE TEMP TABLE ev (u INTEGER, i INTEGER, rating TINYINT, ts INTEGER)")
    for b in range(DEDUP_BUCKETS):
        con.execute(
            f"""INSERT INTO ev
                SELECT uh.u, e.i, e.rating, e.ts
                FROM (SELECT h, i, arg_min(rating, ts) AS rating, min(ts) AS ts
                      FROM (SELECT hash(user_id) AS h, ih.i, rating, CAST(epoch(event_ts) AS INTEGER) AS ts
                            FROM read_parquet('{events_pq}') JOIN ih USING (asin)
                            WHERE hash(user_id) % {DEDUP_BUCKETS} = {b})
                      GROUP BY h, i) e
                JOIN uh USING (h)"""
        )
    con.execute("DROP TABLE uh; DROP TABLE ih")
    con.execute(
        f"COPY (SELECT idx, asin, has_meta FROM item ORDER BY idx) TO '{(out_dir / 'items.parquet').as_posix()}' (FORMAT parquet)"
    )

    # ---- content features
    rows = con.execute("SELECT title, store, category_path, price_cents FROM item ORDER BY idx").fetchall()
    stores = [r[1] for r in rows]
    keys = [category_keys(r[2]) for r in rows]
    prices = np.array([r[3] or 0 for r in rows], dtype=np.float64)
    logp = np.log(prices[prices > 0])
    edges = np.quantile(logp, np.linspace(0, 1, PRICE_BUCKETS + 1)[1:-1]).tolist() if len(logp) else []
    vocab = Vocab(_vocab(stores, 2), _vocab([k[0] for k in keys], 1), _vocab([k[1] for k in keys], 3), edges)
    enc = np.array([vocab.encode(r[1], r[2], r[3]) for r in rows], dtype=np.int32).reshape(-1, 4)
    tokens = np.array([title_tokens(r[0]) for r in rows], dtype=np.int32).reshape(-1, TITLE_TOKENS)
    del rows

    # ---- item-ID vocabulary from the training window only
    counts = np.zeros(n_items, dtype=np.int64)
    for i, c in con.execute(f"SELECT i, count(*) FROM ev WHERE ts < {t_val} GROUP BY 1").fetchall():
        counts[i] = c
    eligible = np.flatnonzero(counts >= MIN_ID_COUNT)
    id_vocab = np.zeros(n_items, dtype=np.int32)
    id_vocab[eligible] = np.arange(1, len(eligible) + 1, dtype=np.int32)
    np.savez(
        out_dir / "item_features.npz",
        title=tokens,
        store=enc[:, 0],
        cat_top=enc[:, 1],
        cat_leaf=enc[:, 2],
        price=enc[:, 3],
        id_vocab=id_vocab,
        train_count=counts.astype(np.int32),
        price_cents=prices.astype(np.int32),
    )
    (out_dir / "vocab.json").write_text(json.dumps(vocab.to_json()), encoding="utf-8", newline="\n")

    # ---- all events in (user, ts) order: the sequence store everything else indexes into. Spill to Parquet and
    # close DuckDB first: holding its buffers and 19M-row arrays at once does not fit on a 16 GB machine.
    del tokens, enc, stores, keys
    seq_path = out_dir / "_events.parquet"
    con.execute(
        f"""COPY (SELECT CAST(u AS INTEGER) u, CAST(i AS INTEGER) i, ts, CAST(rating AS TINYINT) rating
                  FROM ev ORDER BY u, ts, i) TO '{seq_path.as_posix()}' (FORMAT parquet)"""
    )
    con.close()
    table = pq.read_table(seq_path)
    u, i, ts, rating = (table.column(k).to_numpy() for k in ("u", "i", "ts", "rating"))
    del table
    seq_path.unlink()
    n_users = int(n_users_total)
    user_start = np.searchsorted(u, np.arange(n_users + 1)).astype(np.int64)
    pos = np.arange(len(u), dtype=np.int32)
    first = user_start[u].astype(np.int32)
    np.savez(out_dir / "events.npz", u=u, i=i, ts=ts, rating=rating, user_start=user_start)

    # ---- training examples: every train-window event that has history, last MAX_TRAIN_PER_USER per user
    in_train = (ts < t_val) & (pos > first)
    train_pos = pos[in_train]
    n_train_events = np.bincount(u[train_pos], minlength=n_users)
    ends = np.cumsum(n_train_events)[u[train_pos]]
    rank_from_end = ends - np.arange(1, len(train_pos) + 1)
    train_pos = train_pos[rank_from_end < MAX_TRAIN_PER_USER]

    # ---- evaluation queries: each user's first event inside the window; warm = has history, cold = none
    rng = np.random.default_rng(seed)
    queries: dict[str, np.ndarray] = {}
    for name, lo, hi in (("val", t_val, t_test), ("test", t_test, 2**31 - 1)):
        mask = (ts >= lo) & (ts < hi)
        cand = pos[mask]
        # first in-window event per user
        _, first_idx = np.unique(u[cand], return_index=True)
        cand = cand[first_idx]
        warm = cand[cand > first[cand]]
        cold = cand[cand == first[cand]]
        queries[f"{name}_warm"] = np.sort(rng.permutation(warm)[: 60_000 if name == "val" else 25_000])
        queries[f"{name}_cold"] = np.sort(rng.permutation(cold)[:10_000])
    np.savez(out_dir / "examples.npz", train=train_pos, **queries)  # type: ignore[arg-type]

    manifest = {
        "ingest_sha256": ingest_manifest["inputs_sha256"],
        "split": {"val_start": split.val_start, "test_start": split.test_start},
        "seed": seed,
        "n_items": int(n_items),
        "n_users": n_users,
        "n_events_dedup": int(len(u)),
        "n_items_with_id_embedding": int(len(eligible)),
        "n_train_examples": int(len(train_pos)),
        "queries": {k: int(len(v)) for k, v in queries.items()},
        "vocab_sizes": {
            "store": len(vocab.store) + 2,
            "cat_top": len(vocab.cat_top) + 2,
            "cat_leaf": len(vocab.cat_leaf) + 2,
            "price": PRICE_BUCKETS + 1,
        },  # fmt: skip
        "constants": {
            "history": HISTORY,
            "title_tokens": TITLE_TOKENS,
            "title_buckets": TITLE_BUCKETS,
            "min_id_count": MIN_ID_COUNT,
            "max_train_per_user": MAX_TRAIN_PER_USER,
        },  # fmt: skip
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    log(logger, "features built", **{k: v for k, v in manifest.items() if not isinstance(v, dict)})
    return manifest
