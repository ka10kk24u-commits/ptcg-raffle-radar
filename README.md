# PTCG Japan Online Raffle Radar & Rip-EV Analyzer (`ptcg-raffle-radar`)

自動監控日本寶可夢卡牌原價卡盒線上抽籤（`cardchusen.com/pokeka` 與 `pokeca-chusen-navi.com/lottery/`），嚴格過濾僅限實體門市取貨的場次、保留純宅配（含撕膜版）寄往東京足立倉（Lotpost），並結合 SNKRDUNK（CardRush 備援）行情計算「拆盒開包保守變現期望值（Rip-EV）」，透過 GitHub Actions 每 2 小時推播至 Telegram。

---

## 核心特色

1. **雙源情報整合與跨站去重**：同時抓取 `cardchusen.com/pokeka` 與 `pokeca-chusen-navi.com/lottery/`，以 `(卡盒代號, 平台, 截止日期)` 生成 SHA-256 指紋去重，並自動優先保留官網直達申請連結。
2. **配送與封膜解耦過濾**：
   - 100% 排除 `店舗受取`、`店頭抽選`、`店頭で購入`、`来店` 等實體門市限領活動。
   - 保留並標記接受拆盒的純宅配撕膜版（`シュリンクなし` / `シュリンク剥がし` -> `📦 撕膜版（適合拆盒）`）。
3. **雙軌 Rip-EV 估值引擎**：
   - `落地總成本 = 官方定價 + 日本國內運費(滿額免運店為 ¥0，其餘 ¥660) + Lotpost 分攤集運費(¥650)`
   - `拆盒保守變現 = 市場原封盒價 × 開包折算係數 (rip_ratio) × 0.775 (75%–80% 變現中位數)`
   - 自動分級為 `STRONG_BUY`（淨 EV ≥ +¥1,500）、`WORTH_ENTERING`（淨 EV ≥ +¥300 或原盒參考淨值 ≥ +¥2,000）與 `SKIP`。
4. **抗封鎖行情管線**：優先查詢 SNKRDUNK API 並快取 6 小時；若遇 403/429 自動降級為 CardRush 公開售價或目錄參考價。

---

## 本地安裝與測試

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 執行單元測試:
.\.venv\Scripts\python.exe -m pytest -v
# 執行即時 Dry-Run 驗收（不發送 TG，不寫入 state.json）:
.\.venv\Scripts\python.exe -m src.main --dry-run
```

---

## GitHub Actions 自動化部署

1. 將此專案推送至你的 GitHub Repository。
2. 前往 **Settings → Secrets and variables → Actions**，新增兩個 Repository Secrets：
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. 前往 **Settings → Actions → General → Workflow permissions**，選擇 **Read and write permissions**（讓 GitHub Actions 可以自動 Commit 更新 `data/state.json` 與 `data/raffle_log.csv`）。
4. 排程為 `15 */2 * * *`（每 2 小時執行一次），亦可於 Actions 分頁手動觸發 `workflow_dispatch`（可勾選 `dry_run` 測試）。

---

## 新增追蹤卡盒

編輯 [`config/boxes_catalog.json`](config/boxes_catalog.json)，依現有格式加入新彈數的 `code`、`name`、`aliases`、`cardchusen_slug`、`msrp_jpy`、`snkrdunk_id`（可設為 `null` 自動搜尋）、`rip_ratio` 與 `fallback_market_jpy` 即可。
