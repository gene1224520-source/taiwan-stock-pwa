#!/usr/bin/env python3
"""後台抓公開行情寫入 data.json（GitHub Actions 定時跑，無 API Key）。

來源：Yahoo Finance chart API（美股/VIX/台股）；台指期夜盤優先抓期交所 MIS
盤後行情（mis.taifex.com.tw getQuoteList MarketType=1，TX 近月，常回 520 需重試），
fallback 期交所「期貨每日交易行情查詢」盤後報表與 OpenAPI DailyMarketReportFut 盤後列。
夜盤日期驗證：只計目標歸屬日（15:00後=今天、其餘=昨天，週末推回週五），
其他日期標 stale 已過期不計票。抓不到寫 null，不編數字。

選股 rows：每檔抓 Yahoo 日K重算 MA5/MA20、今日量與支撐/壓力
（近20日成交量前3大大量K收盤價取上下最近者，缺席時近30日多次碰觸價補上；
撐壓只選距基準價 ±6.5% 內（含邊界，超出設 null），產業別抓證交所/櫃買 OpenAPI 基本資料。
清單成員與基準價/screenDate 不動；抓不到日K的檔保留舊值。

盤中趨勢 trend：Yahoo ^TWII 1分鐘K＋證交所 MI_5MINS 累積成交金額估算
均價線VWAP與量能速率、MI_INDEX 上市漲跌家數、期交所 MIS 台指期價差；
指數漲跌幅的昨收抓 ^TWII 日K取 trend day 之前最後一個收盤
（不用 1分鐘K meta 的 chartPreviousClose，清晨跑會抓到錯誤昨收），
抓不到 pct 寫 null。訊號抓不到寫 null 不計分。這是定時快照，不是即時行情。

均線方向過濾（VWAP direction filter）：做多觸支撐需進場價 >= VWAP 或在
VWAP 下方 0.5% 內，且目前 VWAP 高於 10 分鐘前；做空觸壓力需進場價
< VWAP，且目前 VWAP 低於 10 分鐘前。被擋觸碰不消耗當日一筆額度，
價格須回到撐壓另一側再觸碰才重判；被擋明細（時間/方向/觸價/VWAP/
原因）與 filteredCount 寫入 data.json 的 sim。
"""
import http.client, http.cookiejar, json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta, date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data.json")
TPE = timezone(timedelta(hours=8))
FEE, TAX = 0.000285, 0.0015  # 群益2折、當沖證交稅0.15%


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
    r = yahoo(sym, "3mo", "1d")
    q = r["indicators"]["quote"][0]
    out = []
    for i, ts in enumerate(r["timestamp"]):
        if q["close"][i] is None or q["high"][i] is None or q["low"][i] is None:
            continue
        out.append({"date": datetime.fromtimestamp(ts, TPE).strftime("%Y-%m-%d"),
                    "h": round(q["high"][i], 2), "l": round(q["low"][i], 2),
                    "c": round(q["close"][i], 2), "v": q["volume"][i] or 0})
    return out


SR_MAX = 0.065  # 撐壓距基準價絕對值只選 ±6.5% 內（含邊界）


def sr_in_band(level, anchor):
    if level is None or not anchor:
        return False
    dist = abs(level / anchor - 1)
    return dist <= SR_MAX + 1e-9


