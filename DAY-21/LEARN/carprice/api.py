"""Price my car (and show your working): valuation with drivers, comparables, and the model's own report card.

Contract, for every endpoint under /v1:
  * `Authorization: Bearer <token>`. The read token may value cars and read reports; only the admin token may retire
    a model (roll back to the previous one).
  * Errors are always `{"error": {"code", "message", "request_id", "details"?}}` - never a stack trace.
  * Every response carries `X-Request-ID` (yours if you sent a valid one), and the same id is on every log line.
  * Lists are cursor-paginated with a stable sort. POST /v1/valuations is idempotent on `Idempotency-Key`; retiring a
    model twice is a no-op.
  * A car unlike anything in training gets `applicability.verdict = "refused"` and no estimate, with the reasons.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from carprice import config, ingest
from carprice.config import correlation_id, log

logger = logging.getLogger("carprice.api")
settings = config.load()
SOURCE = settings.source

REQUESTS = Counter("carprice_http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram("carprice_http_request_seconds", "HTTP request duration", ["route"])
VALUATIONS = Counter("carprice_valuations_total", "Valuations computed (replays excluded)", ["verdict"])
VALUATION_SECONDS = Histogram("carprice_valuation_seconds", "Time to compute one valuation, explanation included")
DB_UNAVAILABLE = Counter("carprice_db_unavailable_total", "Requests that failed because the database was unreachable")
MODEL_UNAVAILABLE = Counter("carprice_model_unavailable_total", "Requests that failed because no model could be loaded")

pool = ConnectionPool(
    settings.api_database_url, min_size=1, max_size=8, timeout=3, open=False,
    kwargs={"row_factory": dict_row, "connect_timeout": 3, "options": "-c timezone=UTC"},
)  # fmt: skip


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    config.setup_logging(settings.log_level)
    pool.open(wait=False)  # start even if the database is down: /readyz says so, and it recovers on its own
    # Load the served model, the reference data and the explainer now, off the request path: the first valuation
    # otherwise pays ~14 s of loading. If it fails, requests load it on demand (and /readyz reports why).
    threading.Thread(target=_warm, daemon=True).start()
    yield
    pool.close()


app = FastAPI(title="Price my car", version="1.0.0", description=__doc__, lifespan=lifespan)


def _warm() -> None:
    from carprice import valuation

    try:
        with connection() as conn:
            art = artifact_for(_served(conn))
            reference(conn)
        valuation.explainer(art)
        log(logger, "model warmed", model=art["model_id"])
    except Exception as exc:  # noqa: BLE001 - warming is an optimisation; the request path reports real failures
        logger.warning("could not warm the model: %s", exc)


@contextmanager
def connection() -> Iterator[psycopg.Connection[Any]]:
    with pool.connection() as conn:
        yield conn


# ---------------------------------------------------------------- errors, request ids, metrics


class ApiError(HTTPException):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(status, {"code": code, "message": message}, headers)


def _error(
    status: int, code: str, message: str, details: Any = None, headers: dict[str, str] | None = None
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message, "request_id": correlation_id.get()}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict):
        return _error(exc.status_code, exc.detail["code"], exc.detail["message"], headers=exc.headers)
    return _error(exc.status_code, "not_found" if exc.status_code == 404 else "http_error", str(exc.detail))


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    details = [{"field": ".".join(str(p) for p in e["loc"] if p != "body"), "problem": e["msg"]} for e in exc.errors()]
    return _error(422, "invalid_request", "The request did not match the schema; see details.", details)


@app.exception_handler(psycopg.OperationalError)
@app.exception_handler(PoolTimeout)
async def _database_down(_: Request, exc: Exception) -> JSONResponse:
    DB_UNAVAILABLE.inc()
    logger.error("database unavailable: %s", str(exc).strip().splitlines()[0] if str(exc) else type(exc).__name__)
    return _error(
        503,
        "database_unavailable",
        "The database cannot be reached right now. Retry shortly.",
        headers={"Retry-After": "5"},
    )


@app.middleware("http")
async def _observe(request: Request, call_next: Any) -> Response:
    supplied = request.headers.get("x-request-id", "")
    request_id = supplied if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", supplied) else uuid.uuid4().hex
    correlation_id.set(request_id)
    started = time.perf_counter()
    try:
        response: Response = await call_next(request)
    except Exception:  # anything a handler above did not turn into a response
        logger.exception("unhandled error")
        response = _error(
            500, "internal_error", "Something went wrong on our side. Quote the request_id if you report it."
        )
    seconds = time.perf_counter() - started
    route = getattr(request.scope.get("route"), "path", "unmatched")
    REQUESTS.labels(request.method, route, response.status_code).inc()
    LATENCY.labels(route).observe(seconds)
    response.headers["X-Request-ID"] = request_id
    if route not in ("/healthz", "/readyz", "/metrics"):
        log(
            logger,
            "request",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            ms=round(seconds * 1000, 1),
        )
    return response


# ---------------------------------------------------------------- auth


def role(authorization: Annotated[str | None, Header()] = None) -> str:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if token and hmac.compare_digest(token.encode(), settings.admin_token.encode()):
        return "admin"
    if token and hmac.compare_digest(token.encode(), settings.read_token.encode()):
        return "read"
    raise ApiError(
        401, "unauthorized", "Send a valid token as 'Authorization: Bearer <token>'.", {"WWW-Authenticate": "Bearer"}
    )


def admin(who: Annotated[str, Depends(role)]) -> str:
    if who != "admin":
        raise ApiError(
            403, "forbidden", "This token can value cars and read reports but cannot change which model is served."
        )
    return who


Reader = Annotated[str, Depends(role)]
Admin = Annotated[str, Depends(admin)]

# ---------------------------------------------------------------- schemas


class Health(BaseModel):
    status: str
    checks: dict[str, str]


Condition = Literal["salvage", "fair", "good", "excellent", "like new", "new"]


class CarIn(BaseModel):
    """What a seller knows about the car. Only make, model and year are required; everything else improves the
    estimate, and 'not given' is a legitimate answer the model was trained with."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    make: str = Field(min_length=2, max_length=40, examples=["toyota"])
    model: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9 .,&+/'()-]+$", examples=["camry le"])
    year: int = Field(ge=1990, le=2030, examples=[2015])
    odometer: int | None = Field(None, ge=0, le=999_999, description="Miles", examples=[85000])
    condition: Condition | None = None
    cylinders: int | None = Field(None, ge=2, le=16)
    fuel: Literal["gas", "diesel", "hybrid", "electric", "other"] | None = None
    title_status: Literal["clean", "rebuilt", "salvage", "lien", "missing", "parts only"] | None = None
    transmission: Literal["automatic", "manual", "other"] | None = None
    drive: Literal["fwd", "rwd", "4wd"] | None = None
    size: Literal["sub-compact", "compact", "mid-size", "full-size"] | None = None
    body_type: Literal["sedan", "suv", "pickup", "truck", "coupe", "hatchback", "wagon", "van", "convertible", "mini-van", "offroad", "bus", "other"] | None = None  # fmt: skip
    paint_color: Literal["white", "black", "silver", "blue", "red", "grey", "green", "custom", "brown", "yellow", "orange", "purple"] | None = None  # fmt: skip
    state: str | None = Field(None, pattern=r"^[a-z]{2}$", description="Two-letter US state, lower case")
    lat: float | None = Field(None, ge=15, le=72)
    lon: float | None = Field(None, ge=-180, le=-60)

    @field_validator("make")
    @classmethod
    def known_make(cls, v: str) -> str:
        make, _ = ingest.make_of(" ".join(v.lower().split()), "")
        if make not in ingest.MAKES:
            raise ValueError(f"unknown make; use one of: {', '.join(sorted(ingest.MAKES))}")
        return make

    @field_validator("model")
    @classmethod
    def tidy_model(cls, v: str) -> str:
        return " ".join(v.lower().split())


