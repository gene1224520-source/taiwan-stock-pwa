#!/usr/bin/env python3
"""後台抓公開行情寫入 data.json（GitHub Actions 定時跑，無 API Key）。

來源：Yahoo Finance chart API（美股/VIX/台股）；台指期夜盤優先抓期交所 MIS
盤後行情（mis.taifex.com.tw getQuoteList MarketType=1，TX 近月，常回 520 需重試），
fallback 期交所「期貨每日交易行情查詢」盤後報表與 OpenAPI DailyMarketReportFut 盤後列。
夜盤日期驗證：只計目標歸屬日（15:00後=今天、其餘=昨天，週末推回週五），
其他日期標 stale 已過期不計票。抓不到寫 null，不編數字。

選股與模擬（2026-12-19 規則）：後台自己抓證交所/櫃買收盤與公司基本資料
全市場篩選（MA5>MA20、量佔股本>5%、5日均量>8,000張、股價>50）。
標的與撐壓只能用模擬日前一交易日（含）以前的日K：模擬 12/16 就只能用
12/15 以前，清單基準日必須恰好是模擬日前一交易日，更早的舊清單不模擬、
標 stale_list 且不顯示損益。撐壓近20日大量K前3/近30日多次碰觸、
只選距基準價 ±8% 內（含邊界）。root rows 是最新收盤基準清單（給下一
交易日），sim.listRows 是模擬日用的前一交易日清單，兩者分開不互相污染。
historySims 保存近一個月所有交易日日期模擬（只讀試算，一次補齊），不覆寫正式；抓不到的日期寫入 historyUnavailable 標原因，不造假。

盤中趨勢 trend：Yahoo ^TWII 1分鐘K＋證交所 MI_5MINS 累積成交金額估算
均價線VWAP與量能速率、MI_INDEX 上市漲跌家數、期交所 MIS 台指期價差；
指數漲跌幅的昨收抓 ^TWII 日K取 trend day 之前最後一個收盤
（不用 1分鐘K meta 的 chartPreviousClose，清晨跑會抓到錯誤昨收），
抓不到 pct 寫 null。訊號抓不到寫 null 不計分。這是定時快照，不是即時行情。

v4＋前高前收補位・弱勢開高改多（碰兩次不破）・跳動對齊・停利2.5%・每筆額度30萬・
進場09:25–10:30；2026-12-30起試行C2：前高補位壓力做空貼均價線（低於均價線<0.5%）才擋，≥0.5%放行：做多只做支撐距基準收盤 -5%<距離<=-3%（恰-5%不做、
恰-3%可做），區間外觸碰被擋、不消耗額度。撐壓第三層補位：大量K與
多次碰觸仍缺壓力時，用基準日最高價（須>基準收盤且≤+8%）標「前高補位」；
缺支撐時用基準日前一交易日收盤（須<基準收盤且≥-8%）標「前收補位」；
缺邊才補、已有不動。v4 武裝：開高越壓力不空，須先有整根 1 分K 完全在
壓力下方、再往上觸碰才做空；開低破支撐對稱，須整根完全在支撐上方再
往下觸碰才做多；09:25 前觸碰不算。弱勢開高改多（碰兩次不破）：加權指數09:25跌幅≤-1%（Yahoo ^TWII 1分K、延遲約20分）且個股09:00–09:25前最高>壓力×1.03→當日不空、壓力轉支撐；第一次回碰先判原VWAP做多路，被擋後須整根離開壓力上方且不破壓力-1%，第二次回碰以壓力價做多；出場停利2.5%/碰VWAP取較優、停損2%。進出場價對齊台股跳動單位。試行C2自2026-12-30起（今日回算，取代試行C）：前高補位壓力做空僅在進場價低於均價線不到0.5%時擋下。
日期模擬以新版重算並標 strategyVersion=v4-prevfill-weakflip-touchtwice-trialC2-300k
（每筆額度30萬：張數=max(1,floor(300000/(進場價*1000)))，50元6張、
150元2張、150元以上1張，同日多筆疊加），歷史正式結算不在此回算，
日期模擬損益為30萬口徑試算。
均線方向過濾（VWAP direction filter）：做多觸支撐需進場價 >= VWAP 或在
VWAP 下方 0.5% 內，且目前 VWAP 高於 10 分鐘前；做空觸壓力需進場價
< VWAP，且目前 VWAP 低於 10 分鐘前。被擋觸碰不消耗當日一筆額度，
價格須回到撐壓另一側再觸碰才重判；被擋明細（時間/方向/觸價/VWAP/
原因）與 filteredCount 寫入 data.json 的 sim。
"""
import concurrent.futures, http.client, http.cookiejar, json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta, date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data.json")
TPE = timezone(timedelta(hours=8))
FEE, TAX = 0.000285, 0.0015  # 群益2折、當沖證交稅0.15%
STRATEGY_VERSION = "v4-prevfill-weakflip-touchtwice-trialC2-300k"  # v4＋前高前收補位・弱勢開高改多（碰兩次不破）・跳動對齊・試行C2貼均價線才擋・停利2.5%・每筆30萬・09:25–10:30
TRIAL_C2_FROM = "2026-12-30"  # 試行C2生效日（今日回算）：前高補位做空貼均價線<0.5%才擋
CAPITAL_PER_TRADE = 300_000  # 每筆額度30萬（2026-12-24採用，正式自2026-12-28）


def yahoo(symbol, range_="5d", interval="1d"):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + f"?range={range_}&interval={interval}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)["chart"]["result"][0]


def daily(symbol):
    r = yahoo(symbol)
    closes = [c for c in r["indicators"]["quote"][0]["close"] if c is not None]
    ts = r["timestamp"][-1]
    return {"price": round(closes[-1], 2),
            "pct": round((closes[-1] / closes[-2] - 1) * 100, 2),
            "date": datetime.fromtimestamp(ts, TPE).strftime("%Y-%m-%d")}


def parse_night(html, query_date):
    """從期交所盤後報表 HTML 取 TX 成交量最大契約的最後成交價/漲跌。

    query_date 為歸屬日（YYYY-MM-DD）。報表須含該歸屬日與盤後時段標示，
    且契約列可解析，否則回 None（不以其他日期資料充數）。
    """
    text = re.sub(r"<script.*?</script>", " ", html, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    y, m, d = query_date.split("-")
    if f"{y}/{m}/{d}" not in text or "盤後交易時段行情表" not in text:
        return None
    rows = []
    # TX 202612 開 高 低 最後成交價 ▲/▼漲跌價 ▲/▼漲跌% 成交量 ...
    pat = re.compile(
        r"\bTX (20\d{4}) [\d,]+(?:\.\d+)? [\d,]+(?:\.\d+)? [\d,]+(?:\.\d+)? "
        r"([\d,]+(?:\.\d+)?) [▲▼]?([+-]?[\d,]+(?:\.\d+)?) "
        r"[▲▼]?([+-]?[\d.]+)% ([\d,]+)")
    for contract, last, change, pct, vol in pat.findall(text):
        rows.append({"contract": contract,
                     "price": float(last.replace(",", "")),
                     "change": float(change.replace(",", "")),
                     "pct": float(pct),
                     "volume": int(vol.replace(",", ""))})
    if not rows:
        return None
    best = max(rows, key=lambda r: r["volume"])
    if best["volume"] <= 0:
        return None
    return {"price": best["price"], "pct": best["pct"],
            "change": best["change"], "contract": best["contract"],
            "date": query_date}


def night_session(now):
    """最近一個已收盤夜盤（期交所官方盤後報表）。

    歸屬日規則：當日 05:00 後查當日（昨晚~今晨的夜盤）；
    00:00~05:00 夜盤進行中，查前一日已收盤的那場。
    15:20 更新時今晚夜盤剛開始、報表無資料，仍顯示當日歸屬的上一場並標日期。
    """
    day = now.date()
    if now.hour < 5:
        day = day - timedelta(days=1)
    query = day.strftime("%Y/%m/%d")
    url = ("https://www.taifex.com.tw/cht/3/futDailyMarketReport?"
           + urllib.parse.urlencode({"queryDate": query, "MarketCode": "1",
                                     "commodity_id": "TX"}))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read().decode("utf-8", "ignore")
    return parse_night(html, day.strftime("%Y-%m-%d"))


def bars_1m(code, market):
    sym = code + (".TWO" if market == "上櫃" else ".TW")
    r = yahoo(sym, "1d", "1m")
    q = r["indicators"]["quote"][0]
    out, day = [], None
    for i, ts in enumerate(r["timestamp"]):
        if q["close"][i] is None or q["high"][i] is None or q["low"][i] is None:
            continue
        d = datetime.fromtimestamp(ts, TPE)
        day = d.strftime("%Y-%m-%d")
        out.append({"t": d.strftime("%H:%M"), "h": q["high"][i], "l": q["low"][i],
                    "c": q["close"][i], "v": q["volume"][i] or 0})
    return day, [b for b in out if "09:00" <= b["t"] <= "13:30"]


def expected_night_date(now):
    """夜盤歸屬日：15:00後=今天、05:00前/白天=昨天（昨晚夜盤收盤供盤前判讀）；
    週末往回推到週五。只計此日期的夜盤，其他標已過期不計票。"""
    d = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _num(v):
    try:
        return float(str(v).replace(",", "").replace("%", ""))
    except Exception:
        return None


def taifex_mis(market_type, retries=8):
    """期交所 MIS 行情，TX 近月。market_type 0=日盤、1=盤後。520 很常見，需重試。"""
    payload = {"MarketType": market_type, "SymbolType": "F", "KindID": "1", "CID": "TXF",
               "ExpireMonth": "", "RowSize": "全部", "PageNo": "",
               "SortColumn": "", "AscDesc": "A"}
    last_err = None
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    for i in range(retries):
        req = urllib.request.Request(
            "https://mis.taifex.com.tw/futures/api/getQuoteList",
            data=json.dumps(payload).encode(),
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                                   "AppleWebKit/537.36 Chrome/120 Safari/537.36",
                     "Content-Type": "application/json",
                     "Referer": "https://mis.taifex.com.tw/futures/"},
            method="POST")
        try:
            if i == 0:  # 先開首頁拿 cookie（520 也可能已 set）
                try:
                    opener.open(urllib.request.Request(
                        "https://mis.taifex.com.tw/futures/",
                        headers={"User-Agent": "Mozilla/5.0"}), timeout=15).read()
                except Exception:
                    pass
            with opener.open(req, timeout=20) as r:
                quotes = json.load(r)["RtData"]["QuoteList"]
            break
        except Exception as e:
            last_err = e
            if i < retries - 1:
                time.sleep(6)
    else:
        raise RuntimeError(f"MIS failed after retries: {last_err}")
    fut = []
    for q in quotes:
        sid = q.get("SymbolID", "")
        if sid.startswith("TXF") and sid.endswith("-M") and _num(q.get("CLastPrice")):
            # TXFA7-M: 月份字母 A-L、年份尾數，排序取近月
            fut.append(((int(sid[4]), sid[3]), q))
    if not fut:
        raise RuntimeError("MIS no TX futures quote")
    q = sorted(fut)[0][1]
    d = q.get("CDate", "")
    qdate = date(int(d[:4]), int(d[4:6]), int(d[6:8]))
    t = (q.get("CTime") or "").zfill(6)
    return {"price": _num(q["CLastPrice"]), "diff": _num(q.get("CDiff")),
            "pct": _num(q.get("CDiffRate")), "ref": _num(q.get("CRefPrice")),
            "date": qdate.isoformat(),
            "time": f"{t[:2]}:{t[2:4]}:{t[4:6]}" if t.strip("0") else None,
            "contract": q.get("DispCName")}


