#!/usr/bin/env python3
"""後台抓公開行情寫入 data.json（GitHub Actions 定時跑，無 API Key）。

來源：Yahoo Finance chart API（美股/VIX/台股）；台指期夜盤優先抓期交所 MIS
盤後行情（mis.taifex.com.tw getQuoteList MarketType=1，TX 近月，常回 520 需重試），
fallback 期交所「期貨每日交易行情查詢」盤後報表與 OpenAPI DailyMarketReportFut 盤後列。
夜盤日期驗證：只計目標歸屬日（15:00後=今天、其餘=昨天，週末推回週五），
其他日期標 stale 已過期不計票。抓不到寫 null，不編數字。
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


def night_mis(now):
    """期交所 MIS 盤後行情，TX 近月。520 很常見，重試 8 次。"""
    payload = {"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF",
               "ExpireMonth": "", "RowSize": "全部", "PageNo": "",
               "SortColumn": "", "AscDesc": "A"}
    last_err = None
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    for i in range(8):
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
            if i < 7:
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
            "contract": q.get("DispCName"), "source": "期交所MIS夜盤",
            "stale": qdate != expected_night_date(now)}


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


def pnl(direction, entry, exit_):
    gross = (exit_ - entry if direction == "long" else entry - exit_) * 1000
    fees = max(20, entry * 1000 * FEE) + max(20, exit_ * 1000 * FEE)
    tax = exit_ * 1000 * TAX
    return round(gross - fees - tax)


def judge(row, bars):
    """09:25-10:30觸撐做多/觸壓做空；停利2.5%與均線賺較多；停損2%；收盤平倉。"""
    armed_l = armed_s = True
    trade = None
    cum_pv = cum_v = 0.0
    vwap = {}
    for b in bars:
        cum_pv += b["c"] * b["v"]; cum_v += b["v"]
        vwap[b["t"]] = cum_pv / cum_v if cum_v else b["c"]
    sup, res = row.get("support"), row.get("resistance")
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
            if sup and armed_l and b["l"] <= sup <= b["h"]:
                trade = {"dir": "long", "entry": sup, "entryTime": b["t"]}
            elif res and armed_s and b["l"] <= res <= b["h"]:
                trade = {"dir": "short", "entry": res, "entryTime": b["t"]}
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
                return trade
    if trade and bars:
        last = bars[-1]
        trade.update(exit=last["c"], exitTime=last["t"], reason="收盤平倉",
                     pnl=pnl(trade["dir"], trade["entry"], last["c"]))
        return trade
    return None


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
    quotes, sim_rows, sim_day, failed = {}, [], None, 0
    for row in data["rows"]:
        try:
            day, bars = bars_1m(row["code"], row["market"])
            if not bars:
                raise ValueError("no bars")
            sim_day = day
            quotes[row["code"]] = {"price": bars[-1]["c"], "time": bars[-1]["t"], "date": day}
            sim_rows.append({"code": row["code"], "trade": judge(row, bars)})
        except Exception as e:
            failed += 1
            sim_rows.append({"code": row["code"], "trade": None, "error": True})
            print(f"{row['code']} failed: {e}", file=sys.stderr)
    trades = [r["trade"] for r in sim_rows if r["trade"]]
    wins = sum(1 for t in trades if t["pnl"] > 0)
    data.update({
        "updatedAt": now.isoformat(timespec="seconds"),
        "preopen": preopen,
        "quotes": quotes,
        "sim": {"date": sim_day, "rows": sim_rows, "traded": len(trades),
                "wins": wins, "losses": len(trades) - wins,
                "winRate": round(wins / len(trades) * 100, 1) if trades else None,
                "pnl": sum(t["pnl"] for t in trades), "failed": failed},
    })
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"preopen got: {got}; quotes: {len(quotes)}/{len(data['rows'])}; "
          f"sim date {sim_day} traded {len(trades)} pnl {data['sim']['pnl']} failed {failed}")


if __name__ == "__main__":
    main()
