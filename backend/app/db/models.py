"""The database tables (docs/DECISIONS.md, 2026-12-01, D1).

- `stores`: one row per store, identified by its domain ("kotn.com").
- `checks`: one row per check someone asked for. It is also the **job queue**: a
  worker claims rows whose status is `queued` (see app/jobs/queue.py).
- `signal_results`: one row per trust signal per check, written as each signal
  finishes, so the page can show partial results.
- `score_snapshots`: the score a finished check produced. A store's snapshots over
  time are its score history.

Entities (stores) are kept apart from events (checks, snapshots): a store's history
is just "its snapshots, newest first", and nothing is ever overwritten.

The schema itself is created by Alembic migrations (backend/migrations/versions/),
not by these classes; tests check that the two agree.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, MetaData, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TIMESTAMP

# Predictable constraint names, so migrations can refer to them.
NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

Timestamp = TIMESTAMP(timezone=True)  # always stored in UTC with the zone attached


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class CheckStatus(StrEnum):
    QUEUED = "queued"  # waiting for a worker
    RUNNING = "running"  # a worker holds it (until lease_expires_at)
    DONE = "done"  # finished; extraction and (if a store was found) a score are stored
    FAILED = "failed"  # gave up; `error` says why in user-safe words


class StoreRow(Base):
    __tablename__ = "stores"

    id: Mapped[int] = mapped_column(primary_key=True)  # internal only, never shown in the API
    domain: Mapped[str] = mapped_column(Text, unique=True)  # "kotn.com": lowercase, no "www."
    first_seen_at: Mapped[datetime] = mapped_column(Timestamp, server_default=func.now())


class CheckRow(Base):
    __tablename__ = "checks"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'done', 'failed')", name="status"),
        # The queue's "next job" query reads queued jobs oldest-first; this keeps it fast
        # however many finished checks pile up (a partial index only holds unfinished rows).
        Index("ix_checks_ready", "created_at", postgresql_where=text("status IN ('queued', 'running')")),
    )

    # UUIDv7: unguessable (unlike 1, 2, 3...) but time-ordered, so the index stays efficient.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, server_default=text("uuidv7()"))
    status: Mapped[str] = mapped_column(Text, server_default=CheckStatus.QUEUED.value)
    store_id: Mapped[int | None] = mapped_column(ForeignKey("stores.id"))  # unknown until extraction

    # What the person sent. The caption is erased once the job has read it (data minimisation).
    caption: Mapped[str | None] = mapped_column(Text)
    store_url: Mapped[str | None] = mapped_column(Text)  # a link the person pasted (already normalised)
    video: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # parsed from the video link at request time

    extraction: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # app.schemas.Extraction, once known
    error: Mapped[str | None] = mapped_column(Text)  # why it failed, safe to show the person

    # Queue bookkeeping (app/jobs/queue.py).
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    available_at: Mapped[datetime] = mapped_column(Timestamp, server_default=func.now())  # retry backoff
    lease_expires_at: Mapped[datetime | None] = mapped_column(Timestamp)  # a crashed worker's job is retaken after this

    created_at: Mapped[datetime] = mapped_column(Timestamp, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    finished_at: Mapped[datetime | None] = mapped_column(Timestamp)

    store: Mapped[StoreRow | None] = relationship(lazy="raise")


class SignalResultRow(Base):
    __tablename__ = "signal_results"
    __table_args__ = (UniqueConstraint("check_id", "name"),)  # one result per signal per check: rewrites are upserts

    id: Mapped[int] = mapped_column(primary_key=True)
    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    value: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    explanation: Mapped[str] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer)  # keeps the signals in their usual order on the page


class ScoreSnapshotRow(Base):
    __tablename__ = "score_snapshots"
    __table_args__ = (Index("ix_score_snapshots_store_history", "store_id", "created_at"),)

    check_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("checks.id", ondelete="CASCADE"), primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id"))
    score: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text)
    reasons: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    notes: Mapped[list[str]] = mapped_column(JSONB)
    scorer_version: Mapped[str] = mapped_column(Text)  # weights change over time; history must say which were used
    created_at: Mapped[datetime] = mapped_column(Timestamp, server_default=func.now())
