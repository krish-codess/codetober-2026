"""All configuration comes from the environment (optionally via a .env file). No defaults for
credentials: a missing URL is an error at the point of use, not a silent fallback."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

REPO = Path(__file__).resolve().parent.parent
DBT_DIR = REPO / "dbt"

load_dotenv(REPO / ".env")


class ConfigError(RuntimeError):
    pass


def db_url(role: str) -> str:
    """role is one of admin, loader, transformer, reporter."""
    name = f"MIM_{role.upper()}_URL"
    url = os.environ.get(name)
    if not url:
        raise ConfigError(f"{name} is not set; copy .env.example to .env and fill it in")
    return url


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    http_timeout_s: float
    http_retries: int
    wayback_min_interval_s: float
    index_base_month: date
    log_level: str


def settings() -> Settings:
    env = os.environ.get
    return Settings(
        data_dir=Path(env("MIM_DATA_DIR", str(REPO / "data"))).resolve(),
        http_timeout_s=float(env("MIM_HTTP_TIMEOUT_S", "30")),
        http_retries=int(env("MIM_HTTP_RETRIES", "4")),
        wayback_min_interval_s=float(env("MIM_WAYBACK_MIN_INTERVAL_S", "1.5")),
        index_base_month=date.fromisoformat(env("MIM_INDEX_BASE_MONTH", "2016-01-01")),
        log_level=env("MIM_LOG_LEVEL", "INFO"),
    )
