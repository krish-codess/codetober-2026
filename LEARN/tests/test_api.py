"""Every endpoint: success, validation failure, authorization failure, malformed input. Real database (connected as
the API's least-privilege user), real trained model."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from carprice import api
from carprice.config import Settings
from tests.conftest import ADMIN_TOKEN, READ_TOKEN

pytestmark = pytest.mark.integration

READ = {"Authorization": f"Bearer {READ_TOKEN}"}
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
NOBODY = uuid.UUID(int=0)
CAR = {"make": "toyota", "model": "camry xle", "year": 2016, "odometer": 70_000, "condition": "good", "state": "tx"}


@pytest.fixture(scope="module")
def client(pipeline: dict[str, Any], settings: Settings) -> Iterator[TestClient]:
    api.settings, api.SOURCE = settings, "synthetic"
    api.pool = ConnectionPool(
        settings.api_database_url,
        min_size=1,
        max_size=4,
        timeout=2,
        open=False,
        kwargs={"row_factory": dict_row, "connect_timeout": 2},
    )
    api._artifact.cache_clear()
    api._reference.cache_clear()
    with TestClient(api.app, raise_server_exceptions=False) as c:
        yield c


def key() -> dict[str, str]:
    return {"Idempotency-Key": f"test-{uuid.uuid4()}"}


def assert_error(response: Any, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["code"] == code and error["message"] and error["request_id"] == response.headers["x-request-id"]
    assert "Traceback" not in response.text
    return error


@pytest.fixture(scope="module")
def valuation(client: TestClient) -> dict[str, Any]:
    r = client.post("/v1/valuations", json=CAR, headers={**READ, **key()})
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------- authentication on every path

PATHS = [
    ("POST", "/v1/valuations"),
    ("GET", f"/v1/valuations/{NOBODY}"),
    ("GET", "/v1/comparables?make=toyota&model_base=camry&year=2016"),
    ("GET", "/v1/catalog"),
    ("GET", "/v1/model"),
    ("GET", "/v1/models"),
    ("GET", f"/v1/models/{NOBODY}/errors"),
    ("GET", f"/v1/models/{NOBODY}/importance"),
    ("GET", f"/v1/models/{NOBODY}/drift"),
    ("POST", f"/v1/models/{NOBODY}/retire"),
]


@pytest.mark.parametrize(("method", "path"), PATHS)
@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic abc"}])
def test_every_endpoint_needs_a_valid_token(
    client: TestClient, method: str, path: str, headers: dict[str, str]
) -> None:
    r = client.request(method, path, headers=headers, json=CAR if method == "POST" else None)
    assert_error(r, 401, "unauthorized")
    assert r.headers["www-authenticate"] == "Bearer"


def test_rollback_needs_the_admin_token(client: TestClient, valuation: dict[str, Any]) -> None:
    assert_error(client.post(f"/v1/models/{valuation['model_id']}/retire", headers=READ), 403, "forbidden")


# ---------------------------------------------------------------- valuation


def test_a_valuation_carries_value_range_drivers_and_verdict(valuation: dict[str, Any]) -> None:
    v = valuation
    assert v["applicability"]["verdict"] == "in_domain" and v["applicability"]["reasons"] == []
    e = v["estimate"]
    assert e["low"] < e["value"] < e["high"] and e["level"] == 0.8
    assert v["parsed"] == {"model_base": "camry", "trim": "xle", "spec_matched": True}
    assert v["drivers"] and {"feature", "value", "log_effect", "percent", "dollars"} <= set(v["drivers"][0])
    # the drivers sum (within rounding to $100) to the estimate: a human can check the arithmetic
    assert abs(v["base_value"] + sum(d["dollars"] for d in v["drivers"]) - e["value"]) <= 60
    assert abs(v["drivers"][0]["log_effect"]) >= abs(v["drivers"][-1]["log_effect"])
    assert set(v["baselines"]) == {"linear", "heuristic"} and v["stale"] is False
    assert v["market_as_of"].startswith("2021-05")


def test_a_valuation_is_stored_and_can_be_read_back_exactly(client: TestClient, valuation: dict[str, Any]) -> None:
    r = client.get(f"/v1/valuations/{valuation['id']}", headers=READ)
    assert r.status_code == 200 and r.json() == valuation
    assert_error(client.get(f"/v1/valuations/{NOBODY}", headers=READ), 404, "valuation_not_found")
    assert_error(client.get("/v1/valuations/not-a-uuid", headers=READ), 422, "invalid_request")


def test_retrying_a_valuation_returns_the_first_answer_and_reusing_a_key_is_refused(client: TestClient) -> None:
    k = key()
    first = client.post("/v1/valuations", json=CAR, headers={**READ, **k})
    again = client.post("/v1/valuations", json=CAR, headers={**READ, **k})
    assert (first.status_code, again.status_code) == (201, 200) and again.json() == first.json()
    assert_error(
        client.post("/v1/valuations", json={**CAR, "year": 2017}, headers={**READ, **k}), 409, "idempotency_conflict"
    )
    assert_error(client.post("/v1/valuations", json=CAR, headers=READ), 422, "invalid_request")  # no key
    assert_error(
        client.post("/v1/valuations", json=CAR, headers={**READ, "Idempotency-Key": "short"}), 422, "invalid_request"
    )


def test_a_car_without_a_state_is_valued_as_in_the_middle_state(client: TestClient) -> None:
    """Every training listing has a state; left missing, the model took an arbitrary branch (+85% on the real data)."""
    no_state = {k: v for k, v in CAR.items() if k != "state"}
    v = client.post("/v1/valuations", json=no_state, headers={**READ, **key()}).json()
    state = next(d for d in v["drivers"] if d["feature"] == "state")
    assumed = state["value"].split("valued as ")[1].split(",")[0].lower()
    assert state["value"].startswith("not given; valued as ")
    same = client.post("/v1/valuations", json={**no_state, "state": assumed}, headers={**READ, **key()}).json()
    assert v["estimate"]["value"] == same["estimate"]["value"]
    assert abs(v["base_value"] + sum(d["dollars"] for d in v["drivers"]) - v["estimate"]["value"]) <= 60


def test_a_car_unlike_the_training_data_is_refused_with_reasons(client: TestClient) -> None:
    r = client.post(
        "/v1/valuations",
        json={"make": "lamborghini", "model": "aventador", "year": 2019, "odometer": 4000},
        headers={**READ, **key()},
    )
    assert r.status_code == 201
    v = r.json()
    assert v["applicability"]["verdict"] == "refused" and v["estimate"] is None and v["drivers"] == []
    assert any(reason["effect"] == "refuse" for reason in v["applicability"]["reasons"])


def test_an_unusual_but_known_car_gets_a_wider_range(client: TestClient, valuation: dict[str, Any]) -> None:
    r = client.post(
        "/v1/valuations",
        json={**CAR, "odometer": 420_000, "condition": "salvage", "title_status": "parts only"},
        headers={**READ, **key()},
    )
    v = r.json()
    assert v["applicability"]["verdict"] in ("widened", "refused")
    if v["estimate"]:
        e, base = v["estimate"], valuation["estimate"]
        assert (e["high"] - e["low"]) / e["value"] > (base["high"] - base["low"]) / base["value"]


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({**CAR, "make": "yugo"}, "make"),
        ({**CAR, "year": 1975}, "year"),
        ({**CAR, "odometer": -1}, "odometer"),
        ({**CAR, "condition": "mint"}, "condition"),
        ({**CAR, "model": "camry; DROP TABLE listing"}, "model"),
        ({**CAR, "state": "Texas"}, "state"),
        ({**CAR, "colour": "red"}, "colour"),
        ({"make": "toyota", "year": 2016}, "model"),
    ],
)
def test_invalid_cars_get_field_level_errors(client: TestClient, body: dict[str, Any], field: str) -> None:
    error = assert_error(client.post("/v1/valuations", json=body, headers={**READ, **key()}), 422, "invalid_request")
    assert field in {d["field"] for d in error["details"]}


def test_malformed_bodies_are_rejected_cleanly(client: TestClient) -> None:
    r = client.post(
        "/v1/valuations", content=b"{not json", headers={**READ, **key(), "content-type": "application/json"}
    )
    assert_error(r, 422, "invalid_request")
    assert_error(client.post("/v1/valuations", json=["a", "list"], headers={**READ, **key()}), 422, "invalid_request")


# ---------------------------------------------------------------- comparables and catalog


def test_comparables_are_real_listings_closest_first_with_a_stable_cursor(
    client: TestClient, valuation: dict[str, Any]
) -> None:
    q = {
        "make": "toyota",
        "model_base": valuation["parsed"]["model_base"],
        "year": 2016,
        "odometer": 70_000,
        "limit": 5,
    }
    first = client.get("/v1/comparables", params=q, headers=READ).json()
    assert len(first["items"]) == 5 and first["next_cursor"]
    distances = [c["distance"] for c in first["items"]]
    assert distances == sorted(distances) and all(2013 <= c["year"] <= 2019 for c in first["items"])
    second = client.get("/v1/comparables", params={**q, "cursor": first["next_cursor"]}, headers=READ).json()
    assert not {c["listing_id"] for c in first["items"]} & {c["listing_id"] for c in second["items"]}
    assert second["items"][0]["distance"] >= distances[-1]
    everything = client.get("/v1/comparables", params={**q, "limit": 10}, headers=READ).json()["items"]
    assert [c["listing_id"] for c in everything] == [c["listing_id"] for c in first["items"] + second["items"]]


def test_comparables_validation_and_empty_and_forged_cursor(client: TestClient) -> None:
    assert client.get(
        "/v1/comparables", params={"make": "toyota", "model_base": "nope", "year": 2016}, headers=READ
    ).json() == {"items": [], "next_cursor": None}
    assert_error(
        client.get(
            "/v1/comparables",
            params={"make": "toyota", "model_base": "camry", "year": 2016, "cursor": "bm9wZQ=="},
            headers=READ,
        ),
        400,
        "invalid_cursor",
    )
    assert_error(
        client.get("/v1/comparables", params={"make": "toyota", "model_base": "camry", "year": 1800}, headers=READ),
        422,
        "invalid_request",
    )
    assert_error(
        client.get("/v1/comparables", params={"make": "toyota", "year": 2016}, headers=READ), 422, "invalid_request"
    )
    assert_error(
        client.get(
            "/v1/comparables",
            params={"make": "toyota", "model_base": "camry", "year": 2016, "limit": 500},
            headers=READ,
        ),
        422,
        "invalid_request",
    )


def test_the_catalog_lists_known_makes_and_models_and_is_cacheable(client: TestClient) -> None:
    r = client.get("/v1/catalog", headers=READ)
    makes = {m["make"]: m for m in r.json()["makes"]}
    assert "toyota" in makes and any(m["model"] == "camry" for m in makes["toyota"]["models"])
    assert "max-age" in r.headers["cache-control"] and r.headers["etag"]


# ---------------------------------------------------------------- the model's report card


def test_the_model_card_reports_every_learner_and_the_audit(client: TestClient) -> None:
    m = client.get("/v1/model", headers=READ).json()
    assert set(m["metrics"]["test"]) == {"heuristic", "linear", "xgboost"}
    assert "experiments" not in m["metrics"]
    assert m["audit"]["problems"] == [] and m["gate"]["passed"]
    assert {"in_domain"} <= set(m["applicability"]["by_verdict"])


def test_errors_by_band_importance_and_drift(client: TestClient, valuation: dict[str, Any]) -> None:
    model_id = valuation["model_id"]
    rows = client.get(f"/v1/models/{model_id}/errors", headers=READ).json()
    assert {r["dimension"] for r in rows} == {"overall", "price_band", "age_band"}
    assert all(r["mae_ci_low"] <= r["mae"] <= r["mae_ci_high"] for r in rows)
    imp = client.get(f"/v1/models/{model_id}/importance", headers=READ).json()
    assert imp["folds"] and imp["stability"]["folds"] == len(imp["folds"])
    assert client.get(f"/v1/models/{model_id}/drift", headers=READ).json()["items"] is not None
    for path in ("errors", "importance", "drift"):
        assert_error(client.get(f"/v1/models/{NOBODY}/{path}", headers=READ), 404, "model_not_found")
    assert_error(client.get(f"/v1/models/{model_id}/drift?cursor=%%%", headers=READ), 400, "invalid_cursor")


def test_model_versions_are_paginated_newest_first(client: TestClient) -> None:
    first = client.get("/v1/models", params={"limit": 1}, headers=READ).json()
    assert len(first["items"]) == 1
    if first["next_cursor"]:
        second = client.get("/v1/models", params={"limit": 1, "cursor": first["next_cursor"]}, headers=READ).json()
        assert second["items"][0]["started_at"] <= first["items"][0]["started_at"]
        assert second["items"][0]["id"] != first["items"][0]["id"]


# ---------------------------------------------------------------- operations


def test_health_checks_exercise_the_database_and_the_model(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok", "checks": {}}
    ready = client.get("/readyz").json()
    assert (
        ready["status"] == "ok"
        and ready["checks"]["database"].startswith("ok (schema 0005)")
        and ready["checks"]["model"].startswith("ok")
    )
    metrics = client.get("/metrics").text
    assert "carprice_http_requests_total" in metrics and "carprice_valuation_seconds" in metrics


def test_request_ids_are_echoed_or_generated(client: TestClient) -> None:
    assert client.get("/healthz", headers={"X-Request-ID": "trace-1234567"}).headers["x-request-id"] == "trace-1234567"
    assert len(client.get("/healthz", headers={"X-Request-ID": "bad id!"}).headers["x-request-id"]) == 32


def test_a_database_outage_is_a_503_with_retry_after(client: TestClient, settings: Settings) -> None:
    healthy = api.pool
    api.pool = ConnectionPool(
        "postgresql://nobody@127.0.0.1:9/none",
        min_size=0,
        max_size=1,
        timeout=1,
        open=True,
        kwargs={"connect_timeout": 1},
    )
    try:
        r = client.get("/v1/model", headers=READ)
        assert_error(r, 503, "database_unavailable")
        assert r.headers["retry-after"] == "5"
        ready = client.get("/readyz")
        assert ready.status_code == 503 and ready.json()["checks"]["database"].startswith("failed")
    finally:
        api.pool.close()
        api.pool = healthy


def test_a_missing_model_file_is_a_503_not_a_crash(
    client: TestClient, settings: Settings, valuation: dict[str, Any]
) -> None:
    api._artifact.cache_clear()
    real = api.settings
    api.settings = Settings(**{**real.__dict__, "data_dir": real.data_dir / "nowhere"})
    try:
        assert_error(
            client.post("/v1/valuations", json={**CAR, "year": 2014}, headers={**READ, **key()}),
            503,
            "model_unavailable",
        )
        assert client.get("/readyz").json()["checks"]["model"] == "failed: artifact cannot be loaded"
    finally:
        api.settings = real
        api._artifact.cache_clear()


def test_rollback_serves_the_previous_model_and_is_idempotent(
    client: TestClient, pipeline: dict[str, Any], settings: Settings
) -> None:
    from carprice import train

    newer = train.train(settings, "synthetic", seed=11, quick=True)
    assert newer["status"] == "complete"
    assert client.get("/v1/model", headers=READ).json()["id"] == newer["model"]
    r = client.post(f"/v1/models/{newer['model']}/retire", headers=ADMIN)
    assert r.status_code == 200 and r.json()["status"] == "retired"
    assert client.post(f"/v1/models/{newer['model']}/retire", headers=ADMIN).json()["status"] == "retired"
    assert client.get("/v1/model", headers=READ).json()["id"] != newer["model"]
    assert_error(client.post(f"/v1/models/{NOBODY}/retire", headers=ADMIN), 404, "model_not_found")
