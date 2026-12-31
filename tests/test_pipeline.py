from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from src.analyzer.ev_calculator import EVCalculator
from src.analyzer.filter_engine import FilterEngine
from src.main import load_boxes_catalog, load_rules, load_state, run_pipeline
from src.models import BoxSpec, EVEvaluation, FilteredRaffle, MarketPrice, RaffleItem
from src.notifier.telegram_bot import format_telegram_message
from src.scrapers.cardchusen import parse_cardchusen_html
from src.scrapers.http_client import HttpRequestError
from src.scrapers.market_pricer import (
    MarketPricer,
    parse_cardrush_html,
    parse_snkrdunk_sales_history_json,
)
from src.scrapers.pokeca_navi import parse_pokeca_navi_deadline, parse_pokeca_navi_html

JST = ZoneInfo("Asia/Tokyo")
ROOT = Path(__file__).resolve().parent.parent
RULES = load_rules(ROOT / "config" / "rules.yaml")
BOXES = load_boxes_catalog(ROOT / "config" / "boxes_catalog.json")
FIXED_NOW = datetime(2026, 12, 16, 14, 0, tzinfo=JST)


def test_instore_pickup_items_100_percent_excluded() -> None:
    engine = FilterEngine(RULES, BOXES)
    future_dl = FIXED_NOW + timedelta(days=2)

    raw_items = [
        # 1. Explicit GEO 店舗受取
        RaffleItem(
            source="cardchusen",
            box_title="ポケモンカードゲーム 30th CELEBRATION 1BOX",
            shop_name="GEO",
            delivery_type_raw="GEOアプリ店舗 | 店舗受取 | オンライン抽選",
            apply_url="https://geo-online.co.jp/store-lottery",
            deadline=future_dl,
            pack_slug="30th-celebration",
            lottery_type="online",
        ),
        # 2. Cardchusen LivePocket online-application but in-store purchase/pickup
        RaffleItem(
            source="cardchusen",
            box_title="ポケモンカードゲーム MEGA 拡張パック「30th CELEBRATION」1BOX（7,200円税込・シュリンクを剥がしてのお渡し）抽選販売",
            shop_name="ふるいちイオンモール幕張新都心店",
            delivery_type_raw="オンライン | 会員 本人確認 | Livepocket WEB抽選（応募は無料・当選後に店頭で購入）",
            apply_url="https://livepocket.jp/e/en8jc",
            deadline=future_dl,
            pack_slug="30th-celebration",
            lottery_type="online",
            area="chiba",
        ),
        # 3. TSUTAYA 店頭QR抽選
        RaffleItem(
            source="cardchusen",
            box_title="ポケモンカードゲーム MEGA 拡張パック「30th CELEBRATION」1BOX（再販・店頭QR抽選・税込7,200円）",
            shop_name="TSUTAYA福井高柳店",
            delivery_type_raw="店頭QR抽選 | area:fukui",
            apply_url="https://example.com/tsutaya",
            deadline=future_dl,
            pack_slug="30th-celebration",
            lottery_type="store",
            area="fukui",
        ),
        # 4. Pokeca-navi finished/waiting-results section should also never parse
    ]

    filtered = engine.process(raw_items, now=FIXED_NOW)
    assert filtered == []


def test_mail_order_unsealed_retained_and_tagged_with_tier() -> None:
    engine = FilterEngine(RULES, BOXES)
    future_dl = FIXED_NOW + timedelta(days=2)

    raw_items = [
        RaffleItem(
            source="pokeca_navi",
            box_title="ヨドバシ・ドット・コム 30th CELEBRATION 1BOX（通販・シュリンクなし）",
            shop_name="ヨドバシ・ドット・コム",
            delivery_type_raw="通販で受け取る抽選 | 通販完結 | シュリンクなし配送",
            apply_url="https://www.yodobashi.com/lottery",
            deadline=future_dl,
        ),
        RaffleItem(
            source="cardchusen",
            box_title="ポケモンカードゲーム スカーレット&バイオレット ハイクラスパック「テラスタルフェスex」BOX（シュリンク剥がし・配送）",
            shop_name="楽天ブックス",
            delivery_type_raw="通販完結 | 配送 | シュリンク剥がし",
            apply_url="https://books.rakuten.co.jp/lottery",
            deadline=future_dl,
            pack_slug="terastal-fes-ex",
        ),
    ]

    filtered = engine.process(raw_items, now=FIXED_NOW)
    assert len(filtered) == 2

    by_shop = {r.canonical_shop: r for r in filtered}
    assert by_shop["rakuten-books"].tier == "TIER_1_READY"
    assert by_shop["rakuten-books"].shrink_status == "NO_SHRINK"
    assert "撕膜版（適合拆盒）" in by_shop["rakuten-books"].shrink_label

    assert by_shop["yodobashi"].tier == "TIER_2_SUPPORTED"
    assert by_shop["yodobashi"].shrink_status == "NO_SHRINK"
    assert "撕膜版（適合拆盒）" in by_shop["yodobashi"].shrink_label