class Reason(BaseModel):
    code: str
    message: str
    effect: str = Field(description="'refuse', or the factor the interval is widened by, e.g. 'x1.5'")


class Applicability(BaseModel):
    verdict: Literal["in_domain", "widened", "refused"]
    interval_widened_by: float
    reasons: list[Reason]


class Estimate(BaseModel):
    value: int = Field(description="Dollars, rounded to $100 (to $10 under $1,000)")
    low: int
    high: int
    level: float = Field(description="Share of cars like this one expected to sell inside [low, high]")


class DriverOut(BaseModel):
    feature: str
    value: str = Field(description="The input as the model saw it ('not given' when missing)")
    log_effect: float = Field(description="SHAP value in log dollars; these sum with the base to the estimate")
    percent: float = Field(description="The same effect as a percentage change")
    dollars: int = Field(description="This driver's step in the waterfall, largest effect applied first")


class Parsed(BaseModel):
    model_base: str = Field(description="The model the free text was read as; comparables use it")
    trim: str | None
    spec_matched: bool = Field(description="Whether reference specs (EPA) were found for this make/model/year")


class ValuationOut(BaseModel):
    id: uuid.UUID
    model_id: uuid.UUID
    created_at: str
    market_as_of: str = Field(description="The model knows prices up to this date; it says nothing about later markets")
    request: CarIn
    parsed: Parsed
    applicability: Applicability
    estimate: Estimate | None = Field(description="Absent when the car is refused")
    base_value: int | None = Field(description="The model's starting point (its average car) before any driver")
    drivers: list[DriverOut]
    baselines: dict[str, int] | None = Field(
        description="What the linear baseline and the heuristic say, for comparison"
    )
    stale: bool = Field(description="True when data or reference specs changed after this model was trained")


