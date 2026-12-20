"""Local sentence embeddings (bge-small, 384 dimensions, ONNX on CPU). Loaded once per process, never downloaded
by a running service: the Docker image bakes the model in and sets HF_HUB_OFFLINE."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from pathlib import Path

import numpy as np

DIM = 384
_lock = threading.Lock()
_models: dict[tuple[str, str, int], object] = {}
# Ingestion embeds passages in batches, off the request path: 4 threads was 2.8x faster than 1 on an 8-core laptop.
PASSAGE_THREADS = 4


def _model(name: str, cache_dir: Path, threads: int = 1) -> object:
    key = (name, str(cache_dir), threads)
    with _lock:
        if key not in _models:
            from fastembed import TextEmbedding

            # Queries use threads=1: the API serves concurrent requests, and one ONNX session per request thread
            # with several threads each would oversubscribe the CPU.
            _models[key] = TextEmbedding(name, cache_dir=str(cache_dir), threads=threads)
        return _models[key]


def passages(texts: Sequence[str], name: str, cache_dir: Path, batch_size: int = 64) -> np.ndarray:
    model = _model(name, cache_dir, PASSAGE_THREADS)
    return np.asarray(list(model.passage_embed(list(texts), batch_size=batch_size)), dtype=np.float32)  # type: ignore[attr-defined]


def query(text: str, name: str, cache_dir: Path) -> np.ndarray:
    model = _model(name, cache_dir)
    return np.asarray(next(iter(model.query_embed(text))), dtype=np.float32)  # type: ignore[attr-defined]


def literal(vec: np.ndarray) -> str:
    """pgvector's text form, passed as a bound parameter and cast with ::vector."""
    return "[" + ",".join(f"{x:.6f}" for x in vec.tolist()) + "]"
