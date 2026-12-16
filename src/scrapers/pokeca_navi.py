from __future__ import annotations

import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup, Tag

from src.models import RaffleItem
from src.scrapers.http_client import PoliteHttpClient

logger = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")
POKECA_NAVI_LOTTERY_URL = "https://pokeca-chusen-navi.com/lottery/"

_FULL_DATE_RE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s*(\d{1,2}):(\d{2})")
_MD_HM_RE = re.compile(r"(\d{1,2})/(\d{1,2})\s*(\d{1,2}):(\d{2})")
_MD_ONLY_RE = re.compile(r"(\d{1,2})/(\d{1,2})")


def _resolve_yearless_date(
    month: int,
    day: int,
    hour: int,
    minute: int,
    now_jst: datetime,
) -> datetime | None:
    for year_offset in (0, 1, -1):
        try:
            candidate = datetime(now_jst.year + year_offset, month, day, hour, minute, tzinfo=JST)
        except ValueError:
            continue
        delta_days = (candidate - now_jst).days
        if -180 <= delta_days <= 180:
            return candidate
    try:
        return datetime(now_jst.year, month, day, hour, minute, tzinfo=JST)
    except ValueError:
        return None


def parse_pokeca_navi_deadline(entry_text: str, now: datetime | None = None) -> datetime | None:
    """Parse Japanese entry period string like '11/25 10:00〜12/20 23:59' into JST datetime."""
    if not entry_text:
        return None
    now_jst = (now or datetime.now(JST)).astimezone(JST)

    target = entry_text
    if "〜" in target:
        target = target.split("〜")[-1]
    elif "~" in target:
        target = target.split("~")[-1]

    m_full = _FULL_DATE_RE.search(target)
    if m_full:
        y, mo, d, h, mi = (int(x) for x in m_full.groups())
        try:
            return datetime(y, mo, d, h, mi, tzinfo=JST)
        except ValueError:
            return None

    m_hm = _MD_HM_RE.search(target)
    if m_hm:
        mo, d, h, mi = (int(x) for x in m_hm.groups())
        return _resolve_yearless_date(mo, d, h, mi, now_jst)

    m_md = _MD_ONLY_RE.search(target)
    if m_md:
        mo, d = (int(x) for x in m_md.groups())
        return _resolve_yearless_date(mo, d, 23, 59, now_jst)

    return None


def _extract_apply_url(article: Tag) -> str:
    actions = article.find(class_="pk-card-actions")
    if actions:
        main_link = actions.find("a", class_="pk-action-main")
        if main_link and main_link.get("href"):
            return str(main_link["href"]).strip()

        for link in actions.find_all("a", href=True):
            rel = [r.lower() for r in (link.get("rel") or [])]
            classes = link.get("class") or []
            if "sponsored" in rel:
                continue
            if any(c in classes for c in ("pk-action-sub", "pk-action-amazon", "pk-action-rakuten")):
                continue
            return str(link["href"]).strip()

    shot_link = article.find("a", class_="pk-official-shot__link", href=True)
    if shot_link:
        return str(shot_link["href"]).strip()

    return ""


def _is_active_section(section_title: str) -> bool:
    return "受付中" in section_title or "開始予定" in section_title


def _is_stop_section(section_title: str) -> bool:
    return any(k in section_title for k in ("当選確認", "結果待ち", "終了済み", "履歴", "当たったら"))


def parse_pokeca_navi_html(html: str, now: datetime | None = None) -> list[RaffleItem]:
    """Parse pokeca-chusen-navi.com/lottery/ HTML into active/upcoming RaffleItem records."""
    soup = BeautifulSoup(html, "html.parser")
    container = soup.find("div", class_="entry-content") or soup
    now_jst = (now or datetime.now(JST)).astimezone(JST)

    current_section = ""
    current_subsection = ""
    items: list[RaffleItem] = []

    for el in container.find_all(["h2", "h3", "article"]):
        if el.name == "h2":
            current_section = el.get_text(" ", strip=True)
            current_subsection = ""
            continue

        if el.name == "h3":
            if el.get("aria-level") == "4" or el.find_parent("article", class_="pk-info-card") is not None:
                continue
            current_subsection = el.get_text(" ", strip=True)
            continue

        if el.name == "article":
            classes = el.get("class") or []
            if "pk-info-card" not in classes:
                continue
            if _is_stop_section(current_section) or not _is_active_section(current_section):
                continue

            visual = el.find(class_="pk-info-visual")
            strong_el = visual.find("strong") if visual else None
            shop_name = strong_el.get_text(" ", strip=True) if strong_el else ""

            title_h3 = el.find("h3", attrs={"aria-level": "4"})
            full_title = title_h3.get_text(" ", strip=True) if title_h3 else ""

            if not shop_name and full_title:
                shop_name = full_title.split()[0]

            box_title = full_title
            if not box_title and visual:
                small_el = visual.find("small")
                box_title = small_el.get_text(" ", strip=True) if small_el else ""

            raw_tags = [
                badge.get_text(" ", strip=True)
                for badge in el.select(".pk-condition-tags .pk-badge")
                if badge.get_text(strip=True)
            ]

            entry_row = el.find(class_="pk-event-facts__row--entry")
            entry_text = entry_row.get_text(" ", strip=True) if entry_row else ""
            if not entry_text and visual and visual.find("em"):
                entry_text = visual.find("em").get_text(" ", strip=True)

            deadline = parse_pokeca_navi_deadline(entry_text, now=now_jst)

            cond_row = el.find(class_="pk-event-facts__row--condition")
            cond_text = cond_row.get_text(" ", strip=True) if cond_row else ""

            apply_url = _extract_apply_url(el)

            delivery_parts = [
                current_subsection,
                " ".join(raw_tags),
                cond_text,
                box_title,
            ]
            delivery_type_raw = " | ".join(part for part in delivery_parts if part)

            items.append(
                RaffleItem(
                    source="pokeca_navi",
                    box_title=box_title,
                    shop_name=shop_name,
                    delivery_type_raw=delivery_type_raw,
                    apply_url=apply_url,
                    deadline=deadline,
                    shrink_hint=f"{box_title} {cond_text}".strip(),
                    raw_tags=raw_tags,
                )
            )

    return items


def fetch_pokeca_navi(
    client: PoliteHttpClient,
    url: str = POKECA_NAVI_LOTTERY_URL,
    now: datetime | None = None,
) -> list[RaffleItem]:
    """Fetch and parse active/upcoming raffles from pokeca-chusen-navi.com/lottery/."""
    html = client.get_text(url, timeout=30)
    return parse_pokeca_navi_html(html, now=now)
