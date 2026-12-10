"""Cross-posting to Facebook Marketplace and Craigslist, plus keeping every copy in step.

Neither site lets an individual seller post with software: Craigslist's terms allow posting only
through its own site and apps, and Meta's terms bar automated access to Facebook. So the app does
everything except the posting itself:

1. `post_kit` builds the text for each site from the reviewed eBay listing (shorter title, plain
   text, local price, pickup area) and `write_kit` saves it next to the photos in posting order.
2. The seller posts by hand, then marks the post as live (`mark_posted`), optionally with its URL.
3. When the item sells anywhere, `mark_sold` records the sale and `takedowns` lists every copy that
   is still up, so nothing gets sold twice.

Nothing here talks to the network; the eBay side lives in publish.py and sync.py.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from .config import Settings
from .models import ChannelListing, Item, Sale, Status, utcnow

LOCAL_CHANNELS = ("facebook", "craigslist")
LABELS = {"ebay": "eBay", "facebook": "Facebook Marketplace", "craigslist": "Craigslist"}

# Facebook Marketplace condition choices for our eBay book condition IDs.
FACEBOOK_CONDITIONS = {
    "1000": "New",
    "2750": "Used - Like New",
    "4000": "Used - Good",
    "5000": "Used - Good",
    "6000": "Used - Fair",
}
# Craigslist's condition menu.
CRAIGSLIST_CONDITIONS = {
    "1000": "new",
    "2750": "like new",
    "4000": "excellent",
    "5000": "good",
    "6000": "fair",
}
# Lines about shipping make no sense for a local pickup post.
SHIPPING_LINE = re.compile(r"\b(ship\w*|postage|media mail|usps|pack(ed|ing|aging))\b", re.I)


class ChannelError(ValueError):
    pass


@dataclass
class PostKit:
    channel: str
    title: str
    price: int
    condition: str
    category_hint: str
    body: str
    photos: list[str]

    def as_text(self) -> str:
        """The whole kit as one block, in the order the site's form asks for it."""
        return (
            f"TITLE\n{self.title}\n\nPRICE\n{self.price}\n\nCONDITION\n{self.condition}\n\n"
            f"CATEGORY\n{self.category_hint}\n\nDESCRIPTION\n{self.body}\n"
        )


# --- Text helpers ---------------------------------------------------------------------


class _TextOf(HTMLParser):
    """HTML description -> plain text, keeping paragraphs and list items as separate lines."""

    BLOCKS = {"p", "div", "br", "h1", "h2", "h3", "h4", "ul", "ol", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self.parts).splitlines()]
        out: list[str] = []
        for line in lines:
            if line or (out and out[-1]):
                out.append(line)
        return "\n".join(out).strip()


def html_to_text(html: str) -> str:
    parser = _TextOf()
    parser.feed(html or "")
    parser.close()
    return parser.text()


