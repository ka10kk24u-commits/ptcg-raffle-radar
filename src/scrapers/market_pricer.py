from __future__ import annotations

import logging
import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from bs4 import BeautifulSoup

from src.models import BoxSpec, MarketPrice
from src.scrapers.http_client import HttpRequestError, PoliteHttpClient

logger = logging.getLogger(__name__)

_MULTI_BOX_EXCLUDE = ("カートン", "2個", "3個", "4個", "5個", "6個", "10個", "12個", "セット")
_ALLOWED_SIZES = {"", "1個", "1BOX", "1box", "1箱"}
_PRICE_DIGITS_RE = re.compile(r"([\d,]+)\s*円")
_SNKRDUNK_APPAREL_RE = re.compile(r"/apparels/(\d+)")


def parse_snkrdunk_search_html(html: str) -> int | None:
    """Extract the best sealed booster box apparel ID from a SNKRDUNK search page."""
    soup = BeautifulSoup(html, "html.parser")
    for link in soup.find_all("a", href=True):
        href = str(link["href"])
        m = _SNKRDUNK_APPAREL_RE.search(href)
        if not m:
            continue
        label = str(link.get("aria-label") or link.get_text(" ", strip=True) or "")
        upper = label.upper()
        if ("ボックス" in label or "BOX" in upper) and not any(
            bad in label for bad in ("シュリンクなし", "カートン", "プロモ", "パック")
        ):
            return int(m.group(1))
    return None


def parse_snkrdunk_apparel_json(data: dict[str, Any]) -> int | None:
    """Extract minPrice from SNKRDUNK /v1/apparels/{id} JSON."""
    if not isinstance(data, dict):
        return None
    min_price = data.get("minPrice")
    if isinstance(min_price, (int, float)) and min_price > 0:
        return int(min_price)
    return None


def parse_snkrdunk_sales_history_json(data: dict[str, Any], max_samples: int = 5) -> int | None:
    """Compute median recent single-box sold price from /v1/apparels/{id}/sales-history."""
    if not isinstance(data, dict):
        return None
    history = data.get("history")
    if not isinstance(history, list):
        return None

    prices: list[int] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        size = str(entry.get("size") or "").strip()
        if size not in _ALLOWED_SIZES and any(bad in size for bad in _MULTI_BOX_EXCLUDE):
            continue
        if size and size not in _ALLOWED_SIZES:
            continue
        price = entry.get("price")
        if isinstance(price, (int, float)) and price > 0:
            prices.append(int(price))
        if len(prices) >= max_samples:
            break

    if not prices:
        return None
    return int(round(statistics.median(prices)))