def night_mis(now):
    r = taifex_mis("1", retries=8)
    r["source"] = "期交所MIS夜盤"
    r["stale"] = r["date"] != expected_night_date(now).isoformat()
    return r


def night_openapi(now):
    """fallback：期交所 OpenAPI 期貨每日行情的盤後列（夜盤收盤後才更新）。
    urllib 常 IncompleteRead，用 partial salvage 截到最後一筆完整物件。"""
    req = urllib.request.Request(
        "https://openapi.taifex.com.tw/v1/DailyMarketReportFut",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
    except http.client.IncompleteRead as e:
        body = e.partial
    text = body.decode("utf-8", "ignore")
    try:
        rows = json.loads(text)
    except Exception:
        rows = json.loads(text[:text.rfind("},") + 1] + "]")
    tx = [x for x in rows if x.get("Contract") == "TX"
          and x.get("TradingSession") == "盤後"
          and "/" not in x.get("ContractMonth(Week)", "")
          and _num(x.get("Last")) is not None]
    if not tx:
        raise RuntimeError("OpenAPI no TX after-hours row")
    x = sorted(tx, key=lambda r: r["ContractMonth(Week)"])[0]
    d = x["Date"]
    qdate = date(int(d[:4]), int(d[4:6]), int(d[6:8]))
    return {"price": _num(x["Last"]), "diff": _num(x.get("Change")),
            "pct": _num(x.get("%")), "ref": None,
            "date": qdate.isoformat(), "time": None,
            "contract": "臺指期" + x["ContractMonth(Week)"],
            "source": "期交所OpenAPI盤後",
            "stale": qdate != expected_night_date(now)}


def night(now):
    try:
        return night_mis(now)
    except Exception as e:
        print(f"night MIS failed: {e}", file=sys.stderr)
    try:
        r = night_session(now)  # 期交所盤後報表，歸屬日為次一營業日
        if r:
            # 報表 date 是歸屬日；換算夜盤起始日 = 歸屬日前一交易日近似
            # 以 expected 驗證：08:40 時歸屬日應為今天
            exp_attr = now.date() if now.hour >= 5 else now.date() - timedelta(days=1)
            return {"price": r["price"], "diff": r.get("change"),
                    "pct": r["pct"], "ref": None, "date": r["date"],
                    "time": None, "contract": "臺指期" + r["contract"],
                    "source": "期交所盤後報表",
                    "stale": r["date"] != exp_attr.isoformat()}
    except Exception as e:
        print(f"night report failed: {e}", file=sys.stderr)
    return night_openapi(now)


# ---------- 選股 rows 撐壓/均線/產業別 ----------
INDUSTRY_NAMES = {  # 證交所/櫃買產業別代碼表（官方分類碼）
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "08": "玻璃陶瓷", "09": "造紙工業",
    "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業", "14": "建材營造",
    "15": "航運業", "16": "觀光餐旅", "17": "金融保險", "18": "貿易百貨",
    "19": "綜合", "20": "其他", "21": "化學工業", "22": "生技醫療",
    "23": "油電燃氣", "24": "半導體業", "25": "電腦及週邊設備業",
    "26": "光電業", "27": "通信網路業", "28": "電子零組件業",
    "29": "電子通路業", "30": "資訊服務業", "31": "其他電子業",
    "32": "文化創意業", "33": "農業科技業", "34": "電子商務",
    "35": "綠能環保", "36": "數位雲端", "37": "運動休閒", "38": "居家生活",
    "80": "管理股票", "91": "存託憑證",
}


def daily_bars(code, market):
    sym = code + (".TWO" if market == "上櫃" else ".TW")
    r = yahoo(sym, "6mo", "1d")
    q = r["indicators"]["quote"][0]
    out = []
    for i, ts in enumerate(r["timestamp"]):
        if q["close"][i] is None or q["high"][i] is None or q["low"][i] is None:
            continue
        out.append({"date": datetime.fromtimestamp(ts, TPE).strftime("%Y-%m-%d"),
                    "h": round(q["high"][i], 2), "l": round(q["low"][i], 2),
                    "c": round(q["close"][i], 2), "v": q["volume"][i] or 0})
    return out


SR_MAX = 0.08  # 撐壓距基準價絕對值只選 ±8% 內（含邊界）


def sr_in_band(level, anchor):
    if level is None or not anchor:
        return False
    dist = abs(level / anchor - 1)
    return dist <= SR_MAX + 1e-9


def _tick_candidates(anchor):
    """基準價 ±8% 內的台股跳動價網格（與交易指揮艙多次碰觸口徑一致）。

    多次碰觸候選不能只用日K實際高/低/收價：同一碰觸區間內較近基準、
    同樣被多日碰到的跳動價（例佳能壓力63.9、支撐58.9）也要能被選中，
    否則 PWA 會選到較遠的64.0/58.7，與指揮艙正式清單不一致。
    """
    from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
    lo, hi = anchor * (1 - SR_MAX), anchor * (1 + SR_MAX)
    out = set()
    price = lo
    while price <= hi:
        tick = 0.01 if price < 10 else 0.05 if price < 50 else \
            0.1 if price < 100 else 0.5 if price < 500 else \
            1.0 if price < 1000 else 5.0
        q = (Decimal(str(price)) / Decimal(str(tick))).to_integral_value(
            rounding=ROUND_CEILING)
        lv = float(q * Decimal(str(tick)))
        if lv > hi:
            break
        out.add(round(lv, 2))
        price = lv + tick / 2
    return out


def compute_sr(bars):
    """以最新收盤為基準重算撐壓/MA/今日量。

    大量K＝近20日（含最新日）成交量前3大日K，收盤價取基準上下最近者；
    缺席時近30日高低價位多次碰觸補上（1%內碰觸天數>=2，
    分數＝碰觸天數－距離%／5，取最高分）。
    撐壓只選距基準價絕對值 ±8% 內（含邊界；超出不要），
    候選在選的時候就套區間，被擋改找區間內其他候選；區間外設 null。
    第三層補位（缺邊才補、已有不動）：仍缺壓力用基準日最高價
    （>基準收盤且≤+8%，source=prev_high，前高補位）；仍缺支撐用
    基準日前一交易日收盤（<基準收盤且≥-8%，source=prev_close，
    前收補位）。
    """
    anchor = bars[-1]["c"]
    closes = [b["c"] for b in bars]
    out = {"ma5": round(sum(closes[-5:]) / 5, 2),
           "ma20": round(sum(closes[-20:]) / 20, 2),
           "todayVolLots": round(bars[-1]["v"] / 1000)}
    cand = sorted(bars[-20:], key=lambda b: -b["v"])[:3]
    levels = {}
    for side, pool in (("resistance", [b for b in cand
                                       if b["c"] > anchor
                                       and sr_in_band(b["c"], anchor)]),
                       ("support", [b for b in cand
                                    if b["c"] < anchor
                                    and sr_in_band(b["c"], anchor)])):
        if pool:
            b = (min if side == "resistance" else max)(pool, key=lambda x: x["c"])
            levels[side] = (b["c"], {"date": b["date"],
                                     "volLots": round(b["v"] / 1000),
                                     "source": "volume"})
    if len(levels) < 2:  # 多次碰觸補缺席側（近30日不含基準日，與空間口徑一致）
        w = bars[-31:-1] if len(bars) > 31 else bars[:-1]
        prices = sorted({b["h"] for b in w} | {b["l"] for b in w}
                        | {b["c"] for b in w} | _tick_candidates(anchor))
        avg_vol = (sum(b["v"] for b in w) / len(w)) if w else 0
        for side in ("resistance", "support"):
            if side in levels:
                continue
            best = None
            for lv in prices:
                if side == "resistance" and not (lv > anchor
                                                 and sr_in_band(lv, anchor)):
                    continue
                if side == "support" and not (lv < anchor
                                              and sr_in_band(lv, anchor)):
                    continue
                days = [b for b in w
                        if abs(b["h"] - lv) / lv <= 0.015
                        or abs(b["l"] - lv) / lv <= 0.015
                        or abs(b["c"] - lv) / lv <= 0.015]
                if len(days) < 2:
                    continue
                touch_vol = sum(b["v"] for b in days)
                extreme = sum(1 for b in days
                              if abs((b["h"] if side == "support"
                                      else b["l"]) - lv) / lv <= 0.015)
                score = (len(days)
                         + (touch_vol / avg_vol if avg_vol else 0)
                         + extreme * 0.5
                         - abs(lv / anchor - 1) * 20)
                key = (score, -abs(lv - anchor))
                if best is None or key > best[0]:
                    best = (key, lv, days, touch_vol)
            if best:
                _, lv, days, touch_vol = best
                levels[side] = (lv, {"date": days[-1]["date"],
                                     "volLots": round(touch_vol / 1000),
                                     "source": "touch", "touches": len(days)})
    # 第三層補位：缺邊才補，已有大量K/多次碰觸者不動
    if "resistance" not in levels:
        lv = bars[-1]["h"]  # 基準日最高價
        if lv > anchor and sr_in_band(lv, anchor):
            levels["resistance"] = (lv, {"date": bars[-1]["date"],
                                         "source": "prev_high"})
    if "support" not in levels and len(bars) >= 2:
        lv = bars[-2]["c"]  # 基準日前一交易日收盤
        if lv < anchor and sr_in_band(lv, anchor):
            levels["support"] = (lv, {"date": bars[-2]["date"],
                                      "source": "prev_close"})
    for side in ("resistance", "support"):
        lv, meta = levels.get(side, (None, None))
        if lv is not None and not sr_in_band(lv, anchor):
            lv, meta = None, None
        out[side] = round(lv, 2) if lv is not None else None
        out[side + "Meta"] = meta
    return out


def industry_map():
    """證交所/櫃買 OpenAPI 上市櫃公司基本資料：代號→產業別名稱。"""
    out = {}
    sources = [
        ("https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "公司代號", "產業別"),
        ("https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
         "SecuritiesCompanyCode", "SecuritiesIndustryCode"),
    ]
    for url, code_key, ind_key in sources:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0",
                              "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                rows = json.load(r)
            for x in rows:
                name = INDUSTRY_NAMES.get(str(x.get(ind_key, "")).strip())
                if name:
                    out[str(x.get(code_key, "")).strip()] = name
        except Exception as e:
            print(f"industry source failed {url}: {e}", file=sys.stderr)
    return out


CANONICAL_LEVELS_PATH = os.path.join(ROOT, "canonical_levels.json")


def canonical_levels():
    """交易指揮艙正式清單撐壓（逐檔對齊用）；檔案缺失回空 dict。

    後台獨立重算的多次碰觸口徑與指揮艙可能差數個跳動單位、甚至來源不同
    （例 6199 天品壓力指揮艙 192.5 前高補位 vs 後台 191.5 多次碰觸），
    會 invent 出指揮艙沒有的進場。故 screenDate 吻合時以指揮艙撐壓覆寫，
    不吻合不套用（不拿舊清單撐壓套新清單）。
    """
    try:
        with open(CANONICAL_LEVELS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def apply_canonical_levels(rows, screen_date):
    canon = canonical_levels()
    if not canon or canon.get("screenDate") != screen_date:
        return 0
    levels = canon.get("levels") or {}
    n = 0
    for row in rows:
        lv = levels.get(row.get("code"))
        if not lv:
            continue
        for side in ("support", "resistance"):
            row[side] = lv.get(side)
            src = lv.get(side + "Source")
            row[side + "Meta"] = ({"source": src, "canonical": True}
                                  if src else None)
        n += 1
    return n


def enrich_rows(data):
    """重算每檔撐壓/MA/今日量/產業別；抓不到保留舊值，不換名單、不動基準價。"""
    industries = industry_map()
    ok = 0
    for row in data["rows"]:
        if industries.get(row["code"]):
            row["industry"] = industries[row["code"]]
        try:
            bars = daily_bars(row["code"], row["market"])
            # 撐壓只能用清單基準日（含）以前的日K，不得用模擬日當天資料
            sd = data.get("screenDate")
            if sd:
                bars = [b for b in bars if b["date"] <= sd]
            if len(bars) < 20:
                raise ValueError(f"only {len(bars)} daily bars")
            row.update(compute_sr(bars))
            ok += 1
        except Exception as e:
            print(f"{row['code']} daily/SR failed, keep old: {e}",
                  file=sys.stderr)
    print(f"canonical levels applied: "
          f"{apply_canonical_levels(data['rows'], data.get('screenDate'))}")
    print(f"rows enriched: {ok}/{len(data['rows'])}; "
          f"industry: {sum(1 for r in data['rows'] if r.get('industry'))}")
    return ok


# ---------- 盤中趨勢 ----------
def twii_prev_close(day):
    """昨收：^TWII 日K中 trend day 之前最後一個收盤。

    不用 1分鐘K meta 的 chartPreviousClose——清晨跑時它可能停在
    前前一交易日（2026-12-17 清晨實測給 12/14 收盤 37,028.2，
    跳過 12/15 的 36,102.06，漲跌幅算錯）。日K當日收盤可能還是
    None，只取日期 < day 且收盤非空的最後一根；抓不到回 None，
    前端 pct 寫 null，不給錯值。range 用 10d 涵蓋連假。
    """
    try:
        r = yahoo("^TWII", "10d", "1d")
        q = r["indicators"]["quote"][0]
        prev = None
        for ts, close in zip(r["timestamp"], q["close"]):
            d = datetime.fromtimestamp(ts, TPE).strftime("%Y-%m-%d")
            if close is not None and d < day:
                prev = close
        return prev
    except Exception as e:
        print(f"trend TWII prev close failed: {e}", file=sys.stderr)
        return None


def twii_bars():
    r = yahoo("^TWII", "1d", "1m")
    q = r["indicators"]["quote"][0]
    out, day = [], None
    for i, ts in enumerate(r["timestamp"]):
        if q["close"][i] is None:
            continue
        d = datetime.fromtimestamp(ts, TPE)
        day = d.strftime("%Y-%m-%d")
        out.append({"t": d.strftime("%H:%M"), "c": q["close"][i],
                    "h": q["high"][i], "l": q["low"][i]})
    prev = twii_prev_close(day) if day else None
    return day, prev, [b for b in out if "09:00" <= b["t"] <= "13:30"]


def mi_amounts(day):
    """證交所每5秒委託成交統計：分鐘→累積成交金額（百萬元）。"""
    url = ("https://www.twse.com.tw/exchangeReport/MI_5MINS?response=json&date="
           + day.replace("-", ""))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    out = {}
    for row in d.get("data") or []:
        v = _num(row[7])
        if v is not None:
            out[row[0][:5]] = v
    return out


def breadth(day):
    """證交所大盤統計：上市股票上漲/下跌/持平與漲跌停家數。"""
    url = ("https://www.twse.com.tw/exchangeReport/MI_INDEX?response=json&type=MS&date="
           + day.replace("-", ""))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    for table in d.get("tables") or []:
        if "漲跌證券數" not in (table.get("title") or ""):
            continue
        vals = {}
        for row in table.get("data") or []:
            m = re.match(r"([\d,]+)(?:\(([\d,]+)\))?", str(row[2]))
            if m:
                vals[row[0]] = (int(m.group(1).replace(",", "")),
                                int((m.group(2) or "0").replace(",", "")))
        up = vals.get("上漲(漲停)"); down = vals.get("下跌(跌停)")
        flat = vals.get("持平")
        if up and down and flat:
            total = up[0] + down[0] + flat[0]
            ratio = round(up[0] / total * 100, 1) if total else None
            score = 1 if ratio >= 55 else -1 if ratio <= 45 else 0
            return {"score": score,
                    "label": "偏多" if score > 0 else "偏空" if score < 0 else "中性",
                    "up": up[0], "limitUp": up[1], "down": down[0],
                    "limitDown": down[1], "flat": flat[0], "upRatio": ratio}
    return None


def _cum_at(amounts, hhmm):
    keys = [k for k in amounts if k <= hhmm]
    return amounts[max(keys)] if keys else None


def _shift_min(hhmm, delta):
    h, m = map(int, hhmm.split(":"))
    t = h * 60 + m + delta
    return f"{t // 60:02d}:{t % 60:02d}"


def compute_trend(now):
    """五訊號盤中趨勢快照；任一訊號抓不到寫 null 不計分，不編造。"""
    signals = {"vwap": None, "breadth": None, "basis": None,
               "volume": None, "divergence": None}
    day = prev = None; bars = []
    try:
        day, prev, bars = twii_bars()
    except Exception as e:
        print(f"trend TWII failed: {e}", file=sys.stderr)
    if not bars:
        return None
    last = bars[-1]
    index = {"price": round(last["c"], 2),
             "pct": round((last["c"] / prev - 1) * 100, 2) if prev else None}
    amounts = {}
    try:
        amounts = mi_amounts(day)
    except Exception as e:
        print(f"trend MI_5MINS failed: {e}", file=sys.stderr)
    # 1) VWAP：每分鐘成交金額增量加權
    if amounts:
        pv = tot = 0.0; prev_amt = 0.0
        for b in bars:
            a = _cum_at(amounts, b["t"])
            if a is None:
                continue
            inc = max(a - prev_amt, 0.0); prev_amt = a
            pv += b["c"] * inc; tot += inc
        if tot > 0:
            vwap = pv / tot
            diff_pct = (last["c"] / vwap - 1) * 100
            score = 1 if diff_pct > 0.05 else -1 if diff_pct < -0.05 else 0
            signals["vwap"] = {
                "score": score,
                "label": "偏多" if score > 0 else "偏空" if score < 0 else "中性",
                "index": round(last["c"], 2), "vwap": round(vwap, 2),
                "diff": round(last["c"] - vwap, 2),
                "diffPct": round(diff_pct, 2)}
    # 2) 漲跌家數
    try:
        signals["breadth"] = breadth(day)
    except Exception as e:
        print(f"trend breadth failed: {e}", file=sys.stderr)
    # 3) 期現價差（日盤/夜盤依時段，抓不到 null）
    hhmm = now.strftime("%H:%M")
    market_type = ("0" if "08:45" <= hhmm <= "13:45"
                   else "1" if hhmm >= "15:00" or hhmm < "05:00" else None)
    if market_type:
        try:
            fut = taifex_mis(market_type, retries=4)
            ok_date = (fut["date"] == day if market_type == "0"
                       else fut["date"] == expected_night_date(now).isoformat())
            if fut.get("price") and ok_date:
                diff = fut["price"] - last["c"]
                diff_pct = diff / last["c"] * 100
                score = 1 if diff_pct > 0.1 else -1 if diff_pct < -0.1 else 0
                signals["basis"] = {
                    "score": score,
                    "label": "偏多" if score > 0 else "偏空" if score < 0 else "中性",
                    "futures": fut["price"], "spot": round(last["c"], 2),
                    "diff": round(diff, 2), "diffPct": round(diff_pct, 2),
                    "contract": fut.get("contract"), "time": fut.get("time")}
        except Exception as e:
            print(f"trend basis failed: {e}", file=sys.stderr)
    # 4) 量能：最近15分鐘 vs 前45分鐘成交金額速率
    if amounts:
        t0, t15, t60 = last["t"], _shift_min(last["t"], -15), _shift_min(last["t"], -60)
        a0, a15 = _cum_at(amounts, t0), _cum_at(amounts, t15)
        # 前45分鐘窗跨開盤時（09:30快照）以09:00起算，分母用實際分鐘數
        prev_start = max(t60, "09:00")
        a60 = 0.0 if t60 < "09:00" else _cum_at(amounts, t60)
        prev_min = ((int(t15[:2]) * 60 + int(t15[3:]))
                    - (int(prev_start[:2]) * 60 + int(prev_start[3:])))
        bar15 = [b for b in bars if b["t"] <= t15]
        if None not in (a0, a15, a60) and a15 > a60 and prev_min > 0 and bar15:
            recent = (a0 - a15) / 100 / 15      # 億元/分
            prev_rate = (a15 - a60) / 100 / prev_min
            ratio = recent / prev_rate if prev_rate else None
            chg15 = last["c"] - bar15[-1]["c"]
            if ratio is not None:
                score = (1 if ratio >= 1.15 and chg15 > 0
                         else -1 if ratio >= 1.15 and chg15 < 0 else 0)
                signals["volume"] = {
                    "score": score,
                    "label": "偏多" if score > 0 else "偏空" if score < 0 else "中性",
                    "recentRateYi": round(recent, 1),
                    "prevRateYi": round(prev_rate, 1),
                    "ratio": round(ratio, 2),
                    "indexChange15": round(chg15, 2)}
    # 5) 背離：最近15根破前45根低點但量能萎縮
    if signals["volume"] and len(bars) >= 60:
        recent_low = min(b["l"] for b in bars[-15:] if b["l"] is not None)
        prev_low = min(b["l"] for b in bars[-60:-15] if b["l"] is not None)
        shrink = signals["volume"]["ratio"] < 1
        hit = recent_low < prev_low and shrink
        signals["divergence"] = {
            "score": 1 if hit else 0,
            "label": "可能反彈" if hit else "中性",
            "detail": (f"指數最近15分鐘低點 {recent_low:,.2f} 破前45分鐘低點 "
                       f"{prev_low:,.2f}，但量能倍數 "
                       f"{signals['volume']['ratio']} 倍萎縮，可能反彈。"
                       if hit else
                       f"最近15分鐘低點 {recent_low:,.2f}、前45分鐘低點 "
                       f"{prev_low:,.2f}，未出現破低量縮背離。")}
    total = sum(s["score"] for s in signals.values() if s)
    light = ("趨勢向上" if total >= 2 else "趨勢向下" if total <= -2
             else "可能反彈" if signals["divergence"]
             and signals["divergence"]["score"] > 0 and total >= -1
             else "盤整")
    return {"date": day, "time": last["t"],
            "session": "收盤" if last["t"] >= "13:30" else "盤中",
            "index": index, "signals": signals,
            "score": total, "light": light}


def lots_for(entry):
    """每筆額度30萬張數：max(1, floor(300000/(進場價*1000)))。
    50元→6張、150元→2張、150元以上→1張（高價1張可超過30萬）。
    每筆各自計算，同日多筆可疊加。"""
    return max(1, int(CAPITAL_PER_TRADE // (entry * 1000)))


def tick_size(price):
    if price < 10: return 0.01
    if price < 50: return 0.05
    if price < 100: return 0.1
    if price < 500: return 0.5
    if price < 1000: return 1.0
    return 5.0


def align_tick(price, direction):
    """direction=up/down；以 Decimal 避免浮點誤差。"""
    from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
    tick = Decimal(str(tick_size(price)))
    q = (Decimal(str(price)) / tick).to_integral_value(
        rounding=ROUND_CEILING if direction == "up" else ROUND_FLOOR)
    return float(q * tick)


def pnl(direction, entry, exit_, lots=None):
    lots = lots_for(entry) if lots is None else lots
    gross = (exit_ - entry if direction == "long" else entry - exit_) * 1000 * lots
    fees = (max(20, entry * 1000 * lots * FEE)
            + max(20, exit_ * 1000 * lots * FEE))
    sell = entry if direction == "short" else exit_  # 證交稅在賣出腿（做空=進場）
    tax = sell * 1000 * lots * TAX
    return round(gross - fees - tax)


# ---------- 均線方向過濾 ----------
def _vwap_10m_ago(vwap, hhmm):
    """10 分鐘前 VWAP；該分鐘缺 bar 時取其前最近一根，無資料回 None。"""
    target = _shift_min(hhmm, -10)
    keys = [t for t in vwap if t <= target]
    return vwap[max(keys)] if keys else None


def vwap_filter(direction, entry, vwap_now, vwap_10m):
    """回傳 (是否通過, 被擋原因或 None)。

    做多：進場價 >= VWAP 或在 VWAP 下方 0.5% 內，且 VWAP 高於 10 分鐘前。
    做空：進場價 < VWAP，且 VWAP 低於 10 分鐘前。
    10 分鐘前 VWAP 無資料時無法確認方向，擋下並標明原因。
    """
    if vwap_10m is None:
        return False, "10分鐘前VWAP無資料，無法確認均線方向"
    if direction == "long":
        if entry < vwap_now * 0.995:
            return False, "進場價低於VWAP超過0.5%"
        if not vwap_now > vwap_10m:
            return False, "VWAP未高於10分鐘前（均線未向上）"
    else:
        if not entry < vwap_now:
            return False, "進場價未低於VWAP"
        if not vwap_now < vwap_10m:
            return False, "VWAP未低於10分鐘前（均線未向下）"
    return True, None


def chart_series(bars, trade=None):
    """江波圖序列：分時收盤＋累積 VWAP（均價線），每 2 分鐘一點。

    進出場分鐘強制保留，讓前端標記落在實際線圖時間上；只供顯示，
    不參與判定。回傳 [[HH:MM, close, vwap], ...]。
    """
    keep = set()
    if trade:
        keep = {trade.get("entryTime"), trade.get("exitTime")}
    cum_pv = cum_v = 0.0
    points = []
    for i, b in enumerate(bars):
        cum_pv += b["c"] * b["v"]; cum_v += b["v"]
        vwap = cum_pv / cum_v if cum_v else b["c"]
        if i % 2 == 0 or i == len(bars) - 1 or b["t"] in keep:
            points.append([b["t"], round(b["c"], 2), round(vwap, 2)])
    return points


def weak_flip_trigger(row, bars, index_pct_0925):
    """弱勢開高改多觸發判定（2026-12-28 正式版）。

    加權指數 09:25 跌幅≤-1%，且個股 09:00–09:25 前（t<09:25）最高
    >壓力×1.03 → 觸發：當日不空、壓力轉支撐。指數數值缺失（None）、
    無壓力或無 09:25 前 bars 一律不觸發並標明原因，不編數字。
    """
    res, base = row.get("resistance"), row.get("price")
    if res and base and not sr_in_band(res, base):
        res = None
    pre = [b for b in bars if b["t"] < "09:25"]
    info = {"triggered": False, "indexPct0925": index_pct_0925,
            "resistance": res, "preHigh": None, "preHighPctVsRes": None,
            "reason": None}
    if index_pct_0925 is None:
        info["reason"] = "指數09:25資料缺失，不觸發弱勢開高改多"
        return info
    if not res:
        info["reason"] = "無壓力（或壓力在±8%外），不觸發弱勢開高改多"
        return info
    if not pre:
        info["reason"] = "個股09:25前分時資料缺失，不觸發弱勢開高改多"
        return info
    pre_high = max(b["h"] for b in pre)
    info["preHigh"] = round(pre_high, 2)
    info["preHighPctVsRes"] = round((pre_high / res - 1) * 100, 2)
    if index_pct_0925 <= -1.0 and pre_high > res * 1.03:
        info["triggered"] = True
        info["reason"] = (f"指數09:25 {index_pct_0925}%≤-1% 且個股09:25前最高"
                          f"高於壓力{info['preHighPctVsRes']}%（>3%），"
                          "當日不空、壓力轉支撐")
    elif index_pct_0925 > -1.0:
        info["reason"] = f"指數09:25 {index_pct_0925}%> -1%，大盤未弱勢，不觸發"
    else:
        info["reason"] = (f"個股09:25前最高僅高於壓力{info['preHighPctVsRes']}%"
                          "（未>3%），不觸發")
    return info


_TWII_0925_CACHE = {}


def twii_pct_0925(day):
    """模擬日加權指數 09:25 跌幅%（vs 前一交易日收盤）。

    Yahoo ^TWII 1分K 取 t≤09:25 最後一根收盤，昨收用日K中 day 之前
    最後收盤。Yahoo 延遲約20分——後台定時快照判定可用，即時判定未
    證明，顯示須標明來源。抓不到回 None（不觸發弱勢版、不編數字）。
    """
    if day in _TWII_0925_CACHE:
        return _TWII_0925_CACHE[day]
    pct = None
    try:
        d0 = datetime.fromisoformat(day).replace(tzinfo=TPE)
        p1, p2 = int(d0.timestamp()), int(d0.timestamp()) + 86400
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote("^TWII")
               + f"?period1={p1}&period2={p2}&interval=1m")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=25) as r:
            res = json.load(r)["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        at25 = None
        for ts, close in zip(res.get("timestamp") or [], q["close"]):
            if close is None:
                continue
            d = datetime.fromtimestamp(ts, TPE)
            if d.strftime("%Y-%m-%d") == day and "09:00" <= d.strftime("%H:%M") <= "09:25":
                at25 = close
        prev = twii_prev_close(day)
        if at25 is not None and prev:
            pct = round((at25 / prev - 1) * 100, 2)
    except Exception as e:
        print(f"twii 09:25 pct {day} failed: {e}", file=sys.stderr)
    _TWII_0925_CACHE[day] = pct
    return pct


def judge(row, bars, index_pct_0925=None, sim_day=None):
    """09:25-10:30觸撐做多/觸壓做空；停利2.5%與均線賺較多；停損2%；收盤平倉。

    均線方向過濾見 vwap_filter。被擋觸碰記錄於 filtered、不消耗當日
    一筆額度，並解除該側 armed，價格須回到撐壓另一側再觸碰才重判。
    v4 武裝：做空須先有整根 1 分K 完全在壓力下方（h<壓力）才武裝，
    開高越壓力（整根在壓力上方）不空、跌回觸碰也不空，須先整根
    跌回壓力下方再往上觸碰；做多對稱（整根完全在支撐上方 l>支撐
    才武裝）。09:25 前觸碰不算並解除武裝。
    弱勢開高改多（碰兩次不破）：觸發當日不空、壓力轉支撐；第一次回碰判原VWAP做多路，被擋後須整根低點>壓力離開、途中不破壓力×0.99，第二次回碰以壓力價做多，出場同現行。試行C2（sim_day>=2026-12-30）：前高補位壓力做空先過均價線過濾，進場價低於均價線<0.5%擋下、≥0.5%放行。
    回傳 (trade 或 None, filtered 明細 list)。
    """
    armed_l = armed_s = armed_f = False
    flip_touched = flip_dead = flip_left = False
    trade = None
    filtered = []
    cum_pv = cum_v = 0.0
    vwap = {}
    for b in bars:
        cum_pv += b["c"] * b["v"]; cum_v += b["v"]
        vwap[b["t"]] = cum_pv / cum_v if cum_v else b["c"]
    sup, res = row.get("support"), row.get("resistance")
    base = row.get("price")  # ±8% 規則：區間外的撐壓不觸發
    if base:
        if sup and not sr_in_band(sup, base):
            sup = None
        if res and not sr_in_band(res, base):
            res = None
    flip = weak_flip_trigger(row, bars, index_pct_0925)["triggered"]
    for b in bars:
        if not trade:
            # v4 武裝狀態：整根在接近側才武裝，整根越過撐壓解除武裝
            if sup:
                if b["l"] > sup: armed_l = True
                elif b["h"] < sup: armed_l = False
            if res:
                if b["h"] < res: armed_s = True
                elif b["l"] > res: armed_s = False
                if flip:
                    if b["l"] > res: armed_f = True
                    elif b["h"] < res: armed_f = False
            if b["t"] < "09:25":
                if sup and b["l"] <= sup <= b["h"]: armed_l = False
                if res and b["l"] <= res <= b["h"]: armed_s = False
                continue
            if b["t"] > "10:30":
                break
            cand = None  # (方向, 進場價, 來源)
            if flip and res:
                touch = armed_f and b["l"] <= res <= b["h"]
                if flip_touched and b["l"] < res * 0.99:
                    flip_dead = True  # 破壓力-1%：碰兩次路失效（同根優先失效）
                elif flip_touched and not flip_left and b["l"] > res:
                    flip_left = True  # 第一次被擋後整根離開壓力上方
                if touch and not flip_touched:
                    flip_touched = True
                    vw_, vw10_ = vwap[b["t"]], _vwap_10m_ago(vwap, b["t"])
                    ok_, _ = vwap_filter("long", res, vw_, vw10_)
                    if ok_:
                        cand = ("long", res, "flip")
                elif touch and flip_left and not flip_dead:
                    cand = ("long", res, "flip-touch-twice")
            if cand is None and sup and armed_l and b["l"] <= sup <= b["h"]:
                cand = ("long", sup, "support")
            elif cand is None and res and armed_s and not flip \
                    and b["l"] <= res <= b["h"]:
                cand = ("short", res, "resistance")
            if cand:
                direction, entry, src = cand
                entry = align_tick(entry, "up" if direction == "long" else "down")
                vw, vw10 = vwap[b["t"]], _vwap_10m_ago(vwap, b["t"])
                if src in ("flip", "flip-touch-twice"):
                    ok, reason = True, None
                elif (direction == "short" and sim_day and sim_day >= TRIAL_C2_FROM
                      and (row.get("resistanceMeta") or {}).get("source") in ("prev_high", "prevHigh")):
                    ok, reason = vwap_filter(direction, entry, vw, vw10)
                    if ok and vw and (entry / vw - 1) > -0.005:
                        ok, reason = False, (f"前高補位壓力貼均價線"
                                             f"（{(entry / vw - 1) * 100:.2f}%），試行C2擋下")
                elif direction == "long" and base:
                    dist = round((entry - base) / base, 10)
                    if not (-0.05 < dist <= -0.03):
                        ok, reason = False, (f"v4做多支撐距基準{dist*100:.2f}%"
                                             "不在-5%<距離≤-3%")
                    else:
                        ok, reason = vwap_filter(direction, entry, vw, vw10)
                else:
                    ok, reason = vwap_filter(direction, entry, vw, vw10)
                if ok:
                    lots = lots_for(entry)
                    if direction == "long":
                        tp = align_tick(entry * 1.025, "up")
                        sl = align_tick(entry * 0.98, "down")
                    else:
                        tp = align_tick(entry * 0.975, "down")
                        sl = align_tick(entry * 1.02, "up")
                    trade = {"dir": direction, "entry": entry,
                             "entryTime": b["t"], "lots": lots,
                             "invested": round(entry * 1000 * lots),
                             "src": src, "takeProfit": tp, "stopLoss": sl,
                             "afterEntryLow": None, "afterEntryHigh": None,
                             "vwapAfterEntryMin": None,
                             "vwapAfterEntryMax": None}
                else:
                    filtered.append({
                        "time": b["t"], "dir": direction,
                        "touchPrice": entry, "entry": entry,
                        "vwap": round(vw, 2),
                        "vwap10mAgo": round(vw10, 2) if vw10 is not None else None,
                        "reason": reason})
                    if direction == "long":
                        armed_l = False
                    else:
                        armed_s = False
            if not trade:
                continue
        if trade and b["t"] > trade["entryTime"]:
            e, vw = trade["entry"], vwap[b["t"]]
            trade["afterEntryLow"] = round(b["l"], 2) if \
                trade.get("afterEntryLow") is None else \
                min(trade["afterEntryLow"], round(b["l"], 2))
            trade["afterEntryHigh"] = round(b["h"], 2) if \
                trade.get("afterEntryHigh") is None else \
                max(trade["afterEntryHigh"], round(b["h"], 2))
            trade["vwapAfterEntryMin"] = round(vw, 2) if \
                trade.get("vwapAfterEntryMin") is None else \
                min(trade["vwapAfterEntryMin"], round(vw, 2))
            trade["vwapAfterEntryMax"] = round(vw, 2) if \
                trade.get("vwapAfterEntryMax") is None else \
                max(trade["vwapAfterEntryMax"], round(vw, 2))
            if trade["dir"] == "long":
                sl = align_tick(e * 0.98, "down")
                tp = align_tick(e * 1.025, "up")
                target = max(tp, align_tick(vw, "up") if vw > e else tp)
                if b["h"] >= target:
                    trade.update(exit=target, exitTime=b["t"],
                                 reason="獲利2.5%出場" if target == tp else "碰均價線停利")
                elif b["l"] <= sl:
                    trade.update(exit=sl, exitTime=b["t"], reason="虧損2%停損")
            else:
                tp = align_tick(e * 0.975, "down")
                sl = align_tick(e * 1.02, "up")
                target = min(tp, align_tick(vw, "down") if vw < e else tp)
                if b["l"] <= target:
                    trade.update(exit=target, exitTime=b["t"],
                                 reason="獲利2.5%出場" if target == tp else "碰均價線停利")
                elif b["h"] >= sl:
                    trade.update(exit=sl, exitTime=b["t"], reason="虧損2%停損")
            if "exit" in trade:
                trade["pnl"] = pnl(trade["dir"], e, trade["exit"], trade.get("lots"))
                return trade, filtered
    if trade and bars:
        last = bars[-1]
        trade.update(exit=last["c"], exitTime=last["t"], reason="收盤平倉",
                     pnl=pnl(trade["dir"], trade["entry"], last["c"], trade.get("lots")))
        return trade, filtered
    return None, filtered

# ---------- 全市場選股（恰好基準日以前資料） ----------
def fetch_json(url, timeout=40, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0", "Accept": "application/json",
                "Referer": "https://www.tpex.org.tw/"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:
            last = e
            if i < retries - 1:
                time.sleep(5)
    raise last


def trading_calendar():
    """^TWII 日K交易日曆（實際交易日，含休市跳過）。"""
    r = yahoo("^TWII", "6mo", "1d")
    days = []
    for ts in r.get("timestamp") or []:
        days.append(datetime.fromtimestamp(ts, TPE).strftime("%Y-%m-%d"))
    return sorted(set(days))


def prev_trading_day(calendar, day):
    prev = [d for d in calendar if d < day]
    return prev[-1] if prev else None


def latest_completed_day(calendar, now):
    today = now.strftime("%Y-%m-%d")
    done = [d for d in calendar if d < today
            or (d == today and now.hour >= 15)]
    return done[-1] if done else None


_UNIVERSE = None


def company_universe():
    """上市+上櫃普通股：代號/簡稱/市場/產業/已發行普通股數。"""
    global _UNIVERSE
    if _UNIVERSE is not None:
        return _UNIVERSE
    out = {}
    try:
        for x in fetch_json("https://openapi.twse.com.tw/v1/opendata/t187ap03_L"):
            code = str(x.get("公司代號", "")).strip()
            issued = _num(x.get("已發行普通股數或TDR原股發行股數"))
            if re.fullmatch(r"[1-9]\d{3}", code) and issued:
                out[code] = {"code": code,
                             "name": str(x.get("公司簡稱") or code).strip(),
                             "market": "上市", "issued": issued,
                             "industry": INDUSTRY_NAMES.get(
                                 str(x.get("產業別", "")).strip())}
    except Exception as e:
        print(f"TWSE universe failed: {e}", file=sys.stderr)
    try:
        for x in fetch_json(
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"):
            code = str(x.get("SecuritiesCompanyCode", "")).strip()
            issued = _num(x.get("IssueShares"))
            if re.fullmatch(r"[1-9]\d{3}", code) and issued and code not in out:
                out[code] = {"code": code,
                             "name": str(x.get("CompanyAbbreviation")
                                         or code).strip(),
                             "market": "上櫃", "issued": issued,
                             "industry": INDUSTRY_NAMES.get(
                                 str(x.get("SecuritiesIndustryCode", ""))
                                 .strip())}
    except Exception as e:
        print(f"TPEx universe failed: {e}", file=sys.stderr)
    _UNIVERSE = out
    return out


def exchange_daily(basis):
    """基準日證交所/櫃買收盤行情：code -> close/volume/changePct。"""
    out = {}
    ymd = basis.replace("-", "")
    try:
        d = fetch_json("https://www.twse.com.tw/exchangeReport/MI_INDEX"
                       f"?response=json&type=ALLBUT0999&date={ymd}")
        for table in d.get("tables") or []:
            if "每日收盤行情" not in (table.get("title") or ""):
                continue
            for row in table.get("data") or []:
                close, vol = _num(row[8]), _num(row[2])
                diff = _num(row[10])
                if close and vol is not None:
                    if str(row[9]).strip() == "-":
                        diff = -abs(diff) if diff is not None else None
                    prev = close - diff if diff is not None else None
                    out[str(row[0]).strip()] = {
                        "close": close, "volume": vol,
                        "changePct": round(diff / prev * 100, 2)
                        if prev else None}
    except Exception as e:
        print(f"TWSE daily {basis} failed: {e}", file=sys.stderr)
    try:
        y, m, dd = basis.split("-")
        roc = f"{int(y) - 1911}/{m}/{dd}"
        d = fetch_json("https://www.tpex.org.tw/web/stock/aftertrading/"
                       "otc_quotes_no1430/stk_wn1430_result.php"
                       f"?l=zh-tw&o=json&d={roc}&se=EW&s=0,asc,0")
        if d.get("date") != ymd:
            raise ValueError(f"TPEx date {d.get('date')} != {ymd}")
        for row in (d.get("tables") or [{}])[0].get("data") or []:
            close, vol, diff = _num(row[2]), _num(row[7]), _num(row[3])
            if close and vol is not None:
                prev = close - diff if diff is not None else None
                out[str(row[0]).strip()] = {
                    "close": close, "volume": vol,
                    "changePct": round(diff / prev * 100, 2) if prev else None}
    except Exception as e:
        print(f"TPEx daily {basis} failed: {e}", file=sys.stderr)
    return out


_BARS_CACHE = {}
_EXCHANGE_CACHE = {}
_CALENDAR = None


def cached_calendar():
    global _CALENDAR
    if _CALENDAR is None:
        _CALENDAR = trading_calendar()
    return _CALENDAR


def cached_exchange_daily(basis):
    if basis not in _EXCHANGE_CACHE:
        _EXCHANGE_CACHE[basis] = exchange_daily(basis)
    return _EXCHANGE_CACHE[basis]


def screen_as_of(basis):
    """以基準日收盤篩選；日K一律截斷至基準日（含），不偷看之後。

    條件：MA5>MA20、基準日量佔股本>5%、5日均量>8,000張、股價>50。
    先用交易所收盤/量預篩（量比>4.5%容來源差），再以 Yahoo 日K
    （截斷至基準日）算均線/均量/量比/撐壓定案。
    """
    universe = company_universe()
    daily = cached_exchange_daily(basis)
    # 5日均量/量比用交易所成交量（含盤後定價與零股，與空間口徑一致）
    cal = [d for d in cached_calendar() if d <= basis][-5:]
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        daily5 = list(ex.map(cached_exchange_daily, cal))
    if len(universe) < 1500 or len(daily) < 1500:
        # 任一市場抓不到就整批不算，避免缺上櫃/上市的錯誤清單
        raise RuntimeError(f"screen {basis}: universe {len(universe)} "
                           f"daily {len(daily)} incomplete")
    cands = []
    for code, co in universe.items():
        q = daily.get(code)
        if not q or q["close"] <= 50:
            continue
        if q["volume"] / co["issued"] * 100 > 4.5:
            cands.append((code, co, q))
    missing_bars = [(code, co) for code, co, q in cands
                    if code not in _BARS_CACHE]
    if missing_bars:
        def _fetch(item):
            code, co = item
            try:
                return code, daily_bars(code, co["market"])
            except Exception as e:
                print(f"screen {basis} {code} daily failed: {e}",
                      file=sys.stderr)
                return code, None
        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
            for code, bars in ex.map(_fetch, missing_bars):
                _BARS_CACHE[code] = bars
    rows = []
    for code, co, q in sorted(cands):
        try:
            if _BARS_CACHE.get(code) is None:
                continue
            bars = [b for b in _BARS_CACHE[code] if b["date"] <= basis]
            if len(bars) < 31 or bars[-1]["date"] != basis:
                continue
            closes = [b["c"] for b in bars]
            ma5 = sum(closes[-5:]) / 5
            ma20 = sum(closes[-20:]) / 20
            ex_vols = [(dd.get(code) or {}).get("volume") for dd in daily5]
            if all(v is not None for v in ex_vols) and len(ex_vols) == 5:
                avg_vol = sum(ex_vols) / 5 / 1000
                vol_ratio = ex_vols[-1] / co["issued"] * 100
            else:
                avg_vol = sum(b["v"] for b in bars[-5:]) / 5 / 1000
                vol_ratio = bars[-1]["v"] / co["issued"] * 100
            if not (ma5 > ma20 and vol_ratio > 5 and avg_vol > 8000
                    and bars[-1]["c"] > 50):
                continue
            row = {"code": code, "name": co["name"], "market": co["market"],
                   "industry": co.get("industry"),
                   "price": bars[-1]["c"],
                   "changePct": q.get("changePct"),
                   "avgVolLots": round(avg_vol),
                   "volRatioPct": round(vol_ratio, 2)}
            row.update(compute_sr(bars))
            rows.append(row)
        except Exception as e:
            print(f"screen {basis} {code} failed: {e}", file=sys.stderr)
    rows.sort(key=lambda r: -r["volRatioPct"])
    applied = apply_canonical_levels(rows, basis)
    if applied:
        print(f"screen {basis}: canonical levels applied {applied}/{len(rows)}")
    print(f"screen {basis}: universe {len(universe)} cands {len(cands)} "
          f"rows {len(rows)}")
    return rows


def bars_1m_on(code, market, day):
    sym = code + (".TWO" if market == "上櫃" else ".TW")
    d0 = datetime.fromisoformat(day).replace(tzinfo=TPE)
    p1, p2 = int(d0.timestamp()), int(d0.timestamp()) + 86400
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym)
           + f"?period1={p1}&period2={p2}&interval=1m")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        res = json.load(r)["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for i, ts in enumerate(res.get("timestamp") or []):
        if q["close"][i] is None or q["high"][i] is None \
                or q["low"][i] is None:
            continue
        d = datetime.fromtimestamp(ts, TPE)
        if d.strftime("%Y-%m-%d") != day:
            continue
        out.append({"t": d.strftime("%H:%M"), "h": q["high"][i],
                    "l": q["low"][i], "c": q["close"][i],
                    "v": q["volume"][i] or 0})
    return [b for b in out if "09:00" <= b["t"] <= "13:30"]


def simulate_day(sim_day, basis, rows):
    """模擬日判定：清單基準必須恰好前一交易日（basis 由呼叫端以
    交易日曆算出並傳入，screen_as_of 已截斷日K至 basis）。"""
    sim_rows, filtered_all, quotes, failed = [], [], {}, 0
    index_pct = twii_pct_0925(sim_day)  # 弱勢門檻；None=資料缺失不觸發
    def _fetch1m(row):
        try:
            return bars_1m_on(row["code"], row["market"], sim_day), None
        except Exception as e:
            return None, e
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        fetched = list(ex.map(_fetch1m, rows))
    for row, (bars, fetch_err) in zip(rows, fetched):
        try:
            if fetch_err is not None:
                raise fetch_err
            if not bars:
                raise ValueError("no 1m bars")
            quotes[row["code"]] = {"price": bars[-1]["c"],
                                   "time": bars[-1]["t"], "date": sim_day}
            trade, filtered = judge(row, bars, index_pct, sim_day)
            sim_row = {"code": row["code"], "name": row["name"],
                       "trade": trade, "filtered": filtered,
                       "filteredCount": len(filtered),
                       "weakFlip": weak_flip_trigger(row, bars, index_pct)}
            if trade:
                # 江波圖只存有進出場的檔，避免 data.json 膨脹
                sim_row["chart"] = chart_series(bars, trade)
            sim_rows.append(sim_row)
            filtered_all.extend({"code": row["code"], "name": row["name"],
                                 **f} for f in filtered)
        except Exception as e:
            failed += 1
            print(f"sim {sim_day} {row['code']} failed: {e}",
                  file=sys.stderr)
            sim_rows.append({"code": row["code"], "name": row["name"],
                             "trade": None, "filtered": [],
                             "filteredCount": 0, "error": True,
                             "weakFlip": {"triggered": False,
                                          "indexPct0925": index_pct,
                                          "reason": "個股分時資料抓不到，未判定、不觸發"}})
    trades = [r["trade"] for r in sim_rows if r["trade"]]
    wins = sum(1 for t in trades if t["pnl"] > 0)
    sim = {"date": sim_day, "screenDate": basis, "strategyVersion": STRATEGY_VERSION,
           "expectedScreenDate": basis, "status": "ok",
           "listRows": rows, "rows": sim_rows,
           "traded": len(trades), "wins": wins,
           "losses": len(trades) - wins,
           "winRate": round(wins / len(trades) * 100, 1) if trades else None,
           "pnl": sum(t["pnl"] for t in trades), "failed": failed,
           "filtered": filtered_all, "filteredCount": len(filtered_all),
           "weakGate": {"indexPct0925": index_pct,
                        "source": "Yahoo ^TWII 1分K（延遲約20分，即時判定未證明）",
                        "triggeredCodes": [r["code"] for r in sim_rows
                                           if (r.get("weakFlip") or {}).get("triggered")],
                        "note": ("指數09:25資料缺失，弱勢開高改多不觸發"
                                 if index_pct is None else None)}}
    return sim, quotes


def stale_sim(sim_day, screen_date, expected):
    return {"date": sim_day, "screenDate": screen_date,
            "expectedScreenDate": expected, "status": "stale_list", "strategyVersion": STRATEGY_VERSION,
            "message": f"舊清單・不模擬：模擬日 {sim_day} 應使用前一交易日 "
                       f"{expected} 的清單，目前清單基準日 "
                       f"{screen_date or '不明'}，不顯示損益。",
            "weakGate": None,
            "listRows": [], "rows": [], "traded": 0, "wins": 0,
            "losses": 0, "winRate": None, "pnl": 0, "failed": 0,
            "filtered": [], "filteredCount": 0}


def prewarm_backfill(calendar, missing):
    """一次補滿前預熱快取：交易所日行情與候選股日K並行抓取，
    之後逐日 screen/simulate 只剩模擬日1分K，避免逐日重抓。"""
    bases = [prev_trading_day(calendar, d) for d in missing]
    ex_days = sorted({d for b in bases
                      for d in [x for x in calendar if x <= b][-5:]})
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(cached_exchange_daily, ex_days))
    universe = company_universe()
    cand_codes = {}
    for b in bases:
        daily = cached_exchange_daily(b)
        for code, co in universe.items():
            q = daily.get(code)
            if q and q["close"] > 50 and q["volume"] / co["issued"] * 100 > 4.5:
                cand_codes[code] = co
    todo = [(c, co) for c, co in cand_codes.items() if c not in _BARS_CACHE]
    print(f"prewarm: exchange {len(ex_days)} days, candidate bars {len(todo)}",
          flush=True)
    def _fetch(item):
        code, co = item
        try:
            return code, daily_bars(code, co["market"])
        except Exception as e:
            print(f"prewarm {code} daily failed: {e}", file=sys.stderr)
            return code, None
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for code, bars in ex.map(_fetch, todo):
            _BARS_CACHE[code] = bars


def _history_reusable(h):
    """歷史模擬可否沿用：版本/基準正確，且有交易的檔都已帶江波圖。

    舊 data.json 的歷史沒有 chart，沿用會讓日期模擬切過去沒圖，
    故缺圖視同缺漏、由 backfill 重算補齊（規則不變、只補顯示資料）。
    """
    # C2 只影響 2026-12-30 起；此前日期的試行C版歷史結果與 C2 相同，可沿用免整月重算
    version_ok = (h.get("strategyVersion") == STRATEGY_VERSION or
                  (h.get("date", "") < TRIAL_C2_FROM and
                   h.get("strategyVersion") ==
                   "v4-prevfill-weakflip-touchtwice-trialC-300k"))
    if not (h.get("status") == "ok" and version_ok
            and h.get("screenDate") == h.get("expectedScreenDate")):
        return False
    return all((not r.get("trade")) or r.get("chart")
               for r in h.get("rows") or [])


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim-date", help="只試算該模擬日並印出，不寫 data.json")
    ap.add_argument("--backfill-only", action="store_true",
                    help="只補近一個月日期模擬寫入 data.json，不重抓盤前/趨勢")
    ap.add_argument("--backfill", type=int, default=99,
                    help="補齊近一個月日期模擬的最多天數（預設一次補滿）")
    args = ap.parse_args()
    now = datetime.now(TPE)
    calendar = trading_calendar()
    if args.sim_date:
        basis = prev_trading_day(calendar, args.sim_date)
        rows = screen_as_of(basis)
        sim, _ = simulate_day(args.sim_date, basis, rows)
        print(json.dumps({k: sim[k] for k in
                          ("date", "screenDate", "expectedScreenDate",
                           "traded", "wins", "losses", "winRate", "pnl",
                           "filteredCount", "failed")},
                         ensure_ascii=False))
        print("list", len(rows), [r["code"] for r in rows])
        for r in sim["rows"]:
            if r["trade"]:
                print(r["code"], r["name"], r["trade"])
        return
    if args.backfill_only:
        with open(DATA, encoding="utf-8") as f:
            data = json.load(f)
        sim_day = latest_completed_day(calendar, now)
        cutoff = (now.date() - timedelta(days=30)).isoformat()
        recent = [d for d in calendar if cutoff <= d <= sim_day]
        history = {h["date"]: h for h in data.get("historySims") or []
                   if _history_reusable(h)}
        unavailable = {x["date"]: x
                       for x in data.get("historyUnavailable") or []
                       if x.get("date") in recent
                       and x["date"] not in history}
        missing = [d for d in reversed(recent) if d not in history]
        missing = missing[:max(args.backfill, 0)]
        print(f"backfill-only: window {recent[0]}..{recent[-1]} "
              f"{len(recent)} trading days, have {len(history)}, "
              f"missing {len(missing)}", flush=True)
        if missing:
            prewarm_backfill(calendar, missing)
        for day in missing:
            b = prev_trading_day(calendar, day)
            try:
                h, _ = simulate_day(day, b, screen_as_of(b))
                if h["listRows"] and h["failed"] >= len(h["listRows"]):
                    unavailable[day] = {"date": day, "screenDate": b,
                        "reason": "模擬日1分鐘K全數抓不到（可能超出Yahoo約30天保留窗口），未判定、不造假"}
                    print(f"backfill {day}: all 1m failed, marked unavailable",
                          flush=True)
                    continue
                history[day] = h
                unavailable.pop(day, None)
                print(f"backfill {day} basis {b} pnl {h['pnl']} "
                      f"rows {len(h['listRows'])} failed {h['failed']}",
                      flush=True)
            except Exception as e:
                unavailable[day] = {"date": day, "screenDate": b,
                    "reason": f"資料抓取失敗：{e}，未判定、不造假"}
                print(f"backfill {day} failed: {e}", file=sys.stderr,
                      flush=True)
        history_sims = [history[d] for d in sorted(history, reverse=True)
                        if d in recent]
        history_unavailable = [unavailable[d]
                               for d in sorted(unavailable, reverse=True)
                               if d not in history]
        data["historySims"] = history_sims
        data["historyUnavailable"] = history_unavailable
        data["updatedAt"] = now.isoformat(timespec="seconds")
        with open(DATA, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        print(f"historySims {len(history_sims)} days "
              f"({history_sims[-1]['date'] if history_sims else '-'}.."
              f"{history_sims[0]['date'] if history_sims else '-'}), "
              f"unavailable {len(history_unavailable)} "
              f"{[x['date'] for x in history_unavailable]}")
        return
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)
    preopen, got = {}, []
    for key, sym in [("nasdaq", "^IXIC"), ("dow", "^DJI"), ("vix", "^VIX")]:
        try:
            preopen[key] = daily(sym); got.append(key)
        except Exception as e:
            preopen[key] = None
            print(f"preopen {key} failed: {e}", file=sys.stderr)
    try:
        preopen["night"] = night(now)
        if preopen["night"]:
            got.append("night")
    except Exception as e:
        preopen["night"] = None
        print(f"preopen night failed: {e}", file=sys.stderr)
    preopen["trial"] = None
    # 模擬日：今天是交易日（日曆含今天或平日盤中）用今天，
    # 週末/休市用最近交易日；基準恰好前一交易日。
    today = now.strftime("%Y-%m-%d")
    if today in calendar or (now.weekday() < 5 and now.hour >= 8
                             and latest_completed_day(calendar, now)
                             and prev_trading_day(calendar, today)
                             == latest_completed_day(calendar, now)):
        sim_day = today
    else:
        sim_day = latest_completed_day(calendar, now)
    basis = prev_trading_day(calendar, sim_day)
    latest_basis = latest_completed_day(calendar, now)
    # 盤前（08:40）latest_basis=basis；盤後 latest_basis=sim_day（明日清單）
    if latest_basis and latest_basis < basis:
        latest_basis = basis
    quotes = {}
    try:
        sim_rows_list = screen_as_of(basis)
        sim, quotes = simulate_day(sim_day, basis, sim_rows_list)
    except Exception as e:
        print(f"sim screen failed: {e}", file=sys.stderr)
        sim = stale_sim(sim_day, data.get("screenDate"), basis)
    try:
        if latest_basis == basis:
            latest_rows = sim.get("listRows") or screen_as_of(latest_basis)
        else:
            latest_rows = screen_as_of(latest_basis)
    except Exception as e:
        print(f"latest screen failed: {e}", file=sys.stderr)
        latest_rows, latest_basis = data.get("rows") or [], \
            data.get("screenDate")
    # 最新清單現價（與模擬清單聯集，模擬日 1分K最後價）
    for row in latest_rows:
        if row["code"] in quotes:
            continue
        try:
            bars = bars_1m_on(row["code"], row["market"], sim_day)
            if bars:
                quotes[row["code"]] = {"price": bars[-1]["c"],
                                       "time": bars[-1]["t"],
                                       "date": sim_day}
        except Exception:
            pass
    # 近一個月日期模擬：保留既有、加入今日、逐次補缺（只讀試算）
    history = {h["date"]: h for h in data.get("historySims") or []
               if _history_reusable(h)}
    if sim.get("status") == "ok":
        history[sim_day] = sim
    # 近1個月所有交易日一次補滿；Yahoo 1分K約保留30天，抓不到明標原因
    cutoff = (now.date() - timedelta(days=30)).isoformat()
    recent = [d for d in calendar if cutoff <= d <= sim_day]
    unavailable = {x["date"]: x for x in data.get("historyUnavailable") or []
                   if x.get("date") in recent and x["date"] not in history}
    missing = [d for d in reversed(recent) if d not in history]
    missing = missing[:max(args.backfill, 0)]
    if missing:
        prewarm_backfill(calendar, missing)
    for day in missing:
        b = prev_trading_day(calendar, day)
        try:
            h, _ = simulate_day(day, b, screen_as_of(b))
            if h["listRows"] and h["failed"] >= len(h["listRows"]):
                unavailable[day] = {"date": day, "screenDate": b,
                    "reason": "模擬日1分鐘K全數抓不到（可能超出Yahoo約30天保留窗口），未判定、不造假"}
                print(f"backfill {day}: all 1m failed, marked unavailable")
                continue
            history[day] = h
            unavailable.pop(day, None)
            print(f"backfill {day} basis {b} pnl {h['pnl']} "
                  f"rows {len(h['listRows'])} failed {h['failed']}", flush=True)
        except Exception as e:
            unavailable[day] = {"date": day, "screenDate": b,
                "reason": f"資料抓取失敗：{e}，未判定、不造假"}
            print(f"backfill {day} failed: {e}", file=sys.stderr, flush=True)
    history_sims = [history[d] for d in sorted(history, reverse=True)
                    if d in recent]
    history_unavailable = [unavailable[d] for d in sorted(unavailable, reverse=True)
                           if d not in history]
    try:
        trend = compute_trend(now)
    except Exception as e:
        trend = None
        print(f"trend failed: {e}", file=sys.stderr)
    data.pop("directionFilter", None)
    data.pop("directionFilters", None)
    data.update({
        "screenDate": latest_basis,
        "computedAt": now.isoformat(timespec="seconds"),
        "note": f"後台自抓全市場篩選：最新清單基準日 {latest_basis}"
                f"（{len(latest_rows)} 檔，給下一交易日）；模擬 {sim_day} "
                f"用前一交易日 {basis} 清單"
                f"（{len(sim.get('listRows') or [])} 檔），撐壓只用基準日"
                "以前日K、±8%內，v4＋前高前收補位・弱勢開高改多（碰兩次不破）・跳動對齊・試行C2貼均價線才擋・停利2.5%・每筆額度30萬・進場09:25–10:30，做多支撐距-5%<距離≤-3%。舊清單不模擬。",
        "rows": latest_rows,
        "updatedAt": now.isoformat(timespec="seconds"),
        "preopen": preopen, "trend": trend, "quotes": quotes,
        "sim": sim, "historySims": history_sims,
        "historyUnavailable": history_unavailable,
    })
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"preopen got: {got}; sim {sim_day} basis {basis} "
          f"status {sim['status']} pnl {sim['pnl']} "
          f"traded {sim['traded']} filtered {sim['filteredCount']}; "
          f"latest list {latest_basis} {len(latest_rows)} rows; "
          f"historySims {len(history_sims)} days "
          f"({history_sims[-1]['date'] if history_sims else '-'}.."
          f"{history_sims[0]['date'] if history_sims else '-'}), "
          f"unavailable {len(history_unavailable)}; "
          f"trend {trend['light'] if trend else None}")


if __name__ == "__main__":
    main()
