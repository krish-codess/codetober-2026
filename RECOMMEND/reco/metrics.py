"""Offline metrics. Retrieval and ranking are measured differently and never mixed:

  retrieval  Recall@K over the full corpus: did the held-out item make it into the top K candidates at all?
  ranking    NDCG@K over the candidate set the retriever produced: given the candidates, how high is it placed?

Each query has exactly one held-out positive (the user's next item), so Recall@K is the hit rate at K and
NDCG@K is 1/log2(1 + rank) when the positive is ranked within K, else 0.
"""

from __future__ import annotations

import numpy as np


def ranks_of_target(ranked: np.ndarray, target: np.ndarray) -> np.ndarray:
    """ranked: [Q, K] item ids best first (-1 padding); target: [Q]. Returns the 1-based rank, or 0 if absent."""
    hit = ranked == target[:, None]
    return np.where(hit.any(1), hit.argmax(1) + 1, 0)


def recall_at_k(ranks: np.ndarray, k: int) -> np.ndarray:
    """Per-query 0/1 vector (single positive per query)."""
    return ((ranks > 0) & (ranks <= k)).astype(np.float64)


def ndcg_at_k(ranks: np.ndarray, k: int) -> np.ndarray:
    """Per-query NDCG@k with one relevant item: the ideal DCG is 1, so NDCG = 1/log2(1 + rank)."""
    out = np.zeros(len(ranks), dtype=np.float64)
    ok = (ranks > 0) & (ranks <= k)
    out[ok] = 1.0 / np.log2(1.0 + ranks[ok])
    return out


def mrr(ranks: np.ndarray) -> np.ndarray:
    return np.where(ranks > 0, 1.0 / np.maximum(ranks, 1), 0.0)


def bootstrap_ci(
    values: np.ndarray, n_boot: int = 1000, seed: int = 0, alpha: float = 0.05
) -> tuple[float, float, float]:
    """Mean and a percentile bootstrap interval over queries."""
    if len(values) == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    means = np.array([values[rng.integers(0, len(values), len(values))].mean() for _ in range(n_boot)])
    lo, hi = np.quantile(means, [alpha / 2, 1 - alpha / 2])
    return float(values.mean()), float(lo), float(hi)


def paired_bootstrap_delta(
    a: np.ndarray, b: np.ndarray, n_boot: int = 1000, seed: int = 0
) -> tuple[float, float, float]:
    """Mean of (a - b) over the same queries, with a bootstrap interval: the comparison that matters between models."""
    return bootstrap_ci(a - b, n_boot=n_boot, seed=seed)


def summarize(per_query: np.ndarray) -> dict[str, float]:
    m, lo, hi = bootstrap_ci(per_query)
    return {"mean": round(m, 5), "ci_low": round(lo, 5), "ci_high": round(hi, 5), "n": int(len(per_query))}
