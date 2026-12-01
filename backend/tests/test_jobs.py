"""The job queue, the processor and the worker loop, against a real Postgres.

These are the behaviours a queue is judged on: one job per worker, crashed workers'
jobs recovered, retries with backoff, and a job that runs twice ending up the same.
"""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import CheckRow, ScoreSnapshotRow, SignalResultRow, StoreRow
from app.extraction.base import ExtractionError, ExtractorNotConfigured, LLMExtraction
from app.extraction.fake import FakeExtractor, FakeResolver
from app.jobs import queue
from app.jobs.processor import GAVE_UP, NOT_CONFIGURED, Tools, process
from app.signals.fake import FakeSignal
from app.worker import run_worker

pytestmark = pytest.mark.anyio

GLOWLAB = LLMExtraction(
    product="vitamin C serum", brand="GlowLab", store_url="glowlab.co", store_url_source="in_caption",
    mentions_link_in_bio=False, discount_code="GLOW20", confidence="high", notes="",
)


def tools(extractor: FakeExtractor | None = None, signals: list | None = None) -> Tools:
    signals = signals if signals is not None else [FakeSignal("domain_age", value={"age_days": 4000}), FakeSignal("popularity", value={"rank": 900})]

    @asynccontextmanager
    async def open_signals():
        yield signals

    return Tools(extractor=extractor or FakeExtractor(GLOWLAB), resolver=FakeResolver(), open_signals=open_signals)


async def row(db: AsyncEngine, job_id: uuid.UUID) -> CheckRow:
    async with db.connect() as conn:
        return (await conn.execute(select(CheckRow.__table__).where(CheckRow.id == job_id))).one()


async def count(db: AsyncEngine, model) -> int:
    async with db.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(model))).scalar_one()


# --- claiming -------------------------------------------------------------------------


async def test_claim_takes_the_oldest_ready_job_and_leases_it(db: AsyncEngine) -> None:
    first = await queue.enqueue(db, caption=None, store_url="https://a.com", video=None)
    await queue.enqueue(db, caption=None, store_url="https://b.com", video=None)

    job = await queue.claim(db)

    assert job is not None and job.id == first and job.attempts == 1
    r = await row(db, first)
    assert r.status == "running" and r.lease_expires_at is not None and r.started_at is not None


async def test_claim_returns_none_when_there_is_nothing_to_do(db: AsyncEngine) -> None:
    assert await queue.claim(db) is None


async def test_a_locked_job_is_skipped_not_waited_for(db: AsyncEngine) -> None:
    """SKIP LOCKED: while another worker holds the only job's row, claim() returns
    immediately with nothing, instead of queueing up behind that lock."""
    await queue.enqueue(db, caption=None, store_url="https://a.com", video=None)

    async with db.connect() as other_worker:
        transaction = await other_worker.begin()
        await other_worker.execute(text("SELECT id FROM checks FOR UPDATE"))  # holds the lock

        job = await asyncio.wait_for(queue.claim(db), timeout=2)  # would time out if it waited

        await transaction.rollback()
    assert job is None


async def test_concurrent_workers_never_get_the_same_job(db: AsyncEngine) -> None:
    for i in range(10):
        await queue.enqueue(db, caption=None, store_url=f"https://s{i}.com", video=None)

    claimed = await asyncio.gather(*(queue.claim(db) for _ in range(15)))

    ids = [j.id for j in claimed if j is not None]
    assert len(ids) == 10 and len(set(ids)) == 10  # every job exactly once; 5 claims found nothing


async def test_an_abandoned_job_is_claimed_again_after_its_lease(db: AsyncEngine) -> None:
    job_id = await queue.enqueue(db, caption=None, store_url="https://a.com", video=None)
    await queue.claim(db)  # its worker "crashes" and never finishes
    assert await queue.claim(db) is None  # still leased

    async with db.begin() as conn:  # time passes: the lease runs out
        await conn.execute(update(CheckRow).values(lease_expires_at=func.now() - timedelta(seconds=1)))

    job = await queue.claim(db)
    assert job is not None and job.id == job_id and job.attempts == 2


async def test_a_job_waiting_to_retry_isnt_claimed_early(db: AsyncEngine) -> None:
    await queue.enqueue(db, caption=None, store_url="https://a.com", video=None)
    async with db.begin() as conn:
        await conn.execute(update(CheckRow).values(available_at=func.now() + timedelta(minutes=1)))

    assert await queue.claim(db) is None


# --- processing -----------------------------------------------------------------------


async def test_a_store_link_check_saves_everything_and_finishes(db: AsyncEngine) -> None:
    job_id = await queue.enqueue(db, caption=None, store_url="https://www.kotn.com", video=None)

    await process(db, await queue.claim(db), tools())

    r = await row(db, job_id)
    assert r.status == "done" and r.finished_at is not None and r.lease_expires_at is None
    assert r.extraction["store_url_source"] == "user_provided"
    async with db.connect() as conn:
        store = (await conn.execute(select(StoreRow.domain))).scalar_one()
        names = (await conn.execute(select(SignalResultRow.name).order_by(SignalResultRow.position))).scalars().all()
        snapshot = (await conn.execute(select(ScoreSnapshotRow.__table__))).one()
    assert store == "kotn.com"  # "www." removed: one store, however it's written
    assert names == ["domain_age", "popularity"]
    assert snapshot.check_id == job_id and snapshot.scorer_version and isinstance(snapshot.reasons, list)


