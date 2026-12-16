from __future__ import annotations

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from src.models import RaffleItem
from src.scrapers.http_client import PoliteHttpClient

logger = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")
CARDCHUSEN_POKEKA_URL = "https://cardchusen.com/pokeka"


def _parse_iso_jst(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def parse_cardchusen_html(html: str) -> list[RaffleItem]:
    """Parse cardchusen.com/pokeka HTML into raw RaffleItem records."""
    soup = BeautifulSoup(html, "html.parser")

    method_catalog: dict[str, dict[str, str]] = {}
    catalog_script = soup.find("script", attrs={"data-method-catalog": True})
    if catalog_script and catalog_script.string:
        try:
            loaded = json.loads(catalog_script.string)
            if isinstance(loaded, dict):
                method_catalog = loaded
        except json.JSONDecodeError as exc:
            logger.warning("Failed to parse cardchusen method catalog JSON: %s", exc)

    items: list[RaffleItem] = []
    for article in soup.find_all("article", attrs={"data-card": True}):
        classes = article.get("class") or []
        if article.has_attr("data-board-ad") or "board-card--pinned-ad" in classes:
            continue
        if (article.get("data-category") or "").strip().lower() != "pokemon":
            continue

        store_el = article.find(class_="board-card__store")
        shop_name = store_el.get_text(" ", strip=True) if store_el else ""
        box_title = ""
        if store_el and store_el.get("title"):
            box_title = str(store_el.get("title")).strip()
        if not box_title:
            media_el = article.find(class_="board-card__media")
            if media_el and media_el.get("aria-label"):
                box_title = str(media_el.get("aria-label")).strip()

        pack_slug = str(article.get("data-pack") or "").strip()
        lottery_type = str(article.get("data-lottery-type") or "").strip()
        area = str(article.get("data-area") or "").strip()
        deadline = _parse_iso_jst(article.get("data-entry-end"))

        cta_el = article.find("a", class_="board-card__cta")
        apply_url = str(cta_el.get("href")).strip() if cta_el and cta_el.get("href") else ""

        how_btn = article.find("button", attrs={"data-method-key": True})
        method_key = str(how_btn.get("data-method-key")).strip() if how_btn else ""
        method_info = method_catalog.get(method_key, {}) if method_key else {}

        if not apply_url and isinstance(method_info, dict):
            apply_url = str(method_info.get("cta-url") or "").strip()

        raw_tags = [
            el.get_text(" ", strip=True)
            for el in article.select(".board-card__tags .board-cond__txt")
            if el.get_text(strip=True)
        ]

        method_el = article.find(class_="board-card__method")
        method_badge = method_el.get_text(" ", strip=True) if method_el else ""

        delivery_parts = [
            box_title,
            method_badge,
            f"area:{area}" if area else "",
            f"lottery_type:{lottery_type}" if lottery_type else "",
            " ".join(raw_tags),
        ]
        if isinstance(method_info, dict):
            for field_name in ("lot-label", "method-label", "method", "method-note"):
                val = str(method_info.get(field_name) or "").strip()
                if val:
                    delivery_parts.append(val)

        delivery_type_raw = " | ".join(part for part in delivery_parts if part)

        if not shop_name and not box_title:
            continue

        items.append(
            RaffleItem(
                source="cardchusen",
                box_title=box_title,
                shop_name=shop_name,
                delivery_type_raw=delivery_type_raw,
                apply_url=apply_url,
                deadline=deadline,
                pack_slug=pack_slug,
                lottery_type=lottery_type,
                area=area,
                shrink_hint=box_title,
                raw_tags=raw_tags,
            )
        )

    return items


def fetch_cardchusen(client: PoliteHttpClient, url: str = CARDCHUSEN_POKEKA_URL) -> list[RaffleItem]:
    """Fetch and parse active Pokemon TCG raffles from cardchusen.com/pokeka."""
    html = client.get_text(url, timeout=25)
    return parse_cardchusen_html(html)
