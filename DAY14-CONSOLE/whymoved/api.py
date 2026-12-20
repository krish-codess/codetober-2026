"""HTTP API for the metrics console.

Contract, for every endpoint:
  * `Authorization: Bearer <token>`. Every user reads; a metric's owner (or an admin) may annotate it.
  * Errors are always `{"error": {"code", "message", "request_id", "details"?}}`, never a stack trace.
  * Lists that grow without bound are cursor-paginated on a stable sort; `next_cursor` is null on the last page.
  * POST /v1/annotations is idempotent on `Idempotency-Key`; DELETE is idempotent by nature.
  * Every response carries `X-Request-ID` (yours if you sent one), and the same id is on every log line.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Any, Generic, Literal, TypeVar

import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from whymoved import briefing, config, engine, narrate, stats
from whymoved.config import correlation_id, log

logger = logging.getLogger("whymoved.api")
settings = config.load()

REQUESTS = Counter("whymoved_http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram("whymoved_http_request_seconds", "HTTP request duration", ["route"])
DB_UNAVAILABLE = Counter("whymoved_db_unavailable_total", "Requests that failed because the database was unreachable")
ANNOTATIONS = Counter("whymoved_annotations_total", "Annotation writes", ["outcome"])

pool = ConnectionPool(
    settings.api_database_url,
    min_size=1,
    max_size=8,
    timeout=3,
    open=False,
    kwargs={"row_factory": dict_row, "connect_timeout": 3, "autocommit": True},
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    config.setup_logging(settings.log_level)
    pool.open(wait=False)  # start even if the database is down: /readyz says so, and it recovers on its own
    yield
    pool.close()


app = FastAPI(title="Why did the number move", version="0.1.0", description=__doc__, lifespan=lifespan)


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
    if exc.status_code == 405:
        return _error(405, "method_not_allowed", "That method is not supported on this path.")
    return _error(exc.status_code, "not_found" if exc.status_code == 404 else "http_error", str(exc.detail))


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    details = [{"field": ".".join(str(p) for p in e["loc"]), "problem": e["msg"]} for e in exc.errors()]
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


# ---------------------------------------------------------------- who is asking


class User(BaseModel):
    id: int
    name: str
    display_name: str
    role: Literal["admin", "owner", "viewer"]


def current_user(authorization: Annotated[str | None, Header()] = None) -> User:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if token and len(token) <= 200:
        with connection() as conn:
            row = conn.execute(
                "SELECT id, name, display_name, role FROM app_user WHERE token_sha256 = %s",
                [hashlib.sha256(token.encode()).hexdigest()],
            ).fetchone()
        if row:
            return User(**row)
    raise ApiError(
        401, "unauthorized", "Send a valid token as 'Authorization: Bearer <token>'.", {"WWW-Authenticate": "Bearer"}
    )


Reader = Annotated[User, Depends(current_user)]
MetricName = Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{1,40}$")]


def can_annotate(user: User, metric: dict[str, Any]) -> bool:
    return user.role == "admin" or (user.role == "owner" and metric["owner_id"] == user.id)


# ---------------------------------------------------------------- schemas


class Health(BaseModel):
    status: str
    checks: dict[str, str]


class Owner(BaseModel):
    name: str
    display_name: str


class Target(BaseModel):
    kind: Literal["at_least", "at_most"]
    value: float
    met: bool | None = Field(description="Whether the newest period meets it; null without data")


class Freshness(BaseModel):
    latest_period: dt.date | None
    age_hours: float | None = Field(description="Hours since the end of the newest period")
    allowed_hours: int
    stale: bool


class PointOut(BaseModel):
    period: dt.date
    value: float
    expected: float | None = Field(description="What the detector expected; null where the period was not tested")
    partial: bool = Field(description="Some series or days are missing: the value is understated and is not tested")
    significant: bool


class Marker(BaseModel):
    id: uuid.UUID
    starts_on: dt.date
    ends_on: dt.date
    title: str
    kind: Literal["data_issue", "real_change", "event"]
    source: Literal["human", "wikimedia", "synthetic"]


class ChangeSummary(BaseModel):
    id: int
    period: dt.date
    actual: float
    expected: float
    relative: float = Field(description="actual / expected - 1")
    z: float
    p_adjusted: float
    headline: str


class Card(BaseModel):
    name: str
    title: str
    description: str
    unit: str
    grain: Literal["day", "week"]
    owner: Owner
    target: Target | None
    higher_is_better: bool
    freshness: Freshness
    latest: PointOut | None
    previous: PointOut | None = Field(description="The period before the newest, for a period-over-period delta")
    trend: list[PointOut]
    annotations: list[Marker] = Field(description="Annotations overlapping the trend window")
    latest_change: ChangeSummary | None = Field(description="The newest significant change in the trend window")
    can_annotate: bool


class Segment(BaseModel):
    segment: str
    actual: float
    expected: float
    delta: float
    share: float = Field(description="This segment's delta / the dimension's total delta; can be < 0 or > 1")
    relative: float | None
    z: float | None = Field(
        description="The segment's own surprise against its own noise; null with too little history"
    )


class Breakdown(BaseModel):
    dimension: str
    concentration: float = Field(description="Largest segment's share of the gross movement, 0-1")
    is_driver: bool
    segments: list[Segment]


class ChangeDetail(ChangeSummary):
    metric: str
    metric_title: str
    unit: str
    grain: Literal["day", "week"]
    significant: bool
    p_value: float
    narrative: str | None
    attribution: list[Breakdown]
    annotations: list[Marker]
    can_annotate: bool


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None


class AnnotationIn(BaseModel):
    metric: str = Field(pattern=r"^[a-z][a-z0-9_]{1,40}$")
    starts_on: dt.date
    ends_on: dt.date
    title: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=4000)
    kind: Literal["data_issue", "real_change", "event"]

    @field_validator("title", "note")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _range(self) -> AnnotationIn:
        if not self.title:
            raise ValueError("title must not be blank")
        if self.ends_on < self.starts_on:
            raise ValueError("ends_on must be on or after starts_on")
        today = dt.datetime.now(dt.UTC).date()
        if self.starts_on < dt.date(2001, 1, 15) or self.ends_on > today + dt.timedelta(days=366):
            raise ValueError("dates must be between 2001-01-15 and a year from today")
        return self


class AnnotationOut(Marker):
    metric: str
    note: str
    author: str | None
    created_at: dt.datetime
    can_delete: bool


class BriefingSummary(BaseModel):
    id: int
    for_date: dt.date
    status: Literal["pending", "sent", "failed"]
    subject: str
    recipients: int
    attempts: int
    sent_at: dt.datetime | None
    last_error: str | None


class BriefingOut(BriefingSummary):
    body_text: str
    body_html: str


# ---------------------------------------------------------------- helpers


def _cursor(values: list[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, default=str).encode()).decode()


def _uncursor(cursor: str | None, kinds: tuple[type, ...]) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(values, list) or len(values) != len(kinds):
            raise ValueError
        return [dt.date.fromisoformat(v) if k is dt.date else k(v) for v, k in zip(values, kinds, strict=True)]
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ApiError(400, "invalid_cursor", "The cursor is not one this API issued. Start again without it.") from exc


def _metric(conn: psycopg.Connection[Any], name: str) -> dict[str, Any]:
    m = conn.execute(
        "SELECT m.*, u.name AS owner_name, u.display_name AS owner_display FROM metric m JOIN app_user u ON u.id = m.owner_id"
        " WHERE m.name = %s AND m.retired_at IS NULL",
        [name],
    ).fetchone()
    if m is None:
        raise ApiError(404, "metric_not_found", f"There is no metric called {name!r}.")
    return m


def _points(conn: psycopg.Connection[Any], metric: str, since: dt.date, until: dt.date) -> list[PointOut]:
    rows = conn.execute(
        """
        SELECT p.period, p.value, p.series_present < p.series_expected AS partial, c.expected, coalesce(c.significant, false) AS significant
        FROM metric_point p LEFT JOIN change c ON c.metric = p.metric AND c.period = p.period
        WHERE p.metric = %s AND p.period BETWEEN %s AND %s ORDER BY p.period
        """,
        [metric, since, until],
    ).fetchall()
    return [
        PointOut(period=r["period"], value=float(r["value"]), expected=None if r["expected"] is None else float(r["expected"]),
                 partial=r["partial"], significant=r["significant"])
        for r in rows
    ]  # fmt: skip


def _markers(conn: psycopg.Connection[Any], metric: str, since: dt.date, until: dt.date) -> list[Marker]:
    rows = conn.execute(
        "SELECT id, starts_on, ends_on, title, kind, source FROM annotation WHERE metric = %s AND deleted_at IS NULL"
        " AND starts_on <= %s AND ends_on >= %s ORDER BY starts_on, id",
        [metric, until, since],
    ).fetchall()
    return [Marker(**r) for r in rows]


def _summary(conn: psycopg.Connection[Any], row: dict[str, Any]) -> ChangeSummary:
    ctx = engine.narrative_context(conn, row["id"])
    headline = (
        narrate.headline(ctx)
        if ctx
        else f"{narrate.percent(float(row['actual']) / float(row['expected']) - 1)} vs expected"
    )
    return ChangeSummary(
        id=row["id"], period=row["period"], actual=float(row["actual"]), expected=float(row["expected"]),
        relative=float(row["actual"]) / float(row["expected"]) - 1, z=row["z"], p_adjusted=row["p_adjusted"], headline=headline,
    )  # fmt: skip


def _card(
    conn: psycopg.Connection[Any],
    m: dict[str, Any],
    user: User,
    since: dt.date | None,
    until: dt.date | None,
    now: dt.datetime,
) -> Card:
    newest = conn.execute("SELECT max(period) AS p FROM metric_point WHERE metric = %s", [m["name"]]).fetchone()
    last = newest["p"] if newest else None
    window = dt.timedelta(days=7 * 52 if m["grain"] == "week" else 120)
    until = until or last or now.date()
    since = since or until - window
    trend = _points(conn, m["name"], since, until)
    complete = [p for p in trend if not p.partial]
    latest = trend[-1] if trend and trend[-1].period == last else None
    previous = trend[-2] if latest and len(trend) > 1 else None
    target = None
    if m["target"] is not None:
        shown = complete[-1] if complete else None
        met = (
            None
            if shown is None
            else (
                shown.value >= float(m["target"])
                if m["target_kind"] == "at_least"
                else shown.value <= float(m["target"])
            )
        )
        target = Target(kind=m["target_kind"], value=float(m["target"]), met=met)
    change = conn.execute(
        "SELECT * FROM change WHERE metric = %s AND significant AND period BETWEEN %s AND %s ORDER BY period DESC LIMIT 1",
        [m["name"], since, until],
    ).fetchone()
    f = briefing.freshness(m, last, now)
    return Card(
        name=m["name"], title=m["title"], description=m["description"], unit=m["unit"], grain=m["grain"],
        owner=Owner(name=m["owner_name"], display_name=m["owner_display"]), target=target,
        higher_is_better=m["higher_is_better"],
        freshness=Freshness(latest_period=f["latest_period"], age_hours=f["age_hours"], allowed_hours=m["freshness_hours"], stale=f["stale"]),
        latest=latest, previous=previous, trend=trend, annotations=_markers(conn, m["name"], since, until),
        latest_change=_summary(conn, change) if change else None, can_annotate=can_annotate(user, m),
    )  # fmt: skip


def _annotation_out(row: dict[str, Any], user: User, metric: dict[str, Any]) -> AnnotationOut:
    return AnnotationOut(
        id=row["id"], metric=row["metric"], starts_on=row["starts_on"], ends_on=row["ends_on"], title=row["title"],
        note=row["note"], kind=row["kind"], source=row["source"], author=row.get("author"), created_at=row["created_at"],
        can_delete=row["source"] == "human" and can_annotate(user, metric),
    )  # fmt: skip


# ---------------------------------------------------------------- health


@app.get("/healthz", response_model=Health, tags=["ops"])
def healthz() -> Health:
    """Liveness: the process is serving. Says nothing about dependencies; that is /readyz."""
    return Health(status="ok", checks={})


@app.get("/readyz", response_model=Health, tags=["ops"], responses={503: {"model": Health}})
def readyz() -> Any:
    """Readiness: queries the database and reports when each pipeline stage last succeeded."""
    checks: dict[str, str] = {}
    try:
        with connection() as conn:
            rows = conn.execute(
                "SELECT job, max(finished_at) AS at FROM job_run WHERE status = 'ok' GROUP BY job"
            ).fetchall()
            metrics = conn.execute("SELECT count(*) AS n FROM metric WHERE retired_at IS NULL").fetchone()
        checks["database"] = "ok"
        checks["metrics"] = str(metrics["n"] if metrics else 0)
        done = {r["job"]: r["at"] for r in rows}
        for job in ("load", "compute", "detect", "brief"):
            checks[job] = f"last ok {done[job].isoformat(timespec='seconds')}" if job in done else "never run"
    except (psycopg.Error, PoolTimeout) as exc:
        checks["database"] = f"unavailable: {type(exc).__name__}"
        return JSONResponse(Health(status="unavailable", checks=checks).model_dump(), status_code=503)
    return Health(status="ok", checks=checks)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------- reading


@app.get("/v1/me", response_model=User, tags=["console"], summary="Who the token belongs to")
def me(user: Reader) -> User:
    return user


@app.get("/v1/metrics", response_model=list[Card], tags=["console"], summary="Every metric's card, in display order")
def list_metrics(user: Reader) -> list[Card]:
    """A bounded list (one card per metric definition), so not paginated. Each card carries its own trend window."""
    now = dt.datetime.now(dt.UTC)
    with connection() as conn:
        rows = conn.execute(
            "SELECT m.*, u.name AS owner_name, u.display_name AS owner_display FROM metric m JOIN app_user u ON u.id = m.owner_id"
            " WHERE m.retired_at IS NULL ORDER BY m.position"
        ).fetchall()
        return [_card(conn, m, user, None, None, now) for m in rows]


@app.get(
    "/v1/metrics/{name}",
    response_model=Card,
    tags=["console"],
    summary="One metric over a chosen range",
    responses={404: {"description": "No such metric"}},
)
def get_metric(
    name: MetricName,
    user: Reader,
    since: Annotated[dt.date | None, Query(alias="from")] = None,
    until: Annotated[dt.date | None, Query(alias="to")] = None,
) -> Card:
    if since and until and since > until:
        raise ApiError(422, "invalid_range", "'from' must be on or before 'to'.")
    if since and until and (until - since).days > 1500:
        raise ApiError(422, "invalid_range", "Ask for at most 1500 days at a time.")
    with connection() as conn:
        m = _metric(conn, name)
        if since and not until:
            until = since + dt.timedelta(days=1500)
        if until and not since:
            since = until - dt.timedelta(days=365)
        return _card(conn, m, user, since, until, dt.datetime.now(dt.UTC))


@app.get(
    "/v1/metrics/{name}/changes",
    response_model=Page[ChangeSummary],
    tags=["console"],
    summary="Significant changes of one metric, newest first",
)
def list_changes(
    name: MetricName,
    _: Reader,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> Page[ChangeSummary]:
    after = _uncursor(cursor, (dt.date, int))
    with connection() as conn:
        _metric(conn, name)
        rows = conn.execute(
            "SELECT * FROM change WHERE metric = %s AND significant AND (%s::date IS NULL OR (period, id) < (%s, %s))"
            " ORDER BY period DESC, id DESC LIMIT %s",
            [name, after and after[0], after and after[0], after and after[1], limit + 1],
        ).fetchall()
        page = rows[:limit]
        return Page[ChangeSummary](
            items=[_summary(conn, r) for r in page],
            next_cursor=_cursor([page[-1]["period"], page[-1]["id"]]) if len(rows) > limit else None,
        )


@app.get(
    "/v1/changes/{change_id}",
    response_model=ChangeDetail,
    tags=["console"],
    summary="What moved a number: the test, the attribution by every dimension, the narrative and the annotations",
)
def get_change(change_id: Annotated[int, Path(ge=1, le=2**62)], user: Reader) -> ChangeDetail:
    with connection() as conn:
        c = conn.execute("SELECT * FROM change WHERE id = %s", [change_id]).fetchone()
        if c is None:
            raise ApiError(404, "change_not_found", f"There is no change {change_id}.")
        m = _metric(conn, c["metric"])
        ctx = engine.narrative_context(conn, change_id)
        breakdowns = []
        if ctx:
            driver = narrate.driver(ctx.by_dimension)
            for dim in m["dimensions"]:
                parts = ctx.by_dimension.get(dim, [])
                breakdowns.append(Breakdown(
                    dimension=dim, concentration=stats.concentration(parts), is_driver=dim == driver,
                    segments=[Segment(segment=p.segment, actual=p.actual, expected=p.expected, delta=p.delta, share=p.share,
                                      relative=p.delta / p.expected if p.expected else None, z=p.z) for p in parts],
                ))  # fmt: skip
        week = m["grain"] == "week"
        summary = _summary(conn, c)
        return ChangeDetail(
            **summary.model_dump(), metric=m["name"], metric_title=m["title"], unit=m["unit"], grain=m["grain"],
            significant=c["significant"], p_value=c["p_value"], narrative=narrate.narrative(ctx) if ctx else None,
            attribution=breakdowns,
            annotations=_markers(conn, m["name"], c["period"], c["period"] + dt.timedelta(days=6 if week else 0)),
            can_annotate=can_annotate(user, m),
        )  # fmt: skip


@app.get(
    "/v1/annotations", response_model=Page[AnnotationOut], tags=["annotations"], summary="Annotations, newest first"
)
def list_annotations(
    user: Reader,
    metric: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_]{1,40}$")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> Page[AnnotationOut]:
    after = _uncursor(cursor, (dt.date, str))
    with connection() as conn:
        metrics_by_name = {m["name"]: m for m in conn.execute("SELECT * FROM metric WHERE retired_at IS NULL")}
        if metric and metric not in metrics_by_name:
            raise ApiError(404, "metric_not_found", f"There is no metric called {metric!r}.")
        rows = conn.execute(
            """
            SELECT a.*, u.display_name AS author FROM annotation a LEFT JOIN app_user u ON u.id = a.author_id
            WHERE a.deleted_at IS NULL AND a.metric = ANY(%s)
              AND (%s::date IS NULL OR (a.starts_on, a.id) < (%s, %s::uuid))
            ORDER BY a.starts_on DESC, a.id DESC LIMIT %s
            """,
            [
                [metric] if metric else list(metrics_by_name),
                after and after[0],
                after and after[0],
                after and after[1],
                limit + 1,
            ],
        ).fetchall()
    page = rows[:limit]
    return Page[AnnotationOut](
        items=[_annotation_out(r, user, metrics_by_name[r["metric"]]) for r in page],
        next_cursor=_cursor([page[-1]["starts_on"], str(page[-1]["id"])]) if len(rows) > limit else None,
    )


# ---------------------------------------------------------------- annotating


@app.post(
    "/v1/annotations",
    response_model=AnnotationOut,
    status_code=201,
    tags=["annotations"],
    summary="Annotate a movement (idempotent on Idempotency-Key)",
    responses={
        200: {
            "model": AnnotationOut,
            "description": "This Idempotency-Key already created this annotation; here it is again",
        },
        403: {"description": "Only the metric's owner or an admin may annotate it"},
        409: {"description": "This Idempotency-Key was used for a different annotation"},
    },
)
def create_annotation(
    body: AnnotationIn,
    user: Reader,
    response: Response,
    idempotency_key: Annotated[str, Header(min_length=8, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")],
) -> AnnotationOut:
    request_sha = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    with connection() as conn, conn.transaction():
        m = _metric(conn, body.metric)
        if not can_annotate(user, m):
            ANNOTATIONS.labels("forbidden").inc()
            raise ApiError(
                403, "forbidden", f"Only {m['owner_display']}, who owns {m['title']}, or an admin can annotate it."
            )
        row = conn.execute(
            """
            INSERT INTO annotation (metric, starts_on, ends_on, title, note, kind, source, author_id, idempotency_key, request_sha256)
            VALUES (%s, %s, %s, %s, %s, %s, 'human', %s, %s, %s)
            ON CONFLICT (idempotency_key) DO NOTHING RETURNING *
            """,
            [
                body.metric,
                body.starts_on,
                body.ends_on,
                body.title,
                body.note,
                body.kind,
                user.id,
                idempotency_key,
                request_sha,
            ],
        ).fetchone()
        if row is None:
            row = conn.execute("SELECT * FROM annotation WHERE idempotency_key = %s", [idempotency_key]).fetchone()
            assert row is not None
            if row["request_sha256"] != request_sha or row["author_id"] != user.id:
                ANNOTATIONS.labels("conflict").inc()
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "This Idempotency-Key was already used for a different annotation. Use a new key.",
                )
            response.status_code = 200
            ANNOTATIONS.labels("replayed").inc()
        else:
            ANNOTATIONS.labels("created").inc()
            log(logger, "annotation created", metric=body.metric, annotation=str(row["id"]), user=user.name)
    return _annotation_out(row | {"author": user.display_name}, user, m)


@app.delete(
    "/v1/annotations/{annotation_id}",
    status_code=204,
    tags=["annotations"],
    summary="Remove an annotation (idempotent: removing it again is not an error)",
    responses={
        403: {"description": "Not the metric's owner or an admin"},
        409: {"description": "Imported annotations are managed at their source"},
    },
)
def delete_annotation(annotation_id: uuid.UUID, user: Reader) -> Response:
    with connection() as conn, conn.transaction():
        row = conn.execute("SELECT * FROM annotation WHERE id = %s", [annotation_id]).fetchone()
        if row is None:
            raise ApiError(404, "annotation_not_found", "There is no such annotation.")
        m = _metric(conn, row["metric"])
        if not can_annotate(user, m):
            raise ApiError(
                403, "forbidden", f"Only {m['owner_display']} or an admin can remove annotations on {m['title']}."
            )
        if row["source"] != "human":
            raise ApiError(
                409, "imported_annotation", f"This annotation is imported from {row['source']}; change it there."
            )
        conn.execute("UPDATE annotation SET deleted_at = coalesce(deleted_at, now()) WHERE id = %s", [annotation_id])
    ANNOTATIONS.labels("deleted").inc()
    return Response(status_code=204)


# ---------------------------------------------------------------- briefings


@app.get("/v1/briefings", response_model=Page[BriefingSummary], tags=["briefings"], summary="Briefings, newest first")
def list_briefings(
    _: Reader,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> Page[BriefingSummary]:
    after = _uncursor(cursor, (dt.date,))
    with connection() as conn:
        rows = conn.execute(
            "SELECT *, cardinality(recipients) AS n FROM briefing WHERE (%s::date IS NULL OR for_date < %s)"
            " ORDER BY for_date DESC LIMIT %s",
            [after and after[0], after and after[0], limit + 1],
        ).fetchall()
    page = rows[:limit]
    return Page[BriefingSummary](
        items=[BriefingSummary(**(r | {"recipients": r["n"]})) for r in page],
        next_cursor=_cursor([page[-1]["for_date"]]) if len(rows) > limit else None,
    )


@app.get("/v1/briefings/{briefing_id}", response_model=BriefingOut, tags=["briefings"], summary="One briefing as sent")
def get_briefing(briefing_id: Annotated[int, Path(ge=1, le=2**62)], _: Reader) -> BriefingOut:
    with connection() as conn:
        r = conn.execute("SELECT *, cardinality(recipients) AS n FROM briefing WHERE id = %s", [briefing_id]).fetchone()
    if r is None:
        raise ApiError(404, "briefing_not_found", f"There is no briefing {briefing_id}.")
    return BriefingOut(**(r | {"recipients": r["n"]}))
