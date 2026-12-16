from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from src.analyzer.ev_calculator import EVCalculator
from src.analyzer.filter_engine import FilterEngine
from src.models import BoxSpec, EVEvaluation, MarketPrice, RaffleItem
from src.notifier.telegram_bot import format_telegram_message, send_telegram_message
from src.scrapers.cardchusen import fetch_cardchusen
from src.scrapers.http_client import PoliteHttpClient
from src.scrapers.market_pricer import MarketPricer
from src.scrapers.pokeca_navi import fetch_pokeca_navi

JST = ZoneInfo("Asia/Tokyo")
logger = logging.getLogger("ptcg_raffle_radar")

CSV_HEADER = [
    "timestamp_jst",
    "raffle_key",
    "source",
    "box_code",
    "box_name",
    "shop_name",
    "tier",
    "delivery_status",
    "shrink_status",
    "deadline_jst",
    "deadline_hkt",
    "msrp_jpy",
    "jp_shipping_jpy",
    "lotpost_jpy",
    "landed_cost_jpy",
    "market_price_jpy",
    "price_source",
    "rip_ratio",
    "conservative_rip_jpy",
    "sealed_ref_jpy",
    "net_ev_jpy",
    "roi_pct",
    "rating",
    "notified",
    "apply_url",
]


def _configure_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def load_rules(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_boxes_catalog(path: Path) -> list[BoxSpec]:
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    boxes: list[BoxSpec] = []
    for entry in raw:
        boxes.append(
            BoxSpec(
                code=str(entry["code"]),
                name=str(entry["name"]),
                aliases=[str(a) for a in entry.get("aliases", [])],
                cardchusen_slug=str(entry.get("cardchusen_slug", "")),
                msrp_jpy=int(entry["msrp_jpy"]),
                snkrdunk_id=int(entry["snkrdunk_id"]) if entry.get("snkrdunk_id") is not None else None,
                snkrdunk_query=str(entry.get("snkrdunk_query", entry["name"])),
                cardrush_query=str(entry.get("cardrush_query", entry["name"])),
                rip_ratio=float(entry.get("rip_ratio", 0.68)),
                fallback_market_jpy=int(entry.get("fallback_market_jpy", entry["msrp_jpy"])),
            )
        )
    return boxes


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"last_run_at": None, "notified_raffles": {}, "price_cache": {}}
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("last_run_at", None)
    data.setdefault("notified_raffles", {})
    data.setdefault("price_cache", {})
    return data


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def prune_notified_raffles(notified: dict[str, Any], now_utc: datetime, max_age_days: int = 30) -> dict[str, Any]:
    cutoff = now_utc - timedelta(days=max_age_days)
    kept: dict[str, Any] = {}
    for key, val in notified.items():
        if not isinstance(val, dict):
            continue
        ts_raw = val.get("notified_at")
        if not ts_raw:
            kept[key] = val
            continue
        try:
            dt = datetime.fromisoformat(str(ts_raw))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                kept[key] = val
        except ValueError:
            kept[key] = val
    return kept


def evaluation_to_csv_row(ev: EVEvaluation, timestamp_jst: str, notified: bool) -> list[Any]:
    r = ev.raffle
    return [
        timestamp_jst,
        r.raffle_key,
        "+".join(r.merged_sources) if r.merged_sources else r.source,
        r.box.code,
        r.box.name,
        r.shop_name,
        r.tier,
        r.delivery_status,
        r.shrink_status,
        r.deadline_jst.strftime("%Y-%m-%d %H:%M") if r.deadline_jst else "",
        r.deadline_hkt.strftime("%Y-%m-%d %H:%M") if r.deadline_hkt else "",
        ev.msrp_jpy,
        ev.jp_shipping_jpy,
        ev.lotpost_jpy,
        ev.landed_cost_jpy,
        ev.market.market_price_jpy,
        ev.market.price_source,
        f"{ev.rip_ratio:.2f}",
        ev.conservative_rip_jpy,
        ev.sealed_ref_jpy,
        ev.net_ev_jpy,
        f"{ev.roi_pct:.1f}",
        ev.rating,
        "YES" if notified else "NO",
        r.apply_url,
    ]