class ComparableOut(BaseModel):
    listing_id: str
    posted_at: str
    price: int
    year: int
    odometer: int | None
    condition: str | None
    trim: str | None
    state: str | None
    region: str | None
    distance: float = Field(description="Years apart plus miles apart / 25,000 (1 when mileage is unknown)")


class ComparablePage(BaseModel):
    items: list[ComparableOut]
    next_cursor: str | None


class ModelSummary(BaseModel):
    id: uuid.UUID
    status: str
    trigger: str
    started_at: str
    finished_at: str | None
    median_ape: float | None = Field(description="XGBoost median absolute percentage error on its test split")
    linear_median_ape: float | None
    error: str | None


class ModelPage(BaseModel):
    items: list[ModelSummary]
    next_cursor: str | None


class BandErrorOut(BaseModel):
    learner: str
    dimension: Literal["overall", "price_band", "age_band"]
    band: str
    band_order: int
    n: int
    mae: float
    mae_ci_low: float
    mae_ci_high: float
    mape: float
    median_ape: float
    interval_coverage: float | None


class DriftOut(BaseModel):
    id: int
    checked_at: str
    window_start: str
    window_end: str
    n: int
    median_ape: float | None
    reference_median_ape: float
    bias: float | None
    psi: dict[str, float]
    degraded: bool
    action: str


class DriftPage(BaseModel):
    items: list[DriftOut]
    next_cursor: str | None


# ---------------------------------------------------------------- helpers


