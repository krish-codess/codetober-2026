"""Environment configuration and structured logging. Nothing here has a secret default that works in production."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

# One id per HTTP request or batch run; every log line carries it.
correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")

DEV_TOKEN = "dev-only-token-change-me"  # noqa: S105 - refused outside RECO_ENV=dev, see Settings.check()


def _default_data_dir() -> str:
    # Raw files, Parquet, models and index artifacts stay out of the repo (and out of OneDrive on Windows).
    base = os.environ.get("LOCALAPPDATA")
    return str(Path(base) / "recommend-twotower") if base else str(Path.cwd() / "data")


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    artifact_dir: Path
    api_database_url: str
    ingest_database_url: str
    migrate_database_url: str
    redis_url: str
    read_token: str
    admin_token: str
    retrieval_k: int  # candidates handed from retrieval to the ranker
    nprobe: int  # IVF lists probed per query; the recall/latency dial
    latency_budget_ms: float  # end-to-end budget for /v1/recommendations, server side
    index_poll_s: float  # how often a serving pod checks for new index deltas
    redis_timeout_s: float
    db_timeout_ms: int
    duckdb_memory_limit: str
    torch_threads: int
    log_level: str

    # Each source ("amazon" or "synthetic") has its own raw, derived and quarantine trees; the code paths are shared.
    def raw_dir(self, source: str) -> Path:
        return self.data_dir / "raw" / source

    def parquet_dir(self, source: str) -> Path:
        return self.data_dir / "parquet" / source

    def quarantine_dir(self, source: str) -> Path:
        return self.data_dir / "quarantine" / source

    def check(self) -> None:
        """Fail fast on configuration that is only acceptable on a laptop."""
        if self.env != "dev" and DEV_TOKEN in (self.read_token, self.admin_token):
            raise SystemExit("RECO_READ_TOKEN and RECO_ADMIN_TOKEN must be set when RECO_ENV is not 'dev'")
        if self.env != "dev" and self.read_token == self.admin_token:
            raise SystemExit("RECO_READ_TOKEN and RECO_ADMIN_TOKEN must differ")
        if not 1 <= self.retrieval_k <= 2000:
            raise SystemExit("RECO_RETRIEVAL_K must be between 1 and 2000")


def load() -> Settings:
    e = os.environ.get
    data_dir = Path(e("RECO_DATA_DIR", _default_data_dir()))
    local = "postgresql://reco_owner@127.0.0.1:54334/reco"
    return Settings(
        env=e("RECO_ENV", "dev"),
        data_dir=data_dir,
        artifact_dir=Path(e("RECO_ARTIFACT_DIR", str(data_dir / "artifacts"))),
        api_database_url=e("RECO_DATABASE_URL", local),
        ingest_database_url=e("RECO_INGEST_DATABASE_URL", e("RECO_DATABASE_URL", local)),
        migrate_database_url=e("RECO_MIGRATE_DATABASE_URL", e("RECO_DATABASE_URL", local)),
        redis_url=e("RECO_REDIS_URL", "redis://127.0.0.1:63790/0"),
        read_token=e("RECO_READ_TOKEN", DEV_TOKEN),
        admin_token=e("RECO_ADMIN_TOKEN", DEV_TOKEN),
        retrieval_k=int(e("RECO_RETRIEVAL_K", "300")),
        nprobe=int(e("RECO_NPROBE", "24")),
        latency_budget_ms=float(e("RECO_LATENCY_BUDGET_MS", "50")),
        index_poll_s=float(e("RECO_INDEX_POLL_S", "30")),
        redis_timeout_s=float(e("RECO_REDIS_TIMEOUT_S", "0.05")),
        db_timeout_ms=int(e("RECO_DB_TIMEOUT_MS", "200")),
        duckdb_memory_limit=e("RECO_DUCKDB_MEMORY", "1GB"),
        torch_threads=int(e("RECO_TORCH_THREADS", "4")),
        log_level=e("RECO_LOG_LEVEL", "INFO"),
    )


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "correlation_id": correlation_id.get(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            out.update(extra)
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for noisy in ("httpx", "httpcore", "uvicorn.access", "faiss.loader"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields: object) -> None:
    logger.log(level, msg, extra={"fields": fields})
