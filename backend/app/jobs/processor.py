"""What a worker does with one claimed job.

    claimed job ─► find the store (caption → LLM, or the pasted link) ─► save it
                ─► run the trust signals, saving each result as it lands
                ─► save the score and mark the job done

Anything that goes wrong is turned into either a retry (it might work later) or a
failure with a message the person can read. Nothing here ever crashes the worker.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from app.checks.pipeline import check_store, find_store
from app.extraction.base import ExtractionError, Extractor, ExtractorNotConfigured
from app.extraction.domain_check import DomainResolver
from app.extraction.store_url import store_domain
from app.jobs import queue
from app.jobs.queue import ClaimedJob
from app.schemas import Extraction
from app.signals.base import Signal, SignalResult

logger = logging.getLogger(__name__)

NOT_CONFIGURED = "Caption checks aren't available right now. You can still check a store by pasting its link."
GAVE_UP = "Something went wrong while checking this store. Please try again."


@dataclass(frozen=True)
class Tools:
    """Everything a job needs from the outside world (fakes in tests)."""

    extractor: Extractor
    resolver: DomainResolver
    open_signals: Callable[[], AbstractAsyncContextManager[list[Signal]]]


async def _run(engine: AsyncEngine, job: ClaimedJob, tools: Tools) -> None:
    # An earlier attempt may already have read the caption: don't pay the LLM twice.
    if job.extraction is not None:
        extraction = Extraction.model_validate(job.extraction)
    else:
        extraction = await find_store(job.caption, job.store_url, tools.extractor, tools.resolver)
    domain = store_domain(extraction.store_url) if extraction.store_url else None
    store_id = await queue.save_extraction(engine, job.id, extraction, domain)

    async def save(position: int, result: SignalResult) -> None:
        await queue.save_signal_result(engine, job.id, position, result)

    async with tools.open_signals() as signals:
        trust = await check_store(extraction, signals, on_result=save)
    await queue.complete(engine, job.id, store_id, trust)


async def process(engine: AsyncEngine, job: ClaimedJob, tools: Tools) -> None:
    if job.attempts > queue.MAX_ATTEMPTS:
        # Claimed again after its lease ran out too many times (its workers kept dying).
        await queue.fail(engine, job, GAVE_UP, retryable=False)
        logger.error("check %s abandoned %s times; giving up", job.id, job.attempts - 1)
        return
    try:
        async with asyncio.timeout(queue.JOB_TIMEOUT_SECONDS):
            await _run(engine, job, tools)
        logger.info("check %s done (attempt %s)", job.id, job.attempts)
    except ExtractorNotConfigured:
        await queue.fail(engine, job, NOT_CONFIGURED, retryable=False)
    except ExtractionError as error:
        # The LLM provider failed: often temporary, so try again shortly.
        retrying = await queue.fail(engine, job, str(error), retryable=True)
        logger.warning("check %s: extraction failed (%s); %s", job.id, error, "will retry" if retrying else "giving up")
    except Exception:
        # Anything else (a database hiccup, a bug): log it in full, retry, then give up.
        logger.exception("check %s failed on attempt %s", job.id, job.attempts)
        await queue.fail(engine, job, GAVE_UP, retryable=True)


