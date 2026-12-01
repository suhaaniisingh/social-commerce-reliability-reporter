"""Orchestrates one scan: decides which steps run and combines their results.

Kept separate from the HTTP route so it can be tested (and later reused by the
Chrome extension's flow or a job queue) without going through FastAPI.
"""

from app.checks.pipeline import check_store, find_store
from app.extraction.base import Extractor
from app.extraction.domain_check import DomainResolver
from app.extraction.video_url import parse_video_url
from app.schemas import ScanRequest, ScanResponse
from app.signals.base import Signal


async def run_scan(
    request: ScanRequest, extractor: Extractor, resolver: DomainResolver, signals: list[Signal]
) -> ScanResponse:
    video = parse_video_url(str(request.video_url)) if request.video_url is not None else None
    extraction = await find_store(request.caption, request.store_url, extractor, resolver)
    return ScanResponse(video=video, extraction=extraction, trust=await check_store(extraction, signals))
