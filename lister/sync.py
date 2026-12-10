"""Keep the item's state true across eBay, Facebook and Craigslist.

* `sync_orders` reads new eBay orders (Fulfillment API, read only) and marks those items SOLD, so the
  app can list the Facebook and Craigslist posts that must come down.
* `hold`, `release` and `sold_locally` handle a local buyer: the eBay copy is withdrawn while they
  come to pick up, put back if they don't, and the sale is recorded if they do.

eBay writes here (withdraw and re-publish) only run when the seller asks for them, like publish.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import httpx

from . import channels
from .config import Settings
from .models import Item, Status
from .publish import EbaySell
from .store import Store

log = logging.getLogger(__name__)

FIRST_LOOKBACK = timedelta(days=30)  # how far back the very first sync looks
OVERLAP = timedelta(minutes=10)      # re-read a little each time; order IDs make it safe


@dataclass
class SyncResult:
    sold: list[Item] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)  # sold on eBay after it sold somewhere else
    unknown_skus: list[str] = field(default_factory=list)


def _state_path(settings: Settings):
    return settings.data_dir / "sync_state.json"


def _load_state(settings: Settings) -> dict:
    path = _state_path(settings)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _save_state(settings: Settings, state: dict) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _state_path(settings).write_text(json.dumps(state, indent=2), encoding="utf-8")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _cancelled(order: dict) -> bool:
    return (order.get("cancelStatus") or {}).get("cancelState") == "CANCELED"


def _line_price(line: dict) -> float | None:
    try:
        return float((line.get("lineItemCost") or line.get("total") or {})["value"])
    except (KeyError, TypeError, ValueError):
        return None


def sync_orders(settings: Settings, store: Store, client: EbaySell | None = None,
                now: datetime | None = None) -> SyncResult:
    """Mark items sold on eBay since the last run. Safe to run as often as you like."""
    client = client or EbaySell(settings)
    now = now or datetime.now(timezone.utc)
    state = _load_state(settings)
    since = datetime.fromisoformat(state["checked_at"]) - OVERLAP if "checked_at" in state else now - FIRST_LOOKBACK

    result = SyncResult()
    for order in client.orders(_iso(since)):
        if _cancelled(order):
            continue
        for line in order.get("lineItems", []):
            sku = line.get("sku") or ""
            item = store.get(sku) if sku else None
            if item is None:
                if sku:
                    result.unknown_skus.append(sku)
                continue
            if item.sale and item.sale.order_id == order.get("orderId"):
                continue  # already recorded
            if item.status == Status.SOLD and item.sale and item.sale.channel != "ebay":
                result.conflicts.append(
                    f"{sku} sold on eBay (order {order.get('orderId')}) after it was marked sold on "
                    f"{channels.LABELS[item.sale.channel]}"
                )
                continue
            channels.mark_sold(item, "ebay", price=_line_price(line), order_id=order.get("orderId", ""))
            store.save(item)
            result.sold.append(item)

    state["checked_at"] = now.isoformat()
    _save_state(settings, state)
    for item in result.sold:
        if item.takedowns():
            alert(settings, f"Sold on eBay: {item.listing.title}. Take it down on "
                            f"{', '.join(channels.LABELS[c] for c in item.takedowns())}.")
    for message in result.conflicts:
        alert(settings, "Possible double sale: " + message)
    return result


def alert(settings: Settings, message: str) -> None:
    """Optional phone alert through ntfy; does nothing unless [alerts] ntfy_topic is set."""
    topic = settings.alerts.ntfy_topic
    if not topic:
        return
    try:
        httpx.post(f"{settings.alerts.ntfy_server.rstrip('/')}/{topic}", content=message.encode(),
                   headers={"Title": "Lister"}, timeout=15)
    except httpx.HTTPError as exc:
        log.warning("ntfy alert failed: %s", exc)


# --- Local buyers ------------------------------------------------------------------------------


def _load(store: Store, sku: str) -> Item:
    item = store.get(sku)
    if item is None:
        raise channels.ChannelError(f"No item {sku}")
    return item


def hold(settings: Settings, store: Store, sku: str, client: EbaySell | None = None) -> Item:
    """A local buyer committed: withdraw the eBay listing so it can't sell twice before pickup."""
    item = _load(store, sku)
    channels.mark_held(item)  # checks the item is live first
    (client or EbaySell(settings)).withdraw(item)
    return store.save(item)


def release(settings: Settings, store: Store, sku: str, client: EbaySell | None = None) -> Item:
    """The local buyer didn't come: put the same eBay listing back up."""
    item = _load(store, sku)
    if item.status != Status.HOLD:
        raise channels.ChannelError(f"{sku} is {item.status}, not on hold")
    listing_id = (client or EbaySell(settings)).publish(item)
    channels.mark_released(item, listing_id)
    return store.save(item)


def sold_locally(settings: Settings, store: Store, sku: str, channel: str, price: float | None = None,
                 client: EbaySell | None = None) -> tuple[Item, list[str]]:
    """Record a Facebook or Craigslist sale and end the eBay copy if it is still up.

    Returns the item and the channels still showing a copy (to take down by hand)."""
    if channel not in channels.LOCAL_CHANNELS:
        raise channels.ChannelError(f"Use one of {', '.join(channels.LOCAL_CHANNELS)} for a local sale")
    item = _load(store, sku)
    ebay = item.channels.get("ebay")
    ebay_ended = False
    if item.status == Status.LISTED or (ebay and ebay.status == "live"):
        try:
            (client or EbaySell(settings)).withdraw(item)
            ebay_ended = True
        except Exception as exc:  # still record the sale; eBay stays on the take-down list
            log.warning("%s: could not end the eBay listing: %s", sku, exc)
    elif ebay and ebay.status == "held":
        ebay_ended = True  # already withdrawn by hold()
    left = channels.mark_sold(item, channel, price=price, ebay_ended=ebay_ended)
    store.save(item)
    return item, left


class SyncLoop(threading.Thread):
    """Background order check while the web UI runs."""

    def __init__(self, settings: Settings, store: Store):
        super().__init__(daemon=True, name="lister-sync")
        self.settings, self.store = settings, store
        self.stop_event = threading.Event()

    def run(self) -> None:
        interval = self.settings.sync.interval_minutes * 60
        while not self.stop_event.is_set():
            try:
                result = sync_orders(self.settings, self.store)
                if result.sold:
                    log.info("Sync: %d sold on eBay", len(result.sold))
            except Exception:
                log.exception("eBay order sync failed")
            self.stop_event.wait(interval)


def can_sync(settings: Settings) -> bool:
    return bool(settings.sync.interval_minutes and settings.seller.ebay_refresh_token
                and settings.pricing.ebay_client_id and settings.pricing.ebay_client_secret)
