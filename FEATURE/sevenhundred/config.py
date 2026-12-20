"""All configuration comes from environment variables; see .env.example."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _default_data_dir() -> Path:
    # Kept outside the repository by default: raw downloads and feature matrices are large.
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "sevenhundred"


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    read_token: str
    run_token: str
    max_points: int
    log_level: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sevenhundred.sqlite"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"


def load() -> Settings:
    return Settings(
        data_dir=Path(os.environ.get("SH_DATA_DIR") or _default_data_dir()),
        read_token=os.environ.get("SH_READ_TOKEN", ""),
        run_token=os.environ.get("SH_RUN_TOKEN", ""),
        max_points=int(os.environ.get("SH_MAX_POINTS", "200000")),
        log_level=os.environ.get("SH_LOG_LEVEL", "INFO"),
    )