def shorten(title: str, limit: int) -> str:
    """Cut at a word boundary so the title fits the site's limit."""
    title = " ".join(title.split())
    if len(title) <= limit:
        return title
    cut = title[: limit + 1].rsplit(" ", 1)[0]
    return (cut if len(cut) >= limit // 2 else title[:limit]).rstrip(" ,;:-")


def local_price(settings: Settings, ebay_price: float | None) -> int:
    """eBay price less the shipping and fees a local sale avoids, in whole dollars (at least $1)."""
    if not ebay_price:
        raise ChannelError("The item has no price yet")
    return max(1, round(ebay_price * settings.channels.local_price_factor))


def _body_lines(item: Item) -> list[str]:
    """The reviewed eBay description as plain lines; falls back to the drafted parts."""
    text = html_to_text(item.listing.description_html)
    if not text and item.description:
        d = item.description
        text = "\n".join([d.intro, "", *(f"- {x}" for x in d.details), "", d.condition])
    return [line for line in text.splitlines() if not SHIPPING_LINE.search(line)]


# --- Kits ------------------------------------------------------------------------------


def post_kit(settings: Settings, item: Item, channel: str) -> PostKit:
    if channel not in LOCAL_CHANNELS:
        raise ChannelError(f"No post kit for {channel!r}; choose one of {', '.join(LOCAL_CHANNELS)}")
    listing, cfg = item.listing, settings.channels
    if not listing.title:
        raise ChannelError(f"{item.sku} has no title yet; review it first")
    limit = cfg.facebook_title_max if channel == "facebook" else cfg.craigslist_title_max
    conditions = FACEBOOK_CONDITIONS if channel == "facebook" else CRAIGSLIST_CONDITIONS
    area = cfg.pickup_area or settings.seller.location

    lines = _body_lines(item)
    while lines and not lines[-1]:
        lines.pop()
    lines += ["", f"Local pickup in {area}.", "", f"Ref {item.sku}"]  # lets you find the item in the app from a buyer's message

    return PostKit(
        channel=channel,
        title=shorten(listing.title, limit),
        price=local_price(settings, listing.price),
        condition=conditions.get(listing.condition_id, "Used - Good" if channel == "facebook" else "good"),
        category_hint="Books, Movies & Music" if channel == "facebook" else "books & magazines - by owner",
        body="\n".join(lines).strip(),
        photos=[p.derived for p in sorted(item.photos, key=lambda p: p.idx)][: cfg.max_photos],
    )


def write_kit(settings: Settings, item: Item, channel: str) -> Path:
    """Save the kit as data/kits/<SKU>/<channel>/: listing.txt plus photos named in posting order."""
    kit = post_kit(settings, item, channel)
    folder = settings.kits_dir / item.sku / channel
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    (folder / "listing.txt").write_text(kit.as_text(), encoding="utf-8")
    for n, src in enumerate(kit.photos, start=1):
        if Path(src).exists():
            shutil.copyfile(src, folder / f"{n:02d}.jpg")
    return folder


# --- Keeping copies in step --------------------------------------------------------------


def record_ebay(item: Item, listing_id: str) -> None:
    """Called after a publish or adopt: the eBay copy is live at this listing ID."""
    from .publish import listing_url  # local import: publish pulls in httpx

    current = item.channels.get("ebay")
    item.channels["ebay"] = ChannelListing(
        channel="ebay", status="live", url=listing_url(listing_id), price=item.listing.price,
        posted_at=current.posted_at if current and current.status != "ended" else utcnow(),
    )


def backfill(item: Item) -> None:
    """Items listed before channels were tracked have an eBay ID but no eBay channel record."""
    if item.ebay_listing_id and "ebay" not in item.channels and item.status in (Status.LISTED, Status.HOLD):
        record_ebay(item, item.ebay_listing_id)
        if item.status == Status.HOLD:
            item.channels["ebay"].status = "held"


def mark_posted(item: Item, channel: str, url: str = "", price: float | None = None) -> None:
    if channel not in LOCAL_CHANNELS:
        raise ChannelError(f"Only hand-made posts are marked here ({', '.join(LOCAL_CHANNELS)})")
    if item.status == Status.SOLD:
        raise ChannelError(f"{item.sku} has already sold; don't post it again")
    if url and not url.startswith("https://"):
        raise ChannelError("The post link should start with https://")
    item.channels[channel] = ChannelListing(channel=channel, url=url, price=price)


def mark_ended(item: Item, channel: str) -> None:
    """The copy on this channel was taken down (or never went up)."""
    current = item.channels.get(channel)
    if current is None:
        raise ChannelError(f"{item.sku} has no {LABELS.get(channel, channel)} post on record")
    current.status = "ended"
    current.ended_at = utcnow()


def mark_held(item: Item) -> None:
    """A local buyer committed: the eBay copy has been withdrawn until pickup (or release)."""
    if item.status != Status.LISTED:
        raise ChannelError(f"{item.sku} is {item.status}, not listed on eBay")
    backfill(item)
    item.status = Status.HOLD
    if "ebay" in item.channels:
        item.channels["ebay"].status = "held"


def mark_released(item: Item, listing_id: str) -> None:
    """The local buyer fell through and the eBay listing went back up."""
    item.status = Status.LISTED
    item.ebay_listing_id = listing_id
    record_ebay(item, listing_id)


def mark_sold(item: Item, channel: str, price: float | None = None, order_id: str = "",
              ebay_ended: bool = False) -> list[str]:
    """Record the sale; returns the channels that still show a copy and need taking down."""
    if channel not in LABELS:
        raise ChannelError(f"Unknown channel {channel!r}")
    backfill(item)
    item.status = Status.SOLD
    item.sale = Sale(channel=channel, price=price, order_id=order_id)  # type: ignore[arg-type]
    sold_copy = item.channels.get(channel)
    if sold_copy:
        sold_copy.status = "ended"
        sold_copy.ended_at = utcnow()
    if ebay_ended and "ebay" in item.channels:
        mark_ended(item, "ebay")
    return item.takedowns()


def takedown_list(items: list[Item]) -> list[tuple[Item, list[str]]]:
    """Sold items that are still up somewhere, oldest sale first."""
    pending = [(i, i.takedowns()) for i in items if i.takedowns()]
    return sorted(pending, key=lambda pair: pair[0].sale.sold_at if pair[0].sale else "")