def test_ev_calculator_math_and_ratings() -> None:
    calc = EVCalculator(RULES)
    box_m6a = next(b for b in BOXES if b.code == "M6a")
    box_m7 = next(b for b in BOXES if b.code == "M7")
    box_sv9 = next(b for b in BOXES if b.code == "SV9")
    future_dl = FIXED_NOW + timedelta(days=1)

    # Case 1: Free shipping (rakuten-books), M6a rip_ratio=0.78, market=18100 -> STRONG_BUY
    r_strong = FilteredRaffle(
        raffle_key="k1",
        source="cardchusen",
        box=box_m6a,
        box_title_raw="30th CELEBRATION BOX",
        shop_name="楽天ブックス",
        canonical_shop="rakuten-books",
        tier="TIER_1_READY",
        delivery_status="MAIL_ORDER",
        shrink_status="NO_SHRINK",
        shrink_label="純宅配寄足立倉｜📦 撕膜版（適合拆盒）",
        deadline_jst=future_dl,
        deadline_hkt=future_dl.astimezone(ZoneInfo("Asia/Hong_Kong")),
        apply_url="https://books.rakuten.co.jp/test",
    )
    mp_m6a = MarketPrice(box_code="M6a", market_price_jpy=18100, price_source="snkrdunk")
    ev_strong = calc.evaluate(r_strong, mp_m6a)
    assert ev_strong.jp_shipping_jpy == 0
    assert ev_strong.landed_cost_jpy == 7200 + 0 + 650  # 7850
    assert ev_strong.conservative_rip_jpy == round(18100 * 0.78 * 0.775)  # 10941
    assert ev_strong.sealed_ref_jpy == round(18100 * 0.775)  # 14028
    assert ev_strong.net_ev_jpy == 10941 - 7850  # +3091
    assert ev_strong.rating == "STRONG_BUY"

    # Case 2: Standard shipping (660 JPY), M7 market=6199 -> SKIP
    r_skip = FilteredRaffle(
        raffle_key="k2",
        source="cardchusen",
        box=box_m7,
        box_title_raw="ハドウシーカー BOX",
        shop_name="ToyShop POTATO KING",
        canonical_shop="toyshop-potato-king",
        tier="TIER_3_NEW_SHOP",
        delivery_status="MAIL_ORDER",
        shrink_status="UNKNOWN",
        shrink_label="純宅配寄足立倉｜📦 封膜未標註（可拆盒）",
        deadline_jst=future_dl,
        deadline_hkt=future_dl.astimezone(ZoneInfo("Asia/Hong_Kong")),
        apply_url="https://potatoking.base.shop/test",
    )
    mp_m7 = MarketPrice(box_code="M7", market_price_jpy=6199, price_source="snkrdunk")
    ev_skip = calc.evaluate(r_skip, mp_m7)
    assert ev_skip.jp_shipping_jpy == 660
    assert ev_skip.landed_cost_jpy == 6000 + 660 + 650  # 7310
    assert ev_skip.conservative_rip_jpy == round(6199 * 0.68 * 0.775)  # 3267
    assert ev_skip.net_ev_jpy == 3267 - 7310
    assert ev_skip.rating == "SKIP"

    # Case 3: Sealed override triggers WORTH_ENTERING when sealed_net >= 2000 even if rip net_ev < 300
    r_worth = FilteredRaffle(
        raffle_key="k3",
        source="cardchusen",
        box=box_sv9,
        box_title_raw="バトルパートナーズ BOX",
        shop_name="Amazon.co.jp",
        canonical_shop="amazon",
        tier="TIER_1_READY",
        delivery_status="MAIL_ORDER",
        shrink_status="WITH_SHRINK",
        shrink_label="純宅配寄足立倉｜✨ 帶膜原盒",
        deadline_jst=future_dl,
        deadline_hkt=future_dl.astimezone(ZoneInfo("Asia/Hong_Kong")),
        apply_url="https://www.amazon.co.jp/dp/test",
    )
    # market=11000 -> sealed_ref=8525, cost=6050 -> sealed_net=2475 >= 2000; rip=5797 -> net_ev=-253
    mp_sv9 = MarketPrice(box_code="SV9", market_price_jpy=11000, price_source="snkrdunk")
    ev_worth = calc.evaluate(r_worth, mp_sv9)
    assert ev_worth.net_ev_jpy < 300
    assert ev_worth.sealed_net_jpy >= 2000
    assert ev_worth.rating == "WORTH_ENTERING"


