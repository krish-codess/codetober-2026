"""Against a real PostgreSQL with pgvector: a fresh database migrated with the real migrations, a slice of the
synthetic corpus ingested through the ingest user, and the API serving through the API user.

Run with TANT_TEST_ADMIN_URL set to a superuser URL, e.g. postgresql://postgres@127.0.0.1:54333/postgres.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from tant import api, config, db, ingest, synth

pytestmark = pytest.mark.integration
ADMIN_URL = os.environ.get("TANT_TEST_ADMIN_URL")
ROLE_PASSWORD = os.environ.get("TANT_TEST_ROLE_PASSWORD", "test-only")
READ, ADMIN = "it-read-token", "it-admin-token"
REPO = Path(__file__).resolve().parent.parent


def _url(
    base: str, user: str | None = None, password: str | None = None, port: str | None = None, dbname: str | None = None
) -> str:
    u = urlsplit(base)
    auth = f"{user or u.username}" + (
        f":{password}" if password else (f":{u.password}" if u.password and not user else "")
    )
    netloc = f"{auth}@{u.hostname}:{port or u.port or 5432}"
    return urlunsplit((u.scheme, netloc, f"/{dbname}" if dbname else u.path, u.query, ""))


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    if not ADMIN_URL:
        pytest.skip("TANT_TEST_ADMIN_URL is not set")
    name = f"tant_it_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
        for user, group in (("tant_it_api", "tant_api_role"), ("tant_it_ingest", "tant_ingest_role")):
            c.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{group}') THEN "
                      f"CREATE ROLE {group} NOLOGIN; END IF; "
                      f"IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{user}') THEN "
                      f"CREATE ROLE {user} LOGIN PASSWORD '{ROLE_PASSWORD}' IN ROLE {group}; END IF; END $$")  # fmt: skip
    owner_url = _url(ADMIN_URL, dbname=name)
    api_url = _url(owner_url, user="tant_it_api", password=ROLE_PASSWORD)
    ingest_url = _url(owner_url, user="tant_it_ingest", password=ROLE_PASSWORD)
    env = os.environ | {"TANT_MIGRATE_DATABASE_URL": owner_url}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], check=True, cwd=REPO, env=env)  # noqa: S603

    data = tmp_path_factory.mktemp("data")
    base = config.load()
    settings = dataclasses.replace(base, env="test", data_dir=data, api_database_url=api_url,
                                   ingest_database_url=ingest_url, migrate_database_url=owner_url,
                                   read_token=READ, admin_token=ADMIN, planner="rules")  # fmt: skip
    info = synth.generate(data / "generated", seed=7)
    files = data / "generated" / "files"
    t = info["restated"]
    picked = ["companies.xlsx", "segment_revenue.csv", f"{t}_statement_FY2021-FY2022.xlsx",
              f"{t}_statement_FY2023-FY2024.xlsx"]  # fmt: skip
    with psycopg.connect(ingest_url, row_factory=psycopg.rows.dict_row) as conn:
        for f in picked:
            ingest.ingest_file(settings, conn, files / f, "synthetic")
            conn.commit()
        ingest.ingest_file(settings, conn, data / "generated" / "late" / f"{t}_statement_FY2023-FY2024_restated.xlsx",
                           "synthetic")  # fmt: skip
        conn.commit()
    questions = [json.loads(x) for x in (data / "generated" / "questions.jsonl").read_text("utf-8").splitlines()]

    saved = api.settings, api.database, api.ingest_database
    api.settings, api.database, api.ingest_database = settings, db.Database(api_url), db.Database(ingest_url)
    try:
        with TestClient(api.app) as client:
            yield {"client": client, "owner_url": owner_url, "api_url": api_url, "ingest_url": ingest_url,
                   "questions": questions, "restated": t, "settings": settings}  # fmt: skip
    finally:
        api.settings, api.database, api.ingest_database = saved
        with psycopg.connect(ADMIN_URL, autocommit=True) as c:
            c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        shutil.rmtree(data, ignore_errors=True)


def _h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _q(stack: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(q for q in stack["questions"] if q["kind"] == kind)


# ---------------------------------------------------------------- answers


@pytest.mark.parametrize("kind", ["lookup_restated", "join", "argmax"])
def test_answers_match_the_generators_ground_truth(stack: dict[str, Any], kind: str) -> None:
    q = _q(stack, kind)
    r = stack["client"].post("/v1/ask", json={"question": q["question"], "dataset": "synthetic"}, headers=_h(READ))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "answered", body["reason"]
    from tant.evaluate import correct

    assert correct(body["answer"]["value"], q["answer"]), (body["answer"], q["answer"])
    comp = body["computation"]
    assert "read_parquet(table " in comp["sql"] and comp["planner"] == "rules"
    assert body["evidence"] and all(e["rows"] for e in body["evidence"])
    if kind == "join":
        assert len(comp["plan"]["tables"]) == 2


def test_the_restatement_supersedes_the_original(stack: dict[str, Any]) -> None:
    with psycopg.connect(stack["owner_url"]) as c:
        rows = c.execute(
            """SELECT t.restated, t.is_current, t.superseded_by IS NOT NULL FROM extracted_table t
               JOIN source_file f ON f.id = t.source_file_id WHERE f.filename LIKE %s ORDER BY t.id""",
            (f"{stack['restated']}_statement_FY2023-FY2024%",),
        ).fetchall()
    assert rows == [(False, False, True), (True, True, False)]


def test_every_question_is_audited_with_its_sql(stack: dict[str, Any]) -> None:
    client = stack["client"]
    client.post(
        "/v1/ask", json={"question": _q(stack, "join")["question"]}, headers={**_h(READ), "X-Request-ID": "it-audit-1"}
    )
    page = client.get("/v1/audit", params={"limit": 200}, headers=_h(ADMIN)).json()
    mine = [a for a in page["items"] if a["request_id"] == "it-audit-1"]
    assert len(mine) == 1 and mine[0]["status"] == "answered" and "read_parquet" in mine[0]["sql"]
    assert mine[0]["principal"] == "reader"


def test_stream_ends_with_the_answer(stack: dict[str, Any]) -> None:
    r = stack["client"].post("/v1/ask", json={"question": _q(stack, "argmax")["question"]},
                             headers={**_h(READ), "Accept": "application/x-ndjson"})  # fmt: skip
    stages = [json.loads(line)["stage"] for line in r.text.splitlines()]
    assert stages[0] == "retrieving" and stages[-1] == "answer" and "computing" in stages


def test_an_unanswerable_question_says_why(stack: dict[str, Any]) -> None:
    r = stack["client"].post("/v1/ask", json={"question": "zzqx flurb wobble"}, headers=_h(READ))
    assert r.status_code == 200 and r.json()["status"] == "no_answer" and r.json()["reason"]


# ---------------------------------------------------------------- contract: auth, validation, pagination


def test_auth_is_enforced_on_every_path(stack: dict[str, Any]) -> None:
    client = stack["client"]
    for method, path in [("get", "/v1/tables"), ("post", "/v1/ask"), ("get", "/v1/audit"), ("get", "/v1/quarantine")]:
        r = getattr(client, method)(path)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated", path
        assert r.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/v1/tables", headers=_h("wrong")).status_code == 401
    for path in ["/v1/audit", "/v1/quarantine"]:
        assert client.get(path, headers=_h(READ)).json()["error"]["code"] == "forbidden"
    r = client.post("/v1/files", files={"file": ("x.csv", b"a,b\n1,2\n")}, headers=_h(READ))
    assert r.status_code == 403


def test_invalid_and_malformed_input_get_structured_errors(stack: dict[str, Any]) -> None:
    client = stack["client"]
    r = client.post("/v1/ask", json={"question": ""}, headers=_h(READ))
    assert r.status_code == 422 and r.json()["error"]["details"][0]["field"].endswith("question")
    r = client.post("/v1/ask", content=b"{not json", headers={**_h(READ), "Content-Type": "application/json"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_request"
    r = client.post("/v1/ask", json={"question": "revenue", "dataset": "DROP TABLE"}, headers=_h(READ))
    assert r.status_code == 422
    assert (
        client.get("/v1/tables", params={"cursor": "not-a-cursor"}, headers=_h(READ)).json()["error"]["code"]
        == "bad_cursor"
    )
    assert client.get("/v1/tables", params={"limit": 0}, headers=_h(READ)).status_code == 422
    assert client.get("/v1/tables/999999", headers=_h(READ)).status_code == 404
    assert client.get("/v1/tables/abc", headers=_h(READ)).status_code == 422


def test_cursor_pagination_is_stable_and_complete(stack: dict[str, Any]) -> None:
    client, seen, cursor = stack["client"], [], None
    while True:
        page = client.get("/v1/tables", params={"limit": 2, **({"cursor": cursor} if cursor else {})},
                          headers=_h(READ)).json()  # fmt: skip
        seen += [t["id"] for t in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == sorted(set(seen)) and len(seen) == 4  # 5 tables ingested, one superseded
    rows = client.get(f"/v1/tables/{seen[0]}/rows", params={"limit": 3}, headers=_h(READ)).json()
    nxt = client.get(f"/v1/tables/{seen[0]}/rows", params={"limit": 3, "cursor": rows["next_cursor"]},
                     headers=_h(READ)).json()  # fmt: skip
    assert rows["rows"][-1]["_row"] < nxt["rows"][0]["_row"]


def test_upload_is_safe_to_retry(stack: dict[str, Any]) -> None:
    client = stack["client"]
    body = b"city,population\nAlphaville,1200\nBetatown,800\n"
    first = client.post(
        "/v1/files", files={"file": ("cities.csv", body)}, data={"dataset": "uploads"}, headers=_h(ADMIN)
    )
    again = client.post(
        "/v1/files", files={"file": ("cities.csv", body)}, data={"dataset": "uploads"}, headers=_h(ADMIN)
    )
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["status"] == "duplicate" and again.json()["table_ids"] == first.json()["table_ids"]
    r = client.post("/v1/files", files={"file": ("tool.exe", b"MZ")}, headers=_h(ADMIN))
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsupported_type"


# ---------------------------------------------------------------- least privilege, data invariants, failure


def test_each_service_user_can_do_only_its_job(stack: dict[str, Any]) -> None:
    with psycopg.connect(stack["api_url"]) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("UPDATE extracted_table SET title = 'x'")
    with psycopg.connect(stack["ingest_url"]) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("SELECT count(*) FROM query_audit")
    with psycopg.connect(stack["ingest_url"]) as c, pytest.raises(psycopg.errors.InsufficientPrivilege):
        c.execute("DELETE FROM source_file")


def test_catalog_invariants_hold(stack: dict[str, Any]) -> None:
    with psycopg.connect(stack["owner_url"]) as c:
        one = lambda sql: c.execute(sql).fetchone()[0]  # noqa: E731
        assert (
            one(
                "SELECT count(*) FROM (SELECT 1 FROM extracted_table WHERE is_current GROUP BY dataset, table_key HAVING count(*) > 1) d"
            )
            == 0
        )
        assert (
            one(
                "SELECT count(*) FROM extracted_table t WHERE n_cols <> (SELECT count(*) FROM table_column c WHERE c.table_id = t.id)"
            )
            == 0
        )
        assert (
            one(
                "SELECT count(*) FROM extracted_table t WHERE NOT EXISTS (SELECT 1 FROM text_chunk c WHERE c.table_id = t.id)"
            )
            == 0
        )
        assert (
            one(
                "SELECT count(*) FROM table_column WHERE null_count > (SELECT n_rows FROM extracted_table t WHERE t.id = table_id)"
            )
            == 0
        )
        # Chunks tile each table's rows without gaps or overlaps.
        assert (
            one("""SELECT count(*) FROM (SELECT table_id, first_row, lag(last_row) OVER (PARTITION BY table_id ORDER BY first_row) AS prev
                      FROM text_chunk) s WHERE prev IS NOT NULL AND first_row <> prev + 1""")
            == 0
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE extracted_table SET n_rows = 0 WHERE id = (SELECT min(id) FROM extracted_table)")


def test_database_outage_is_a_503_with_retry_after_and_readyz_says_so(stack: dict[str, Any]) -> None:
    client = stack["client"]
    assert client.get("/readyz").json()["checks"]["postgres"] == "ok"
    healthy = api.database
    dead = db.Database(_url(stack["api_url"], port="1"), timeout=1.0)
    dead.open()
    api.database = dead
    try:
        r = client.get("/v1/tables", headers=_h(READ))
        assert r.status_code == 503 and r.headers["Retry-After"] == "5"
        assert r.json()["error"]["code"] == "database_unavailable"
        ready = client.get("/readyz")
        assert ready.status_code == 503 and ready.json()["checks"]["postgres"].startswith("error")
    finally:
        api.database = healthy
        dead.close()
    assert client.get("/v1/tables", headers=_h(READ)).status_code == 200
