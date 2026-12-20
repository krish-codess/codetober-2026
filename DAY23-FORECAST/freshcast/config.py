"""All configuration comes from the environment (prefix FC_). See .env.example for what each variable means."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"FC_{name}", default)


def _keys(spec: str) -> dict[str, str]:
    """FC_API_KEYS="<key>:<role>,..." -> {key: role}. Roles: reader (GET), operator (also POST)."""
    out: dict[str, str] = {}
    for item in filter(None, (s.strip() for s in spec.split(","))):
        key, sep, role = item.rpartition(":")
        if not sep or role not in ("reader", "operator") or len(key) < 16:
            raise ValueError("FC_API_KEYS entries must look like <key of 16+ chars>:reader|operator")
        out[key] = role
    return out


@dataclass(frozen=True)
class Settings:
    dsn: str = field(default_factory=lambda: _env("DSN", "postgresql://postgres@127.0.0.1:5432/freshcast"), repr=False)
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://127.0.0.1:6379/0"), repr=False)
    kafka: str = field(default_factory=lambda: _env("KAFKA", "127.0.0.1:9092"))
    api_keys: dict[str, str] = field(default_factory=lambda: _keys(_env("API_KEYS", "")), repr=False)
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    metrics_port: int = field(default_factory=lambda: int(_env("METRICS_PORT", "0")))
    cors_origins: tuple[str, ...] = field(
        default_factory=lambda: tuple(filter(None, _env("CORS_ORIGINS", "").split(",")))
    )

    # Kafka topology
    topic: str = field(default_factory=lambda: _env("TOPIC", "fc.observations"))
    topic_dlq: str = field(default_factory=lambda: _env("TOPIC_DLQ", "fc.observations.dlq"))
    partitions: int = field(default_factory=lambda: int(_env("PARTITIONS", "12")))
    retention_h: int = field(default_factory=lambda: int(_env("RETENTION_H", "168")))
    group: str = field(default_factory=lambda: _env("GROUP", "fc-ingest"))
    batch_max: int = field(default_factory=lambda: int(_env("BATCH_MAX", "2000")))

    # Time
    step_s: int = field(default_factory=lambda: int(_env("STEP_S", "3600")))
    snap_tolerance_s: int = field(default_factory=lambda: int(_env("SNAP_TOLERANCE_S", "300")))
    future_tolerance_steps: int = field(default_factory=lambda: int(_env("FUTURE_TOLERANCE_STEPS", "2")))
    stale_after_steps: int = field(default_factory=lambda: int(_env("STALE_AFTER_STEPS", "6")))
    max_gap_steps: int = field(default_factory=lambda: int(_env("MAX_GAP_STEPS", "72")))

    # Drift and refit
    drift_ratio: float = field(default_factory=lambda: float(_env("DRIFT_RATIO", "1.5")))
    cusum_h: float = field(default_factory=lambda: float(_env("CUSUM_H", "12")))
    clip_sigmas: float = field(default_factory=lambda: float(_env("CLIP_SIGMAS", "4")))
    refit_window: int = field(default_factory=lambda: int(_env("REFIT_WINDOW", "336")))
    refit_cooldown_steps: int = field(default_factory=lambda: int(_env("REFIT_COOLDOWN_STEPS", "24")))
    promote_margin: float = field(default_factory=lambda: float(_env("PROMOTE_MARGIN", "0.05")))
    refit_lease_s: int = field(default_factory=lambda: int(_env("REFIT_LEASE_S", "120")))
    refit_batch: int = field(default_factory=lambda: int(_env("REFIT_BATCH", "20")))
    refit_max_attempts: int = field(default_factory=lambda: int(_env("REFIT_MAX_ATTEMPTS", "3")))

    # Serving
    max_horizon: int = field(default_factory=lambda: int(_env("MAX_HORIZON", "168")))
    cache_ttl_s: int = field(default_factory=lambda: int(_env("CACHE_TTL_S", "900")))

    # Retries against every dependency: exponential backoff from base, capped, bounded attempts.
    retry_base_s: float = field(default_factory=lambda: float(_env("RETRY_BASE_S", "0.2")))
    retry_cap_s: float = field(default_factory=lambda: float(_env("RETRY_CAP_S", "10")))
    retry_attempts: int = field(default_factory=lambda: int(_env("RETRY_ATTEMPTS", "6")))
