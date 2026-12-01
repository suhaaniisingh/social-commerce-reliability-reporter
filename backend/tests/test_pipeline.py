"""The steps of one check (app/checks/pipeline.py), without a database or HTTP.

The extractor, DNS and signals are fakes, so these run offline and instantly.
"""

import pytest

from app.checks.pipeline import check_store, find_store
from app.extraction.base import LLMExtraction
from app.extraction.fake import FakeExtractor, FakeResolver
from app.schemas import StoreUrlSource
from app.signals.fake import FakeSignal

pytestmark = pytest.mark.anyio

GLOWLAB = LLMExtraction(
    product="vitamin C serum",
    brand="GlowLab",
    store_url="glowlab.co",
    store_url_source="in_caption",
    mentions_link_in_bio=False,
    discount_code="GLOW20",
    confidence="high",
    notes="",
)


async def test_a_caption_goes_through_the_extractor_and_the_rules() -> None:
    extractor = FakeExtractor(GLOWLAB)

    extraction = await find_store("Obsessed w this serum, code GLOW20 at glowlab.co", None, extractor, FakeResolver())

    assert extractor.calls == ["Obsessed w this serum, code GLOW20 at glowlab.co"]
    assert extraction.store_url == "https://glowlab.co"  # checked against the caption, then normalised
    assert extraction.store_url_source is StoreUrlSource.IN_CAPTION
    assert extraction.discount_code == "GLOW20"


async def test_a_store_link_alone_skips_the_extractor() -> None:
    extractor = FakeExtractor(GLOWLAB)

    extraction = await find_store(None, "https://glowlab.co", extractor, FakeResolver())

    assert extractor.calls == []  # no LLM call: instant and free
    assert (extraction.store_url, extraction.store_url_source, extraction.confidence) == (
        "https://glowlab.co", StoreUrlSource.USER_PROVIDED, "high",
    )


async def test_the_pasted_link_beats_the_one_in_the_caption() -> None:
    extraction = await find_store("serum at glowlab.co", "https://glowlab-official.com", FakeExtractor(GLOWLAB), FakeResolver())

    assert extraction.store_url == "https://glowlab-official.com"
    assert extraction.store_url_source is StoreUrlSource.USER_PROVIDED
    assert extraction.product == "vitamin C serum"  # still extracted from the caption
    assert "glowlab.co" in extraction.notes  # the mismatch is flagged, not hidden


async def test_signals_run_on_the_stores_domain_and_report_each_result() -> None:
    signal = FakeSignal(name="domain_age", label="Domain age", value={"age_days": 21}, explanation="Registered 21 days ago.")
    extraction = await find_store(None, "https://www.GlowLab.co/serum", FakeExtractor(), FakeResolver())
    reported = []

    async def on_result(position, result):
        reported.append((position, result.name))

    report = await check_store(extraction, [signal], on_result)

    assert signal.calls[0].domain == "glowlab.co"
    assert reported == [(0, "domain_age")]
    assert report.signals[0].value == {"age_days": 21} and report.score is not None


async def test_no_store_means_no_trust_report() -> None:
    signal = FakeSignal()
    extraction = await find_store("love this serum", None, FakeExtractor(), FakeResolver())  # finds no store

    assert await check_store(extraction, [signal]) is None
    assert signal.calls == []


async def test_a_failing_signal_never_breaks_the_check() -> None:
    extraction = await find_store(None, "https://glowlab.co", FakeExtractor(), FakeResolver())

    report = await check_store(extraction, [FakeSignal(name="ok"), FakeSignal(name="broken", error=RuntimeError("boom"))])

    assert [s.status for s in report.signals] == ["ok", "failed"]
