"""The checks API: POST /api/checks queues a check, GET /api/checks/{id} reports on it.

Most tests use the real test database (the `api` fixture). Input validation needs
none (the `client` fixture), since bad input is rejected before anything is queued.
"""

import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import CheckRow
from app.extraction.base import LLMExtraction
from app.extraction.fake import FakeExtractor, FakeResolver
from app.jobs import queue
from app.jobs.processor import Tools, process
from app.schemas import MAX_CAPTION_CHARS
from app.signals.fake import FakeSignal

GLOWLAB = LLMExtraction(
    product="vitamin C serum", brand="GlowLab", store_url="glowlab.co", store_url_source="in_caption",
    mentions_link_in_bio=False, discount_code="GLOW20", confidence="high", notes="",
)


async def run_next_job(db: AsyncEngine, extractor: FakeExtractor | None = None, signals: list | None = None) -> None:
    """Do what the worker would do with the next job, using fakes."""
    @asynccontextmanager
    async def open_signals():
        yield signals if signals is not None else [FakeSignal("domain_age", label="Domain age", value={"age_days": 4000})]

    job = await queue.claim(db)
    await process(db, job, Tools(extractor or FakeExtractor(GLOWLAB), FakeResolver(), open_signals))


# --- input validation (no database needed) ---------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"caption": ""},
        {"caption": "   ", "store_url": "  "},
        {"video_url": "https://www.tiktok.com/@anna/video/7301234567890123456"},  # a link alone isn't enough
        {"caption": "x" * (MAX_CAPTION_CHARS + 1)},
        {"caption": "hi", "video_url": "not a url"},
        {"store_url": "not a website"},
    ],
)
def test_invalid_input_returns_422(client: TestClient, payload: dict) -> None:
    assert client.post("/api/checks", json=payload).status_code == 422


def test_a_malformed_check_id_returns_422(client: TestClient) -> None:
    assert client.get("/api/checks/42").status_code == 422


# --- the full flow ----------------------------------------------------------------------

pytestmark_db = pytest.mark.anyio  # the tests below need the database (the `api` fixture)


@pytestmark_db
async def test_creating_a_check_answers_202_at_once_and_queues_it(api: httpx.AsyncClient) -> None:
    response = await api.post("/api/checks", json={"store_url": "GlowLab.co"})

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued" and uuid.UUID(body["id"]).version == 7
    assert response.headers["location"] == f"/api/checks/{body['id']}"

    polled = (await api.get(response.headers["location"])).json()
    assert (polled["status"], polled["extraction"], polled["signals"], polled["trust"]) == ("queued", None, [], None)


@pytestmark_db
async def test_a_finished_check_has_everything(api: httpx.AsyncClient, db: AsyncEngine) -> None:
    check_id = (await api.post("/api/checks", json={"store_url": "https://www.GlowLab.co/serum"})).json()["id"]

    await run_next_job(db)
    body = (await api.get(f"/api/checks/{check_id}")).json()

    assert body["status"] == "done" and body["finished_at"] is not None and body["error"] is None
    assert body["extraction"]["store_url"] == "https://www.glowlab.co/serum"
    assert body["extraction"]["store_url_source"] == "user_provided"
    assert [s["name"] for s in body["signals"]] == ["domain_age"]
    assert body["signals"][0]["value"] == {"age_days": 4000}
    assert body["trust"]["label"] and body["trust"]["reasons"]


@pytestmark_db
async def test_the_caption_is_trimmed_queued_and_read_by_the_worker(api: httpx.AsyncClient, db: AsyncEngine) -> None:
    extractor = FakeExtractor(GLOWLAB)
    check_id = (await api.post("/api/checks", json={"caption": "  Obsessed w this serum at glowlab.co  "})).json()["id"]

    await run_next_job(db, extractor)
    body = (await api.get(f"/api/checks/{check_id}")).json()

    assert extractor.calls == ["Obsessed w this serum at glowlab.co"]  # surrounding whitespace removed
    assert body["extraction"]["brand"] == "GlowLab" and body["status"] == "done"
    async with db.connect() as conn:  # and it wasn't kept
        assert (await conn.execute(select(CheckRow.caption))).scalar_one() is None


@pytestmark_db
async def test_the_video_link_is_parsed_when_the_check_is_created(api: httpx.AsyncClient) -> None:
    created = await api.post(
        "/api/checks", json={"store_url": "glowlab.co", "video_url": "https://www.tiktok.com/@anna/video/7301234567890123456"}
    )

    body = (await api.get(f"/api/checks/{created.json()['id']}")).json()
    assert body["video"] == {"platform": "tiktok", "video_id": "7301234567890123456", "creator_handle": "anna"}


@pytestmark_db
async def test_a_check_without_a_video_link_has_no_video(api: httpx.AsyncClient) -> None:
    created = await api.post("/api/checks", json={"store_url": "glowlab.co"})

    assert (await api.get(f"/api/checks/{created.json()['id']}")).json()["video"] is None


@pytestmark_db
async def test_partial_results_show_while_the_check_runs(api: httpx.AsyncClient, db: AsyncEngine) -> None:
    from app.signals.base import SignalResult

    check_id = (await api.post("/api/checks", json={"store_url": "glowlab.co"})).json()["id"]
    job = await queue.claim(db)
    await queue.save_signal_result(db, job.id, 0, SignalResult(
        name="domain_age", label="Domain age", status="ok", value={"age_days": 9}, explanation="", source=None, duration_ms=3,
    ))

    body = (await api.get(f"/api/checks/{check_id}")).json()
    assert body["status"] == "running" and [s["name"] for s in body["signals"]] == ["domain_age"] and body["trust"] is None


@pytestmark_db
async def test_a_failed_check_says_why(api: httpx.AsyncClient, db: AsyncEngine) -> None:
    from app.extraction.base import ExtractorNotConfigured
    from app.jobs.processor import NOT_CONFIGURED

    check_id = (await api.post("/api/checks", json={"caption": "serum at glowlab.co"})).json()["id"]
    await run_next_job(db, FakeExtractor(error=ExtractorNotConfigured("no key")))

    body = (await api.get(f"/api/checks/{check_id}")).json()
    assert (body["status"], body["error"]) == ("failed", NOT_CONFIGURED)


@pytestmark_db
async def test_an_unknown_check_is_404(api: httpx.AsyncClient) -> None:
    response = await api.get(f"/api/checks/{uuid.uuid4()}")

    assert response.status_code == 404


@pytestmark_db
async def test_health_is_ok_when_the_database_answers(api: httpx.AsyncClient) -> None:
    response = await api.get("/api/health")

    assert (response.status_code, response.json()) == (200, {"status": "ok", "database": "ok"})