def test_cross_source_dedup_prefers_direct_url() -> None:
    engine = FilterEngine(RULES, BOXES)
    dl_cc = datetime(2026, 12, 20, 23, 59, tzinfo=JST)
    dl_pn = datetime(2026, 12, 20, 23, 59, tzinfo=JST)

    raw_items = [
        RaffleItem(
            source="pokeca_navi",
            box_title="楽天ブックス 30th CELEBRATION BOX",
            shop_name="楽天ブックス",
            delivery_type_raw="通販で受け取る抽選 | 通販完結",
            apply_url="https://x.com/pokeca_info/status/12345",
            deadline=dl_pn,
        ),
        RaffleItem(
            source="cardchusen",
            box_title="30th CELEBRATION 1BOX（シュリンクなし）",
            shop_name="楽天ブックス",
            delivery_type_raw="通販完結 | 配送",
            apply_url="https://books.rakuten.co.jp/event/lottery/m6a",
            deadline=dl_cc,
            pack_slug="30th-celebration",
        ),
    ]

    filtered = engine.process(raw_items, now=FIXED_NOW)
    assert len(filtered) == 1
    assert filtered[0].apply_url == "https://books.rakuten.co.jp/event/lottery/m6a"
    assert filtered[0].shrink_status == "NO_SHRINK"
    assert set(filtered[0].merged_sources) == {"pokeca_navi", "cardchusen"}


def test_deadline_filtering_and_year_rollover_parsing() -> None:
    engine = FilterEngine(RULES, BOXES)
    raw_items = [
        # Expired
        RaffleItem(
            source="cardchusen",
            box_title="30th CELEBRATION BOX",
            shop_name="あみあみ",
            delivery_type_raw="通販完結",
            apply_url="https://www.amiami.jp/expired",
            deadline=FIXED_NOW - timedelta(minutes=5),
        ),
        # Less than 30 minutes remaining -> dropped
        RaffleItem(
            source="cardchusen",
            box_title="30th CELEBRATION BOX",
            shop_name="楽天ブックス",
            delivery_type_raw="通販完結",
            apply_url="https://books.rakuten.co.jp/soon",
            deadline=FIXED_NOW + timedelta(minutes=25),
        ),
        # More than 30 minutes remaining -> kept
        RaffleItem(
            source="cardchusen",
            box_title="30th CELEBRATION BOX",
            shop_name="Amazon.co.jp",
            delivery_type_raw="通販完結",
            apply_url="https://www.amazon.co.jp/valid",
            deadline=FIXED_NOW + timedelta(minutes=45),
        ),
    ]
    filtered = engine.process(raw_items, now=FIXED_NOW)
    assert len(filtered) == 1
    assert filtered[0].canonical_shop == "amazon"

    # Year-rollover check: on Dec 28, "12/20 10:00〜1/5 23:59" resolves to Jan 5 next year
    dec_now = datetime(2026, 12, 28, 12, 0, tzinfo=JST)
    parsed = parse_pokeca_navi_deadline("12/20 10:00〜1/5 23:59", now=dec_now)
    assert parsed == datetime(2027, 1, 5, 23, 59, tzinfo=JST)


