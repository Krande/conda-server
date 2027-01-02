from __future__ import annotations

import asyncio

from fastapi import APIRouter, Response
from sqlalchemy import text

from conda_server import __version__, db
from conda_server.logging import get_logger

router = APIRouter(tags=["health"])
log = get_logger(__name__)

READY_TIMEOUT_SECONDS = 2.0


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


async def _check_database() -> None:
    async with db.get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))


@router.get("/ready")
async def ready(response: Response) -> dict[str, str]:
    try:
        await asyncio.wait_for(_check_database(), timeout=READY_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("health.ready_failed", error=type(exc).__name__)
        response.status_code = 503
        return {"status": "not ready", "detail": "database unavailable"}
    return {"status": "ready"}
