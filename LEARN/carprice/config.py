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

DEV_TOKEN = "dev-only-token-change-me"  # noqa: S105 - refused outside CARPRICE_ENV=dev, see Settings.check()

# Craigslist used-vehicle listings, April-May 2021 (Austin Reese, CC BY 4.0), as archived on Zenodo.
LISTINGS_URL = "https://zenodo.org/records/10457828/files/Used%20Cars%20Dataset.zip?download=1"
LISTINGS_MD5 = "d7462a2fb71459c76170c24a6fd0578a"  # published by Zenodo; a download that differs is not this dataset
# EPA fuel economy data: one row per make/model/year/engine variant. Updated by the EPA, so it is versioned by hash.
SPECS_URL = "https://www.fueleconomy.gov/feg/epadata/vehicles.csv.zip"


def _default_data_dir() -> str:
    # Keep raw files and model artifacts out of the repo (and out of OneDrive on Windows).
    base = os.environ.get("LOCALAPPDATA")
    return str(Path(base) / "learn-carprice") if base else str(Path.cwd() / "data")


@dataclass(frozen=True)
class Settings:
    env: str
    data_dir: Path
    api_database_url: str
    batch_database_url: str
    migrate_database_url: str
    read_token: str
    admin_token: str
    listings_url: str
    specs_url: str
    log_level: str
    source: str

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def artifact_dir(self) -> Path:
        return self.data_dir / "artifacts"

    def check(self) -> None:
        """Fail fast on configuration that is only acceptable on a laptop."""
        if self.env != "dev" and DEV_TOKEN in (self.read_token, self.admin_token):
            raise SystemExit("CARPRICE_READ_TOKEN and CARPRICE_ADMIN_TOKEN must be set when CARPRICE_ENV is not 'dev'")
        if self.read_token == self.admin_token and self.env != "dev":
            raise SystemExit("CARPRICE_READ_TOKEN and CARPRICE_ADMIN_TOKEN must differ")


def load() -> Settings:
    e = os.environ.get
    dev_db = "postgresql://carprice@127.0.0.1:54332/carprice"
    api_url = e("CARPRICE_DATABASE_URL", dev_db)
    s = Settings(
        env=e("CARPRICE_ENV", "dev"),
        data_dir=Path(e("CARPRICE_DATA_DIR") or _default_data_dir()),
        api_database_url=api_url,
        batch_database_url=e("CARPRICE_BATCH_DATABASE_URL", api_url),
        migrate_database_url=e("CARPRICE_MIGRATE_DATABASE_URL", api_url),
        read_token=e("CARPRICE_READ_TOKEN", DEV_TOKEN),
        admin_token=e("CARPRICE_ADMIN_TOKEN", DEV_TOKEN),
        listings_url=e("CARPRICE_LISTINGS_URL", LISTINGS_URL),
        specs_url=e("CARPRICE_SPECS_URL", SPECS_URL),
        log_level=e("CARPRICE_LOG_LEVEL", "INFO"),
        source=e("CARPRICE_SOURCE", "craigslist"),  # which market the API serves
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
    """Structured log line: `log(logger, "ingested", rows=120)`."""
    logger.info(msg, extra={"fields": fields})


def warn(logger: logging.Logger, msg: str, /, **fields: object) -> None:
    logger.warning(msg, extra={"fields": fields})


def fault(point: str) -> None:
    """Failure injection for the tests: with CARPRICE_FAULT=<point> the process dies here, as abruptly as kill -9
    (no exception handlers, no cleanup, no commit). Never set outside tests."""
    if os.environ.get("CARPRICE_FAULT") == point:
        os._exit(137)
