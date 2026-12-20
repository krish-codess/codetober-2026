"""HTTP API. Skeleton: liveness only; the recommendation routes arrive with the services."""

from __future__ import annotations

from fastapi import FastAPI

app = FastAPI(title="reco", version="0.1.0")


@app.get("/healthz", tags=["ops"])
def healthz() -> dict[str, str]:
    """Liveness: the process is up. Readiness, which exercises dependencies, is /readyz."""
    return {"status": "ok"}
