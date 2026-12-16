#!/usr/bin/env python3
"""後台抓公開行情寫入 data.json（GitHub Actions 定時跑，無 API Key）。

來源：Yahoo Finance chart API（伺服器端無 CORS 問題）。
選股清單維持 data.json 預置 17 檔與支撐/壓力（全市場掃描不在此做，基準日標示於頁面）。
抓不到的項目寫 null，頁面誠實標示「抓不到・不計票」，不編數字。
"""
import json, os, sys, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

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
    preopen["night"] = None   # 台指期夜盤公開來源抓不到，誠實標示
    preopen["trial"] = None   # 試撮家數同上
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