def parse_cardrush_html(html: str) -> int | None:
    """Extract sealed A-grade booster box price from CardRush product-list HTML."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[bool, int]] = []

    for cell in soup.find_all("li", class_="list_item_cell"):
        name_el = cell.find(class_="goods_name")
        if not name_el:
            continue
        name = name_el.get_text(" ", strip=True)
        if "未開封BOX" not in name and "BOX" not in name.upper():
            continue
        if any(bad in name for bad in ("〔状態", "シュリンクなし", "カートン", "バラ", "オリパ")):
            continue
        if "パック】" in name or "パック(" in name:
            continue

        price_el = cell.select_one(".selling_price .figure")
        if not price_el:
            continue
        m = _PRICE_DIGITS_RE.search(price_el.get_text(" ", strip=True))
        if not m:
            continue
        price = int(m.group(1).replace(",", ""))
        if price <= 0:
            continue

        is_sold_out = bool(cell.find("img", attrs={"data-x2": re.compile(r"534f4c44204f5554", re.I)}))
        candidates.append((is_sold_out, price))

    if not candidates:
        return None
    # Prefer in-stock listings first; fall back to lowest listed price.
    in_stock = [p for sold_out, p in candidates if not sold_out]
    if in_stock:
        return min(in_stock)
    return min(p for _, p in candidates)


class MarketPricer:
    """Resilient market pricer: Cache -> SNKRDUNK API -> CardRush fallback -> Catalog fallback."""

    def __init__(
        self,
        client: PoliteHttpClient,
        price_cache: dict[str, dict[str, Any]] | None = None,
        ttl_hours: int = 6,
        no_live_price: bool = False,
    ) -> None:
        self.client = client
        self.price_cache = price_cache if price_cache is not None else {}
        self.ttl_hours = ttl_hours
        self.no_live_price = no_live_price

    def _get_cached(self, box_code: str, now_utc: datetime) -> MarketPrice | None:
        entry = self.price_cache.get(box_code)
        if not isinstance(entry, dict):
            return None
        fetched_raw = entry.get("fetched_at")
        price_val = entry.get("market_price_jpy")
        if not fetched_raw or not isinstance(price_val, (int, float)) or price_val <= 0:
            return None
        try:
            fetched_dt = datetime.fromisoformat(str(fetched_raw))
        except ValueError:
            return None
        if fetched_dt.tzinfo is None:
            fetched_dt = fetched_dt.replace(tzinfo=timezone.utc)
        if (now_utc - fetched_dt) > timedelta(hours=self.ttl_hours):
            return None

        return MarketPrice(
            box_code=box_code,
            market_price_jpy=int(price_val),
            price_source=f"{entry.get('price_source', 'cache')}(cached)",
            min_listing_jpy=entry.get("min_listing_jpy"),
            last_sold_jpy=entry.get("last_sold_jpy"),
            fetched_at=str(fetched_raw),
        )

    def _save_cache(self, mp: MarketPrice) -> None:
        self.price_cache[mp.box_code] = {
            "market_price_jpy": mp.market_price_jpy,
            "price_source": mp.price_source,
            "min_listing_jpy": mp.min_listing_jpy,
            "last_sold_jpy": mp.last_sold_jpy,
            "fetched_at": mp.fetched_at,
        }

    def _fetch_snkrdunk(self, box: BoxSpec, now_iso: str) -> MarketPrice | None:
        apparel_id = box.snkrdunk_id
        if apparel_id is None:
            search_url = f"https://snkrdunk.com/search?keywords={quote(box.snkrdunk_query)}"
            html = self.client.get_text(search_url, polite_delay=True)
            apparel_id = parse_snkrdunk_search_html(html)
        if apparel_id is None:
            return None

        detail_url = f"https://snkrdunk.com/v1/apparels/{apparel_id}"
        detail_json = self.client.get_json(detail_url, polite_delay=True)
        min_listing = parse_snkrdunk_apparel_json(detail_json)

        last_sold: int | None = None
        try:
            history_url = f"https://snkrdunk.com/v1/apparels/{apparel_id}/sales-history?page=1&perPage=10"
            history_json = self.client.get_json(history_url, polite_delay=True)
            last_sold = parse_snkrdunk_sales_history_json(history_json)
        except HttpRequestError as exc:
            logger.warning("SNKRDUNK sales-history unavailable for %s (%s): %s", box.code, apparel_id, exc)

        chosen = last_sold or min_listing
        if not chosen:
            return None

        return MarketPrice(
            box_code=box.code,
            market_price_jpy=chosen,
            price_source="snkrdunk",
            min_listing_jpy=min_listing,
            last_sold_jpy=last_sold,
            fetched_at=now_iso,
        )

    def _fetch_cardrush(self, box: BoxSpec, now_iso: str) -> MarketPrice | None:
        url = f"https://www.cardrush-pokemon.jp/product-list?keyword={quote(box.cardrush_query)}"
        html = self.client.get_text(url, polite_delay=True)
        price = parse_cardrush_html(html)
        if not price:
            return None
        return MarketPrice(
            box_code=box.code,
            market_price_jpy=price,
            price_source="cardrush_fallback",
            min_listing_jpy=price,
            last_sold_jpy=None,
            fetched_at=now_iso,
        )

    def get_market_price(self, box: BoxSpec, *, force_refresh: bool = False) -> MarketPrice:
        """Return market price for a box using cache, SNKRDUNK, CardRush, or catalog fallback."""
        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()

        if not force_refresh:
            cached = self._get_cached(box.code, now_utc)
            if cached is not None:
                return cached

        if self.no_live_price:
            return MarketPrice(
                box_code=box.code,
                market_price_jpy=box.fallback_market_jpy,
                price_source="catalog_fallback",
                fetched_at=now_iso,
            )

        try:
            mp = self._fetch_snkrdunk(box, now_iso)
            if mp is not None:
                self._save_cache(mp)
                return mp
        except HttpRequestError as exc:
            logger.warning("SNKRDUNK failed for %s (HTTP %s), switching to CardRush fallback", box.code, exc.status_code)
        except Exception as exc:
            logger.warning("SNKRDUNK unexpected error for %s: %s", box.code, exc)

        try:
            mp = self._fetch_cardrush(box, now_iso)
            if mp is not None:
                self._save_cache(mp)
                return mp
        except Exception as exc:
            logger.warning("CardRush fallback failed for %s: %s", box.code, exc)

        return MarketPrice(
            box_code=box.code,
            market_price_jpy=box.fallback_market_jpy,
            price_source="catalog_fallback",
            fetched_at=now_iso,
        )
