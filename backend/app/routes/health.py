"""GET /api/health: is the API up, and can it reach the database?

Used by the deploy's smoke test and by Docker's health check on the `api` container,
so "deployed" means "actually answering", not just "process started".
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.dependencies import get_db_engine

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
async def health(response: Response, engine: Annotated[AsyncEngine, Depends(get_db_engine)]) -> dict[str, str]:
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable", "database": "unreachable"}
    return {"status": "ok", "database": "ok"}
