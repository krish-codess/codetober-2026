"""The two towers. The item tower reads only catalog content plus an optional learned ID embedding, so an item
that arrives after training still gets a vector from its title, store, category and price: that is what makes
index refresh without retraining possible. The user tower reads the user's recent history at request time, so a
user's vector moves the moment they interact, with no per-user parameters to retrain."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

from reco.features import HISTORY, TITLE_BUCKETS


@dataclass(frozen=True)
class TowerSizes:
    n_id: int  # items with a learned ID embedding (+1 for "none")
    store: int
    cat_top: int
    cat_leaf: int
    price: int
    dim: int = 64

    @classmethod
    def from_manifest(cls, m: dict[str, Any], dim: int = 64) -> TowerSizes:
        v = m["vocab_sizes"]
        return cls(m["n_items_with_id_embedding"] + 1, v["store"], v["cat_top"], v["cat_leaf"], v["price"], dim)


class ItemFeatures:
    """Content feature columns for every item, as tensors that share memory with the numpy arrays."""

    COLUMNS = ("title", "store", "cat_top", "cat_leaf", "price", "id_vocab")

    def __init__(self, arrays: dict[str, np.ndarray]) -> None:
        self.cols = {k: torch.from_numpy(np.ascontiguousarray(arrays[k]).astype(np.int64)) for k in self.COLUMNS}

    @classmethod
    def load(cls, path: Path) -> ItemFeatures:
        with np.load(path) as z:
            return cls({k: z[k] for k in cls.COLUMNS})

    def __len__(self) -> int:
        return len(self.cols["store"])

    def gather(self, idx: torch.Tensor) -> dict[str, torch.Tensor]:
        return {k: v[idx] for k, v in self.cols.items()}

    def append(self, arrays: dict[str, np.ndarray]) -> None:
        """New items from the refresh pipeline get dense ids at the end."""
        for k in self.COLUMNS:
            self.cols[k] = torch.cat([self.cols[k], torch.from_numpy(arrays[k].astype(np.int64))])


def _mlp(d_in: int, d_out: int) -> nn.Sequential:
    return nn.Sequential(nn.Linear(d_in, 256), nn.ReLU(), nn.Linear(256, 128), nn.ReLU(), nn.Linear(128, d_out))


class TwoTower(nn.Module):
    def __init__(self, s: TowerSizes) -> None:
        super().__init__()
        self.sizes = s
        self.item_id = nn.Embedding(s.n_id, 32, padding_idx=0)
        self.title = nn.EmbeddingBag(TITLE_BUCKETS, 32, mode="mean", padding_idx=0)
        self.store = nn.Embedding(s.store, 16, padding_idx=0)
        self.cat_top = nn.Embedding(s.cat_top, 8, padding_idx=0)
        self.cat_leaf = nn.Embedding(s.cat_leaf, 16, padding_idx=0)
        self.price = nn.Embedding(s.price, 8, padding_idx=0)
        self.item_mlp = _mlp(32 + 32 + 16 + 8 + 16 + 8, s.dim)
        # history items are summarised cheaply (ID + leaf category + store) so a forward pass over 20 of them is fast
        self.user_mlp = _mlp(2 * 64 + 8, s.dim)
        self.len_emb = nn.Embedding(HISTORY + 1, 8)

    def item_vec(self, f: dict[str, torch.Tensor]) -> torch.Tensor:
        x = torch.cat(
            [self.item_id(f["id_vocab"]), self.title(f["title"]), self.store(f["store"]), self.cat_top(f["cat_top"]),
             self.cat_leaf(f["cat_leaf"]), self.price(f["price"])], dim=-1)  # fmt: skip
        return F.normalize(self.item_mlp(x), dim=-1)

    def user_vec(self, h: dict[str, torch.Tensor], mask: torch.Tensor) -> torch.Tensor:
        """h: history features [B, HISTORY] oldest to newest, right-aligned; mask: [B, HISTORY] true where real."""
        rep = torch.cat([self.item_id(h["id_vocab"]), self.cat_leaf(h["cat_leaf"]), self.store(h["store"])], dim=-1)
        m = mask.unsqueeze(-1).float()
        n = mask.sum(1)
        mean = (rep * m).sum(1) / n.clamp(min=1).unsqueeze(-1)
        last = rep[:, -1]  # right-aligned, so the last slot is the most recent event
        x = torch.cat([mean, last, self.len_emb(n.clamp(max=HISTORY))], dim=-1)
        return F.normalize(self.user_mlp(x), dim=-1)


def history_tensors(feats: ItemFeatures, hist: np.ndarray) -> tuple[dict[str, torch.Tensor], torch.Tensor]:
    """hist: [B, HISTORY] item ids, right-aligned, -1 for padding."""
    h = torch.from_numpy(hist.astype(np.int64))
    mask = h >= 0
    f = feats.gather(h.clamp(min=0))
    for k in ("id_vocab", "store", "cat_leaf"):
        f[k] = f[k] * mask
    return f, mask


@torch.no_grad()
def embed_items(model: TwoTower, feats: ItemFeatures, ids: np.ndarray | None = None, batch: int = 16384) -> np.ndarray:
    model.eval()
    ids = np.arange(len(feats)) if ids is None else ids
    out = np.empty((len(ids), model.sizes.dim), dtype=np.float32)
    for s in range(0, len(ids), batch):
        idx = torch.from_numpy(ids[s : s + batch].astype(np.int64))
        out[s : s + len(idx)] = model.item_vec(feats.gather(idx)).numpy()
    return out


@torch.no_grad()
def embed_users(model: TwoTower, feats: ItemFeatures, hist: np.ndarray, batch: int = 8192) -> np.ndarray:
    model.eval()
    out = np.empty((len(hist), model.sizes.dim), dtype=np.float32)
    for s in range(0, len(hist), batch):
        f, mask = history_tensors(feats, hist[s : s + batch])
        out[s : s + len(mask)] = model.user_vec(f, mask).numpy()
    return out


def save(model: TwoTower, path: Path) -> None:
    torch.save({"sizes": model.sizes.__dict__, "state": model.state_dict()}, path)


def load(path: Path) -> TwoTower:
    ck = torch.load(path, map_location="cpu", weights_only=True)
    m = TwoTower(TowerSizes(**ck["sizes"]))
    m.load_state_dict(ck["state"])
    m.eval()
    return m
