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

DEV_TOKEN = "dev-only-token-change-me"  # noqa: S105 - refused outside TANT_ENV=dev, see Settings.check()


def _default_data_dir() -> str:
    # Raw files, Parquet and model caches stay out of the repo (and out of OneDrive on Windows).
    base = os.environ.get("LOCALAPPDATA")
    return str(Path(base) / "tant-retrieve") if base else str(Path.cwd() / "data")


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    api_database_url: str
    ingest_database_url: str
    migrate_database_url: str
    read_token: str
    admin_token: str
    planner: str  # "auto" (Claude when a key is configured, rules otherwise), "claude", "rules"
    claude_model: str
    claude_timeout_s: float
    claude_max_calls_per_question: int
    embed_model: str
    model_dir: Path
    duckdb_memory_limit: str
    log_level: str

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def parquet_dir(self) -> Path:
        return self.data_dir / "parquet"

    @property
    def quarantine_dir(self) -> Path:
        return self.data_dir / "quarantine"

    def check(self) -> None:
        """Fail fast on configuration that is only acceptable on a laptop."""
        if self.env != "dev" and DEV_TOKEN in (self.read_token, self.admin_token):
            raise SystemExit("TANT_READ_TOKEN and TANT_ADMIN_TOKEN must be set when TANT_ENV is not 'dev'")
        if self.env != "dev" and self.read_token == self.admin_token:
            raise SystemExit("TANT_READ_TOKEN and TANT_ADMIN_TOKEN must differ")
        if self.planner not in ("auto", "claude", "rules"):
            raise SystemExit("TANT_PLANNER must be one of auto, claude, rules")


def load() -> Settings:
    e = os.environ.get
    local = "postgresql://tant_owner@127.0.0.1:54333/tant"
    return Settings(
        env=e("TANT_ENV", "dev"),
        data_dir=Path(e("TANT_DATA_DIR", _default_data_dir())),
        api_database_url=e("TANT_DATABASE_URL", local),
        ingest_database_url=e("TANT_INGEST_DATABASE_URL", e("TANT_DATABASE_URL", local)),
        migrate_database_url=e("TANT_MIGRATE_DATABASE_URL", e("TANT_DATABASE_URL", local)),
        read_token=e("TANT_READ_TOKEN", DEV_TOKEN),
        admin_token=e("TANT_ADMIN_TOKEN", DEV_TOKEN),
        planner=e("TANT_PLANNER", "auto"),
        claude_model=e("TANT_CLAUDE_MODEL", "claude-opus-5-5"),
        claude_timeout_s=float(e("TANT_CLAUDE_TIMEOUT_S", "30")),
        claude_max_calls_per_question=int(e("TANT_CLAUDE_MAX_CALLS", "2")),
        embed_model=e("TANT_EMBED_MODEL", "BAAI/bge-small-en-v1.5"),
        model_dir=Path(e("TANT_MODEL_DIR", str(Path(e("TANT_DATA_DIR", _default_data_dir())) / "models"))),
        duckdb_memory_limit=e("TANT_DUCKDB_MEMORY", "512MB"),
        log_level=e("TANT_LOG_LEVEL", "INFO"),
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
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def log(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields: object) -> None:
    logger.log(level, msg, extra={"fields": fields})
