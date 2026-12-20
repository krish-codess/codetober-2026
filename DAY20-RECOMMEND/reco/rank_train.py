"""Train and evaluate the ranker on the retriever's real candidate sets.

The ranker learns from validation-window queries and is evaluated on test-window queries. Its candidates come from
the same IVF index configuration that serves traffic, so it trains on the distribution it will rerank.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from reco import metrics, ranker
from reco.config import log
from reco.features import HISTORY
from reco.index import ItemIndex
from reco.model import ItemFeatures, embed_items, embed_users, load
from reco.train import Events, search_excluding

logger = logging.getLogger(__name__)


def featurize(
    ev: Events, tl: ranker.ItemTimeline, feats: ItemFeatures, item_vecs: np.ndarray, user_vecs: np.ndarray,
    pos: np.ndarray, cands: np.ndarray, price_cents: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:  # fmt: skip
    cols = {k: v.numpy() for k, v in feats.cols.items()}
    hists = ev.history(pos, HISTORY)
    xs, ys, groups = [], [], []
    for q, p in enumerate(pos):
        c = cands[q][cands[q] >= 0]
        if not len(c):
            continue
        t = int(ev.ts[p])
        h = hists[q]
        hv = h[h >= 0]
        cv = item_vecs[c].astype(np.float32)
        scores = cv @ user_vecs[q]
        start = ev.user_start[ev.u[p]]
        content = {k: cols[k][c] for k in ("store", "cat_top", "cat_leaf", "id_vocab")}
        hist_c = {f"hist_{k}": np.where(h >= 0, cols[k][np.maximum(h, 0)], 0) for k in ("store", "cat_top", "cat_leaf")}
        x = ranker.pair_features(
            c, scores, tl.stats(c, np.full(len(c), t, dtype=np.int64)), h, ev.rating[start:p].astype(np.float64),
            (t - int(ev.ts[p - 1])) / ranker.DAY if p > start else np.nan,
            item_vecs[np.maximum(h, 0)].astype(np.float32) if len(hv) else np.zeros((0, item_vecs.shape[1])),
            cv, content | hist_c, price_cents[c],
        )  # fmt: skip
        xs.append(x)
        ys.append((c == ev.i[p]).astype(np.int32))
        groups.append(len(c))
    return np.concatenate(xs), np.concatenate(ys), np.array(groups)


def _only_hits(x: np.ndarray, y: np.ndarray, g: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    bounds = np.concatenate([[0], np.cumsum(g)])
    keep = [q for q in range(len(g)) if y[bounds[q] : bounds[q + 1]].any()]
    rows = np.concatenate([np.arange(bounds[q], bounds[q + 1]) for q in keep]) if keep else np.zeros(0, np.int64)
    return x[rows], y[rows], g[keep]


def run(
    feature_dir: Path, retrieval_dir: Path, artifact_root: Path, k: int, nprobe: int,
    nlist: int, cfg: ranker.RankerConfig, max_val_queries: int = 60_000,
) -> Path:  # fmt: skip
    t0 = time.time()
    ev = Events(feature_dir)
    feats = ItemFeatures.load(feature_dir / "item_features.npz")
    with np.load(feature_dir / "item_features.npz") as z:
        price_cents = z["price_cents"]
    model = load(retrieval_dir / "model.pt")
    item_vecs = embed_items(model, feats)
    index = ItemIndex.build(item_vecs, np.arange(len(item_vecs)), nlist=nlist, kind="flat", nprobe=nprobe)
    item_vecs16 = item_vecs.astype(np.float16)  # pair features only need ~3 significant digits
    del item_vecs
    tl = ranker.ItemTimeline(ev)
    log(logger, "ranker: index and timeline ready", seconds=round(time.time() - t0, 1))

    def sets(name: str, limit: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
        pos = ev.examples[name][:limit]
        uv = embed_users(model, feats, ev.history(pos))
        cands = search_excluding(index, uv, k, ev, pos)
        x, y, g = featurize(ev, tl, feats, item_vecs16, uv, pos, cands, price_cents)
        log(logger, "ranker: featurized", window=name, queries=len(pos), rows=len(y))
        return x, y, g, len(pos)

    xv, yv, gv, _ = sets("val_warm", max_val_queries)
    xv, yv, gv = _only_hits(xv, yv, gv)  # a query with no positive contributes no LambdaRank gradient
    n_fit = int(len(gv) * 0.85)
    cut = int(gv[:n_fit].sum())
    booster = ranker.fit(xv[:cut], yv[:cut], gv[:n_fit], xv[cut:], yv[cut:], gv[n_fit:], cfg)
    del xv, yv

    xt, yt, gt, n_test = sets("test_warm", 10**9)
    report: dict[str, Any] = {
        "queries_test": n_test,
        "queries_with_hit": int(len(_only_hits(xt[:, :1], yt, gt)[2])),
        "methods": {},
    }
    per_query = {}
    for name, score in (
        ("retrieval_order", -xt[:, ranker.FEATURES.index("retrieval_rank")]),
        ("popularity_order", xt[:, ranker.FEATURES.index("pop_30d")]),
        ("lightgbm_lambdarank", booster.predict(xt, num_threads=4)),
    ):
        r = ranker.ndcg_report(np.asarray(score), yt, gt, n_test)
        per_query[name] = r.pop("_per_query")
        report["methods"][name] = r
    report["delta_vs_retrieval_order"] = dict(
        zip(("mean", "ci_low", "ci_high"),
            metrics.paired_bootstrap_delta(per_query["lightgbm_lambdarank"], per_query["retrieval_order"]), strict=True)
    )  # fmt: skip
    gain = booster.feature_importance("gain")
    report["feature_gain"] = dict(
        sorted(zip(ranker.FEATURES, (float(x) for x in gain), strict=True), key=lambda kv: -kv[1])
    )
    version = f"rk-{datetime.now(UTC):%Y%m%d%H%M%S}"
    out = artifact_root / "models" / version
    out.mkdir(parents=True, exist_ok=True)
    ranker.save(booster, out, {"version": version, "kind": "ranker", "parent_version": retrieval_dir.name,
                               "params": cfg.__dict__, "k": k, "nprobe": nprobe, "nlist": nlist,
                               "best_iteration": booster.best_iteration, "seconds": round(time.time() - t0, 1)})  # fmt: skip
    (out / "metrics.json").write_text(json.dumps(report, indent=2), encoding="utf-8", newline="\n")
    return out
