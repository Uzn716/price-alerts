"""Shared logic for deal-site RSS feeds (Slickdeals, DealNews).

These sites list deals as people/editors find them, across every store.
There's no "normal price" in a feed, so a post alerts when it matches a
tracked part AND (it's under your alert_below price OR it's called a
price error) — or on every match if the feed has alert_all_matches: true.
"""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests

from ..config import Config, FeedsConfig
from ..http import TIMEOUT, SourceError
from ..models import Listing
from ..state import State, _parse_time

_PRICE_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?")
ERROR_RE = re.compile(
    r"\b(price\s*(?:error|mistake|glitch)|pricing\s*(?:error|mistake)|mis-?priced|glitch(?:ed)?)\b",
    re.IGNORECASE,
)
RETRY_PAUSE = 3
_TAG_RE = re.compile(r"<[^>]+>")

KNOWN_STORES = [
    "Amazon", "Newegg", "Best Buy", "Micro Center", "B&H", "Walmart", "Adorama",
    "Antonline", "Costco", "Target", "eBay", "Dell", "Lenovo", "HP", "Office Depot",
    "Staples", "Sam's Club", "Monoprice", "Corsair", "AMD", "Nvidia", "Woot",
]
_STORE_RES = [(s, re.compile(r"(?<![\w])" + re.escape(s) + r"(?![\w])", re.IGNORECASE)) for s in KNOWN_STORES]


def extract_price(title: str) -> float | None:
    """First dollar amount in the title that isn't '$X off', 'save $X', etc."""
    for m in _PRICE_RE.finditer(title):
        before = title[max(0, m.start() - 12) : m.start()].lower()
        after = title[m.end() : m.end() + 12].lower()
        if re.match(r"\s*(off|gift|credit|back|promo|reward|instant)", after):
            continue
        if re.search(r"(save|extra|get|earn|\+)\s*$", before):
            continue
        try:
            return float(m.group(1).replace(",", "") + (m.group(2) or ""))
        except ValueError:
            continue
    return None


_ROUNDUP_RE = re.compile(r"\b(doorbusters?|roundup|round-up|various|assorted|multiple items)\b", re.IGNORECASE)


def count_prices(title: str) -> int:
    n = 0
    for m in _PRICE_RE.finditer(title):
        after = title[m.end() : m.end() + 12].lower()
        if not re.match(r"\s*(off|gift|credit|back|promo|reward|instant)", after):
            n += 1
    return n


def is_roundup(title: str) -> bool:
    """A post listing several different deals ("Doorbusters: 9800X3D $300, 5600 $90...")."""
    return bool(_ROUNDUP_RE.search(title)) or count_prices(title) >= 3


def extract_store(title: str, default: str) -> str:
    for name, pattern in _STORE_RES:
        if pattern.search(title):
            return name
    return default


def plain(text: str) -> str:
    return " ".join(html.unescape(_TAG_RE.sub(" ", text or "")).split())


@dataclass
class FeedItem:
    item_id: str
    title: str
    url: str
    body: str = ""
    price: float | None = None
    store: str | None = None
    image_url: str | None = None


class FeedSource:
    name = "feed"
    store = "Deal site"

    def __init__(self, config: Config, state: State, session: requests.Session, now: datetime):
        self.config = config
        self.state = state
        self.session = session
        self.now = now

    # subclasses provide these
    @property
    def feeds_config(self) -> FeedsConfig:
        raise NotImplementedError

    def parse(self, content: bytes) -> list[FeedItem]:
        raise NotImplementedError

    @property
    def available(self) -> bool:
        return self.feeds_config.enabled and bool(self.feeds_config.feeds)

    def fetch(self) -> list[Listing]:
        listings: list[Listing] = []
        failures = []
        due = [f for f in self.feeds_config.feeds if self._due(f)]
        for feed in due:
            try:
                listings.extend(self._fetch_feed(feed))
            except SourceError as exc:
                failures.append(f"{feed.get('name', feed['url'])}: {exc}")
        if failures and len(failures) == len(due):
            raise SourceError("; ".join(failures))
        for f in failures:
            print(f"  {self.name} warning: {f}")
        return listings

    def _due(self, feed: dict) -> bool:
        """Feeds can set every_minutes to be checked less often than every run."""
        every = int(feed.get("every_minutes") or 0)
        if every <= 0:
            return True
        key = f"{self.name}:{feed.get('name') or feed['url']}"
        last = self.state.meta.setdefault("feed_last", {}).get(key)
        if last and self.now - _parse_time(last) < timedelta(minutes=every - 1):
            return False
        self.state.meta["feed_last"][key] = self.now.isoformat()
        return True

    def _fetch_feed(self, feed: dict) -> list[Listing]:
        url = str(feed["url"])
        label = feed.get("name") or url
        feed_id = f"{self.name}:{label}"
        try:
            resp = self.session.get(url, timeout=TIMEOUT, headers={"Accept": "application/rss+xml, application/xml"})
            if resp.status_code in (406, 429, 503):  # these sites sometimes refuse a request at random
                time.sleep(RETRY_PAUSE)
                resp = self.session.get(url, timeout=TIMEOUT, headers={"Accept": "*/*"})
        except requests.RequestException as exc:
            raise SourceError(f"unreachable ({exc.__class__.__name__})") from None
        if resp.status_code != 200:
            raise SourceError(f"HTTP {resp.status_code}")
        items = self.parse(resp.content)

        first_time = not self.state.feed_initialized(feed_id)
        self.state.seen.setdefault(feed_id, [])
        listings = []
        for item in items:
            if not item.item_id or self.state.is_seen(feed_id, item.item_id):
                continue
            self.state.mark_seen(feed_id, item.item_id)
            listings.append(
                Listing(
                    source=self.name,
                    store=item.store or extract_store(item.title, self.store),
                    item_id=item.item_id,
                    title=item.title,
                    url=item.url,
                    # Roundups mix several products, so their price can't be trusted.
                    price=None if is_roundup(item.title) else (
                        item.price if item.price is not None else extract_price(item.title)),
                    image_url=item.image_url,
                    error_words=bool(ERROR_RE.search(item.title) or ERROR_RE.search(item.body[:600])),
                    alert_all_matches=bool(feed.get("alert_all_matches", False)),
                    # On a feed's very first run, old posts only teach the bot
                    # prices; they never alert (so you aren't flooded).
                    learn_only=first_time,
                )
            )
        if first_time:
            print(f"  {self.name}: first run for '{label}', remembered {len(items)} existing posts")
        return listings
