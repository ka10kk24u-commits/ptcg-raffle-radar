from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.models import BoxSpec, FilteredRaffle, RaffleItem

JST = ZoneInfo("Asia/Tokyo")
HKT = ZoneInfo("Asia/Hong_Kong")

_EXPLICIT_SHIPPING_KW = (
    "通販完結",
    "通販",
    "配送",
    "発送",
    "郵送",
    "送料",
    "ネットショップ",
    "オンラインストア",
    "ネット通販",
    "自宅配送",
    "宅配",
    "BASE ショップ",
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").strip()


def _norm_lower(text: str) -> str:
    return _norm(text).lower()


def _url_priority(url: str) -> int:
    if not url:
        return 0
    low = url.lower()
    if any(dom in low for dom in ("x.com/", "twitter.com/", "pokeca-chusen-navi.com/", "cardchusen.com/")):
        return 1
    return 3


class FilterEngine:
    """Matches boxes, filters out in-store pickup, tags shrink status, tiers shops, and deduplicates."""

    def __init__(self, rules: dict[str, Any], boxes: list[BoxSpec]) -> None:
        self.rules = rules
        self.boxes = boxes
        self.boxes_by_slug = {b.cardchusen_slug: b for b in boxes if b.cardchusen_slug}

        # Precompute (normalized_alias_lower, BoxSpec) sorted longest alias first.
        alias_pairs: list[tuple[str, BoxSpec]] = []
        for box in boxes:
            for alias in [box.name, box.code, *box.aliases]:
                nalias = _norm_lower(alias)
                if nalias:
                    alias_pairs.append((nalias, box))
        alias_pairs.sort(key=lambda pair: len(pair[0]), reverse=True)
        self._alias_pairs = alias_pairs

        filters = rules.get("filters", {})
        self.in_store_kw = [_norm_lower(k) for k in filters.get("in_store_exclude_keywords", [])]
        self.online_pos_kw = [_norm_lower(k) for k in filters.get("online_delivery_positive_keywords", [])]
        self.non_box_kw = [_norm_lower(k) for k in filters.get("non_box_exclude_keywords", [])]
        self.no_shrink_kw = [_norm_lower(k) for k in filters.get("no_shrink_keywords", [])]
        self.with_shrink_kw = [_norm_lower(k) for k in filters.get("with_shrink_keywords", [])]
        self.explicit_shipping_kw = [_norm_lower(k) for k in _EXPLICIT_SHIPPING_KW]

        ev_cfg = rules.get("ev", {})
        self.min_minutes_before_deadline = int(ev_cfg.get("min_minutes_before_deadline", 30))

        tiers = rules.get("tiers", {})
        self.tier1_kw = [_norm_lower(k) for k in tiers.get("TIER_1_READY", [])]
        self.tier2_kw = [_norm_lower(k) for k in tiers.get("TIER_2_SUPPORTED", [])]

        self.shop_aliases: list[tuple[str, str]] = []
        for canonical, variants in (rules.get("shop_aliases") or {}).items():
            for v in variants:
                nv = _norm_lower(v)
                if nv:
                    self.shop_aliases.append((nv, canonical))
        self.shop_aliases.sort(key=lambda pair: len(pair[0]), reverse=True)

    def match_boxes(self, item: RaffleItem) -> list[tuple[BoxSpec, str]]:
        """Match a RaffleItem to one or more BoxSpecs, splitting multi-product '/' titles."""
        raw_title = _norm(item.box_title)
        if not raw_title:
            return []

        segments = [seg.strip() for seg in raw_title.split("/") if seg.strip()]
        if not segments:
            segments = [raw_title]

        matched: list[tuple[BoxSpec, str]] = []
        seen_codes: set[str] = set()

        for seg in segments:
            seg_low = _norm_lower(seg)
            if any(bad in seg_low for bad in self.non_box_kw):
                continue

            found_box: BoxSpec | None = None
            for alias_low, box in self._alias_pairs:
                if alias_low in seg_low:
                    found_box = box
                    break

            if found_box is None and len(segments) == 1 and item.pack_slug:
                found_box = self.boxes_by_slug.get(item.pack_slug.strip())

            if found_box is not None and found_box.code not in seen_codes:
                seen_codes.add(found_box.code)
                matched.append((found_box, seg))

        return matched

    def canonicalize_shop(self, shop_name: str) -> str:
        shop_low = _norm_lower(shop_name)
        for variant, canonical in self.shop_aliases:
            if variant in shop_low:
                return canonical
        cleaned = re.sub(r"[\s　・\-_/()（）]+", "-", shop_low).strip("-")
        return cleaned or "unknown-shop"

    def classify_tier(self, shop_name: str) -> str:
        shop_low = _norm_lower(shop_name)
        if any(k in shop_low for k in self.tier1_kw):
            return "TIER_1_READY"
        if any(k in shop_low for k in self.tier2_kw):
            return "TIER_2_SUPPORTED"
        return "TIER_3_NEW_SHOP"

    def classify_delivery(self, item: RaffleItem, canonical_shop: str, tier: str) -> str:
        """Classify whether a raffle supports mail-order delivery to Tokyo warehouse."""
        combined_low = _norm_lower(f"{item.delivery_type_raw} {item.box_title} {item.shop_name}")

        # 1. Hard exclusion for any physical store pickup / in-store condition.
        if any(bad in combined_low for bad in self.in_store_kw):
            return "IN_STORE_ONLY"

        has_explicit_shipping = any(k in combined_low for k in self.explicit_shipping_kw)
        shop_norm = _norm(item.shop_name)
        looks_like_branch = shop_norm.endswith("店") and not any(
            online_hint in _norm_lower(shop_norm)
            for online_hint in ("オンライン", "ネット", "通販", "楽天", "yahoo", "base")
        )

        # 2. Area-tagged or branch-named shops without explicit shipping are store raffles.
        if (item.area or looks_like_branch) and not has_explicit_shipping:
            return "IN_STORE_ONLY"

        # 3. Positive mail-order verification.
        if tier in ("TIER_1_READY", "TIER_2_SUPPORTED") and not item.area and not looks_like_branch:
            return "MAIL_ORDER"
        if any(pos in combined_low for pos in self.online_pos_kw):
            return "MAIL_ORDER"

        return "UNCONFIRMED_DELIVERY"

    def classify_shrink(self, item: RaffleItem, segment_title: str) -> tuple[str, str]:
        """Decoupled shrink status tagging: NO_SHRINK is preserved and highlighted."""
        text_low = _norm_lower(f"{segment_title} {item.shrink_hint} {item.delivery_type_raw}")
        if any(k in text_low for k in self.no_shrink_kw):
            return "NO_SHRINK", "純宅配寄足立倉｜📦 撕膜版（適合拆盒）"
        if any(k in text_low for k in self.with_shrink_kw):
            return "WITH_SHRINK", "純宅配寄足立倉｜✨ 帶膜原盒"
        return "UNKNOWN", "純宅配寄足立倉｜📦 封膜未標註（可拆盒）"

    def _compute_key(self, box_code: str, canonical_shop: str, deadline_jst: datetime | None) -> str:
        date_part = deadline_jst.strftime("%Y-%m-%d") if deadline_jst else "unknown"
        raw = f"{box_code}|{canonical_shop}|{date_part}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def process(self, items: list[RaffleItem], now: datetime | None = None) -> list[FilteredRaffle]:
        """Filter, normalize, classify, and deduplicate raw RaffleItems."""
        now_jst = (now or datetime.now(JST)).astimezone(JST)
        min_remaining = timedelta(minutes=self.min_minutes_before_deadline)

        deduped: dict[str, FilteredRaffle] = {}

        for item in items:
            deadline_jst: datetime | None = None
            deadline_hkt: datetime | None = None
            if item.deadline is not None:
                deadline_jst = (
                    item.deadline.replace(tzinfo=JST)
                    if item.deadline.tzinfo is None
                    else item.deadline.astimezone(JST)
                )
                if (deadline_jst - now_jst) < min_remaining:
                    continue
                deadline_hkt = deadline_jst.astimezone(HKT)

            canonical_shop = self.canonicalize_shop(item.shop_name)
            tier = self.classify_tier(item.shop_name)
            delivery_status = self.classify_delivery(item, canonical_shop, tier)
            if delivery_status != "MAIL_ORDER":
                continue

            matched_boxes = self.match_boxes(item)
            if not matched_boxes:
                continue

            for box, seg_title in matched_boxes:
                shrink_status, shrink_label = self.classify_shrink(item, seg_title)
                raffle_key = self._compute_key(box.code, canonical_shop, deadline_jst)

                candidate = FilteredRaffle(
                    raffle_key=raffle_key,
                    source=item.source,
                    box=box,
                    box_title_raw=seg_title,
                    shop_name=item.shop_name,
                    canonical_shop=canonical_shop,
                    tier=tier,
                    delivery_status=delivery_status,
                    shrink_status=shrink_status,
                    shrink_label=shrink_label,
                    deadline_jst=deadline_jst,
                    deadline_hkt=deadline_hkt,
                    apply_url=item.apply_url,
                    merged_sources=[item.source],
                )

                existing = deduped.get(raffle_key)
                if existing is None:
                    deduped[raffle_key] = candidate
                else:
                    if item.source not in existing.merged_sources:
                        existing.merged_sources.append(item.source)
                    if _url_priority(candidate.apply_url) > _url_priority(existing.apply_url):
                        existing.apply_url = candidate.apply_url
                    if existing.shrink_status == "UNKNOWN" and candidate.shrink_status != "UNKNOWN":
                        existing.shrink_status = candidate.shrink_status
                        existing.shrink_label = candidate.shrink_label
                    if existing.deadline_jst is None and candidate.deadline_jst is not None:
                        existing.deadline_jst = candidate.deadline_jst
                        existing.deadline_hkt = candidate.deadline_hkt

        result = list(deduped.values())
        result.sort(
            key=lambda r: (
                0 if r.tier == "TIER_1_READY" else (1 if r.tier == "TIER_2_SUPPORTED" else 2),
                r.deadline_jst or datetime.max.replace(tzinfo=JST),
            )
        )
        return result
