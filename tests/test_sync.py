"""eBay order sync and local-buyer steps, with eBay replaced by a fake client."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from lister import channels, sync
from lister.config import Settings
from lister.models import Item, Status
from lister.publish import EbayError
from lister.store import Store

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class FakeSell:
    def __init__(self, orders=(), fail_withdraw=False):
        self.orders_returned = list(orders)
        self.since: list[str] = []
        self.withdrawn: list[str] = []
        self.published: list[str] = []
        self.fail_withdraw = fail_withdraw

    def orders(self, modified_since):
        self.since.append(modified_since)
        return self.orders_returned

    def withdraw(self, item):
        if self.fail_withdraw:
            raise EbayError("eBay POST /withdraw -> 500")
        self.withdrawn.append(item.sku)

    def publish(self, item):
        self.published.append(item.sku)
        return "999"


def order(order_id, sku, price="12.50", cancelled=False):
    return {
        "orderId": order_id,
        "cancelStatus": {"cancelState": "CANCELED" if cancelled else "NONE_REQUESTED"},
        "lineItems": [{"sku": sku, "lineItemCost": {"value": price, "currency": "USD"}}],
    }


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path)


@pytest.fixture
def store(settings) -> Store:
    return Store(settings.db_path)


def listed(store, sku="BK-1", local=("facebook",)) -> Item:
    item = Item(sku=sku, status=Status.LISTED, ebay_listing_id="111")
    item.listing.title = "Arden Midsummer Night's Dream"
    item.listing.price = 12.5
    channels.record_ebay(item, "111")
    for c in local:
        channels.mark_posted(item, c)
    return store.save(item)


def test_sync_marks_sold_and_remembers(settings, store):
    listed(store)
    fake = FakeSell([order("01-1", "BK-1"), order("01-2", "BK-9"), order("01-3", "BK-1", cancelled=True)])
    result = sync.sync_orders(settings, store, client=fake, now=NOW)

    assert fake.since == ["2026-11-01T12:00:00.000Z"]  # first run looks back 30 days
    assert [i.sku for i in result.sold] == ["BK-1"] and result.unknown_skus == ["BK-9"]
    item = store.get("BK-1")
    assert item.status == Status.SOLD and item.sale.price == 12.5 and item.sale.order_id == "01-1"
    assert item.takedowns() == ["facebook"]
    state = json.loads((settings.data_dir / "sync_state.json").read_text())
    assert state["checked_at"] == NOW.isoformat()

    # The next run starts just before the last check and doesn't record the same order twice.
    later = NOW + timedelta(minutes=15)
    result = sync.sync_orders(settings, store, client=fake, now=later)
    assert fake.since[-1] == "2026-12-01T11:50:00.000Z"
    assert result.sold == []


def test_sync_flags_a_double_sale(settings, store):
    item = listed(store)
    channels.mark_sold(item, "facebook", price=10)
    store.save(item)
    result = sync.sync_orders(settings, store, client=FakeSell([order("01-1", "BK-1")]), now=NOW)
    assert result.sold == [] and "after it was marked sold on Facebook Marketplace" in result.conflicts[0]
    assert store.get("BK-1").sale.channel == "facebook"  # the first sale stands


def test_alert_only_with_a_topic(settings, store, monkeypatch):
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append((url, kw["content"].decode())))
    listed(store)
    sync.sync_orders(settings, store, client=FakeSell([order("01-1", "BK-1")]), now=NOW)
    assert sent == []

    settings = replace(settings, alerts=replace(settings.alerts, ntfy_topic="lister-abc123"))
    listed(store, sku="BK-2")
    sync.sync_orders(settings, store, client=FakeSell([order("01-4", "BK-2")]), now=NOW + timedelta(hours=1))
    assert sent and sent[0][0] == "https://ntfy.sh/lister-abc123"
    assert "Take it down on Facebook Marketplace" in sent[0][1]


def test_hold_release_and_local_sale(settings, store):
    listed(store)
    fake = FakeSell()
    item = sync.hold(settings, store, "BK-1", client=fake)
    assert fake.withdrawn == ["BK-1"] and item.status == Status.HOLD

    item = sync.release(settings, store, "BK-1", client=fake)
    assert fake.published == ["BK-1"] and item.status == Status.LISTED and item.ebay_listing_id == "999"

    item, left = sync.sold_locally(settings, store, "BK-1", "facebook", price=11, client=fake)
    assert fake.withdrawn == ["BK-1", "BK-1"]  # still live on eBay, so it was ended
    assert item.status == Status.SOLD and left == []
    assert store.get("BK-1").channels["ebay"].status == "ended"


def test_local_sale_after_hold_needs_no_ebay_call(settings, store):
    listed(store, local=("craigslist",))
    fake = FakeSell()
    sync.hold(settings, store, "BK-1", client=fake)
    item, left = sync.sold_locally(settings, store, "BK-1", "craigslist", client=fake)
    assert fake.withdrawn == ["BK-1"] and left == []


def test_local_sale_still_recorded_when_ebay_fails(settings, store):
    listed(store, local=("facebook", "craigslist"))
    item, left = sync.sold_locally(settings, store, "BK-1", "facebook", client=FakeSell(fail_withdraw=True))
    assert item.status == Status.SOLD
    assert left == ["ebay", "craigslist"]  # end eBay by hand too


def test_local_steps_check_the_item(settings, store):
    fake = FakeSell()
    store.save(Item(sku="BK-5", status=Status.REVIEW))
    with pytest.raises(channels.ChannelError):
        sync.hold(settings, store, "BK-5", client=fake)
    with pytest.raises(channels.ChannelError):
        sync.release(settings, store, "BK-5", client=fake)
    with pytest.raises(channels.ChannelError):
        sync.sold_locally(settings, store, "BK-5", "ebay", client=fake)
    with pytest.raises(channels.ChannelError):
        sync.hold(settings, store, "NOPE", client=fake)
    assert fake.withdrawn == [] and fake.published == []


def test_can_sync_needs_credentials(settings):
    assert not sync.can_sync(settings)
    ready = replace(settings, seller=replace(settings.seller, ebay_refresh_token="r"),
                    pricing=replace(settings.pricing, ebay_client_id="i", ebay_client_secret="s"))
    assert sync.can_sync(ready)
    assert not sync.can_sync(replace(ready, sync=replace(ready.sync, interval_minutes=0)))
