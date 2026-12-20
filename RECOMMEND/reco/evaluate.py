"""Retrieval evaluation on held-out time windows: every model against the baselines, on the same queries, with
bootstrap intervals and paired deltas. Ranking is evaluated separately in reco.ranker (NDCG on candidate sets)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from reco import baselines, metrics
from reco.features import Split
from reco.model import ItemFeatures, load
from reco.train import Events, evaluate_retrieval

KS = (10, 50, 100, 300)


def _ts(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp())


def _report(ranks: np.ndarray) -> dict[str, Any]:
    return {f"recall@{k}": metrics.summarize(metrics.recall_at_k(ranks, k)) for k in KS}


def retrieval_report(feature_dir: Path, model_dirs: list[Path], window: str = "test") -> dict[str, Any]:
    manifest = json.loads((feature_dir / "manifest.json").read_text())
    split = Split(**manifest["split"])
    start = _ts(split.test_start if window == "test" else split.val_start)
    ev = Events(feature_dir)
    feats = ItemFeatures.load(feature_dir / "item_features.npz")
    warm, cold = ev.examples[f"{window}_warm"], ev.examples[f"{window}_cold"]
    target_w, target_c = ev.i[warm], ev.i[cold]
    out: dict[str, Any] = {"window": window, "queries": {"warm": len(warm), "cold": len(cold)}, "warm": {}, "cold": {}}
    ranks: dict[str, np.ndarray] = {}

    k = max(KS)
    ranks["popularity"] = metrics.ranks_of_target(baselines.popularity(ev, warm, start, k), target_w)
    ranks["leaf_popularity"] = metrics.ranks_of_target(
        baselines.leaf_popularity(ev, feats.cols["cat_leaf"].numpy(), warm, start, k), target_w
    )
    for d in model_dirs:
        res = evaluate_retrieval(load(d / "model.pt"), feats, ev, warm, KS)
        ranks[d.name] = res["_ranks"]
    for name, r in ranks.items():
        out["warm"][name] = _report(r)
    base = ranks["popularity"]
    out["warm_delta_vs_popularity"] = {
        name: {
            f"recall@{kk}": dict(
                zip(
                    ("mean", "ci_low", "ci_high"),
                    metrics.paired_bootstrap_delta(metrics.recall_at_k(r, kk), metrics.recall_at_k(base, kk)),
                    strict=True,
                )  # fmt: skip
            )
            for kk in (100, 300)
        }
        for name, r in ranks.items()
        if name != "popularity"
    }
    # cold start: the fallback is all we can serve; measure it, and the alternatives we did not choose
    for days in (30, 90, 365):
        r = metrics.ranks_of_target(baselines.popularity(ev, cold, start, k, days=days), target_c)
        out["cold"][f"popularity_{days}d"] = _report(r)
    return out