def test_market_pricer_snkrdunk_and_403_cardrush_fallback() -> None:
    box_sv8a = next(b for b in BOXES if b.code == "SV8a")

    # 1. Verify sales-history ignores multi-box entries and computes median of 1-box sales
    history_payload = {
        "history": [
            {"price": 17000, "size": "1個"},
            {"price": 51000, "size": "3個セット"},  # must ignore!
            {"price": 17200, "size": "1個"},
            {"price": 16800, "size": "1個"},
            {"price": 340000, "size": "1カートン"},  # must ignore!
        ]
    }
    assert parse_snkrdunk_sales_history_json(history_payload) == 17000

    # 2. Verify CardRush parser ignores 〔状態A-〕 / 〔状態B〕 and extracts mint sealed box price
    cardrush_html = """
    <ul>
      <li class="list_item_cell">
        <p class="item_name"><span class="goods_name">〔状態A-〕ハイクラスパック『テラスタルフェスex』(SV8a)【未開封BOX】{-}</span></p>
        <div class="price"><p class="selling_price"><span class="figure">16,500円</span></p></div>
      </li>
      <li class="list_item_cell">
        <p class="item_name"><span class="goods_name">ハイクラスパック『テラスタルフェスex』(SV8a)【未開封BOX】{-}</span></p>
        <div class="price"><p class="selling_price"><span class="figure">19,800円</span></p></div>
      </li>
    </ul>
    """
    assert parse_cardrush_html(cardrush_html) == 19800

    # 3. Verify MarketPricer automatically falls back to CardRush on SNKRDUNK HTTP 403
    mock_client = MagicMock()

    def fake_get_json(url: str, **kwargs):
        raise HttpRequestError(url, status_code=403, message="Cloudflare 403")

    def fake_get_text(url: str, **kwargs):
        if "cardrush-pokemon.jp" in url:
            return cardrush_html
        raise AssertionError(f"Unexpected URL: {url}")

    mock_client.get_json.side_effect = fake_get_json
    mock_client.get_text.side_effect = fake_get_text

    pricer = MarketPricer(mock_client, price_cache={})
    mp = pricer.get_market_price(box_sv8a)
    assert mp.price_source == "cardrush_fallback"
    assert mp.market_price_jpy == 19800


def test_telegram_html_escaping_and_formatting() -> None:
    calc = EVCalculator(RULES)
    box_m6a = next(b for b in BOXES if b.code == "M6a")
    dl = datetime(2026, 12, 20, 23, 59, tzinfo=JST)
    raffle = FilteredRaffle(
        raffle_key="abc123",
        source="cardchusen",
        box=box_m6a,
        box_title_raw="30th CELEBRATION",
        shop_name="Shop <A&B>",
        canonical_shop="rakuten-books",
        tier="TIER_1_READY",
        delivery_status="MAIL_ORDER",
        shrink_status="NO_SHRINK",
        shrink_label="純宅配寄足立倉｜📦 撕膜版（適合拆盒）",
        deadline_jst=dl,
        deadline_hkt=dl.astimezone(ZoneInfo("Asia/Hong_Kong")),
        apply_url="https://example.com/lottery?a=1&b=2",
    )
    mp = MarketPrice(box_code="M6a", market_price_jpy=18100, price_source="snkrdunk")
    ev = calc.evaluate(raffle, mp)
    msg = format_telegram_message(ev)

    assert "Shop &lt;A&amp;B&gt;" in msg
    assert 'href="https://example.com/lottery?a=1&amp;b=2"' in msg
    assert "30th CELEBRATION (M6a)" in msg
    assert "📦 撕膜版（適合拆盒）" in msg
    assert "2026-12-20 23:59 (JST) / 22:59 (HKT)" in msg
    assert "SNKRDUNK 原封市價" in msg


