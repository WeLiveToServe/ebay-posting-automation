"""Domain records. The LLM-facing models double as structured-output schemas."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from .categories import BOOK_CONDITIONS, CATEGORIES

CategoryKey = Literal[tuple(CATEGORIES)]  # type: ignore[valid-type]
ConditionId = Literal[tuple(BOOK_CONDITIONS)]  # type: ignore[valid-type]
Confidence = Literal["high", "medium", "low"]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Status(StrEnum):
    CAPTURING = "capturing"   # photos still being added
    QUEUED = "queued"         # waiting for the worker
    PROCESSING = "processing"
    REVIEW = "review"         # drafts ready for a human
    APPROVED = "approved"     # will be included in the next export / publish
    EXPORTED = "exported"     # written to a CSV for Seller Hub upload
    LISTED = "listed"         # published to eBay through the API
    HOLD = "hold"             # a local buyer committed; the eBay offer is withdrawn until pickup
    SOLD = "sold"             # sold on any channel; every other copy must come down
    ERROR = "error"


# --- LLM outputs -----------------------------------------------------------


class Aspect(BaseModel):
    name: str = Field(description="eBay item-specific name, exactly as listed for the category.")
    value: str


class Identification(BaseModel):
    category: CategoryKey
    formal_title: str = Field(description="Title as printed on the title page, without the author.")
    creator: str = Field(description="Primary author (or maker/brand for non-book items).")
    listing_title: str = Field(
        description="Buyer-facing eBay title, at most 80 characters, keyword-rich, no ALL CAPS or emoji."
    )
    isbn: str | None = Field(description="ISBN-10/13 digits only, if visible in a photo.")
    publisher: str | None
    publication_year: str | None
    edition_statement: str | None = Field(description="Edition/printing exactly as stated, e.g. 'First Edition, 3rd printing'.")
    is_first_edition: bool | None = Field(description="True only when the photos show evidence (statement or number line).")
    binding: str | None = Field(description="e.g. Hardcover, Paperback, Leather, Cloth.")
    aspects: list[Aspect]
    condition_id: ConditionId
    condition_notes: list[str] = Field(description="Specific observed flaws or confirmations, one per entry.")
    notable_features: list[str] = Field(description="Collector-relevant points: signatures, illustrations, provenance.")
    uncertainties: list[str] = Field(description="Facts that the photos could not establish and a human should check.")
    confidence: Confidence
    comps_query: str = Field(description="Short eBay search query for finding comparable copies.")


class RatedComp(BaseModel):
    index: int = Field(description="Index into the supplied comparables list.")
    relevance: Literal["strong", "partial", "weak"]
    note: str


class ResearchComp(BaseModel):
    kind: Literal["sold", "asking"]
    title: str
    price: float = Field(description="USD; convert if the source used another currency.")
    date: str | None = Field(description="Sale or listing date if known.")
    url: str | None
    relevance: Literal["strong", "partial", "weak"]
    note: str


class PriceSuggestion(BaseModel):
    list_price: float = Field(description="Recommended fixed price in USD.")
    low: float
    high: float
    confidence: Confidence
    rationale: str = Field(description="Two to four sentences on how the price was reached.")
    rated_active: list[RatedComp] = Field(description="Ratings for the supplied eBay active listings, by index.")
    research_comps: list[ResearchComp] = Field(description="Every priced comparable found in the web research.")
    warnings: list[str]


class DescriptionDraft(BaseModel):
    intro: str = Field(description="One short paragraph introducing the item and why it is appealing.")
    details: list[str] = Field(description="Bibliographic/physical facts as short bullet points.")
    condition: str = Field(description="Honest condition paragraph matching the condition grade and notes.")
    closing: str | None = Field(description="Optional one-line shipping/packing note; null to omit.")


# --- Stored records --------------------------------------------------------


class Comp(BaseModel):
    source: Literal["ebay_active", "ebay_sold", "web"]
    title: str
    price: float
    currency: str = "USD"
    shipping: float | None = None
    condition: str | None = None
    url: str | None = None
    sold_date: str | None = None
    notes: str | None = None
    relevance: str | None = None


class Photo(BaseModel):
    idx: int
    original: str
    derived: str
    url: str | None = None


class ListingFields(BaseModel):
    """What gets exported. Built from the drafts, then editable in review."""

    category: str = "books"
    title: str = ""
    price: float | None = None
    condition_id: str = ""
    isbn: str = ""
    aspects: dict[str, str] = Field(default_factory=dict)
    description_html: str = ""


# --- Multi-agent run state (see lister/crew.py) ----------------------------------

ROLE_ORDER = ("edition", "condition", "pricing", "description")


class Attempt(BaseModel):
    output: dict
    saved_at: str = Field(default_factory=utcnow)
    corrections: list[str] = Field(default_factory=list, description="Corrections in force when this was produced.")


class RoleState(BaseModel):
    attempts: list[Attempt] = Field(default_factory=list)
    corrections: list[str] = Field(default_factory=list)
    stale: bool = False  # an earlier stage changed after this result was saved

    @property
    def latest(self) -> dict | None:
        return self.attempts[-1].output if self.attempts else None


class Assembled(BaseModel):
    category: str
    title: str
    price: float
    condition_id: str
    grade: str
    isbn: str = ""
    aspects: dict[str, str] = Field(default_factory=dict)
    description_html: str
    photo_order: list[int]
    problems: list[str] = Field(default_factory=list)  # "role: message", blocking
    questions: list[str] = Field(default_factory=list)
    assembled_at: str = Field(default_factory=utcnow)


class CrewRun(BaseModel):
    started_at: str = Field(default_factory=utcnow)
    roles: dict[str, RoleState] = Field(default_factory=lambda: {r: RoleState() for r in ROLE_ORDER})
    assembled: Assembled | None = None
    signed_off_at: str = ""


# --- Channels (eBay plus the places the seller posts by hand) ----------------------

ChannelName = Literal["ebay", "facebook", "craigslist"]
CHANNELS: tuple[str, ...] = ("ebay", "facebook", "craigslist")


class ChannelListing(BaseModel):
    """Where one copy of the item is (or was) offered. eBay is written by the app; Facebook and
    Craigslist records are written when the seller marks a hand-made post as live or taken down."""

    channel: ChannelName
    status: Literal["live", "held", "ended"] = "live"
    url: str = ""
    price: float | None = None
    posted_at: str = Field(default_factory=utcnow)
    ended_at: str = ""


class Sale(BaseModel):
    channel: ChannelName
    price: float | None = None
    sold_at: str = Field(default_factory=utcnow)
    order_id: str = ""  # eBay order ID when the sale came from eBay


class Item(BaseModel):
    sku: str
    status: Status = Status.CAPTURING
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)
    notes: str = ""
    shelf_location: str = ""
    cost: float | None = None
    photos: list[Photo] = Field(default_factory=list)
    identification: Identification | None = None
    comps: list[Comp] = Field(default_factory=list)
    research_summary: str = ""
    price: PriceSuggestion | None = None
    description: DescriptionDraft | None = None
    listing: ListingFields = Field(default_factory=ListingFields)
    error: str = ""
    exported_file: str = ""
    ebay_listing_id: str = ""
    crew: CrewRun | None = None  # multi-agent run (agent mode)
    channels: dict[str, ChannelListing] = Field(default_factory=dict)
    sale: Sale | None = None

    def live_channels(self) -> list[str]:
        return [name for name, c in self.channels.items() if c.status in ("live", "held")]

    def takedowns(self) -> list[str]:
        """Channels still showing a copy of an item that has already sold somewhere else."""
        if self.status != Status.SOLD:
            return []
        sold_on = self.sale.channel if self.sale else ""
        return [name for name in self.live_channels() if name != sold_on]
