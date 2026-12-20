"""Second stage: a LightGBM LambdaRank model that re-orders the retriever's candidates using features the retriever
cannot use. Either they depend on the (user, item) pair beyond one dot product, or they are too costly to compute
over 1.6M items but cheap over 300.

Every feature is computed as of the query timestamp t from events strictly before t (the leakage rule). Offline,
that means exact as-of windows over the full event log. At serving time the same definitions are read from an item
statistics snapshot (see ItemStats) refreshed by a job, so serving lags training by at most the snapshot age.

Ranking is measured with NDCG@10 over the candidate set. That is a different question from Recall@K, and the two
are never folded into one number (reco.metrics).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np

from reco import metrics
from reco.train import Events

DAY = 86400
FEATURES = [
    "retrieval_score", "retrieval_rank", "pop_30d", "pop_365d", "pop_all", "pop_rank_in_set", "avg_rating",
    "item_age_days", "days_since_item_last", "log_price", "has_price", "id_embedded", "hist_len", "user_avg_rating",
    "days_since_user_last", "same_leaf_as_last", "top_share", "store_count", "max_sim_hist", "mean_sim_hist",
]  # fmt: skip


class ItemTimeline:
    """Per-item sorted event times and running rating sums, for exact as-of counts at any timestamp."""

    BIG = np.int64(1) << 32

    def __init__(self, ev: Events) -> None:
        order = np.lexsort((ev.ts, ev.i))
        self.key = ev.i[order].astype(np.int64) * self.BIG + ev.ts[order].astype(np.int64)
        self.cum_rating = np.concatenate([[0], np.cumsum(ev.rating[order].astype(np.int64))])
        n_items = int(ev.i.max()) + 1 if len(ev.i) else 0
        self.start = np.searchsorted(self.key, np.arange(n_items + 1, dtype=np.int64) * self.BIG)

    def _pos(self, items: np.ndarray, t: np.ndarray) -> np.ndarray:
        return np.searchsorted(self.key, items.astype(np.int64) * self.BIG + t.astype(np.int64))

    def count_between(self, items: np.ndarray, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
        return self._pos(items, hi) - self._pos(items, lo)

    def stats(self, items: np.ndarray, t: np.ndarray) -> dict[str, np.ndarray]:
        first = self.start[items]
        end = self._pos(items, t)  # events strictly before t
        n_all = end - first
        rating_sum = self.cum_rating[end] - self.cum_rating[first]
        first_ts = np.where(n_all > 0, self.key[np.minimum(first, len(self.key) - 1)] % self.BIG, t)
        last_ts = np.where(n_all > 0, self.key[np.maximum(end - 1, 0)] % self.BIG, t)
        return {
            "pop_30d": self.count_between(items, t - 30 * DAY, t),
            "pop_365d": self.count_between(items, t - 365 * DAY, t),
            "pop_all": n_all,
            "avg_rating": np.where(n_all > 0, rating_sum / np.maximum(n_all, 1), np.nan),
            "item_age_days": (t - first_ts) / DAY,
            "days_since_item_last": (t - last_ts) / DAY,
        }


@dataclass
class ItemStats:
    """The serving-time snapshot of ItemTimeline.stats at one timestamp, one row per item."""

    as_of: int
    cols: dict[str, np.ndarray]

    @classmethod
    def compute(cls, tl: ItemTimeline, n_items: int, as_of: int) -> ItemStats:
        items = np.arange(n_items)
        s = tl.stats(items, np.full(n_items, as_of, dtype=np.int64))
        return cls(as_of, {k: v.astype(np.float32) for k, v in s.items()})

    def save(self, path: Path) -> None:
        np.savez(path, as_of=np.int64(self.as_of), **self.cols)  # type: ignore[arg-type]

    @classmethod
    def load(cls, path: Path) -> ItemStats:
        with np.load(path) as z:
            return cls(int(z["as_of"]), {k: z[k] for k in z.files if k != "as_of"})

    def lookup(self, items: np.ndarray) -> dict[str, np.ndarray]:
        """Items beyond the snapshot (created since) get the values of an item nobody has interacted with yet."""
        n = len(next(iter(self.cols.values())))
        known = items < n
        idx = np.where(known, items, 0)
        out = {}
        for k, v in self.cols.items():
            col = v[idx].astype(np.float64)
            fill = {"avg_rating": np.nan}.get(k, 0.0)
            out[k] = np.where(known, col, fill)
        return out


def pair_features(
    cands: np.ndarray, scores: np.ndarray, item_stats: dict[str, np.ndarray], hist: np.ndarray,
    user_ratings: np.ndarray, user_last_days: float, item_vecs: np.ndarray, cand_vecs: np.ndarray,
    content: dict[str, np.ndarray], price_cents: np.ndarray,
) -> np.ndarray:  # fmt: skip
    """One query's feature matrix [len(cands), len(FEATURES)].

    hist: the user's history item ids (oldest to newest, -1 padded). item_vecs: their embeddings, one row per
    history slot. cand_vecs: the candidates' embeddings. content: per-candidate store / cat_top / cat_leaf /
    id_vocab, and the same for history slots under the "hist_" prefix.
    """
    n = len(cands)
    real = hist >= 0
    n_hist = int(real.sum())
    pop30 = item_stats["pop_30d"]
    pop_rank = np.empty(n)
    pop_rank[np.argsort(-pop30, kind="stable")] = np.arange(n)
    if n_hist:
        sims = cand_vecs @ item_vecs[real].T
        max_sim, mean_sim = sims.max(1), sims.mean(1)
        last_leaf = content["hist_cat_leaf"][real][-1]
        same_leaf = (content["cat_leaf"] == last_leaf) & (last_leaf > 1)
        tops = content["hist_cat_top"][real]
        top_share = (content["cat_top"][:, None] == tops[None, :]).mean(1) * (content["cat_top"] > 1)
        stores = content["hist_store"][real]
        store_count = (content["store"][:, None] == stores[None, :]).sum(1) * (content["store"] > 1)
    else:
        max_sim = mean_sim = top_share = store_count = np.zeros(n)
        same_leaf = np.zeros(n, dtype=bool)
    cols = [
        scores, np.arange(n), pop30, item_stats["pop_365d"], item_stats["pop_all"], pop_rank,
        item_stats["avg_rating"], item_stats["item_age_days"], item_stats["days_since_item_last"],
        np.log(np.maximum(price_cents, 1)), price_cents > 0, content["id_vocab"] > 0, np.full(n, n_hist),
        np.full(n, user_ratings.mean() if len(user_ratings) else np.nan), np.full(n, user_last_days),
        same_leaf, top_share, store_count, max_sim, mean_sim,
    ]  # fmt: skip
    return np.column_stack([np.asarray(c, dtype=np.float32) for c in cols])


@dataclass(frozen=True)
class RankerConfig:
    num_leaves: int = 63
    learning_rate: float = 0.05
    n_estimators: int = 400
    min_data_in_leaf: int = 50
    seed: int = 0


def fit(x: np.ndarray, y: np.ndarray, groups: np.ndarray, xv: np.ndarray, yv: np.ndarray, gv: np.ndarray,
        cfg: RankerConfig) -> lgb.Booster:  # fmt: skip
    params = {
        "objective": "lambdarank", "metric": "ndcg", "ndcg_eval_at": [10], "num_leaves": cfg.num_leaves,
        "learning_rate": cfg.learning_rate, "min_data_in_leaf": cfg.min_data_in_leaf, "seed": cfg.seed,
        "deterministic": True, "num_threads": 4, "verbose": -1, "lambdarank_truncation_level": 30,
    }  # fmt: skip
    dtrain = lgb.Dataset(x, y, group=groups, feature_name=FEATURES)
    dval = lgb.Dataset(xv, yv, group=gv, reference=dtrain)
    return lgb.train(
        params, dtrain, cfg.n_estimators, valid_sets=[dval], callbacks=[lgb.early_stopping(40, verbose=False)]
    )


def ndcg_report(scores: np.ndarray, y: np.ndarray, groups: np.ndarray, n_queries_total: int) -> dict[str, Any]:
    """NDCG@10 within candidate sets. `conditional` covers only queries whose positive was retrieved (the
    ranker's own job); `overall` divides by every query, so a retrieval miss counts as 0 (the user's view)."""
    ranks = np.zeros(len(groups), dtype=np.int64)
    hit = np.zeros(len(groups), dtype=bool)
    s = 0
    for q, g in enumerate(groups):
        order = np.argsort(-scores[s : s + g], kind="stable")
        pos = np.flatnonzero(y[s : s + g][order] > 0)
        hit[q] = len(pos) > 0
        ranks[q] = pos[0] + 1 if len(pos) else 0
        s += g
    nd = metrics.ndcg_at_k(ranks, 10)
    overall = np.concatenate([nd, np.zeros(max(0, n_queries_total - len(nd)))])
    return {"ndcg@10_conditional": metrics.summarize(nd[hit]), "ndcg@10_overall": metrics.summarize(overall),
            "_per_query": overall}  # fmt: skip


def save(booster: lgb.Booster, path: Path, meta: dict[str, Any]) -> None:
    booster.save_model(str(path / "ranker.txt"))
    (path / "config.json").write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8", newline="\n")
