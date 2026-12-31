from __future__ import annotations

import html
import logging
import re

import requests

from src.models import EVEvaluation

logger = logging.getLogger(__name__)

_TIER_LABELS = {
    "TIER_1_READY": "TIER 1 已激活帳號",
    "TIER_2_SUPPORTED": "TIER 2 支援純宅配",
    "TIER_3_NEW_SHOP": "TIER 3 新網店（請確認集運接受度）",
}

_PRICE_SOURCE_LABELS = {
    "snkrdunk": "SNKRDUNK 原封市價",
    "snkrdunk(cached)": "SNKRDUNK 原封市價(快取)",
    "cardrush_fallback": "CardRush 備援市價",
    "cardrush_fallback(cached)": "CardRush 備援市價(快取)",
    "catalog_fallback": "目錄預設參考價",
}


def format_telegram_message(ev: EVEvaluation) -> str:
    """Format an EVEvaluation into a Traditional Chinese Telegram HTML alert."""
    r = ev.raffle
    m = ev.market

    header_icon = "🔥" if ev.rating == "STRONG_BUY" else "✅"
    rating_tag = "強烈推薦必抽" if ev.rating == "STRONG_BUY" else "值得參與抽籤"
    tier_label = _TIER_LABELS.get(r.tier, r.tier)

    box_display = html.escape(f"{r.box.name} ({r.box.code})")
    shop_display = html.escape(r.shop_name)
    shrink_display = html.escape(r.shrink_label)

    if r.deadline_jst and r.deadline_hkt:
        deadline_str = (
            f"{r.deadline_jst.strftime('%Y-%m-%d %H:%M')} (JST) / "
            f"{r.deadline_hkt.strftime('%H:%M')} (HKT)"
        )
    else:
        deadline_str = "未公表（請點擊連結確認）"

    cost_parts = [f"官價 ¥{ev.msrp_jpy:,}"]
    if ev.jp_shipping_jpy > 0:
        cost_parts.append(f"日本運費 ¥{ev.jp_shipping_jpy:,}")
    else:
        cost_parts.append("日本免運")
    cost_parts.append(f"集運 ¥{ev.lotpost_jpy:,}")
    cost_breakdown = " + ".join(cost_parts)

    price_label = _PRICE_SOURCE_LABELS.get(m.price_source, m.price_source)
    net_sign = "+" if ev.net_ev_jpy >= 0 else ""
    roi_sign = "+" if ev.roi_pct >= 0 else ""
    sealed_sign = "+" if ev.sealed_net_jpy >= 0 else ""
    realization_pct = f"{ev.realization_rate * 100:.1f}%"

    safe_url = html.escape(r.apply_url or "", quote=True)
    link_line = (
        f'🔗 <a href="{safe_url}">立即前往登記抽籤</a>'
        if safe_url
        else "🔗 請手動前往該店鋪官網確認抽籤連結"
    )

    lines = [
        f"{header_icon} <b>【PTCG 官價純宅配抽籤警報｜{html.escape(rating_tag)}】</b>",
        f"📦 <b>卡盒</b>：ポケモンカードゲーム {box_display}",
        f"🏪 <b>平台</b>：{shop_display} 【{html.escape(tier_label)}】",
        f"🚚 <b>配送與封膜</b>：{shrink_display}",
        f"⏰ <b>截止時間</b>：{html.escape(deadline_str)}",
        "",
        "💰 <b>成本與拆盒 EV 估算</b>：",
        f"• 落地總成本：¥{ev.landed_cost_jpy:,}（{html.escape(cost_breakdown)}）",
        f"• {html.escape(price_label)}：¥{m.market_price_jpy:,}",
        (
            f"• 拆盒保守變現 ({realization_pct} × 係數 {ev.rip_ratio:.2f})："
            f"<b>¥{ev.conservative_rip_jpy:,}</b>"
            f"（淨 EV：<b>{net_sign}¥{ev.net_ev_jpy:,} / {roi_sign}{ev.roi_pct:.1f}%</b>）"
        ),
        f"• 原封不拆參考淨值：¥{ev.sealed_ref_jpy:,}（{sealed_sign}¥{ev.sealed_net_jpy:,}）",
        "",
        link_line,
    ]
    return "\n".join(lines)


_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{8,}")


def redact_bot_token(text: str, bot_token: str = "") -> str:
    """Mask Telegram Bot tokens in log strings and exception messages."""
    out = str(text or "")
    if bot_token:
        out = out.replace(bot_token, "***REDACTED***")
    return _BOT_TOKEN_RE.sub("bot***REDACTED***", out)


def send_telegram_message(bot_token: str, chat_id: str, text: str, timeout: int = 15) -> bool:
    """Send an HTML message via Telegram Bot API."""
    if not bot_token or not chat_id:
        logger.warning("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID; skipping send.")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = requests.post(url, json=payload, timeout=timeout)
        if resp.status_code != 200:
            logger.error(
                "Telegram API HTTP %s: %s",
                resp.status_code,
                redact_bot_token(resp.text[:300], bot_token),
            )
            return False
        data = resp.json()
        if not data.get("ok"):
            logger.error("Telegram API returned ok=false: %s", redact_bot_token(str(data), bot_token))
            return False
        return True
    except requests.RequestException as exc:
        logger.error("Failed to send Telegram message: %s", redact_bot_token(str(exc), bot_token))
        return False