async def test_the_caption_is_erased_once_read(db: AsyncEngine) -> None:
    extractor = FakeExtractor(GLOWLAB)
    job_id = await queue.enqueue(db, caption="obsessed w this serum glowlab.co code GLOW20", store_url=None, video=None)
    assert (await row(db, job_id)).caption is not None

    await process(db, await queue.claim(db), tools(extractor))

    r = await row(db, job_id)
    assert extractor.calls == ["obsessed w this serum glowlab.co code GLOW20"]
    assert r.caption is None and r.extraction["brand"] == "GlowLab"


async def test_no_store_found_finishes_without_a_score(db: AsyncEngine) -> None:
    nothing = GLOWLAB.model_copy(update={"store_url": None, "store_url_source": "none", "brand": None})
    job_id = await queue.enqueue(db, caption="loving this!!", store_url=None, video=None)

    await process(db, await queue.claim(db), tools(FakeExtractor(nothing)))

    assert (await row(db, job_id)).status == "done"
    assert await count(db, ScoreSnapshotRow) == 0 and await count(db, StoreRow) == 0


async def test_an_llm_failure_is_retried_with_backoff_then_fails(db: AsyncEngine) -> None:
    broken = FakeExtractor(error=ExtractionError("The extraction service timed out."))
    job_id = await queue.enqueue(db, caption="a caption", store_url=None, video=None)

    for attempt in range(1, queue.MAX_ATTEMPTS + 1):
        async with db.begin() as conn:  # skip the backoff wait
            await conn.execute(update(CheckRow).values(available_at=func.now()))
        job = await queue.claim(db)
        assert job.attempts == attempt
        await process(db, job, tools(broken))
        r = await row(db, job_id)
        if attempt < queue.MAX_ATTEMPTS:
            assert r.status == "queued" and r.available_at > r.created_at  # waits before the next go

    assert (r.status, r.error) == ("failed", "The extraction service timed out.")
    assert r.caption is None  # erased on failure too


async def test_a_missing_api_key_fails_at_once_without_retrying(db: AsyncEngine) -> None:
    job_id = await queue.enqueue(db, caption="a caption", store_url=None, video=None)

    await process(db, await queue.claim(db), tools(FakeExtractor(error=ExtractorNotConfigured("no key"))))

    r = await row(db, job_id)
    assert (r.status, r.error, r.attempts) == ("failed", NOT_CONFIGURED, 1)


async def test_a_job_abandoned_too_often_is_given_up(db: AsyncEngine) -> None:
    job_id = await queue.enqueue(db, caption=None, store_url="https://a.com", video=None)
    async with db.begin() as conn:
        await conn.execute(update(CheckRow).values(attempts=queue.MAX_ATTEMPTS))

    await process(db, await queue.claim(db), tools())  # this would be attempt 4

    assert ((await row(db, job_id)).status, (await row(db, job_id)).error) == ("failed", GAVE_UP)


async def test_running_a_job_twice_gives_the_same_result(db: AsyncEngine) -> None:
    """Idempotency: a worker that crashed after saving can't leave duplicates behind."""
    job_id = await queue.enqueue(db, caption=None, store_url="https://kotn.com", video=None)
    job = await queue.claim(db)

    await process(db, job, tools())
    await process(db, job, tools())

    assert (await row(db, job_id)).status == "done"
    assert await count(db, SignalResultRow) == 2 and await count(db, ScoreSnapshotRow) == 1 and await count(db, StoreRow) == 1


async def test_a_retry_doesnt_call_the_llm_again_if_the_caption_was_already_read(db: AsyncEngine) -> None:
    extractor = FakeExtractor(GLOWLAB)
    exploding = [FakeSignal("domain_age", value={"age_days": 1})]
    job_id = await queue.enqueue(db, caption="glowlab.co", store_url=None, video=None)

    async def failing_save(*args, **kwargs):
        raise RuntimeError("database hiccup")

    original = queue.save_signal_result
    queue.save_signal_result = failing_save
    try:
        await process(db, await queue.claim(db), tools(extractor, exploding))  # extraction saved, then a crash
    finally:
        queue.save_signal_result = original
    async with db.begin() as conn:
        await conn.execute(update(CheckRow).values(available_at=func.now()))
    await process(db, await queue.claim(db), tools(extractor, exploding))

    assert len(extractor.calls) == 1  # the second attempt reused the saved extraction
    assert (await row(db, job_id)).status == "done"


# --- the worker loop ------------------------------------------------------------------


async def test_the_worker_runs_queued_jobs_and_stops_cleanly(db: AsyncEngine) -> None:
    ids = [await queue.enqueue(db, caption=None, store_url=f"https://s{i}.com", video=None) for i in range(5)]
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db, tools(), stop, concurrency=2))

    async with asyncio.timeout(10):
        while True:
            statuses = {(await row(db, i)).status for i in ids}
            if statuses == {"done"}:
                break
            await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(worker, timeout=5)

    assert await count(db, ScoreSnapshotRow) == 5


async def test_the_worker_lets_running_jobs_finish_when_stopped(db: AsyncEngine) -> None:
    job_id = await queue.enqueue(db, caption=None, store_url="https://slow.com", video=None)
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(db, tools(signals=[FakeSignal("domain_age", value={"age_days": 100}, delay=0.5)]), stop))

    async with asyncio.timeout(5):
        while (await row(db, job_id)).status != "running":
            await asyncio.sleep(0.02)
    stop.set()  # like a deploy's SIGTERM, mid-job
    await asyncio.wait_for(worker, timeout=5)

    assert (await row(db, job_id)).status == "done"
