"""The ANN index over item vectors: FAISS IVF with inner product (vectors are L2-normalised, so this is cosine).

Why IVF: new items can be added to an existing IVF index without retraining it - a new vector is assigned to its
nearest coarse centroid and appended to that list - and items can be removed or replaced by id. HNSW cannot delete,
and a flat index is exact but scans everything. The coarse quantizer is trained once per full build; what degrades
as items are added is list balance, which `imbalance()` reports so the refresh pipeline can call for a rebuild.

Ids in the index are dense item ids, the same ids every feature array is indexed by.
"""

from __future__ import annotations

import threading
from pathlib import Path

import faiss
import numpy as np


class ItemIndex:
    def __init__(self, index: faiss.Index, nprobe: int) -> None:
        self.index = index
        self.ivf = faiss.extract_index_ivf(index)
        self.ivf.nprobe = nprobe
        self.ivf.set_direct_map_type(faiss.DirectMap.Hashtable)  # type: ignore[attr-defined]  # lets remove/replace by id stay O(1) per id
        # ponytail: one lock for search and mutation; deltas apply in milliseconds. A reader-writer lock, or a
        # copy-on-write swap per delta, if many concurrent searches per pod ever contend on it.
        self.lock = threading.Lock()

    @classmethod
    def build(
        cls, vectors: np.ndarray, ids: np.ndarray, nlist: int, kind: str = "flat", nprobe: int = 24, seed: int = 0,
        train_sample: int = 200_000,
    ) -> ItemIndex:  # fmt: skip
        d = vectors.shape[1]
        nlist = max(1, min(nlist, len(vectors) // 39))  # FAISS wants ~39 training points per centroid
        spec = {"flat": f"IVF{nlist},Flat", "sq8": f"IVF{nlist},SQ8"}[kind]
        index = faiss.index_factory(d, spec, faiss.METRIC_INNER_PRODUCT)
        rng = np.random.default_rng(seed)
        sample = vectors[rng.permutation(len(vectors))[:train_sample]] if len(vectors) > train_sample else vectors
        faiss.extract_index_ivf(index).cp.seed = seed
        index.train(np.ascontiguousarray(sample, dtype=np.float32))
        out = cls(index, nprobe)
        out.upsert(ids, vectors)
        return out

    @property
    def ntotal(self) -> int:
        return int(self.index.ntotal)

    def search(self, queries: np.ndarray, k: int, nprobe: int | None = None) -> tuple[np.ndarray, np.ndarray]:
        params = faiss.SearchParametersIVF(nprobe=nprobe or self.ivf.nprobe)  # type: ignore[call-arg]
        with self.lock:
            return self.index.search(np.ascontiguousarray(queries, dtype=np.float32), k, params=params)

    def upsert(self, ids: np.ndarray, vectors: np.ndarray) -> None:
        """Insert or replace by id. A replaced item's old vector is removed first, so an id is never present twice."""
        ids = np.ascontiguousarray(ids, dtype=np.int64)
        if len(np.unique(ids)) != len(ids):
            raise ValueError("duplicate ids in one upsert")
        # with a hashtable direct map FAISS only accepts an IDSelectorArray, which borrows `ids`' memory
        with self.lock:
            self.index.remove_ids(faiss.IDSelectorArray(len(ids), faiss.swig_ptr(ids)))
            self.index.add_with_ids(np.ascontiguousarray(vectors, dtype=np.float32), ids)

    def remove(self, ids: np.ndarray) -> int:
        ids = np.ascontiguousarray(ids, dtype=np.int64)  # must outlive the selector, which only borrows the pointer
        with self.lock:
            return int(self.index.remove_ids(faiss.IDSelectorArray(len(ids), faiss.swig_ptr(ids))))

    def contains(self, item_id: int) -> bool:
        try:
            self.ivf.direct_map.get(int(item_id))
        except RuntimeError:
            return False
        return True

    def list_sizes(self) -> np.ndarray:
        inv = self.ivf.invlists
        assert inv is not None
        return np.array([inv.list_size(i) for i in range(self.ivf.nlist)], dtype=np.int64)

    def imbalance(self) -> float:
        """1.0 = perfectly even lists. Search cost at fixed nprobe grows with it; FAISS reports ~1.1-1.5 fresh."""
        s = self.list_sizes().astype(np.float64)
        return float(len(s) * (s**2).sum() / max(s.sum() ** 2, 1.0))

    def save(self, path: Path) -> None:
        with self.lock:
            faiss.write_index(self.index, str(path))

    @classmethod
    def load(cls, path: Path, nprobe: int) -> ItemIndex:
        return cls(faiss.read_index(str(path)), nprobe)