def _cursor(values: list[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode()


def _uncursor(cursor: str | None, kinds: tuple[type, ...]) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if (
            not isinstance(values, list)
            or len(values) != len(kinds)
            or not all(isinstance(v, k) for v, k in zip(values, kinds, strict=True))
        ):
            raise ValueError
    except (ValueError, binascii.Error) as exc:
        raise ApiError(400, "invalid_cursor", "The cursor is not one this API issued. Start again without it.") from exc
    return values


def _source_id(conn: psycopg.Connection[Any]) -> int:
    row = conn.execute("SELECT id FROM source WHERE name = %s", [SOURCE]).fetchone()
    if row is None:
        raise ApiError(503, "no_data", f"No listings have been loaded for {SOURCE!r} yet.")
    return int(row["id"])


def _served(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM model_version WHERE source_id = %s AND status = 'complete' ORDER BY finished_at DESC LIMIT 1",
        [_source_id(conn)],
    ).fetchone()
    if row is None:
        raise ApiError(503, "no_model", "No model has been trained and promoted yet. Run `carprice train`.")
    return dict(row)


def _stale(conn: psycopg.Connection[Any], model: dict[str, Any]) -> bool:
    from carprice.train import data_version

    return bool(model["data_version"] != data_version(conn, model["source_id"]))


@functools.lru_cache(maxsize=2)
def _artifact(artifact_file: str, sha256: str) -> dict[str, Any]:
    from carprice.train import load_artifact

    return load_artifact(settings, artifact_file, sha256)


def artifact_for(model: dict[str, Any]) -> dict[str, Any]:
    try:
        return _artifact(model["artifact_file"], model["artifact_sha256"])
    except (OSError, ValueError) as exc:
        MODEL_UNAVAILABLE.inc()
        logger.error("model artifact unavailable: %s", exc)
        raise ApiError(
            503,
            "model_unavailable",
            "The served model's file cannot be loaded on this server. Retry shortly; operators have been alerted by /readyz.",
        ) from exc


@functools.lru_cache(maxsize=2)
def _reference(spec_sha: str) -> Any:
    from carprice.features import Reference

    with connection() as conn:
        ref = Reference(conn)
    return ref


def reference(conn: psycopg.Connection[Any]) -> Any:
    row = conn.execute("SELECT sha256 FROM spec_file WHERE is_current").fetchone()
    return _reference(row["sha256"] if row else "none")


def _iso(v: Any) -> str | None:
    return v.isoformat() if v is not None else None


# ---------------------------------------------------------------- operational endpoints


@app.get("/healthz", response_model=Health, tags=["operations"], summary="Liveness: the process is up")
def healthz() -> Health:
    return Health(status="ok", checks={})


@app.get(
    "/readyz",
    response_model=Health,
    tags=["operations"],
    summary="Readiness: exercises the database and loads the served model",
)
def readyz(response: Response) -> Health:
    checks: dict[str, str] = {}
    model = None
    try:
        with connection() as conn:
            row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
            checks["database"] = (
                f"ok (schema {row['version_num']})" if row else "failed: no schema version; run migrations"
            )
            try:
                model = _served(conn)
            except ApiError as exc:
                checks["model"] = f"failed: {exc.detail['message']}"  # type: ignore[index]
    except (psycopg.Error, PoolTimeout) as exc:
        checks["database"] = f"failed: {type(exc).__name__}"
    if model is not None:
        try:
            artifact_for(model)
            checks["model"] = f"ok ({model['id']})"
        except ApiError:
            checks["model"] = "failed: artifact cannot be loaded"
    ok = all(v.startswith("ok") for v in checks.values()) and "model" in checks
    if not ok:
        response.status_code = 503
    return Health(status="ok" if ok else "unavailable", checks=checks)


@app.get("/metrics", include_in_schema=False)
def prometheus() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------- valuations


def _request_hash(car: CarIn) -> str:
    return hashlib.sha256(json.dumps(car.model_dump(), sort_keys=True).encode()).hexdigest()


@app.post(
    "/v1/valuations", response_model=ValuationOut, status_code=201, tags=["valuation"],
    summary="Value a car: estimate, interval, the drivers behind it, and whether the model should be trusted on it",
    responses={
        200: {"model": ValuationOut, "description": "This Idempotency-Key already produced this valuation; here it is again"},
        409: {"description": "This Idempotency-Key was used for a different car"},
        503: {"description": "No model is being served, or its file cannot be loaded"},
    },
)  # fmt: skip
def create_valuation(
    car: CarIn,
    response: Response,
    _: Reader,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")],
) -> ValuationOut:
    from carprice import valuation

    digest = _request_hash(car)
    with connection() as conn:
        previous = conn.execute("SELECT * FROM valuation WHERE idempotency_key = %s", [idempotency_key]).fetchone()
        if previous is not None:
            if previous["request_hash"] != digest:
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "This Idempotency-Key was already used for a different car. Use a new key.",
                )
            response.status_code = 200
            return ValuationOut(**previous["response"])
        model = _served(conn)
        art = artifact_for(model)
        ref = reference(conn)
        started = time.perf_counter()
        result = valuation.value(art, car.model_dump(), ref)
        VALUATION_SECONDS.observe(time.perf_counter() - started)
        out = ValuationOut(
            id=uuid.uuid4(), model_id=model["id"], created_at=datetime.now(UTC).isoformat(), request=car, stale=_stale(conn, model),
            **{k: v for k, v in result.items() if k != "explanation_check"},
        )  # fmt: skip
        stored = conn.execute(
            "INSERT INTO valuation (id, idempotency_key, request_hash, model_id, request, response, created_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id",
            [
                out.id,
                idempotency_key,
                digest,
                model["id"],
                Jsonb(car.model_dump()),
                Jsonb(out.model_dump(mode="json")),
                out.created_at,
            ],
        ).fetchone()
        if stored is None:  # a concurrent retry with the same key committed first: answer with what it stored
            winner = conn.execute("SELECT * FROM valuation WHERE idempotency_key = %s", [idempotency_key]).fetchone()
            if winner is None or winner["request_hash"] != digest:
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "This Idempotency-Key was already used for a different car. Use a new key.",
                )
            response.status_code = 200
            return ValuationOut(**winner["response"])
    VALUATIONS.labels(out.applicability.verdict).inc()
    return out


