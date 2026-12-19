# 台股盤前＋模擬室 PWA

把「開盤前15分鐘」與「模擬室」兩個空間的核心功能重寫成的純前端 PWA，可加到手機主畫面。
固定連結（GitHub Pages 開啟後）：https://gene1224520-source.github.io/taiwan-stock-pwa/

## 功能

- **盤前判讀**：美股 Nasdaq/Dow、VIX、台指期夜盤（後台抓期交所 MIS 盤後行情 TX 近月，標日期/時間；只計目標歸屬日，舊資料標已過期不計票）；試撮漲跌家數抓不到，誠實標示「抓不到・不計票」，不拿舊資料充數。
- **選股清單**：條件 MA5>MA20、成交量佔股本>5%、5日均量>8,000張、股價>50元，含支撐/壓力（撐壓只選距基準價 ±8% 內，含邊界，超出不顯示也不觸發）。後台自己抓證交所/櫃買收盤與公司基本資料全市場篩選，最新清單基準日為最新收盤日、給下一交易日用；撐壓只用基準日（含）以前日K。
- **模擬室**：標的與撐壓只能用模擬日前一交易日（含）以前資料，清單基準日必須恰好是前一交易日（模擬 12/16 只能用 12/15 以前），更早的舊清單不模擬、不顯示損益；可選近一個月日期模擬（後台預算、只讀試算）。撐壓 ±8% 內才觸發；09:25–10:30 觸支撐做多1張、觸壓力做空1張（09:25前觸碰不算、須回到另一側再觸碰；10:30後不進場只等出場）；停利賺2.5%與碰均價線VWAP取賺較多者；停損虧2%（無均線停損）；收盤平倉。手續費群益2折（買賣各0.0285%、最低20元），證交稅0.15%。顯示基準日/檔數/逐筆/被擋/勝敗與勝率。

## 資料來源與限制

- Yahoo Finance chart API（美股、VIX、個股1分鐘K）、TWSE MIS 公開行情（現價）。
- 這些來源多半沒有 CORS 標頭，瀏覽器直連常被擋；頁面會依序嘗試直連與公開 CORS proxy（allorigins、codetabs）。
  **風險**：公開 proxy 是第三方服務，可能延遲、限流、失效，理論上也能看到請求內容；本頁請求不含任何個人資料或金鑰。抓不到時頁面誠實標示，不編造數字。
- 行情可能延遲，分時判定約1分鐘粒度，純模擬不保證實際成交，不給買賣建議。

## 無 API Key

本專案不含任何 API Key、token 或個人資料。原空間本來就用公開行情，沒有使用永豐 Shioaji Key；分享版同樣不包任何金鑰。

## 如何更新

- 選股清單由後台 `scripts/update_data.py` 自抓重算，不要手改 `data.json` 清單；`python3 scripts/update_data.py --sim-date YYYY-MM-DD` 可試算任一模擬日（基準自動取前一交易日）。
- 更新程式：直接改 `index.html`；改版時把 `sw.js` 的 `CACHE` 版本號 +1，讓手機抓新版。
- 版本管理：所有變更走 Git commit / push 到 `main`。

## 本機測試

```bash
cd taiwan-stock-pwa
python3 -m http.server 8000
# 開 http://localhost:8000
```

## 後台自動更新（GitHub Actions）

瀏覽器直連 TWSE/Yahoo 會被 CORS 擋，改由 `.github/workflows/update-data.yml` 在交易日台北時間 08:40 / 09:30 / 10:30 / 13:35 / 15:20（GitHub cron 為 UTC 且可能延遲）跑 `scripts/update_data.py`（標準庫、無 API Key），抓美股/VIX、全市場篩選前一交易日清單與最新清單、1 分鐘 K 判定模擬、逐次補齊近一個月日期模擬，寫回 `data.json` 並 commit。頁面只讀 `data.json`，更新按鈕重新讀取（cache-bust）。也可在 repo 的 Actions 頁面手動 Run workflow。台指期夜盤優先抓期交所 MIS 盤後行情（getQuoteList MarketType=1、TX 近月，常回 520 會重試），fallback 期交所盤後報表/OpenAPI 盤後列；只計目標歸屬日，舊資料標已過期不計票，抓不到寫 null；試撮公開來源抓不到，標示不計票；root `rows` 是最新收盤基準清單（給下一交易日），`sim.listRows` 是模擬日用的前一交易日清單，兩者分開；舊清單標 `stale_list` 不顯示損益。
