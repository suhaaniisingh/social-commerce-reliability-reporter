"""A small job queue on Postgres: the `checks` table *is* the queue (DECISIONS 2026-12-01, D3).

Written by hand on purpose, to learn the mechanics; in production a library such as
procrastinate (Python) or Solid Queue (Rails) does this. The three questions any
queue has to answer, and how this one answers them:

1. **Two workers must never take the same job.** `claim()` picks a job with
   `SELECT ... FOR UPDATE SKIP LOCKED`: the first worker locks the row, and any other
   worker looking at the same moment *skips* it instead of waiting, and takes the next.
2. **A worker can crash halfway.** Claiming sets a *lease* (`lease_expires_at`). A job
   still `running` after its lease has expired is treated as abandoned and claimed
   again. A job can't outlive its lease while its worker is alive: the processor
   stops any job at `JOB_TIMEOUT_SECONDS`, which is shorter than the lease.
3. **So a job can run twice** (a worker that crashed after saving some results).
   Every write is idempotent: signal results are upserts, the score snapshot is
   written once, and finishing is a plain status update. Running twice gives the
   same final state.

Failures that might be temporary (the LLM provider timing out) are retried with a
growing wait (`available_at`); after `MAX_ATTEMPTS` the job fails with a reason the
person can read.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import CheckRow, CheckStatus, ScoreSnapshotRow, SignalResultRow, StoreRow
from app.schemas import Extraction, TrustReport
from app.scoring import SCORER_VERSION
from app.signals.base import SignalResult

LEASE_SECONDS = 120
JOB_TIMEOUT_SECONDS = 100  # must stay below LEASE_SECONDS (see point 2 above)
MAX_ATTEMPTS = 3
RETRY_BASE_SECONDS = 5  # waits 5 s after the first failure, 10 s after the second


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    attempts: int  # including this one
    caption: str | None
    store_url: str | None
    extraction: dict[str, Any] | None  # set if an earlier attempt already got this far


async def enqueue(engine: AsyncEngine, *, caption: str | None, store_url: str | None, video: dict | None) -> uuid.UUID:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(CheckRow).values(caption=caption, store_url=store_url, video=video).returning(CheckRow.id)
        )
        return result.scalar_one()


async def claim(engine: AsyncEngine) -> ClaimedJob | None:
    """Take the oldest job that's ready, or None if there's nothing to do.

    One statement, so taking the job and marking it ours happen atomically:

        UPDATE checks SET status='running', attempts=attempts+1, lease_expires_at=now()+120s
        WHERE id = (SELECT id FROM checks
                    WHERE (status='queued' AND available_at <= now())
                       OR (status='running' AND lease_expires_at < now())   -- abandoned
                    ORDER BY created_at LIMIT 1
                    FOR UPDATE SKIP LOCKED)
        RETURNING ...
    """
    now = func.now()
    next_job = (
        select(CheckRow.id)
        .where(
            or_(
                and_(CheckRow.status == CheckStatus.QUEUED, CheckRow.available_at <= now),
                and_(CheckRow.status == CheckStatus.RUNNING, CheckRow.lease_expires_at < now),
            )
        )
        .order_by(CheckRow.created_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    statement = (
        update(CheckRow)
        .where(CheckRow.id == next_job)
        .values(
            status=CheckStatus.RUNNING,
            attempts=CheckRow.attempts + 1,
            lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
            started_at=func.coalesce(CheckRow.started_at, now),
        )
        .returning(CheckRow.id, CheckRow.attempts, CheckRow.caption, CheckRow.store_url, CheckRow.extraction)
    )
    async with engine.begin() as conn:
        row = (await conn.execute(statement)).one_or_none()
    return None if row is None else ClaimedJob(*row)


async def save_extraction(engine: AsyncEngine, job_id: uuid.UUID, extraction: Extraction, store_domain: str | None) -> int | None:
    """Record what the caption/link pointed to, and erase the caption (we don't keep it).
    Returns the store's id (creating the store on first sight), or None if there's no store."""
    async with engine.begin() as conn:
        store_id = None
        if store_domain is not None:
            # Insert-or-ignore, then read: safe when two jobs meet the same new store at once.
            await conn.execute(pg_insert(StoreRow).values(domain=store_domain).on_conflict_do_nothing())
            store_id = (await conn.execute(select(StoreRow.id).where(StoreRow.domain == store_domain))).scalar_one()
        await conn.execute(
            update(CheckRow)
            .where(CheckRow.id == job_id)
            .values(extraction=extraction.model_dump(mode="json"), store_id=store_id, caption=None)
        )
    return store_id


async def save_signal_result(engine: AsyncEngine, job_id: uuid.UUID, position: int, result: SignalResult) -> None:
    values = result.model_dump(mode="json") | {"check_id": job_id, "position": position}
    statement = pg_insert(SignalResultRow).values(**values)
    statement = statement.on_conflict_do_update(
        constraint="uq_signal_results_check_id_name",
        set_={c: statement.excluded[c] for c in ("label", "status", "value", "explanation", "source", "duration_ms", "position")},
    )
    async with engine.begin() as conn:
        await conn.execute(statement)


async def complete(engine: AsyncEngine, job_id: uuid.UUID, store_id: int | None, trust: TrustReport | None) -> None:
    """Save the score (once) and mark the job done, in one transaction."""
    async with engine.begin() as conn:
        if trust is not None and store_id is not None:
            await conn.execute(
                pg_insert(ScoreSnapshotRow)
                .values(
                    check_id=job_id,
                    store_id=store_id,
                    score=trust.score,
                    label=trust.label,
                    confidence=trust.confidence.value,
                    reasons=[r.model_dump(mode="json") for r in trust.reasons],
                    notes=trust.notes,
                    scorer_version=SCORER_VERSION,
                )
                .on_conflict_do_nothing()  # a second run of the same job keeps the first snapshot
            )
        await conn.execute(
            update(CheckRow)
            .where(CheckRow.id == job_id)
            .values(status=CheckStatus.DONE, finished_at=func.now(), lease_expires_at=None, error=None, caption=None)
        )


async def fail(engine: AsyncEngine, job: ClaimedJob, message: str, *, retryable: bool) -> bool:
    """Give the job another go later if it might work then; otherwise mark it failed.
    Returns True if it will be retried."""
    retry = retryable and job.attempts < MAX_ATTEMPTS
    if retry:
        wait = timedelta(seconds=RETRY_BASE_SECONDS * 2 ** (job.attempts - 1))
        values = {"status": CheckStatus.QUEUED, "available_at": func.now() + wait, "lease_expires_at": None}
    else:
        values = {"status": CheckStatus.FAILED, "error": message, "finished_at": func.now(), "lease_expires_at": None,
                  "caption": None}
    async with engine.begin() as conn:
        await conn.execute(update(CheckRow).where(CheckRow.id == job.id).values(**values))
    return retry
