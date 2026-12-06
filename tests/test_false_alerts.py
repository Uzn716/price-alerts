"""Replays the real false alerts from Nov 27-28 and checks the fixes around them."""
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from conftest import FakeResponse, FakeSession

from pricebot.__main__ import _migrate, run
from pricebot.config import load_config
from pricebot.detector import evaluate, resolve_part
from pricebot.models import Listing
from pricebot.sources.feeds import is_roundup
from pricebot.state import State
from test_sources import rss

NOW = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)

# The 5 alerts the bot actually sent, none of which were good deals
REAL_FALSE_ALERTS = [
    "[Central Computers] Black Friday Doorbusters: Ryzen 7 9800X3D CPU $300, Ryzen 5 5600 CPU $90, more",
    'GIGABYTE GAMING A16: 16" FHD+ IPS 165Hz, RTX 5070, Ryzen 7 260, 16GB DDR5, 1TB SSD $1299.99',
    "(Used - Like New) AMD Ryzen 7 7800X3D $236.79 - Amazon",
    '(Cert. Refurb) MSI Vector HX AI: 18" QHD+ 240Hz IPS, Intel Ultra 275HX, RTX 5090, 32GB DDR5 $2749.99',
    "(Cert. Refurb) MSI Codex Z2 Gaming Desktop PC: R7-8700F, RTX 5060, 16GB DDDR5, 2TB SSD $999",
    "Z370 Motherboard LGA1151 DDR4 64GB for $212",
]


@pytest.mark.parametrize("title", REAL_FALSE_ALERTS)
def test_real_false_alerts_are_now_filtered(root, title):
    c = load_config(root / "config.yaml")
    listing = Listing("slickdeals", "Slickdeals", title, title, "u", None if is_roundup(title) else 500)
    assert resolve_part(listing, c.parts, c.settings) is None or listing.price is None
    assert evaluate(listing, c.parts, c.settings, learned_typical=5000, gpu_normal=2000) is None


@pytest.mark.parametrize("title", [
    "ASUS ROG Zephyrus G16 RTX 5070 Ti Core Ultra 9",
    "Lenovo Legion Pro 7i Gen 10 RTX 5080 32GB",
    "HP Victus 15 RTX 4060 Ryzen 5",
    "Acer Predator Helios Neo 16 RTX 5070 Ti",
    "MSI Katana 15 HX RTX 5060 Intel Core i7-14650HX",
])
def test_gaming_laptops_without_the_word_laptop(root, title):
    c = load_config(root / "config.yaml")
    assert resolve_part(Listing("t", "S", "1", title, "u", 999), c.parts, c.settings) is None


@pytest.mark.parametrize("title,expected", [
    ("Sapphire PULSE AMD Radeon RX 9070 XT 16GB", "RX 9070 XT"),          # "pulse" isn't a laptop
    ("ASUS ROG Crosshair X870E Hero AM5 Motherboard", "AM5 motherboard (X870 / B850 / X670 / B650)"),
    ("Lenovo Legion Tower 5 Gen 10 Gaming Desktop RX 9070 XT", "Prebuilt PC: RX 9070 XT"),
    ("Corsair HX1000i 1000W Power Supply", "1000W+ power supply"),
])
def test_laptop_filter_keeps_real_parts(root, title, expected):
    c = load_config(root / "config.yaml")
    part = resolve_part(Listing("t", "S", "1", title, "u", 300), c.parts, c.settings)
    assert part and part.name == expected


def test_roundup_detection():
    assert is_roundup("Black Friday Doorbusters: Ryzen 7 9800X3D $300, Ryzen 5 5600 $90")
    assert is_roundup("RTX 5070 $549, RX 9070 $499, Arc B580 $219")
    assert not is_roundup("MSI RTX 5070 12GB $549 + $50 gift card at Newegg")
    assert not is_roundup("Ryzen 7 9800X3D $399 ($479 list) at Amazon")


def _env(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/x/y")
    for k in ("KEEPA_API_KEY", "BESTBUY_API_KEY", "EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET"):
        monkeypatch.delenv(k, raising=False)
    import pricebot.notify as nt
    monkeypatch.setattr(nt.time, "sleep", lambda s: None)


def test_far_above_normal_prices_are_not_learned(tmp_path, root, monkeypatch):
    _env(monkeypatch)
    shutil.copy(root / "config.yaml", tmp_path / "config.yaml")
    posts = [{"id": "1", "title": "Some RTX 5070 bundle $1,499 at Newegg", "body": ""},   # 1.76x the $850 starting price
             {"id": "2", "title": "MSI RTX 5070 12GB Graphics Card $799 at Newegg", "body": ""}]
    s = FakeSession([("slickdeals.net", FakeResponse(200, content=rss(posts))),
                     ("dealnews.com", FakeResponse(200, content=rss([])))])
    run(str(tmp_path / "config.yaml"), str(tmp_path / "s.json"), now=NOW, session=s)
    assert State.load(tmp_path / "s.json").history["prices:RTX 5070"] == {NOW.date().isoformat(): 799}


def test_cleanup_v2_removes_laptop_prices_already_learned(root):
    c = load_config(root / "config.yaml")
    st = State({"meta": {"migrations": ["split-prebuilt-prices"]}})
    st.history["prices:RTX 5070"] = {"2026-12-01": 799, "2026-12-02": 1299.99, "2026-12-03": 819}
    _migrate(st, c)
    assert st.history["prices:RTX 5070"] == {"2026-12-01": 799, "2026-12-03": 819}


def test_feeds_retry_once_when_refused(root, monkeypatch):
    import pricebot.sources.feeds as feeds
    from pricebot.sources.dealnews import DealNewsSource
    from test_sources import DN_FEED
    monkeypatch.setattr(feeds, "RETRY_PAUSE", 0)
    c = load_config(root / "config.yaml")
    replies = iter([FakeResponse(406, content=b"no"), FakeResponse(200, content=DN_FEED)])
    s = FakeSession([("dealnews.com", lambda u, p: next(replies))])
    DealNewsSource(c, State(), s, NOW).fetch()  # would raise if the retry didn't happen
    assert len(s.calls) == 2


def test_daily_checkin_shows_closest_call(tmp_path, root, monkeypatch):
    _env(monkeypatch)
    shutil.copy(root / "config.yaml", tmp_path / "config.yaml")
    cfg, st = str(tmp_path / "config.yaml"), str(tmp_path / "s.json")
    early = datetime(2026, 12, 6, 13, 0, tzinfo=timezone.utc)  # 8am New York

    def check(when, posts):
        s = FakeSession([("slickdeals.net", FakeResponse(200, content=rss(posts))),
                         ("dealnews.com", FakeResponse(200, content=rss([])))])
        run(cfg, st, now=when, session=s)
        return [e for p in s.posts for e in p["embeds"]]

    posts = [{"id": "seed", "title": "nothing", "body": ""}]
    check(early, posts)  # first run only learns
    posts.append({"id": "a", "title": "PNY RTX 5070 Ti 16GB Graphics Card $1,049 at Newegg", "body": ""})  # 14.6% under $1,229
    assert check(early + timedelta(minutes=5), posts) == []  # not 15% -> no alert
    summary = check(early + timedelta(minutes=95), posts)     # 9:35am -> daily check-in
    assert len(summary) == 1
    assert "**Closest call:**" in summary[0]["description"]
    assert "14.6% below normal (needs 15%)" in summary[0]["description"]
