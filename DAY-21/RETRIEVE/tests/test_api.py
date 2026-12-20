from fastapi.testclient import TestClient

from tant.api import app


def test_healthz_is_up_and_carries_request_id() -> None:
    with TestClient(app) as client:
        r = client.get("/healthz", headers={"X-Request-ID": "abc"})
    assert r.status_code == 200
    assert r.headers["X-Request-ID"] == "abc"


def test_committed_openapi_matches_the_code() -> None:
    """docs/openapi.json is the API reference; regenerate it (see README) when the contract changes."""
    import json
    from pathlib import Path

    committed = json.loads((Path(__file__).resolve().parent.parent / "docs" / "openapi.json").read_text("utf-8"))
    assert committed == json.loads(json.dumps(app.openapi()))
