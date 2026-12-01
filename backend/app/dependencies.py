"""FastAPI dependencies: how routes get their collaborators.

Routes ask for an `Extractor` via `Depends(get_extractor)` instead of creating one.
Tests replace these with `app.dependency_overrides[...]`, so no test reaches the
real LLM or real DNS.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.session import get_engine
from app.extraction.base import Extractor
from app.extraction.claude import ClaudeExtractor
from app.extraction.domain_check import DnsResolver, DomainResolver
from app.ratelimit import RateLimiter
from app.signals.base import Signal
from app.signals.domain_age import DomainAgeSignal
from app.signals.fetcher import SafeFetcher
from app.signals.popularity import PopularitySignal, default_tranco
from app.signals.safe_browsing import SafeBrowsingSignal
from app.signals.store_pages import ShopifySignal, StorePageLoader, StorePagesSignal


@lru_cache
def get_extractor() -> Extractor:
    # One shared instance, so the HTTP connection pool inside the SDK client is reused.
    return ClaudeExtractor()


def get_domain_resolver() -> DomainResolver:
    return DnsResolver()


@asynccontextmanager
async def open_signals() -> AsyncIterator[list[Signal]]:
    """The five trust signals for one check. A fresh page fetcher per check keeps each
    check's robots.txt cache and page loads separate; it's closed afterwards.
    Used by the worker for every job, and by get_signals below."""
    fetcher = SafeFetcher()
    pages = StorePageLoader(fetcher)
    try:
        yield [
            DomainAgeSignal(),
            SafeBrowsingSignal(),
            StorePagesSignal(pages),
            ShopifySignal(pages),
            PopularitySignal(default_tranco()),
        ]
    finally:
        await fetcher.aclose()


async def get_signals() -> AsyncIterator[list[Signal]]:
    async with open_signals() as signals:
        yield signals


@lru_cache
def get_rate_limiter() -> RateLimiter:
    # One limiter for the whole process, so counts are shared by all requests.
    return RateLimiter()


def get_db_engine() -> AsyncEngine:
    # One engine (and connection pool) for the whole process, created on first use.
    return get_engine()
