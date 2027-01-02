from __future__ import annotations

from fastapi import APIRouter, Response

from conda_server import __version__, db
from conda_server.logging import get_logger

router = APIRouter(tags=["health"])
log = get_logger(__name__)

READY_TIMEOUT_SECONDS = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@router.get("/ready")
async def ready(response: Response) -> dict[str, str]:
    try:
        await db.check_database_ready(READY_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("health.ready_failed", error=type(exc).__name__)
        response.status_code = 503
        return {"status": "not ready", "detail": "database unavailable"}
    return {"status": "ready"}
