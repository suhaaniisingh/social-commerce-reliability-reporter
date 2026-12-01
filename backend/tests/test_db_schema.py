"""The database schema: migrations, the models, and the rules the tables enforce.

Runs against a real Postgres (see the `db` fixture in conftest.py).
"""

import uuid

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import Base, CheckRow, SignalResultRow, StoreRow
from tests.conftest import BACKEND

pytestmark = pytest.mark.anyio


async def test_the_migrations_match_the_models(db: AsyncEngine) -> None:
    """If someone changes app/db/models.py without writing a migration, this fails."""
    async with db.connect() as conn:
        diff = await conn.run_sync(lambda sync_conn: compare_metadata(MigrationContext.configure(sync_conn), Base.metadata))

    assert diff == []


def test_the_migrations_can_be_undone_and_redone(database_url: str) -> None:
    config = Config(str(BACKEND / "alembic.ini"))
    config.attributes["database_url"] = database_url
    config.attributes["configure_logging"] = False

    command.downgrade(config, "base")
    command.upgrade(config, "head")  # leaves the test database as it was


async def test_check_ids_are_uuidv7(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        first = (await conn.execute(insert(CheckRow).values(store_url="https://a.com").returning(CheckRow.id))).scalar_one()
        second = (await conn.execute(insert(CheckRow).values(store_url="https://b.com").returning(CheckRow.id))).scalar_one()

    assert isinstance(first, uuid.UUID) and first.version == 7
    assert second > first  # time-ordered


async def test_a_new_check_starts_queued_with_no_attempts(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(insert(CheckRow).values(store_url="https://a.com"))
        row = (await conn.execute(select(CheckRow.status, CheckRow.attempts))).one()

    assert row == ("queued", 0)


async def test_unknown_statuses_are_rejected(db: AsyncEngine) -> None:
    with pytest.raises(IntegrityError, match="ck_checks_status"):
        async with db.begin() as conn:
            await conn.execute(insert(CheckRow).values(store_url="https://a.com", status="paused"))


async def test_store_domains_are_unique(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        await conn.execute(insert(StoreRow).values(domain="kotn.com"))

    with pytest.raises(IntegrityError, match="uq_stores_domain"):
        async with db.begin() as conn:
            await conn.execute(insert(StoreRow).values(domain="kotn.com"))


async def test_one_result_per_signal_per_check(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        check_id = (await conn.execute(insert(CheckRow).values(store_url="https://a.com").returning(CheckRow.id))).scalar_one()
    result = {"check_id": check_id, "name": "domain_age", "label": "Domain age", "status": "ok", "value": {"age_days": 9},
              "explanation": "", "source": None, "duration_ms": 5, "position": 0}

    async with db.begin() as conn:
        await conn.execute(insert(SignalResultRow).values(**result))
    with pytest.raises(IntegrityError, match="uq_signal_results_check_id_name"):
        async with db.begin() as conn:
            await conn.execute(insert(SignalResultRow).values(**result))


async def test_deleting_a_check_deletes_its_results(db: AsyncEngine) -> None:
    async with db.begin() as conn:
        check_id = (await conn.execute(insert(CheckRow).values(store_url="https://a.com").returning(CheckRow.id))).scalar_one()
        await conn.execute(insert(SignalResultRow).values(
            check_id=check_id, name="x", label="X", status="ok", value=None, explanation="", source=None,
            duration_ms=1, position=0,
        ))
        await conn.execute(text("DELETE FROM checks"))
        remaining = (await conn.execute(text("SELECT count(*) FROM signal_results"))).scalar_one()

    assert remaining == 0
