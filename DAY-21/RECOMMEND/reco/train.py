"""Train the two-tower retriever with sampled softmax.

Negatives, and why they are sampled the way they are: at serving time the retriever scores the user against the
*entire* corpus, uniformly. In-batch negatives alone are drawn in proportion to popularity, so the model learns to
push popular items down and over-ranks the tail it never saw as a negative. Two corrections, both measured
(docs/experiments.md):
  inbatch        plain in-batch softmax
  inbatch_logq   subtract log(expected sample count) per in-batch item (Yi et al. 2019), undoing the popularity skew
  mixed          logQ-corrected in-batch negatives plus negatives drawn uniformly from the whole corpus (Yang et al.
                 2020), so the loss also sees the long tail the index will actually search over
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import faiss
import numpy as np
import torch
import torch.nn.functional as F

from reco import metrics
from reco.config import log
from reco.features import HISTORY
from reco.model import ItemFeatures, TowerSizes, TwoTower, embed_items, embed_users, history_tensors, save

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TrainConfig:
    negatives: str = "mixed"  # inbatch | inbatch_logq | mixed
    epochs: int = 3
    batch: int = 1024
    n_uniform: int = 2048
    lr: float = 2e-3
    temperature: float = 0.05
    dim: int = 64
    seed: int = 0
    max_steps_per_epoch: int = 0  # 0 = full epoch
    val_queries: int = 4000


class Events:
    """The (user, ts)-ordered event store from features.build and the history lookups built on it."""

    def __init__(self, feature_dir: Path) -> None:
        with np.load(feature_dir / "events.npz") as z:
            self.u, self.i, self.ts, self.rating, self.user_start = (
                z[k] for k in ("u", "i", "ts", "rating", "user_start")
            )
        with np.load(feature_dir / "examples.npz") as z:
            self.examples = {k: z[k] for k in z.files}

    def history(self, pos: np.ndarray, length: int = HISTORY) -> np.ndarray:
        """[B, length] item ids of each event's preceding events by the same user, right-aligned, -1 padded."""
        start = self.user_start[self.u[pos]]
        offs = pos[:, None] - length + np.arange(length)[None, :]
        valid = offs >= start[:, None]
        return np.where(valid, self.i[np.clip(offs, 0, None)], -1)

    def seen(self, pos: int) -> np.ndarray:
        """Every item the user interacted with before this event (excluded from their candidates)."""
        return self.i[self.user_start[self.u[pos]] : pos]


def search_excluding(index: Any, users: np.ndarray, k: int, ev: Events, pos: np.ndarray, extra: int = 50) -> np.ndarray:
    """Top-k ids per query with the user's already-seen items removed."""
    _, ids = index.search(users, k + extra)
    out = np.full((len(pos), k), -1, dtype=np.int64)
    for q, p in enumerate(pos):
        seen = ev.seen(int(p))
        row = ids[q][~np.isin(ids[q], seen)][:k] if len(seen) else ids[q][:k]
        out[q, : len(row)] = row
    return out


def evaluate_retrieval(model: TwoTower, feats: ItemFeatures, ev: Events, pos: np.ndarray, ks: tuple[int, ...]) -> dict:
    items = embed_items(model, feats)
    index = faiss.IndexFlatIP(items.shape[1])
    index.add(items)
    users = embed_users(model, feats, ev.history(pos))
    ranked = search_excluding(index, users, max(ks), ev, pos)
    ranks = metrics.ranks_of_target(ranked, ev.i[pos])
    return {f"recall@{k}": metrics.summarize(metrics.recall_at_k(ranks, k)) for k in ks} | {"_ranks": ranks}


def _code_version() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()  # noqa: S607
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def train(feature_dir: Path, artifact_root: Path, cfg: TrainConfig, threads: int = 4) -> Path:
    torch.manual_seed(cfg.seed)
    torch.set_num_threads(threads)
    rng = np.random.default_rng(cfg.seed)
    manifest = json.loads((feature_dir / "manifest.json").read_text())
    feats = ItemFeatures.load(feature_dir / "item_features.npz")
    ev = Events(feature_dir)
    n_items = len(feats)
    model = TwoTower(TowerSizes.from_manifest(manifest, cfg.dim))
    opt = torch.optim.Adam(model.parameters(), lr=cfg.lr)

    train_pos = ev.examples["train"]
    # sampling probability of each item as an in-batch negative = its frequency as a training target
    freq = np.bincount(ev.i[train_pos], minlength=n_items).astype(np.float64)
    log_q = torch.from_numpy(np.log(np.maximum(freq, 1.0) / freq.sum()).astype(np.float32))
    log_uniform = float(np.log(cfg.n_uniform / n_items))
    val_pos = rng.permutation(ev.examples["val_warm"])[: cfg.val_queries]

    version = f"tt-{datetime.now(UTC):%Y%m%d%H%M%S}-{cfg.negatives}"
    out = artifact_root / "models" / version
    out.mkdir(parents=True, exist_ok=True)
    history_log: list[dict[str, Any]] = []
    best = -1.0
    t_start = time.time()
    for epoch in range(cfg.epochs):
        model.train()
        order = rng.permutation(train_pos)
        n_steps = len(order) // cfg.batch
        if cfg.max_steps_per_epoch:
            n_steps = min(n_steps, cfg.max_steps_per_epoch)
        t0, running = time.time(), 0.0
        for step in range(n_steps):
            b = order[step * cfg.batch : (step + 1) * cfg.batch]
            tgt = torch.from_numpy(ev.i[b].astype(np.int64))
            h, mask = history_tensors(feats, ev.history(b))
            u = model.user_vec(h, mask)
            v = model.item_vec(feats.gather(tgt))
            logits = u @ v.T / cfg.temperature
            if cfg.negatives in ("inbatch_logq", "mixed"):
                logits = logits - (log_q[tgt] + float(np.log(cfg.batch)))[None, :]
            # the same item twice in a batch is not a negative for itself
            dup = (tgt[None, :] == tgt[:, None]) & ~torch.eye(len(tgt), dtype=torch.bool)
            logits = logits.masked_fill(dup, float("-inf"))
            if cfg.negatives == "mixed":
                neg = torch.from_numpy(rng.integers(0, n_items, cfg.n_uniform))
                vn = model.item_vec(feats.gather(neg))
                ln = u @ vn.T / cfg.temperature - log_uniform
                ln = ln.masked_fill(neg[None, :] == tgt[:, None], float("-inf"))
                logits = torch.cat([logits, ln], dim=1)
            loss = F.cross_entropy(logits, torch.arange(len(tgt)))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            running += loss.item()
            if (step + 1) % 500 == 0:
                log(logger, "train", epoch=epoch, step=step + 1, of=n_steps, loss=round(running / 500, 4),
                    steps_per_s=round((step + 1) / (time.time() - t0), 1))  # fmt: skip
                running = 0.0
        val = evaluate_retrieval(model, feats, ev, val_pos, (100,))
        r100 = val["recall@100"]["mean"]
        entry = {"epoch": epoch, "steps": n_steps, "val_recall@100": r100, "seconds": round(time.time() - t0, 1)}
        history_log.append(entry)
        log(logger, "epoch done", **entry)
        if r100 > best:
            best = r100
            save(model, out / "model.pt")
    config = {
        "version": version,
        "kind": "retrieval",
        "train": asdict(cfg),
        "features": manifest,
        "code_version": _code_version(),
        "trained_seconds": round(time.time() - t_start, 1),
        "epochs": history_log,
        "best_val_recall@100": best,
    }
    (out / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8", newline="\n")
    return out
