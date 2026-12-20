"""Structured logs with a correlation id, retries with capped backoff, and every metric in one place."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import sys
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import TypeVar

from prometheus_client import Counter, Gauge, Histogram, start_http_server

# Set per consumer batch, refit claim or API request; every log line inside carries it.
correlation_id: ContextVar[str] = ContextVar("correlation_id", default="-")

_STANDARD = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}
log = logging.getLogger("freshcast")
T = TypeVar("T")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "cid": correlation_id.get(),
            **{k: v for k, v in record.__dict__.items() if k not in _STANDARD},
        }
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    logging.getLogger("aiokafka").setLevel(logging.WARNING)


async def retry(
    what: str,
    fn: Callable[[], Awaitable[T]],
    base: float,
    cap: float,
    attempts: int,
    retry_on: tuple[type[BaseException], ...],
) -> T:
    """Full-jitter exponential backoff, capped per sleep and bounded in attempts; the last error propagates."""
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except retry_on as exc:
            RETRIES.labels(what).inc()
            if attempt == attempts:
                raise
            delay = random.uniform(0, min(cap, base * 2**attempt))
            log.warning(
                "retrying",
                extra={"dependency": what, "attempt": attempt, "delay_s": round(delay, 3), "error": repr(exc)},
            )
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")


RETRIES = Counter("fc_retries_total", "Retried calls to a dependency", ["dependency"])
# --- ingest ---
CONSUMED = Counter("fc_messages_consumed_total", "Kafka messages read by the ingest worker")
OUTCOMES = Counter("fc_observations_total", "Observation outcomes at ingest", ["outcome"])
QUARANTINED = Counter("fc_quarantined_total", "Messages sent to the dead-letter topic", ["reason"])
BATCH_SECONDS = Histogram(
    "fc_ingest_batch_seconds", "Time to apply one consumer batch end to end",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)  # fmt: skip
FRESHNESS = Histogram(
    "fc_state_lag_seconds", "Kafka append to model state committed",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 300),
)  # fmt: skip
CACHE_INVALIDATION_BACKLOG = Gauge("fc_cache_invalidation_backlog", "Series whose cache invalidation is pending")
# --- drift and refit ---
REFITS_ENQUEUED = Counter("fc_refits_enqueued_total", "Series put on the refit queue", ["reason"])
REFITS = Counter("fc_refits_total", "Refit outcomes", ["outcome"])
REFIT_SECONDS = Histogram(
    "fc_refit_seconds", "Time to fit, validate and decide one series", buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5)
)
QUEUE_DEPTH = Gauge("fc_refit_queue_depth", "Series waiting for a refit")
QUEUE_OLDEST = Gauge("fc_refit_queue_oldest_seconds", "Age of the oldest waiting refit")
# --- serving ---
FORECASTS = Counter("fc_forecasts_total", "Forecasts served", ["source", "status"])
FORECAST_SECONDS = Histogram(
    "fc_forecast_seconds", "Forecast handler latency",
    buckets=(0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1),
)  # fmt: skip
SERIES_BY_STATUS = Gauge("fc_series", "Series by model status", ["status"])
DEPENDENCY_UP = Gauge("fc_dependency_up", "1 when the last health probe of a dependency succeeded", ["dependency"])
# --- every worker ---
LAST_SUCCESS = Gauge(
    "fc_last_success_timestamp_seconds", "Last time this worker completed a round trip to its dependencies"
)


def serve_metrics(port: int) -> None:
    if port:
        start_http_server(port)
