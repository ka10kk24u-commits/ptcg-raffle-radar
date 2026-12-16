from __future__ import annotations

from typing import Any

from src.models import EVEvaluation, FilteredRaffle, MarketPrice


class EVCalculator:
    """Calculates landed cost and conservative Rip-EV for booster box raffles."""

    def __init__(self, rules: dict[str, Any]) -> None:
        shipping = rules.get("shipping", {})
        self.jp_domestic_default_jpy = int(shipping.get("jp_domestic_default_jpy", 660))
        self.lotpost_forwarding_jpy = int(shipping.get("lotpost_forwarding_jpy", 650))
        self.free_shipping_shops = set(shipping.get("free_shipping_shops", []))
        self.free_shipping_thresholds = {
            k: int(v) for k, v in (shipping.get("free_shipping_threshold_jpy") or {}).items()
        }

        ev_cfg = rules.get("ev", {})
        self.default_rip_ratio = float(ev_cfg.get("default_rip_ratio", 0.68))
        self.realization_rate = float(ev_cfg.get("realization_rate", 0.775))
        self.strong_buy_net_ev_jpy = int(ev_cfg.get("strong_buy_net_ev_jpy", 1500))
        self.worth_entering_net_ev_jpy = int(ev_cfg.get("worth_entering_net_ev_jpy", 300))
        self.worth_entering_sealed_net_jpy = int(ev_cfg.get("worth_entering_sealed_net_jpy", 2000))

    def compute_jp_shipping(self, canonical_shop: str, msrp_jpy: int) -> int:
        if canonical_shop in self.free_shipping_shops:
            return 0
        if canonical_shop in self.free_shipping_thresholds:
            threshold = self.free_shipping_thresholds[canonical_shop]
            if msrp_jpy >= threshold:
                return 0
        return self.jp_domestic_default_jpy

    def evaluate(self, raffle: FilteredRaffle, market: MarketPrice) -> EVEvaluation:
        msrp_jpy = raffle.box.msrp_jpy
        jp_shipping_jpy = self.compute_jp_shipping(raffle.canonical_shop, msrp_jpy)
        lotpost_jpy = self.lotpost_forwarding_jpy
        landed_cost_jpy = msrp_jpy + jp_shipping_jpy + lotpost_jpy

        rip_ratio = raffle.box.rip_ratio or self.default_rip_ratio
        conservative_rip_jpy = round(market.market_price_jpy * rip_ratio * self.realization_rate)
        sealed_ref_jpy = round(market.market_price_jpy * self.realization_rate)

        net_ev_jpy = conservative_rip_jpy - landed_cost_jpy
        sealed_net_jpy = sealed_ref_jpy - landed_cost_jpy
        roi_pct = round((net_ev_jpy / landed_cost_jpy) * 100, 1) if landed_cost_jpy > 0 else 0.0

        if net_ev_jpy >= self.strong_buy_net_ev_jpy:
            rating = "STRONG_BUY"
        elif net_ev_jpy >= self.worth_entering_net_ev_jpy or sealed_net_jpy >= self.worth_entering_sealed_net_jpy:
            rating = "WORTH_ENTERING"
        else:
            rating = "SKIP"

        return EVEvaluation(
            raffle=raffle,
            market=market,
            msrp_jpy=msrp_jpy,
            jp_shipping_jpy=jp_shipping_jpy,
            lotpost_jpy=lotpost_jpy,
            landed_cost_jpy=landed_cost_jpy,
            rip_ratio=rip_ratio,
            realization_rate=self.realization_rate,
            conservative_rip_jpy=conservative_rip_jpy,
            sealed_ref_jpy=sealed_ref_jpy,
            net_ev_jpy=net_ev_jpy,
            sealed_net_jpy=sealed_net_jpy,
            roi_pct=roi_pct,
            rating=rating,
        )
