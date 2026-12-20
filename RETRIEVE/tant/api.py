"""HTTP API for table question answering.

Contract, for every endpoint:
  * `Authorization: Bearer <token>`. The read token may ask and browse; only the admin token may upload files and
    read the audit log and the quarantine.
  * Errors are always `{"error": {"code", "message", "request_id", "details"?}}`, never a stack trace.
  * Every response carries `X-Request-ID` (yours if you sent one), and the same id is on every log line.
  * Lists are cursor-paginated with a stable sort; `next_cursor` is null on the last page.
  * POST /v1/files is idempotent by content: the same bytes twice return the first result (200, not 201).
  * POST /v1/ask with `Accept: application/x-ndjson` streams one JSON line per stage, the answer last.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import queue
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
import psycopg
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from tant import answer, compute, config, db, embed, ingest
from tant.config import correlation_id, log

logger = logging.getLogger("tant.api")
settings = config.load()
database = db.Database(settings.api_database_url)
ingest_database = db.Database(settings.ingest_database_url, max_size=2)

REQUESTS = Counter("tant_http_requests_total", "HTTP requests", ["method", "route", "status"])
LATENCY = Histogram("tant_http_request_seconds", "HTTP request duration", ["route"])
ANSWERS = Counter("tant_answers_total", "Questions by outcome and planner", ["status", "planner"])
STAGE = Histogram("tant_ask_stage_seconds", "Time per /v1/ask stage", ["stage"],
                  buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30))  # fmt: skip
DEGRADED = Counter("tant_degraded_total", "Answers returned with a degradation", ["kind"])
DB_UNAVAILABLE = Counter("tant_db_unavailable_total", "Requests that failed because PostgreSQL was unreachable")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    config.setup_logging(settings.log_level)
    settings.check()
    database.open()  # start even if the database is down: /readyz says so, and the pool recovers on its own
    ingest_database.open()
    yield
    database.close()
    ingest_database.close()


app = FastAPI(title="Tables are not text", version="0.1.0", description=__doc__, lifespan=lifespan)


# ---------------------------------------------------------------- errors, request ids, metrics


class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str
    details: Any = None


class ErrorOut(BaseModel):
    error: ErrorBody


ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorOut, "description": "malformed request"},
    401: {"model": ErrorOut, "description": "missing or wrong bearer token"},
    403: {"model": ErrorOut, "description": "this token may not do that"},
    422: {"model": ErrorOut, "description": "the request did not match the schema"},
    503: {"model": ErrorOut, "description": "a dependency is unavailable"},
}


class ApiError(HTTPException):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(status, message)
        self.code, self.details = code, details


def _error(
    status: int, code: str, message: str, details: Any = None, headers: dict[str, str] | None = None
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message, "request_id": correlation_id.get()}
    if details is not None:
        body["details"] = details
    return JSONResponse({"error": body}, status_code=status, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = getattr(exc, "code", None) or {404: "not_found", 405: "method_not_allowed"}.get(
        exc.status_code, "http_error"
    )
    headers = {"WWW-Authenticate": "Bearer"} if exc.status_code == 401 else None
    return _error(exc.status_code, code, str(exc.detail), getattr(exc, "details", None), headers)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    details = [{"field": ".".join(str(x) for x in e["loc"]), "problem": e["msg"]} for e in exc.errors()]
    return _error(422, "invalid_request", "the request does not match the schema", details)


@app.exception_handler(psycopg.OperationalError)
@app.exception_handler(PoolTimeout)
async def _database_down(_: Request, exc: Exception) -> JSONResponse:
    DB_UNAVAILABLE.inc()
    log(logger, "database unavailable", level=logging.WARNING, error=type(exc).__name__)
    return _error(503, "database_unavailable", "the catalog database is unreachable; retry shortly",
                  headers={"Retry-After": "5"})  # fmt: skip


@app.middleware("http")
async def _observe(request: Request, call_next: Any) -> Response:
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    rid = re.sub(r"[^A-Za-z0-9._-]", "", rid)[:64] or uuid.uuid4().hex
    token = correlation_id.set(rid)
    started = time.perf_counter()
    try:
        response: Response = await call_next(request)
    except Exception:
        logger.exception("unhandled error")
        response = _error(500, "internal", "unexpected server error; quote the request id when reporting it")
    route = request.scope.get("route")
    path = getattr(route, "path", "unmatched")
    elapsed = time.perf_counter() - started
    REQUESTS.labels(request.method, path, str(response.status_code)).inc()
    LATENCY.labels(path).observe(elapsed)
    response.headers["X-Request-ID"] = rid
    log(logger, "request", method=request.method, path=path, status=response.status_code, ms=round(elapsed * 1000, 1))
    correlation_id.reset(token)
    return response


# ---------------------------------------------------------------- auth


def role(authorization: Annotated[str | None, Header()] = None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ApiError(401, "unauthenticated", "send Authorization: Bearer <token>")
    supplied = authorization[7:].strip().encode()
    if hmac.compare_digest(supplied, settings.admin_token.encode()):
        return "admin"
    if hmac.compare_digest(supplied, settings.read_token.encode()):
        return "reader"
    raise ApiError(401, "unauthenticated", "the token is not valid")


def admin(who: Annotated[str, Depends(role)]) -> str:
    if who != "admin":
        raise ApiError(403, "forbidden", "this needs the admin token")
    return who


Reader = Annotated[str, Depends(role)]
Admin = Annotated[str, Depends(admin)]


# ---------------------------------------------------------------- pagination


def _cursor(values: list[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode().rstrip("=")


def _uncursor(cursor: str | None, kinds: tuple[type, ...]) -> list[Any] | None:
    if cursor is None:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ApiError(400, "bad_cursor", "the cursor is not one this API issued") from exc
    if (
        not isinstance(values, list)
        or len(values) != len(kinds)
        or not all(isinstance(v, k) for v, k in zip(values, kinds, strict=True))
    ):
        raise ApiError(400, "bad_cursor", "the cursor is not one this API issued")
    return values


Limit = Annotated[int, Query(ge=1, le=200, description="page size")]
Cursor = Annotated[str | None, Query(max_length=200, description="next_cursor from the previous page")]


# ---------------------------------------------------------------- operations


class Health(BaseModel):
    status: str
    checks: dict[str, str]


@app.get("/healthz", response_model=Health, tags=["operations"], summary="Liveness: the process is up")
def healthz() -> Health:
    return Health(status="ok", checks={})


@app.get("/readyz", response_model=Health, tags=["operations"], summary="Readiness: every dependency answers",
         responses={503: {"model": Health}})  # fmt: skip
def readyz(response: Response) -> Health:
    """Exercises each dependency: a catalog query, a DuckDB read of a real Parquet file, and one embedding."""
    checks: dict[str, str] = {}
    path = None
    try:
        with database.conn() as conn:
            row = conn.execute(
                "SELECT parquet_path FROM extracted_table WHERE is_current ORDER BY id LIMIT 1"
            ).fetchone()
            path = row["parquet_path"] if row else None
        checks["postgres"] = "ok"
    except Exception as exc:  # noqa: BLE001 - reported, not raised
        checks["postgres"] = f"error: {type(exc).__name__}"
    try:
        con = compute.connect(settings.parquet_dir, settings.duckdb_memory_limit)
        try:
            if path:
                con.execute("SELECT count(*) FROM read_parquet(?)", [path]).fetchone()
            else:
                con.execute("SELECT 1").fetchone()
        finally:
            con.close()
        checks["duckdb_parquet"] = "ok" if path else "ok (no tables ingested yet)"
    except duckdb.Error as exc:
        checks["duckdb_parquet"] = f"error: {type(exc).__name__}"
    try:
        embed.query("readiness", settings.embed_model, settings.model_dir)
        checks["embedding_model"] = "ok"
    except Exception as exc:  # noqa: BLE001
        checks["embedding_model"] = f"degraded: {type(exc).__name__} (keyword-only retrieval)"
    checks["planner"] = answer.planner_mode(settings)
    ok = all(v.startswith("ok") for k, v in checks.items() if k in ("postgres", "duckdb_parquet"))
    response.status_code = 200 if ok else 503
    return Health(status="ok" if ok else "unavailable", checks=checks)


@app.get("/metrics", include_in_schema=False)
def prometheus() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------- ask


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500, description="a question about the ingested tables")
    dataset: str | None = Field(
        default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$", description="restrict to one dataset"
    )
    planner: Literal["auto", "claude", "rules"] = "auto"

    @field_validator("question")
    @classmethod
    def _printable(cls, v: str) -> str:
        v = " ".join(v.split())
        if any(ord(ch) < 32 for ch in v):
            raise ValueError("control characters are not allowed")
        if len(v) < 3:
            raise ValueError("the question is too short")
        return v


def _ask(body: AskIn, who: str, progress: Any = None) -> answer.Answer:
    with database.conn() as conn:
        ans = answer.ask(settings, conn, body.question, principal=who, dataset=body.dataset,
                         planner=None if body.planner == "auto" else body.planner, progress=progress)  # fmt: skip
    ANSWERS.labels(ans.status, ans.computation.planner if ans.computation else "none").inc()
    for stage, ms in ans.timings_ms.items():
        STAGE.labels(stage).observe(ms / 1000)
    for d in ans.degraded:
        DEGRADED.labels(d.split(" ")[0].lower()[:20]).inc()
    return ans


@app.post("/v1/ask", response_model=answer.Answer, tags=["questions"], responses=ERRORS,
          summary="Answer a question from the tables, with the SQL and rows behind it")  # fmt: skip
def ask(body: AskIn, who: Reader, accept: Annotated[str | None, Header()] = None) -> Any:
    """Retrieves candidate tables, then rows; plans the computation (Claude or rules); runs it in DuckDB.

    `status` is `answered` or `no_answer` (with `reason`). A degraded dependency never fails silently: it is
    listed in `degraded`. With `Accept: application/x-ndjson` the response is a stream of
    `{"stage": ..., ...}` lines (retrieving, retrieved, planning, computing, computed) ending in
    `{"stage": "answer", "answer": {...}}`."""
    if accept and "application/x-ndjson" in accept:
        return StreamingResponse(_stream(body, who), media_type="application/x-ndjson")
    return _ask(body, who)


def _stream(body: AskIn, who: str) -> Iterator[bytes]:
    events: queue.Queue[tuple[str, Any] | None] = queue.Queue()
    rid = correlation_id.get()

    def work() -> None:
        token = correlation_id.set(rid)
        try:
            ans = _ask(body, who, progress=lambda stage, info: events.put((stage, info)))
            events.put(("answer", {"answer": ans.model_dump(mode="json")}))
        except (psycopg.OperationalError, PoolTimeout):
            DB_UNAVAILABLE.inc()
            events.put(
                (
                    "error",
                    {
                        "error": {
                            "code": "database_unavailable",
                            "message": "the catalog database is unreachable; retry shortly",
                            "request_id": rid,
                        }
                    },
                )
            )
        except Exception:
            logger.exception("ask failed")
            events.put(
                ("error", {"error": {"code": "internal", "message": "unexpected server error", "request_id": rid}})
            )
        finally:
            events.put(None)
            correlation_id.reset(token)

    threading.Thread(target=work, daemon=True).start()
    while (item := events.get()) is not None:
        stage, info = item
        yield (json.dumps({"stage": stage, **info}, default=str) + "\n").encode()


# ---------------------------------------------------------------- tables


class ColumnOut(BaseModel):
    name: str
    header_path: list[str]
    dtype: str
    unit: str | None
    scale: float
    semantic: str | None
    null_count: int
    distinct_count: int
    null_codes: dict[str, int]
    min_value: float | None
    max_value: float | None
    sample_values: list[str]


class TableOut(BaseModel):
    id: int
    title: str
    dataset: str
    filename: str
    sheet: str
    cell_range: str
    layout: str
    n_rows: int
    n_cols: int
    is_current: bool
    superseded_by: int | None
    vintage: int | None
    restated: bool
    received_at: str


class TableDetail(TableOut):
    notes: list[str]
    warnings: list[str]
    header_rows: int
    columns: list[ColumnOut]


class Page(BaseModel):
    next_cursor: str | None


class TablePage(Page):
    items: list[TableOut]


_TABLE_COLS = """t.id, t.title, t.dataset, f.filename, t.sheet, t.cell_range, t.layout, t.n_rows, t.n_cols, t.is_current,
                 t.superseded_by, t.vintage, t.restated, f.received_at::text AS received_at"""


@app.get("/v1/tables", response_model=TablePage, tags=["tables"], responses=ERRORS, summary="List extracted tables")
def list_tables(
    _: Reader,
    limit: Limit = 50,
    cursor: Cursor = None,
    dataset: Annotated[str | None, Query(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")] = None,
    q: Annotated[str | None, Query(max_length=100, description="words that must appear in the title")] = None,
    include_superseded: bool = False,
) -> TablePage:
    after = _uncursor(cursor, (int,))
    with database.conn() as conn:
        rows = conn.execute(
            f"""SELECT {_TABLE_COLS} FROM extracted_table t JOIN source_file f ON f.id = t.source_file_id
                WHERE (%(after)s::bigint IS NULL OR t.id > %(after)s) AND (%(ds)s::text IS NULL OR t.dataset = %(ds)s)
                  AND (%(all)s OR t.is_current) AND (%(q)s::text IS NULL OR t.title ILIKE '%%' || %(q)s || '%%')
                ORDER BY t.id LIMIT %(n)s""",  # noqa: S608 - fixed column list
            {"after": after[0] if after else None, "ds": dataset, "all": include_superseded, "q": q, "n": limit + 1},
        ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return TablePage(items=[TableOut(**r) for r in rows], next_cursor=_cursor([rows[-1]["id"]]) if more else None)


def _table_row(conn: psycopg.Connection[Any], tid: int) -> dict[str, Any]:
    row = conn.execute(
        f"""SELECT {_TABLE_COLS}, t.notes, t.warnings, t.header_rows, t.raw_parquet_path
            FROM extracted_table t JOIN source_file f ON f.id = t.source_file_id WHERE t.id = %s""",  # noqa: S608
        (tid,),
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", f"no table {tid}")
    return dict(row)


@app.get("/v1/tables/{table_id}", response_model=TableDetail, tags=["tables"], responses=ERRORS,
         summary="One table: provenance, notes, and every column's type, unit and profile")  # fmt: skip
def get_table(table_id: Annotated[int, PathParam(ge=1)], _: Reader) -> TableDetail:
    with database.conn() as conn:
        row = _table_row(conn, table_id)
        cols = conn.execute(
            """SELECT name, header_path, dtype, unit, scale, semantic, null_count, distinct_count, null_codes,
                      min_value, max_value, sample_values FROM table_column WHERE table_id = %s ORDER BY ordinal""",
            (table_id,),
        ).fetchall()
    row.pop("raw_parquet_path")
    return TableDetail(**row, columns=[ColumnOut(**c) for c in cols])


class RowsPage(Page):
    columns: list[str]
    rows: list[dict[str, Any]]


@app.get("/v1/tables/{table_id}/rows", response_model=RowsPage, tags=["tables"], responses=ERRORS,
         summary="The table's cells as published, in source order")  # fmt: skip
def table_rows(table_id: Annotated[int, PathParam(ge=1)], _: Reader, limit: Limit = 100, cursor: Cursor = None,
               around: Annotated[int | None, Query(ge=0, description="start a page a few rows before this _row")] = None) -> RowsPage:  # fmt: skip
    after = _uncursor(cursor, (int,))
    start = after[0] if after else (max(around - 5, 0) - 1 if around is not None else -1)
    with database.conn() as conn:
        path = _table_row(conn, table_id)["raw_parquet_path"]
    con = compute.connect(settings.parquet_dir, settings.duckdb_memory_limit)
    try:
        cur = con.execute(
            "SELECT * FROM read_parquet(?) WHERE _row > ? ORDER BY _row LIMIT ?", [path, start, limit + 1]
        )
        names = [d[0] for d in cur.description or []]
        data = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
    finally:
        con.close()
    more = len(data) > limit
    data = data[:limit]
    return RowsPage(columns=[n for n in names if not n.startswith("_")], rows=data,
                    next_cursor=_cursor([data[-1]["_row"]]) if more else None)  # fmt: skip


# ---------------------------------------------------------------- ingestion (admin)


class UploadOut(BaseModel):
    filename: str
    sha256: str
    status: Literal["extracted", "partially_extracted", "quarantined", "duplicate"]
    table_ids: list[int]
    quarantined: int


@app.post("/v1/files", response_model=UploadOut, status_code=201, tags=["ingestion"], responses=ERRORS,
          summary="Upload a spreadsheet, CSV or HTML report; safe to retry")  # fmt: skip
def upload(
    _: Admin,
    response: Response,
    file: Annotated[UploadFile, File(description="xlsx, csv, tsv or html, at most 50 MB")],
    dataset: Annotated[str, Form(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")] = "uploads",
) -> UploadOut:
    name = Path(file.filename or "upload").name
    suffix = Path(name).suffix.lower()
    if suffix not in ingest.MEDIA:
        raise ApiError(
            400, "unsupported_type", f"{suffix or 'no extension'} is not supported; use one of {sorted(ingest.MEDIA)}"
        )
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / f"upload{suffix}"
        with dest.open("wb") as fh:
            shutil.copyfileobj(file.file, fh, length=1 << 20)
            if fh.tell() > ingest.MAX_FILE_BYTES:
                raise ApiError(400, "too_large", f"files are limited to {ingest.MAX_FILE_BYTES} bytes")
        try:
            with ingest_database.conn() as conn:
                res = ingest.ingest_file(settings, conn, dest, dataset, name)
        except ValueError as exc:
            raise ApiError(400, "invalid_file", str(exc)) from exc
    if res.status == "duplicate":
        response.status_code = 200
        with database.conn() as conn:
            res.tables = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM extracted_table WHERE source_file_id = %s ORDER BY id", (res.source_file_id,)
                ).fetchall()
            ]
            res.quarantined = conn.execute(
                "SELECT count(*) AS n FROM quarantine WHERE source_file_id = %s", (res.source_file_id,)
            ).fetchone()["n"]  # type: ignore[index]
    return UploadOut.model_validate(
        {
            "filename": name,
            "sha256": res.sha256,
            "status": res.status,
            "table_ids": res.tables,
            "quarantined": res.quarantined,
        }  # fmt: skip
    )


# ---------------------------------------------------------------- audit and quarantine (admin)


class AuditOut(BaseModel):
    id: int
    request_id: str
    principal: str
    asked_at: str
    question: str
    status: str
    planner: str | None
    degraded: list[str]
    table_ids: list[int]
    sql: str | None
    params: Any
    answer: Any
    row_count: int | None
    latency_ms: int
    error: str | None


class AuditPage(Page):
    items: list[AuditOut]


@app.get("/v1/audit", response_model=AuditPage, tags=["audit"], responses=ERRORS,
         summary="Every question asked, newest first, with its SQL and answer")  # fmt: skip
def audit(_: Admin, limit: Limit = 50, cursor: Cursor = None) -> AuditPage:
    after = _uncursor(cursor, (str, int))
    with database.conn() as conn:
        rows = conn.execute(
            """SELECT id, request_id, principal, asked_at::text AS asked_at, question, status, planner, degraded, table_ids,
                      sql, params, answer, row_count, latency_ms, error
               FROM query_audit
               WHERE %(t)s::timestamptz IS NULL OR (asked_at, id) < (%(t)s::timestamptz, %(i)s)
               ORDER BY asked_at DESC, id DESC LIMIT %(n)s""",
            {"t": after[0] if after else None, "i": after[1] if after else None, "n": limit + 1},
        ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return AuditPage(items=[AuditOut(**r) for r in rows],
                     next_cursor=_cursor([rows[-1]["asked_at"], rows[-1]["id"]]) if more else None)  # fmt: skip


class QuarantineOut(BaseModel):
    id: int
    filename: str
    sheet: str | None
    block: int | None
    reason: str
    detail: Any
    created_at: str


class QuarantinePage(Page):
    items: list[QuarantineOut]


@app.get("/v1/quarantine", response_model=QuarantinePage, tags=["ingestion"], responses=ERRORS,
         summary="What could not be extracted, and why")  # fmt: skip
def quarantine(_: Admin, limit: Limit = 50, cursor: Cursor = None) -> QuarantinePage:
    after = _uncursor(cursor, (int,))
    with database.conn() as conn:
        rows = conn.execute(
            """SELECT q.id, f.filename, q.sheet, q.block, q.reason, q.detail, q.created_at::text AS created_at
               FROM quarantine q JOIN source_file f ON f.id = q.source_file_id
               WHERE %(a)s::bigint IS NULL OR q.id > %(a)s ORDER BY q.id LIMIT %(n)s""",
            {"a": after[0] if after else None, "n": limit + 1},
        ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return QuarantinePage(
        items=[QuarantineOut(**r) for r in rows], next_cursor=_cursor([rows[-1]["id"]]) if more else None
    )