def test_html_parsers_and_offline_dry_run_preserves_state(tmp_path: Path) -> None:
    # Copy config and clean data to tmp_path so real data/state.json is never touched
    cfg_dir = tmp_path / "config"
    dt_dir = tmp_path / "data"
    shutil.copytree(ROOT / "config", cfg_dir)
    dt_dir.mkdir(parents=True)
    initial_state = {"last_run_at": None, "notified_raffles": {}, "price_cache": {}}
    (dt_dir / "state.json").write_text(json.dumps(initial_state), encoding="utf-8")

    # Verify cardchusen HTML parser + pokeca-navi HTML parser on realistic snippets
    cc_html = """
    <html><body>
      <script type="application/json" data-method-catalog>
        {"k0": {"cta-url": "https://potatoking.base.shop/items/1", "lot-label": "オンライン", "method-label": "BASE ショップの抽選販売", "method": "当選ならそのまま商品が発送される", "method-note": "送料別"}}
      </script>
      <article class="board-row board-card" data-card data-category="pokemon" data-lottery-type="online" data-pack="30th-celebration" data-area="" data-entry-end="2026-12-20T23:59:00+09:00">
        <p class="board-card__store" title="ポケモンカードゲーム MEGA 拡張パック 30th CELEBRATION 1BOX">ToyShop POTATO KING</p>
        <a class="board-card__cta" href="https://potatoking.base.shop/items/1">応募</a>
        <button data-method-key="k0">応募方法をみる</button>
      </article>
    </body></html>
    """
    cc_items = parse_cardchusen_html(cc_html)
    assert len(cc_items) == 1
    assert cc_items[0].shop_name == "ToyShop POTATO KING"

    pn_html = """
    <div class="entry-content">
      <h2>受付中・今すぐ確認</h2>
      <h3>通販で受け取る抽選（1件）</h3>
      <article class="pk-info-card" data-lottery-id="rakuten-m6a">
        <div class="pk-info-visual"><strong>楽天ブックス</strong><small>30th CELEBRATION BOX</small><em>12/20 23:59まで</em></div>
        <h3 role="heading" aria-level="4">楽天ブックス 30th CELEBRATION 1BOX（シュリンクなし）</h3>
        <div class="pk-condition-tags"><span class="pk-badge">通販完結</span></div>
        <div class="pk-event-facts__row--entry">12/15 10:00〜12/20 23:59</div>
        <div class="pk-card-actions"><a class="pk-action-main" href="https://books.rakuten.co.jp/lottery/m6a">応募する</a></div>
      </article>
      <h2>終了済み・履歴</h2>
      <article class="pk-info-card" data-lottery-id="old-item">
        <div class="pk-info-visual"><strong>あみあみ</strong></div>
        <h3 role="heading" aria-level="4">あみあみ 30th CELEBRATION BOX</h3>
      </article>
    </div>
    """
    pn_items = parse_pokeca_navi_html(pn_html, now=FIXED_NOW)
    assert len(pn_items) == 1  # Finished item ignored
    assert pn_items[0].shop_name == "楽天ブックス"

    summary = run_pipeline(
        dry_run=True,
        no_live_price=True,
        config_dir=cfg_dir,
        data_dir=dt_dir,
        raw_items_override=[*cc_items, *pn_items],
        now=FIXED_NOW,
    )
    assert summary["filtered_count"] == 2
    assert len(summary["simulated_messages"]) == 2
    # Dry-run must NOT mutate state.json
    assert load_state(dt_dir / "state.json") == initial_state


def test_telegram_exception_log_redacts_bot_token(monkeypatch, caplog) -> None:
    import requests as req_lib
    from src.notifier.telegram_bot import redact_bot_token, send_telegram_message

    fake_token = "123456789:ABCDEF_secret_token_999"

    def boom(*args, **kwargs):
        raise req_lib.ConnectionError(
            f"HTTPSConnectionPool: Max retries exceeded with url: /bot{fake_token}/sendMessage"
        )

    monkeypatch.setattr(req_lib, "post", boom)
    with caplog.at_level("ERROR"):
        ok = send_telegram_message(fake_token, "99999", "hello")
    assert ok is False
    assert fake_token not in caplog.text
    assert "***REDACTED***" in caplog.text
    assert fake_token not in redact_bot_token(f"err bot{fake_token}/sendMessage")
