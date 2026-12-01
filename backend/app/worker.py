"""The worker: takes checks off the queue and runs them. Its own container (D8):

    python -m app.worker

Loop: claim a job → run it in the background → claim the next, keeping at most
WORKER_CONCURRENCY jobs in flight. When there's nothing to do it waits
POLL_SECONDS and looks again (simple polling; Postgres LISTEN/NOTIFY could wake it
instantly, added only if measurements show the wait matters).

Stopping (docker sends SIGTERM on deploys): it stops claiming, lets running jobs
finish, then exits. If it's killed before they finish, their leases expire and
another worker run picks them up (app/jobs/queue.py).
"""

import asyncio
import importlib
import logging
import os
import signal
import time

from sqlalchemy.ext.asyncio import AsyncEngine

from app.jobs import queue
from app.jobs.processor import Tools, process
from app.signals.popularity import default_tranco

logger = logging.getLogger(__name__)

POLL_SECONDS = 0.5
ERROR_PAUSE_SECONDS = 5.0  # after a failed claim (e.g. the database restarting)


async def run_worker(engine: AsyncEngine, tools: Tools, stop: asyncio.Event, concurrency: int = 2) -> None:
    slots = asyncio.Semaphore(concurrency)

    async def run_job(job: queue.ClaimedJob) -> None:
        try:
            await process(engine, job, tools)
        except Exception:
            # process() turns job errors into retries/failures; this only catches the
            # database being unreachable while recording that. The lease will expire
            # and the job will be picked up again.
            logger.exception("couldn't record the outcome of check %s", job.id)
        finally:
            slots.release()

    async def pause(seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async with asyncio.TaskGroup() as running:  # on exit, waits for the jobs still running
        while not stop.is_set():
            await slots.acquire()
            try:
                job = await queue.claim(engine)
            except Exception:
                slots.release()
                logger.exception("couldn't claim a job; retrying in %ss", ERROR_PAUSE_SECONDS)
                await pause(ERROR_PAUSE_SECONDS)
                continue
            if job is None:
                slots.release()
                await pause(POLL_SECONDS)
                continue
            logger.info("check %s claimed (attempt %s)", job.id, job.attempts)
            running.create_task(run_job(job))
    logger.info("worker stopped")


def _real_tools() -> Tools:
    from app.dependencies import get_domain_resolver, get_extractor, open_signals

    return Tools(extractor=get_extractor(), resolver=get_domain_resolver(), open_signals=open_signals)


def _warm_up() -> None:
    """Load the slow parts once at start (the Anthropic SDK takes seconds to import,
    the popularity list is 100,000 rows), so the first job doesn't pay for them."""
    started = time.perf_counter()
    importlib.import_module("anthropic")
    default_tranco()
    logger.info("warm-up finished in %.1fs", time.perf_counter() - started)


async def main() -> None:
    from app.db.session import get_engine

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    concurrency = int(os.environ.get("WORKER_CONCURRENCY", "2"))
    logger.info("worker starting (concurrency %s)", concurrency)
    await asyncio.to_thread(_warm_up)
    engine = get_engine()
    try:
        await run_worker(engine, _real_tools(), stop, concurrency)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    from app import runtime

    runtime.configure()  # same logging and backend/.env loading as the API
    asyncio.run(main())
