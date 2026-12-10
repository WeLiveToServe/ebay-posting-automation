"""Post kits for Facebook Marketplace / Craigslist and keeping copies in step (no network)."""

from __future__ import annotations

import io
from dataclasses import replace

import pytest
from PIL import Image

from lister import channels
from lister.config import Settings
from lister.models import DescriptionDraft, Item, Photo, Status


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path)


def make_item(tmp_path, title="A Midsummer Night's Dream Arden Shakespeare Harold Brooks Paperback 1979 Methuen",
              price=12.5, photos=3) -> Item:
    item = Item(sku="BK-260101-001", status=Status.LISTED)
    item.listing.title = title
    item.listing.price = price
    item.listing.condition_id = "5000"
    item.listing.description_html = (
        "<p>The Arden &amp; scholarly edition.</p><ul><li>Methuen, 1979</li><li>Paperback</li></ul>"
        "<p>Good: creased spine, some pencil.</p><p>Ships within one business day, well packed.</p>"
    )
    for n in range(photos, 0, -1):  # stored out of order on purpose
        path = tmp_path / f"d{n}.jpg"
        out = io.BytesIO()
        Image.new("RGB", (20, 20), (n * 40, 0, 0)).save(out, "JPEG")
        path.write_bytes(out.getvalue())
        item.photos.append(Photo(idx=n, original="o.jpg", derived=str(path)))
    return item


def test_facebook_kit(settings, tmp_path):
    kit = channels.post_kit(settings, make_item(tmp_path), "facebook")
    assert len(kit.title) <= 100
    assert kit.price == 11  # 12.50 x 0.9, whole dollars
    assert kit.condition == "Used - Good"
    assert "- Methuen, 1979" in kit.body and "The Arden & scholarly edition." in kit.body
    assert "Ships" not in kit.body  # shipping lines don't belong in a pickup post
    assert "Local pickup in Newfields, NH." in kit.body
    assert kit.body.endswith("Ref BK-260101-001")
    assert [p.rsplit("/", 1)[1] for p in kit.photos] == ["d1.jpg", "d2.jpg", "d3.jpg"]


def test_craigslist_title_is_cut_at_a_word(settings, tmp_path):
    kit = channels.post_kit(settings, make_item(tmp_path), "craigslist")
    assert len(kit.title) <= 70
    assert make_item(tmp_path).listing.title.startswith(kit.title)
    assert not kit.title.endswith(" ")
    assert kit.condition == "good"


def test_kit_uses_drafted_description_when_html_is_empty(settings, tmp_path):
    item = make_item(tmp_path)
    item.listing.description_html = ""
    item.description = DescriptionDraft(intro="Intro.", details=["Fact one"], condition="Good.", closing="Packed with care.")
    kit = channels.post_kit(settings, item, "facebook")
    assert "Intro." in kit.body and "- Fact one" in kit.body and "Packed" not in kit.body


def test_local_price_settings(settings):
    cheap = replace(settings, channels=replace(settings.channels, local_price_factor=0.5))
    assert channels.local_price(cheap, 1.0) == 1  # never below $1
    assert channels.local_price(settings, 40) == 36
    with pytest.raises(channels.ChannelError):
        channels.local_price(settings, None)


def test_kit_needs_a_title_and_a_known_channel(settings, tmp_path):
    item = make_item(tmp_path, title="")
    with pytest.raises(channels.ChannelError, match="no title"):
        channels.post_kit(settings, item, "facebook")
    with pytest.raises(channels.ChannelError):
        channels.post_kit(settings, make_item(tmp_path), "ebay")


def test_write_kit(settings, tmp_path):
    folder = channels.write_kit(settings, make_item(tmp_path), "facebook")
    assert sorted(p.name for p in folder.iterdir()) == ["01.jpg", "02.jpg", "03.jpg", "listing.txt"]
    text = (folder / "listing.txt").read_text(encoding="utf-8")
    assert text.startswith("TITLE\n") and "PRICE\n11\n" in text
    # Rewriting replaces the old kit instead of mixing photos.
    item = make_item(tmp_path, photos=1)
    folder = channels.write_kit(settings, item, "facebook")
    assert sorted(p.name for p in folder.iterdir()) == ["01.jpg", "listing.txt"]


def test_max_photos(settings, tmp_path):
    few = replace(settings, channels=replace(settings.channels, max_photos=2))
    assert len(channels.post_kit(few, make_item(tmp_path), "facebook").photos) == 2


def test_sale_on_ebay_lists_local_takedowns(tmp_path):
    item = make_item(tmp_path)
    item.ebay_listing_id = "111"
    channels.record_ebay(item, "111")
    channels.mark_posted(item, "facebook", url="https://www.facebook.com/marketplace/item/1", price=11)
    channels.mark_posted(item, "craigslist")
    assert set(item.live_channels()) == {"ebay", "facebook", "craigslist"}
    assert item.takedowns() == []  # nothing sold yet

    left = channels.mark_sold(item, "ebay", price=12.5, order_id="01-1")
    assert item.status == Status.SOLD and item.sale.order_id == "01-1"
    assert item.channels["ebay"].status == "ended"
    assert left == ["facebook", "craigslist"]

    channels.mark_ended(item, "facebook")
    assert item.takedowns() == ["craigslist"]
    assert channels.takedown_list([item]) == [(item, ["craigslist"])]
    channels.mark_ended(item, "craigslist")
    assert channels.takedown_list([item]) == []


def test_posting_rules(tmp_path):
    item = make_item(tmp_path)
    with pytest.raises(channels.ChannelError, match="https"):
        channels.mark_posted(item, "facebook", url="javascript:alert(1)")
    with pytest.raises(channels.ChannelError):
        channels.mark_posted(item, "ebay")
    channels.mark_sold(item, "facebook")
    with pytest.raises(channels.ChannelError, match="already sold"):
        channels.mark_posted(item, "craigslist")
    with pytest.raises(channels.ChannelError):
        channels.mark_ended(item, "craigslist")  # never posted


def test_items_listed_before_tracking_are_backfilled(tmp_path):
    item = make_item(tmp_path)
    item.ebay_listing_id = "222"  # listed by an older version: no channel record
    left = channels.mark_sold(item, "craigslist", price=10)
    assert left == ["ebay"]  # the eBay copy is still up and must come down
    assert item.channels["ebay"].url == "https://www.ebay.com/itm/222"


def test_hold_and_release(tmp_path):
    item = make_item(tmp_path)
    channels.record_ebay(item, "333")
    channels.mark_held(item)
    assert item.status == Status.HOLD and item.channels["ebay"].status == "held"
    with pytest.raises(channels.ChannelError):
        channels.mark_held(item)  # already held
    channels.mark_released(item, "334")
    assert item.status == Status.LISTED and item.ebay_listing_id == "334"
    assert item.channels["ebay"].status == "live" and item.channels["ebay"].url.endswith("/334")


def test_html_to_text():
    text = channels.html_to_text("<h3>About</h3><p>One  two<br>three</p><ol><li>a</li><li>b</li></ol>")
    assert text == "About\n\nOne two\nthree\n\n- a\n- b"


def test_items_round_trip_through_json(tmp_path):
    item = make_item(tmp_path)
    channels.record_ebay(item, "1")
    channels.mark_sold(item, "ebay", price=5)
    again = Item.model_validate_json(item.model_dump_json())
    assert again.sale.channel == "ebay" and again.channels["ebay"].status == "ended"
    assert Item.model_validate_json(Item(sku="X").model_dump_json()).channels == {}  # old rows still load
