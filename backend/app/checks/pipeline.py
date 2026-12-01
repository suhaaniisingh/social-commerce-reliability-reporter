"""The steps of one check, without any database or HTTP: easy to test on their own.

1. `find_store`: work out the store from the caption and/or the pasted link.
2. `check_store`: run the trust signals on it and score the results.

The worker (app/jobs/processor.py) runs these for each job and saves what they
produce; it reports each signal's result as soon as it lands via `on_result`.
"""

from app.extraction.base import Extractor
from app.extraction.domain_check import DomainResolver
from app.extraction.postprocess import apply_rules
from app.schemas import Confidence, Extraction, StoreUrlSource, TrustReport
from app.scoring import score_signals
from app.signals.base import Signal, Store
from app.signals.runner import OnResult, run_signals


def _from_store_url_only(store_url: str) -> Extraction:
    return Extraction(
        product=None,
        brand=None,
        store_url=store_url,
        store_url_source=StoreUrlSource.USER_PROVIDED,
        mentions_link_in_bio=False,
        discount_code=None,
        confidence=Confidence.HIGH,
        notes="Store link provided by you; there was no caption to extract from.",
    )


async def find_store(
    caption: str | None, store_url: str | None, extractor: Extractor, resolver: DomainResolver
) -> Extraction:
    """No caption: the pasted link is the store (no LLM call: instant and free).
    With a caption: the LLM reads it, then our rules check and correct the result."""
    if caption is None:
        if store_url is None:
            raise ValueError("A check needs a caption or a store link.")
        return _from_store_url_only(store_url)
    llm_result = await extractor.extract(caption)
    return await apply_rules(llm_result, caption, resolver, user_store_url=store_url)


async def check_store(extraction: Extraction, signals: list[Signal], on_result: OnResult | None = None) -> TrustReport | None:
    """None when no store was identified: there's nothing to check."""
    if extraction.store_url is None:
        return None
    results = await run_signals(signals, Store.from_url(extraction.store_url), on_result)
    return TrustReport(**score_signals(results, extraction.store_url_source).model_dump(), signals=results)
