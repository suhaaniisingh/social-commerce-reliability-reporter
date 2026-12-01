"""The API's data contract: the shapes of requests and responses.

Pydantic models do two jobs at once: they validate incoming JSON (rejecting bad
input with a 422 before our code runs) and they describe outgoing JSON (which
also appears in the auto-generated docs at /docs).
"""

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

from app.extraction.store_url import normalize_store_url
from app.signals.base import SignalResult

# Bounds how much text (and therefore how many LLM tokens) one check can send.
MAX_CAPTION_CHARS = 5000
MAX_STORE_URL_CHARS = 2048


class Platform(StrEnum):
    TIKTOK = "tiktok"
    INSTAGRAM = "instagram"
    UNKNOWN = "unknown"


class StoreUrlSource(StrEnum):
    """Where `store_url` came from. The page shows this so a guess never looks like a fact."""

    IN_CAPTION = "in_caption"  # the domain appears in the caption text
    USER_PROVIDED = "user_provided"  # the user pasted the store link
    GUESSED_FROM_BRAND = "guessed_from_brand"  # the LLM proposed the brand's official domain
    NONE = "none"


class Confidence(StrEnum):
    """Coarse buckets instead of a 0-1 number: LLM self-reported probabilities are
    poorly calibrated, and three buckets are easy to label and evaluate."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class CheckRequest(BaseModel):
    """What the client sends. At least one of `caption` or `store_url` is required.

    `video_url` alone isn't enough: the platforms' public endpoints don't return
    captions (see docs/DECISIONS.md), so a link gives us nothing to extract from.
    """

    caption: str | None = Field(default=None, max_length=MAX_CAPTION_CHARS)
    video_url: HttpUrl | None = None
    # A plain string, not HttpUrl: people paste "glowlab.co" without https://.
    store_url: str | None = Field(default=None, max_length=MAX_STORE_URL_CHARS)

    @field_validator("caption", "store_url", mode="before")
    @classmethod
    def blank_to_none(cls, value: object) -> object:
        """Treat empty or whitespace-only text as "not provided"."""
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("store_url")
    @classmethod
    def normalize(cls, value: str | None) -> str | None:
        """'GlowLab.co' -> 'https://glowlab.co'. Not a domain -> 422 with this message."""
        return None if value is None else normalize_store_url(value)

    @model_validator(mode="after")
    def require_caption_or_store_url(self) -> CheckRequest:
        if self.caption is None and self.store_url is None:
            raise ValueError("Provide the video's caption, the store link, or both.")
        return self


class VideoInfo(BaseModel):
    """What we can read from the video link itself, without any network call."""

    platform: Platform
    video_id: str | None
    creator_handle: str | None


class Extraction(BaseModel):
    """What the scan found out about the promotion."""

    product: str | None
    brand: str | None
    store_url: str | None
    store_url_source: StoreUrlSource
    mentions_link_in_bio: bool
    discount_code: str | None
    confidence: Confidence
    notes: str


class Reason(BaseModel):
    """One line of the score's explanation: what was found and what it did to the score."""

    points: int  # added to (or subtracted from) the starting 50; 0 = context only
    text: str
    signal: str  # which signal it came from ("combination" for combined rules)
    cap: int | None = None  # set when this reason caps the score instead (Safe Browsing)


class TrustScore(BaseModel):
    score: int  # 0-100; always 50 + the sum of the reasons' points, then any cap
    label: str  # "Higher trust" / "Mixed signals" / "Lower trust"
    confidence: Confidence  # how complete the evidence is (drops when checks fail)
    reasons: list[Reason]
    notes: list[str]


class TrustReport(TrustScore):
    """The score plus each signal's raw result: what the pipeline produces for one check."""

    signals: list[SignalResult]


class CheckStatus(StrEnum):
    QUEUED = "queued"  # waiting for a worker
    RUNNING = "running"  # being checked; `signals` fills in as each one finishes
    DONE = "done"  # finished: `extraction` is set, and `trust` too if a store was found
    FAILED = "failed"  # gave up; `error` says why


class CheckCreated(BaseModel):
    """The answer to POST /api/checks: the check exists and is waiting to run."""

    id: uuid.UUID
    status: CheckStatus


class CheckResponse(BaseModel):
    """The answer to GET /api/checks/{id}. Poll it until `status` is done or failed."""

    id: uuid.UUID
    status: CheckStatus
    created_at: datetime
    finished_at: datetime | None
    video: VideoInfo | None  # None when no video link was sent
    extraction: Extraction | None  # None until the store has been worked out
    signals: list[SignalResult]  # the trust checks finished so far (all of them once done)
    trust: TrustScore | None  # the score, once done; None if no store was identified
    error: str | None  # why it failed, in words that are safe to show