def append_csv_rows(csv_path: Path, rows: list[list[Any]]) -> None:
    if not rows:
        return
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    with csv_path.open("a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(CSV_HEADER)
        writer.writerows(rows)


def run_pipeline(
    *,
    dry_run: bool = False,
    no_live_price: bool = False,
    refresh_prices: bool = False,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
    raw_items_override: list[RaffleItem] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute full scraping, filtering, pricing, EV evaluation, and notification pipeline."""
    root_dir = Path(__file__).resolve().parent.parent
    cfg_dir = config_dir or (root_dir / "config")
    dt_dir = data_dir or (root_dir / "data")

    rules = load_rules(cfg_dir / "rules.yaml")
    boxes = load_boxes_catalog(cfg_dir / "boxes_catalog.json")
    state_path = dt_dir / "state.json"
    csv_path = dt_dir / "raffle_log.csv"
    state = load_state(state_path)

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_jst = now_utc.astimezone(JST)
    timestamp_jst = now_jst.strftime("%Y-%m-%d %H:%M:%S")

    scrape_client = PoliteHttpClient(min_delay=0.2, max_delay=0.5, timeout=30)
    price_client = PoliteHttpClient(min_delay=1.5, max_delay=3.5, timeout=20)

    raw_items: list[RaffleItem] = []
    if raw_items_override is not None:
        raw_items = list(raw_items_override)
    else:
        try:
            cc_items = fetch_cardchusen(scrape_client)
            logger.info("Fetched %d items from cardchusen.com/pokeka", len(cc_items))
            raw_items.extend(cc_items)
        except Exception as exc:
            logger.error("Failed to fetch cardchusen.com/pokeka: %s", exc)

        try:
            pn_items = fetch_pokeca_navi(scrape_client, now=now_jst)
            logger.info("Fetched %d items from pokeca-chusen-navi.com/lottery/", len(pn_items))
            raw_items.extend(pn_items)
        except Exception as exc:
            logger.error("Failed to fetch pokeca-chusen-navi.com/lottery/: %s", exc)

    filter_engine = FilterEngine(rules, boxes)
    filtered = filter_engine.process(raw_items, now=now_jst)
    logger.info("Filtered down to %d mail-order active raffles (from %d raw)", len(filtered), len(raw_items))

    ttl_hours = int((rules.get("cache") or {}).get("price_ttl_hours", 6))
    pricer = MarketPricer(
        price_client,
        price_cache=state["price_cache"],
        ttl_hours=ttl_hours,
        no_live_price=no_live_price,
    )

    prices_by_code: dict[str, MarketPrice] = {}
    for raffle in filtered:
        if raffle.box.code not in prices_by_code:
            prices_by_code[raffle.box.code] = pricer.get_market_price(
                raffle.box, force_refresh=refresh_prices
            )

    calculator = EVCalculator(rules)
    evaluations: list[EVEvaluation] = [
        calculator.evaluate(raffle, prices_by_code[raffle.box.code]) for raffle in filtered
    ]

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    notified_map: dict[str, Any] = state["notified_raffles"]
    csv_rows: list[list[Any]] = []
    sent_count = 0
    simulated_messages: list[str] = []

    for ev in evaluations:
        key = ev.raffle.raffle_key
        already_notified = key in notified_map
        is_alertable = ev.rating in ("STRONG_BUY", "WORTH_ENTERING")
        did_notify = False

        if is_alertable and not already_notified:
            msg = format_telegram_message(ev)
            if dry_run:
                simulated_messages.append(msg)
                did_notify = True
            else:
                if send_telegram_message(bot_token, chat_id, msg):
                    notified_map[key] = {
                        "notified_at": now_utc.isoformat(),
                        "box_code": ev.raffle.box.code,
                        "shop_name": ev.raffle.shop_name,
                        "rating": ev.rating,
                    }
                    did_notify = True
                    sent_count += 1

        csv_rows.append(evaluation_to_csv_row(ev, timestamp_jst, did_notify or already_notified))

    if dry_run:
        print(f"\n=== DRY-RUN SUMMARY ({timestamp_jst} JST) ===")
        print(f"Raw items: {len(raw_items)} | Filtered mail-order items: {len(evaluations)}")
        print(f"Alertable new raffles: {len(simulated_messages)}")
        for i, ev in enumerate(evaluations, 1):
            r = ev.raffle
            dl = r.deadline_jst.strftime("%m/%d %H:%M") if r.deadline_jst else "TBD"
            print(
                f"  [{i}] {ev.rating:14s} | {r.box.code:5s} {r.box.name} | "
                f"{r.shop_name} ({r.tier}) | {r.shrink_status} | DL={dl} | "
                f"Cost=¥{ev.landed_cost_jpy:,} | Mkt=¥{ev.market.market_price_jpy:,} ({ev.market.price_source}) | "
                f"RipEV={ev.net_ev_jpy:+,} ({ev.roi_pct:+.1f}%)"
            )
        if simulated_messages:
            print("\n=== SIMULATED TELEGRAM MESSAGES ===")
            for idx, msg in enumerate(simulated_messages, 1):
                print(f"\n--- Message {idx} ---\n{msg}")
        print("\n=== CSV PREVIEW (header + rows) ===")
        print(",".join(CSV_HEADER))
        for row in csv_rows:
            print(",".join(str(x) for x in row))
    else:
        append_csv_rows(csv_path, csv_rows)
        state["notified_raffles"] = prune_notified_raffles(notified_map, now_utc)
        state["last_run_at"] = now_utc.isoformat()
        save_state(state_path, state)

    return {
        "raw_count": len(raw_items),
        "filtered_count": len(evaluations),
        "evaluations": evaluations,
        "sent_count": sent_count,
        "simulated_messages": simulated_messages,
        "csv_rows": csv_rows,
    }


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="PTCG Japan Online Raffle Radar & Rip-EV Analyzer")
    parser.add_argument("--dry-run", action="store_true", help="Run full pipeline without sending TG or mutating state")
    parser.add_argument("--no-live-price", action="store_true", help="Use catalog fallback prices without live HTTP lookups")
    parser.add_argument("--refresh-prices", action="store_true", help="Ignore cached market prices and refresh live")
    parser.add_argument("--config-dir", type=Path, default=None, help="Override config directory path")
    parser.add_argument("--data-dir", type=Path, default=None, help="Override data directory path")
    args = parser.parse_args(argv)

    run_pipeline(
        dry_run=args.dry_run,
        no_live_price=args.no_live_price,
        refresh_prices=args.refresh_prices,
        config_dir=args.config_dir,
        data_dir=args.data_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