def compute_sr(bars):
    """以最新收盤為基準重算撐壓/MA/今日量。

    大量K＝近20日（含最新日）成交量前3大日K，收盤價取基準上下最近者；
    缺席時近30日高低價位多次碰觸補上（1%內碰觸天數>=2，
    分數＝碰觸天數－距離%／5，取最高分）。
    撐壓只選距基準價絕對值 ±6.5% 內（含邊界；超出不要），
    候選在選的時候就套區間，被擋改找區間內其他候選；區間外設 null。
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
    if len(levels) < 2:  # 多次碰觸補缺席側
        w = bars[-30:]
        prices = sorted({b["h"] for b in w} | {b["l"] for b in w})

        def touch_days(level):
            return [b for b in w
                    if abs(b["h"] - level) / level <= 0.01
                    or abs(b["l"] - level) / level <= 0.01]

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
                days = touch_days(lv)
                if len(days) < 2:
                    continue
                score = len(days) - abs(lv / anchor - 1) * 20
                key = (score, -abs(lv - anchor))
                if best is None or key > best[0]:
                    best = (key, lv, days)
            if best:
                _, lv, days = best
                levels[side] = (lv, {"date": days[-1]["date"],
                                     "volLots": round(days[-1]["v"] / 1000),
                                     "source": "touch", "touches": len(days)})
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


def pnl(direction, entry, exit_):
    gross = (exit_ - entry if direction == "long" else entry - exit_) * 1000
    fees = max(20, entry * 1000 * FEE) + max(20, exit_ * 1000 * FEE)
    tax = exit_ * 1000 * TAX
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


def judge(row, bars):
    """09:25-10:30觸撐做多/觸壓做空；停利2.5%與均線賺較多；停損2%；收盤平倉。

    均線方向過濾見 vwap_filter。被擋觸碰記錄於 filtered、不消耗當日
    一筆額度，並解除該側 armed，價格須回到撐壓另一側再觸碰才重判。
    回傳 (trade 或 None, filtered 明細 list)。
    """
    armed_l = armed_s = True
    trade = None
    filtered = []
    cum_pv = cum_v = 0.0
    vwap = {}
    for b in bars:
        cum_pv += b["c"] * b["v"]; cum_v += b["v"]
        vwap[b["t"]] = cum_pv / cum_v if cum_v else b["c"]
    sup, res = row.get("support"), row.get("resistance")
    base = row.get("price")  # ±6.5% 規則：區間外的撐壓不觸發
    if base:
        if sup and not sr_in_band(sup, base):
            sup = None
        if res and not sr_in_band(res, base):
            res = None
    for b in bars:
        if not trade:
            if b["t"] < "09:25":
                if sup and b["l"] <= sup: armed_l = False
                if res and b["h"] >= res: armed_s = False
                continue
            if b["t"] > "10:30":
                break
            if sup and not armed_l and b["l"] > sup: armed_l = True
            if res and not armed_s and b["h"] < res: armed_s = True
            cand = None
            if sup and armed_l and b["l"] <= sup <= b["h"]:
                cand = ("long", sup)
            elif res and armed_s and b["l"] <= res <= b["h"]:
                cand = ("short", res)
            if cand:
                direction, entry = cand
                vw, vw10 = vwap[b["t"]], _vwap_10m_ago(vwap, b["t"])
                ok, reason = vwap_filter(direction, entry, vw, vw10)
                if ok:
                    trade = {"dir": direction, "entry": entry,
                             "entryTime": b["t"]}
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
            if trade["dir"] == "long":
                tp, sl = e * 1.025, e * 0.98
                target = max(tp, vw if vw > e else tp)
                if b["h"] >= target:
                    trade.update(exit=round(target, 2), exitTime=b["t"],
                                 reason="獲利2.5%出場" if target == tp else "碰均價線停利")
                elif b["l"] <= sl:
                    trade.update(exit=round(sl, 2), exitTime=b["t"], reason="虧損2%停損")
            else:
                tp, sl = e * 0.975, e * 1.02
                target = min(tp, vw if vw < e else tp)
                if b["l"] <= target:
                    trade.update(exit=round(target, 2), exitTime=b["t"],
                                 reason="獲利2.5%出場" if target == tp else "碰均價線停利")
                elif b["h"] >= sl:
                    trade.update(exit=round(sl, 2), exitTime=b["t"], reason="虧損2%停損")
            if "exit" in trade:
                trade["pnl"] = pnl(trade["dir"], e, trade["exit"])
                return trade, filtered
    if trade and bars:
        last = bars[-1]
        trade.update(exit=last["c"], exitTime=last["t"], reason="收盤平倉",
                     pnl=pnl(trade["dir"], trade["entry"], last["c"]))
        return trade, filtered
    return None, filtered

def main():
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)
    now = datetime.now(TPE)
    preopen, got = {}, []
    for key, sym in [("nasdaq", "^IXIC"), ("dow", "^DJI"), ("vix", "^VIX")]:
        try:
            preopen[key] = daily(sym); got.append(key)
        except Exception as e:
            preopen[key] = None; print(f"preopen {key} failed: {e}", file=sys.stderr)
    try:
        preopen["night"] = night(now)
        if preopen["night"]:
            got.append("night")
    except Exception as e:
        preopen["night"] = None
        print(f"preopen night failed: {e}", file=sys.stderr)
    preopen["trial"] = None   # 試撮家數公開來源抓不到，誠實標示
    enrich_rows(data)  # 先重算撐壓/MA/今日量/產業別，模擬用新撐壓判定
    quotes, sim_rows, sim_day, failed = {}, [], None, 0
    bars_by_code = {}
    for row in data["rows"]:
        try:
            day, bars = bars_1m(row["code"], row["market"])
            if not bars:
                raise ValueError("no bars")
            sim_day = max(sim_day or day, day)
            quotes[row["code"]] = {"price": bars[-1]["c"], "time": bars[-1]["t"], "date": day}
            bars_by_code[row["code"]] = (day, bars)
        except Exception as e:
            failed += 1
            bars_by_code[row["code"]] = (None, None)
            print(f"{row['code']} failed: {e}", file=sys.stderr)
    # 模擬只能用前一交易日收盤算出的清單：screenDate 必須 < 模擬日，
    # 同日清單不得回跑同日（那是給下一交易日用的名單）。
    screen_date = data.get("screenDate")
    sim_eligible = bool(screen_date and sim_day and screen_date < sim_day)
    # 清掉舊版方向欄位（已取消，不保留）
    data.pop("directionFilter", None)
    data.pop("directionFilters", None)
    filtered_all = []
    if sim_eligible:
        for row in data["rows"]:
            day, bars = bars_by_code[row["code"]]
            if bars and day == sim_day:
                trade, filtered = judge(row, bars)
                sim_rows.append({"code": row["code"], "trade": trade,
                                 "filtered": filtered,
                                 "filteredCount": len(filtered)})
                filtered_all.extend(
                    {"code": row["code"], "name": row.get("name"), **f}
                    for f in filtered)
            else:
                sim_rows.append({"code": row["code"], "trade": None,
                                 "filtered": [], "filteredCount": 0,
                                 "error": True})
    trades = [r["trade"] for r in sim_rows if r["trade"]]
    wins = sum(1 for t in trades if t["pnl"] > 0)
    try:
        trend = compute_trend(now)
    except Exception as e:
        trend = None
        print(f"trend failed: {e}", file=sys.stderr)
    data.update({
        "updatedAt": now.isoformat(timespec="seconds"),
        "preopen": preopen,
        "trend": trend,
        "quotes": quotes,
        "sim": ({"date": sim_day, "screenDate": screen_date, "status": "ok",
                 "rows": sim_rows, "traded": len(trades),
                 "wins": wins, "losses": len(trades) - wins,
                 "winRate": round(wins / len(trades) * 100, 1) if trades else None,
                 "pnl": sum(t["pnl"] for t in trades), "failed": failed,
                 "filtered": filtered_all,
                 "filteredCount": len(filtered_all)}
                if sim_eligible else
                {"date": sim_day, "screenDate": screen_date,
                 "status": "not_started",
                 "message": "模擬尚未開始：清單是給下一交易日用的，"
                            "只能用前一天選股操作，不回跑同日。",
                 "rows": [], "traded": 0, "wins": 0, "losses": 0,
                 "winRate": None, "pnl": 0, "failed": failed,
                 "filtered": [], "filteredCount": 0}),
    })
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"preopen got: {got}; quotes: {len(quotes)}/{len(data['rows'])}; "
          f"vwap-filtered {len(filtered_all)}; "
          f"sim date {sim_day} traded {len(trades)} pnl {data['sim']['pnl']} failed {failed}; "
          f"trend {trend['light'] if trend else None} "
          f"score {trend['score'] if trend else None} "
          f"signals {[k for k, v in (trend or {}).get('signals', {}).items() if v]}")


if __name__ == "__main__":
    main()
