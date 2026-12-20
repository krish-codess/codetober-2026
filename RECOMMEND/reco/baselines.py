"""Retrieval baselines every model is reported against, and the cold-start fallback.

popularity      the most-reviewed items in the 90 days before the evaluation window. Also the documented
                fallback for users with no history: it is what we serve when there is nothing to personalise on.
leaf_popularity the most popular items in the leaf category of the user's most recent item, topped up with
                global popularity: a one-line heuristic that already uses the sequential signal.
"""

from __future__ import annotations

import numpy as np

from reco.train import Events

DAY = 86400


def popular_items(ev: Events, before_ts: int, days: int, k: int) -> np.ndarray:
    m = (ev.ts < before_ts) & (ev.ts >= before_ts - days * DAY)
    counts = np.bincount(ev.i[m], minlength=1)
    top = np.argsort(-counts, kind="stable")[:k]
    return top[counts[top] > 0]


def _exclude(cands: np.ndarray, seen: np.ndarray, k: int) -> np.ndarray:
    keep = cands[~np.isin(cands, seen)] if len(seen) else cands
    out = np.full(k, -1, dtype=np.int64)
    out[: min(k, len(keep))] = keep[:k]
    return out


def popularity(ev: Events, pos: np.ndarray, before_ts: int, k: int, days: int = 90) -> np.ndarray:
    top = popular_items(ev, before_ts, days, k + 200)
    return np.stack([_exclude(top, ev.seen(int(p)), k) for p in pos]) if len(pos) else np.zeros((0, k), np.int64)


def leaf_popularity(
    ev: Events, cat_leaf: np.ndarray, pos: np.ndarray, before_ts: int, k: int, days: int = 365
) -> np.ndarray:
    m = (ev.ts < before_ts) & (ev.ts >= before_ts - days * DAY)
    counts = np.bincount(ev.i[m], minlength=len(cat_leaf))
    order = np.argsort(-counts, kind="stable")
    order = order[counts[order] > 0]
    by_leaf: dict[int, np.ndarray] = {}
    leaf_of_order = cat_leaf[order]
    for leaf in np.unique(leaf_of_order):
        if leaf > 1:  # 0 missing, 1 rare: no meaningful leaf
            by_leaf[int(leaf)] = order[leaf_of_order == leaf][: k + 50]
    glob = order[: k + 200]
    rows = []
    for p in pos:
        hist = ev.history(np.array([p]), 1)[0]
        last = int(hist[-1])
        leaf_c = by_leaf.get(int(cat_leaf[last]), np.zeros(0, np.int64)) if last >= 0 else np.zeros(0, np.int64)
        cands = np.concatenate([leaf_c, glob])
        _, first = np.unique(cands, return_index=True)
        rows.append(_exclude(cands[np.sort(first)], ev.seen(int(p)), k))
    return np.stack(rows) if rows else np.zeros((0, k), np.int64)
