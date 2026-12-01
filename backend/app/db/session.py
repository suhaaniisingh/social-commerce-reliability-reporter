"""Connecting to Postgres.

DATABASE_URL looks like `postgresql+asyncpg://user:password@host:5432/dbname`
(`+asyncpg` picks the async driver). docker-compose builds it from the root .env.
"""

import os
from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine


class DatabaseNotConfigured(RuntimeError):
    pass


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise DatabaseNotConfigured("DATABASE_URL isn't set (docker-compose sets it; see README).")
    return url


def make_engine(url: str, **kwargs) -> AsyncEngine:
    # pool_pre_ping: test a pooled connection before using it, so a database restart
    # costs one quick reconnect instead of an error for the next request.
    return create_async_engine(url, pool_pre_ping=True, **kwargs)


@lru_cache
def get_engine() -> AsyncEngine:
    # A small pool: one app container on a 1 GB server, and Postgres's default limit is 100.
    return make_engine(database_url(), pool_size=5, max_overflow=5)


def sessionmaker_for(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit (no surprise reloads).
    return async_sessionmaker(engine, expire_on_commit=False)
