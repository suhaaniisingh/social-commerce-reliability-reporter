"""The checks API (docs/DECISIONS.md, 2026-12-01, D5).

    POST /api/checks        {caption?, store_url?, video_url?}  →  202 Accepted, {id, status: "queued"}
    GET  /api/checks/{id}   →  the check's status and everything found so far

POST only validates, applies the rate limits and puts the check on the queue, so it
answers instantly whatever the check involves; the worker does the slow part. The
client then polls GET until `status` is `done` or `failed`.
"""

import os
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import CheckRow, ScoreSnapshotRow, SignalResultRow
from app.dependencies import get_db_engine, get_rate_limiter
from app.extraction.video_url import parse_video_url
from app.jobs import queue
from app.ratelimit import RateLimiter, client_ip
from app.schemas import CheckCreated, CheckRequest, CheckResponse, CheckStatus, Reason, TrustScore
from app.signals.base import SignalResult

router = APIRouter(prefix="/api", tags=["checks"])


@router.post(
    "/checks",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CheckCreated,
    responses={
        429: {"description": "This visitor is over a rate limit; see the Retry-After header."},
        503: {"description": "Today's site-wide caption budget is used up (store links still work)."},
    },
)
async def create_check(
    body: CheckRequest,
    request: Request,
    response: Response,
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    engine: Annotated[AsyncEngine, Depends(get_db_engine)],
) -> CheckCreated:
    # Rate limits first: before any queueing, paid LLM call or outbound request.
    ip = client_ip(
        request.headers.get("x-forwarded-for"),
        request.client.host if request.client else None,
        int(os.environ.get("TRUSTED_PROXY_HOPS", "0")),  # 1 on the server (Caddy sets one entry)
    )
    decision = limiter.check(ip, "caption" if body.caption is not None else "store")
    if not decision.allowed:
        raise HTTPException(decision.status, detail=decision.message, headers={"Retry-After": str(decision.retry_after)})

    video = parse_video_url(str(body.video_url)).model_dump(mode="json") if body.video_url is not None else None
    check_id = await queue.enqueue(engine, caption=body.caption, store_url=body.store_url, video=video)
    response.headers["Location"] = f"/api/checks/{check_id}"  # where to poll: the standard companion of 202
    return CheckCreated(id=check_id, status=CheckStatus.QUEUED)


@router.get("/checks/{check_id}", response_model=CheckResponse, responses={404: {"description": "No such check."}})
async def get_check(check_id: uuid.UUID, engine: Annotated[AsyncEngine, Depends(get_db_engine)]) -> CheckResponse:
    async with engine.connect() as conn:
        check = (await conn.execute(select(CheckRow.__table__).where(CheckRow.id == check_id))).one_or_none()
        if check is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No check with that ID.")
        results = (
            await conn.execute(
                select(SignalResultRow.__table__).where(SignalResultRow.check_id == check_id).order_by(SignalResultRow.position)
            )
        ).all()
        snapshot = (
            await conn.execute(select(ScoreSnapshotRow.__table__).where(ScoreSnapshotRow.check_id == check_id))
        ).one_or_none()

    trust = None
    if snapshot is not None:
        trust = TrustScore(
            score=snapshot.score,
            label=snapshot.label,
            confidence=snapshot.confidence,
            reasons=[Reason.model_validate(r) for r in snapshot.reasons],
            notes=snapshot.notes,
        )
    return CheckResponse(
        id=check.id,
        status=check.status,
        created_at=check.created_at,
        finished_at=check.finished_at,
        video=check.video,
        extraction=check.extraction,
        signals=[SignalResult.model_validate(r, from_attributes=True) for r in results],
        trust=trust,
        error=check.error,
    )
