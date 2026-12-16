from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class BoxSpec:
    """Catalog specification for a tracked Pokemon TCG booster box."""

    code: str
    name: str
    aliases: list[str]
    cardchusen_slug: str
    msrp_jpy: int
    snkrdunk_id: int | None
    snkrdunk_query: str
    cardrush_query: str
    rip_ratio: float
    fallback_market_jpy: int


@dataclass
class RaffleItem:
    """Raw raffle record extracted from an aggregator source."""

    source: str
    box_title: str
    shop_name: str
    delivery_type_raw: str
    apply_url: str
    deadline: datetime | None = None
    pack_slug: str = ""
    lottery_type: str = ""
    area: str = ""
    shrink_hint: str = ""
    raw_tags: list[str] = field(default_factory=list)


@dataclass
class FilteredRaffle:
    """Raffle item matched to a box, verified for mail-order delivery, and deduplicated."""

    raffle_key: str
    source: str
    box: BoxSpec
    box_title_raw: str
    shop_name: str
    canonical_shop: str
    tier: str
    delivery_status: str
    shrink_status: str
    shrink_label: str
    deadline_jst: datetime | None
    deadline_hkt: datetime | None
    apply_url: str
    merged_sources: list[str] = field(default_factory=list)


@dataclass
class MarketPrice:
    """Market reference price for a sealed booster box in JPY."""

    box_code: str
    market_price_jpy: int
    price_source: str
    min_listing_jpy: int | None = None
    last_sold_jpy: int | None = None
    fetched_at: str = ""


@dataclass
class EVEvaluation:
    """Landed cost and conservative Rip-EV analysis for a filtered raffle."""

    raffle: FilteredRaffle
    market: MarketPrice
    msrp_jpy: int
    jp_shipping_jpy: int
    lotpost_jpy: int
    landed_cost_jpy: int
    rip_ratio: float
    realization_rate: float
    conservative_rip_jpy: int
    sealed_ref_jpy: int
    net_ev_jpy: int
    sealed_net_jpy: int
    roi_pct: float
    rating: str
