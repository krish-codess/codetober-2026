"""Environment configuration and structured logging. Nothing here has a secret default that works in production."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# One id per HTTP request or pipeline run; every log line carries it.
correlation_id: contextvars.ContextVar[str] = contextvars.ContextVar("correlation_id", default="-")

DEV_DB = "postgresql://postgres@127.0.0.1:54334/whymoved"
DEV_TOKENS = {"admin": "dev-admin-token", "owner": "dev-owner-token", "viewer": "dev-viewer-token"}


def _default_data_dir() -> str:
    # Raw files stay out of the repo (and out of OneDrive on Windows).
    base = os.environ.get("LOCALAPPDATA")
    return str(Path(base) / "console-whymoved" / "data") if base else str(Path.cwd() / "data")


@dataclass(frozen=True)
class Settings:
    env: str = "dev"
    data_dir: Path = field(default_factory=lambda: Path(_default_data_dir()))
    # One login per component, least privilege each (see migrations/versions/0002_roles.py).
    api_database_url: str = DEV_DB
    engine_database_url: str = DEV_DB
    loader_database_url: str = DEV_DB
    migrate_database_url: str = DEV_DB
    # The warehouse the metrics are computed from. Read-only; may be a different server entirely.
    warehouse_url: str = DEV_DB
    metrics_file: Path = Path("metrics.toml")
    log_level: str = "INFO"
    # Bootstrap users created by `whymoved seed`; afterwards tokens live hashed in the database.
    admin_token: str = DEV_TOKENS["admin"]
    owner_token: str = DEV_TOKENS["owner"]
    viewer_token: str = DEV_TOKENS["viewer"]
    # Scheduled briefing: when (UTC) and to whom, over SMTP.
    briefing_at: str = "07:00"
    briefing_recipients: tuple[str, ...] = ()
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 1025
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "whymoved@localhost"
    smtp_starttls: bool = False
    public_url: str = "http://localhost:8080"
    # Real source. Wikimedia asks every client to identify itself with a contact address.
    wikimedia_user_agent: str = "whymoved/0.1 (set WHYMOVED_WIKIMEDIA_USER_AGENT to a contact address)"
    wikimedia_start: str = "2022-07-01"
    # Which sources the pipeline pulls: wikimedia (real, needs the internet), synthetic (the generated shop).
    sources: tuple[str, ...] = ("wikimedia", "synthetic")
    synthetic_seed: int = 2026
    synthetic_start: str = "2023-10-18"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    def check(self) -> None:
        """Fail fast on configuration that is only acceptable on a laptop."""
        if self.env == "dev":
            return
        tokens = (self.admin_token, self.owner_token, self.viewer_token)
        if set(tokens) & set(DEV_TOKENS.values()) or len(set(tokens)) != 3:
            raise SystemExit("WHYMOVED_ADMIN_TOKEN, _OWNER_TOKEN and _VIEWER_TOKEN must be set and distinct")
        if len(min(tokens, key=len)) < 16:
            raise SystemExit("tokens must be at least 16 characters")


def load() -> Settings:
    e = os.environ.get
    api_url = e("WHYMOVED_DATABASE_URL", DEV_DB)
    s = Settings(
        env=e("WHYMOVED_ENV", "dev"),
        data_dir=Path(e("WHYMOVED_DATA_DIR") or _default_data_dir()),
        api_database_url=api_url,
        engine_database_url=e("WHYMOVED_ENGINE_DATABASE_URL", api_url),
        loader_database_url=e("WHYMOVED_LOADER_DATABASE_URL", api_url),
        migrate_database_url=e("WHYMOVED_MIGRATE_DATABASE_URL", api_url),
        warehouse_url=e("WHYMOVED_WAREHOUSE_URL", e("WHYMOVED_ENGINE_DATABASE_URL", api_url)),
        metrics_file=Path(e("WHYMOVED_METRICS_FILE", "metrics.toml")),
        log_level=e("WHYMOVED_LOG_LEVEL", "INFO"),
        admin_token=e("WHYMOVED_ADMIN_TOKEN", DEV_TOKENS["admin"]),
        owner_token=e("WHYMOVED_OWNER_TOKEN", DEV_TOKENS["owner"]),
        viewer_token=e("WHYMOVED_VIEWER_TOKEN", DEV_TOKENS["viewer"]),
        briefing_at=e("WHYMOVED_BRIEFING_AT", "07:00"),
        briefing_recipients=tuple(r.strip() for r in e("WHYMOVED_BRIEFING_RECIPIENTS", "").split(",") if r.strip()),
        smtp_host=e("WHYMOVED_SMTP_HOST", "127.0.0.1"),
        smtp_port=int(e("WHYMOVED_SMTP_PORT", "1025")),
        smtp_user=e("WHYMOVED_SMTP_USER", ""),
        smtp_password=e("WHYMOVED_SMTP_PASSWORD", ""),
        smtp_from=e("WHYMOVED_SMTP_FROM", "whymoved@localhost"),
        smtp_starttls=e("WHYMOVED_SMTP_STARTTLS", "false").lower() == "true",
        public_url=e("WHYMOVED_PUBLIC_URL", "http://localhost:8080"),
        wikimedia_user_agent=e("WHYMOVED_WIKIMEDIA_USER_AGENT", Settings.wikimedia_user_agent),
        wikimedia_start=e("WHYMOVED_WIKIMEDIA_START", "2022-07-01"),
        sources=tuple(x.strip() for x in e("WHYMOVED_SOURCES", "wikimedia,synthetic").split(",") if x.strip()),
        synthetic_seed=int(e("WHYMOVED_SYNTHETIC_SEED", "2026")),
        synthetic_start=e("WHYMOVED_SYNTHETIC_START", "2023-10-18"),
    )
    s.check()
    return s


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "correlation_id": correlation_id.get(),
        }
        out.update(getattr(record, "fields", {}))
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)


def log(logger: logging.Logger, msg: str, /, **fields: object) -> None:
    """Structured log line: `log(logger, "loaded", rows=120)`."""
    logger.info(msg, extra={"fields": fields})


def warn(logger: logging.Logger, msg: str, /, **fields: object) -> None:
    logger.warning(msg, extra={"fields": fields})