@app.get(
    "/v1/valuations/{valuation_id}",
    response_model=ValuationOut,
    tags=["valuation"],
    summary="A valuation made earlier, exactly as returned then",
)
def get_valuation(valuation_id: uuid.UUID, _: Reader) -> ValuationOut:
    with connection() as conn:
        row = conn.execute("SELECT response FROM valuation WHERE id = %s", [valuation_id]).fetchone()
    if row is None:
        raise ApiError(404, "valuation_not_found", f"No valuation {valuation_id}.")
    return ValuationOut(**row["response"])


@app.get(
    "/v1/comparables", response_model=ComparablePage, tags=["valuation"],
    summary="Real listings of the same model, closest in year and mileage first (one row per car, latest asking price)",
)  # fmt: skip
def comparables(
    _: Reader,
    response: Response,
    make: Annotated[str, Query(min_length=2, max_length=40)],
    model_base: Annotated[str, Query(min_length=1, max_length=40, description="`parsed.model_base` from a valuation")],
    year: Annotated[int, Query(ge=1990, le=2030)],
    odometer: Annotated[int | None, Query(ge=0, le=999_999)] = None,
    cursor: Annotated[str | None, Query(max_length=600)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ComparablePage:
    after = _uncursor(cursor, (float, str))
    with connection() as conn:
        rows = conn.execute(
            "WITH cars AS ("
            "  SELECT DISTINCT ON (l.vehicle_key) l.listing_id, l.posted_at, l.price, l.year, l.odometer, l.condition, f.trim,"
            "         l.state, l.region,"
            "         (abs(l.year - %(year)s) + coalesce(abs(l.odometer - %(odometer)s::int) / 25000.0, 1.0))::float8 AS distance"
            "  FROM listing_features f JOIN listing l USING (source_id, listing_id)"
            "  WHERE f.source_id = %(source)s AND f.model_base = %(model)s AND l.make = %(make)s"
            "    AND l.year BETWEEN %(year)s - 3 AND %(year)s + 3"
            "  ORDER BY l.vehicle_key, l.posted_at DESC)"
            " SELECT * FROM cars WHERE %(after_d)s::float8 IS NULL OR (distance, listing_id) > (%(after_d)s, %(after_id)s)"
            " ORDER BY distance, listing_id LIMIT %(limit)s",
            {
                "year": year, "odometer": odometer, "source": _source_id(conn), "model": model_base.lower(),
                "make": make.lower(), "after_d": after and after[0], "after_id": after and after[1], "limit": limit + 1,
            },
        ).fetchall()  # fmt: skip
    page = rows[:limit]
    response.headers["Cache-Control"] = "private, max-age=300"
    return ComparablePage(
        items=[ComparableOut(**{**r, "posted_at": r["posted_at"].isoformat()}) for r in page],
        next_cursor=_cursor([page[-1]["distance"], page[-1]["listing_id"]]) if len(rows) > limit else None,
    )


@app.get("/v1/catalog", tags=["valuation"], summary="Makes and models the served model has seen, with how many cars")
def catalog(_: Reader, response: Response) -> dict[str, Any]:
    with connection() as conn:
        model = _served(conn)
    art = artifact_for(model)
    domain = art["domain"]
    makes: dict[str, list[dict[str, Any]]] = {}
    for key, n in domain.model_counts.items():
        make, _, base = key.partition(" ")
        if n >= 5:
            makes.setdefault(make, []).append({"model": base, "cars": n})
    response.headers["Cache-Control"] = "private, max-age=600"
    response.headers["ETag"] = f'"{model["id"]}"'
    return {
        "model_id": str(model["id"]),
        "makes": [
            {"make": m, "cars": domain.make_counts.get(m, 0), "models": sorted(v, key=lambda x: -x["cars"])}
            for m, v in sorted(makes.items())
        ],
    }


# ---------------------------------------------------------------- the model's report card


@app.get(
    "/v1/model",
    tags=["model"],
    summary="The served model: data, split, every learner's test error, intervals, applicability, gate, audit",
)
def model_card(_: Reader, response: Response) -> dict[str, Any]:
    with connection() as conn:
        model = _served(conn)
        stale = _stale(conn, model)
        drift = conn.execute(
            "SELECT * FROM drift_check WHERE model_id = %s ORDER BY checked_at DESC, id DESC LIMIT 1", [model["id"]]
        ).fetchone()
    metrics = dict(model["metrics"])
    metrics.pop("experiments", None)
    response.headers["Cache-Control"] = "private, max-age=60"
    return {
        "id": str(model["id"]),
        "trigger": model["trigger"],
        "trained_at": _iso(model["finished_at"]),
        "code_version": model["code_version"],
        "data_version": model["data_version"],
        "stale": stale,
        "split": model["split"],
        "metrics": metrics,
        "applicability": model["domain"],
        "gate": model["gate"],
        "audit": model["audit"],
        "timings": model["timings"],
        "latest_drift_check": None if drift is None else _drift_out(drift).model_dump(),
    }


@app.get("/v1/models", response_model=ModelPage, tags=["model"], summary="Every model version, newest first")
def models(
    _: Reader,
    cursor: Annotated[str | None, Query(max_length=600)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ModelPage:
    after = _uncursor(cursor, (str, str))
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, status, trigger, started_at, finished_at, error,"
            " (metrics -> 'test' -> 'xgboost' ->> 'median_ape')::float8 AS median_ape,"
            " (metrics -> 'test' -> 'linear' ->> 'median_ape')::float8 AS linear_median_ape"
            " FROM model_version WHERE source_id = %s"
            " AND (%s::timestamptz IS NULL OR (started_at, id) < (%s::timestamptz, %s::uuid))"
            " ORDER BY started_at DESC, id DESC LIMIT %s",
            [_source_id(conn), after and after[0], after and after[0], after and after[1], limit + 1],
        ).fetchall()
    page = rows[:limit]
    return ModelPage(
        items=[
            ModelSummary(**{**r, "started_at": r["started_at"].isoformat(), "finished_at": _iso(r["finished_at"])})
            for r in page
        ],
        next_cursor=_cursor([page[-1]["started_at"].isoformat(), str(page[-1]["id"])]) if len(rows) > limit else None,
    )


def _model(conn: psycopg.Connection[Any], model_id: uuid.UUID) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM model_version WHERE id = %s", [model_id]).fetchone()
    if row is None:
        raise ApiError(404, "model_not_found", f"No model {model_id}.")
    return dict(row)


@app.get(
    "/v1/models/{model_id}/errors",
    response_model=list[BandErrorOut],
    tags=["model"],
    summary="Test error per learner, overall and by price band and age band",
)
def band_errors(model_id: uuid.UUID, _: Reader) -> list[BandErrorOut]:
    with connection() as conn:
        _model(conn, model_id)
        rows = conn.execute(
            "SELECT * FROM band_error WHERE model_id = %s ORDER BY dimension, learner, band_order", [model_id]
        ).fetchall()
    return [BandErrorOut(**r) for r in rows]


@app.get(
    "/v1/models/{model_id}/importance",
    tags=["model"],
    summary="Mean |SHAP| per feature in each time fold, and how stable the ranking is",
)
def importance(model_id: uuid.UUID, _: Reader) -> dict[str, Any]:
    with connection() as conn:
        m = _model(conn, model_id)
        rows = conn.execute(
            "SELECT fold, feature, mean_abs_shap, rank FROM feature_importance WHERE model_id = %s ORDER BY fold, rank",
            [model_id],
        ).fetchall()
    folds: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        folds.setdefault(r["fold"], []).append(
            {"feature": r["feature"], "mean_abs_shap": r["mean_abs_shap"], "rank": r["rank"]}
        )
    return {
        "folds": folds,
        "stability": (m["metrics"] or {}).get("stability"),
        "backtest": (m["metrics"] or {}).get("backtest"),
    }


def _drift_out(r: dict[str, Any]) -> DriftOut:
    return DriftOut(
        **{
            **r,
            "checked_at": r["checked_at"].isoformat(),
            "window_start": r["window_start"].isoformat(),
            "window_end": r["window_end"].isoformat(),
        }
    )


@app.get(
    "/v1/models/{model_id}/drift",
    response_model=DriftPage,
    tags=["model"],
    summary="Drift checks for a model, newest first",
)
def drift_checks(
    model_id: uuid.UUID,
    _: Reader,
    cursor: Annotated[str | None, Query(max_length=600)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> DriftPage:
    after = _uncursor(cursor, (str, int))
    with connection() as conn:
        _model(conn, model_id)
        rows = conn.execute(
            "SELECT * FROM drift_check WHERE model_id = %s"
            " AND (%s::timestamptz IS NULL OR (checked_at, id) < (%s::timestamptz, %s::bigint))"
            " ORDER BY checked_at DESC, id DESC LIMIT %s",
            [model_id, after and after[0], after and after[0], after and after[1], limit + 1],
        ).fetchall()
    page = rows[:limit]
    return DriftPage(
        items=[_drift_out(r) for r in page],
        next_cursor=_cursor([page[-1]["checked_at"].isoformat(), page[-1]["id"]]) if len(rows) > limit else None,
    )


@app.post(
    "/v1/models/{model_id}/retire", response_model=ModelSummary, tags=["model"],
    summary="Stop serving a model (rollback): the previous complete model is served again. Retiring twice is a no-op.",
)  # fmt: skip
def retire(model_id: uuid.UUID, _: Admin) -> ModelSummary:
    with connection() as conn:
        m = _model(conn, model_id)
        if m["status"] not in ("complete", "retired"):
            raise ApiError(
                409, "not_retirable", f"Model {model_id} is '{m['status']}'; only a served model can be retired."
            )
        if m["status"] == "complete":
            conn.execute(
                "UPDATE model_version SET status = 'retired' WHERE id = %s AND status = 'complete'", [model_id]
            )
            m["status"] = "retired"
            log(logger, "model retired", model=str(model_id))
    metrics = m["metrics"] or {}
    return ModelSummary(
        id=m["id"], status=m["status"], trigger=m["trigger"], started_at=m["started_at"].isoformat(), finished_at=_iso(m["finished_at"]),
        median_ape=metrics.get("test", {}).get("xgboost", {}).get("median_ape"),
        linear_median_ape=metrics.get("test", {}).get("linear", {}).get("median_ape"), error=m["error"],
    )  # fmt: skip
