"""Shared test setup.

No test reaches a live LLM, real DNS or a real website: the extractor, DNS resolver
and trust signals are fakes everywhere (tests that need specific answers change the
fakes' settings). Database tests use a real Postgres; see the end of this file.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from urllib.parse import quote

import asyncpg
import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import NullPool, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import Base
from app.db.session import make_engine
from app.dependencies import get_db_engine, get_rate_limiter
from app.extraction.fake import FakeExtractor, FakeResolver
from app.main import app
from app.ratelimit import RateLimiter


@pytest.fixture
def anyio_backend() -> str:
    """Run `@pytest.mark.anyio` tests on asyncio only (the default also tries trio)."""
    return "asyncio"


@pytest.fixture
def fake_extractor() -> FakeExtractor:
    return FakeExtractor()


@pytest.fixture
def fake_resolver() -> FakeResolver:
    return FakeResolver()


@pytest.fixture
def fake_signals() -> list:
    """Signals used by the `client` fixture. Empty by default; tests append FakeSignals."""
    return []


@pytest.fixture
def rate_limiter() -> RateLimiter:
    """A fresh limiter per test, so scans in one test never count against another."""
    return RateLimiter()


def unreachable_engine() -> AsyncEngine:
    """An engine pointing nowhere: for API tests that must never reach a database
    (input validation). If one ever tries, it fails loudly with "connection refused"."""
    return make_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/nothing", poolclass=NullPool)


@pytest.fixture
def client(rate_limiter: RateLimiter) -> Iterator[TestClient]:
    """The API without a database: enough for anything rejected before queueing."""
    app.dependency_overrides[get_db_engine] = unreachable_engine
    app.dependency_overrides[get_rate_limiter] = lambda: rate_limiter
    yield TestClient(app)
    app.dependency_overrides.clear()


# --- Database tests -------------------------------------------------------------------
# They run against a real Postgres (docs/DECISIONS.md, 2026-11-26): a mock can't reproduce
# locking, constraints or SKIP LOCKED. They use their own database, `reporter_test`, so
# running tests never touches your local data.
#   CI:     TEST_DATABASE_URL points at the workflow's Postgres service; tests always run.
#   Local:  `docker compose up -d postgres`, then the tests find it on 127.0.0.1:5433
#           (compose.override.yaml) using the password in the repo's root .env.
#           If it isn't running, database tests are skipped with a message; others still run.

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = Path(__file__).resolve().parents[1]


def _local_test_database_url() -> str | None:
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return None
    for line in env_file.read_text().splitlines():
        if line.startswith("POSTGRES_PASSWORD="):
            password = quote(line.split("=", 1)[1].strip(), safe="")
            return f"postgresql+asyncpg://reporter:{password}@127.0.0.1:5433/reporter_test"
    return None


def _ensure_database_exists(url: str) -> None:
    """CREATE DATABASE reporter_test if needed (connecting to the server's default database)."""
    parts = make_url(url)

    async def create() -> None:
        conn = await asyncpg.connect(
            user=parts.username, password=parts.password, host=parts.host, port=parts.port, database="postgres",
            timeout=3,
        )
        try:
            exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", parts.database)
            if not exists:
                await conn.execute(f'CREATE DATABASE "{parts.database}"')
        finally:
            await conn.close()

    asyncio.run(create())


@pytest.fixture(scope="session")
def database_url() -> str:
    """A migrated test database, set up once per test run."""
    url = os.environ.get("TEST_DATABASE_URL") or _local_test_database_url()
    try:
        if url is None:
            raise OSError("no TEST_DATABASE_URL and no root .env")
        _ensure_database_exists(url)
    except (OSError, asyncpg.PostgresError) as error:
        if os.environ.get("CI"):
            raise  # in CI the database must be there
        pytest.skip(f"Postgres isn't reachable ({error}). Start it with `docker compose up -d postgres`.")
    config = Config(str(BACKEND / "alembic.ini"))
    config.attributes["database_url"] = url
    config.attributes["configure_logging"] = False
    command.upgrade(config, "head")
    return url


@pytest.fixture
async def db(database_url: str) -> AsyncIterator[AsyncEngine]:
    """An engine on the test database, emptied before each test.

    NullPool: no connection is kept between uses, so nothing leaks from one test's
    event loop into the next.
    """
    engine = make_engine(database_url, poolclass=NullPool)
    async with engine.begin() as conn:
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    yield engine
    await engine.dispose()


@pytest.fixture
async def api(db: AsyncEngine, rate_limiter: RateLimiter) -> AsyncIterator[httpx.AsyncClient]:
    """The API wired to the test database, called in-process (no server, no network)."""
    app.dependency_overrides[get_db_engine] = lambda: db
    app.dependency_overrides[get_rate_limiter] = lambda: rate_limiter
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
