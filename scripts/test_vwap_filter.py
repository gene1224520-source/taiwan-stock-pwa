#!/usr/bin/env python3
"""均線方向過濾單元測試（合成 1 分鐘 bars，不抓網路、不動 data.json）。

跑法：python3 scripts/test_vwap_filter.py
涵蓋今天（2026-12-17）案例邏輯：強勢日觸壓力做空但進場價在 VWAP
上方被擋、觸支撐做多但進場價低於 VWAP 超過 0.5% 被擋；以及被擋
不消耗一筆、須回到另一側再觸才重判。
"""
import importlib.util
import os
import unittest

_spec = importlib.util.spec_from_file_location(
    "update_data",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "update_data.py"))
ud = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ud)


def bars(segments):
    """segments: [(起, 訖, 收, 低, 高), ...]，時間 HH:MM 含頭尾，等量。"""
    out = []
    for start, end, c, lo, hi in segments:
        t = int(start[:2]) * 60 + int(start[3:])
        last = int(end[:2]) * 60 + int(end[3:])
        while t <= last:
            out.append({"t": f"{t // 60:02d}:{t % 60:02d}",
                        "h": hi, "l": lo, "c": c, "v": 1000})
            t += 1
    return out


class VwapFilterUnit(unittest.TestCase):
    def test_long_boundary_and_slope(self):
        # 進場價剛好在 VWAP 下方 0.5%、VWAP 向上 -> 通過
        ok, _ = ud.vwap_filter("long", 99.5, 100.0, 99.9)
        self.assertTrue(ok)
        # 低於 VWAP 超過 0.5%（今天大甲做多被擋型）-> 擋
        ok, reason = ud.vwap_filter("long", 99.4, 100.0, 99.9)
        self.assertFalse(ok)
        self.assertIn("0.5%", reason)
        # 位置合格但 VWAP 未向上 -> 擋
        ok, reason = ud.vwap_filter("long", 100.0, 100.0, 100.0)
        self.assertFalse(ok)
        self.assertIn("未高於10分鐘前", reason)

    def test_short_position_and_slope(self):
        ok, _ = ud.vwap_filter("short", 99.9, 100.0, 100.1)
        self.assertTrue(ok)
        # 進場價在 VWAP 上方做空（今天零壹/佳能/事欣科被擋型）-> 擋
        ok, reason = ud.vwap_filter("short", 101.0, 100.0, 99.9)
        self.assertFalse(ok)
        self.assertIn("未低於VWAP", reason)
        # 進場價等於 VWAP 不算低於 -> 擋
        ok, _ = ud.vwap_filter("short", 100.0, 100.0, 100.1)
        self.assertFalse(ok)
        # 位置合格但 VWAP 未向下 -> 擋
        ok, reason = ud.vwap_filter("short", 99.9, 100.0, 99.8)
        self.assertFalse(ok)
        self.assertIn("未低於10分鐘前", reason)

    def test_missing_vwap_10m_blocks(self):
        ok, reason = ud.vwap_filter("long", 100.0, 100.0, None)
        self.assertFalse(ok)
        self.assertIn("無資料", reason)


class JudgeSynthetic(unittest.TestCase):
    def test_long_filtered_then_retouch_passes_not_consumed(self):
        # 支撐 100.4：09:25 觸撐，位置合格但 VWAP 向下被擋；
        # 回到支撐上方後 09:36 再觸，VWAP 已轉上 -> 進場，證明不消耗。
        row = {"price": 104.0, "support": 100.4, "resistance": None}  # v4 距離-3.46%合格
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:14", 101.0, 100.8, 101.2),
            ("09:15", "09:24", 100.6, 100.5, 100.8),
            ("09:25", "09:25", 100.5, 100.3, 100.7),   # 觸撐被擋
            ("09:26", "09:35", 101.0, 100.9, 101.2),   # 回另一側
            ("09:36", "09:36", 100.6, 100.3, 100.8),   # 再觸通過
            ("09:37", "09:37", 103.0, 102.8, 103.2),   # +2.5% 停利
        ]))
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["time"], "09:25")
        self.assertEqual(filtered[0]["dir"], "long")
        self.assertEqual(filtered[0]["touchPrice"], 100.4)
        self.assertIn("vwap", filtered[0])
        self.assertIn("未高於10分鐘前", filtered[0]["reason"])
        self.assertIsNotNone(trade)
        self.assertEqual(trade["dir"], "long")
        self.assertEqual(trade["entryTime"], "09:36")
        self.assertEqual(trade["entry"], 100.4)
        self.assertEqual(trade["reason"], "獲利2.5%出場")
        self.assertGreater(trade["pnl"], 0)

    def test_short_passes_below_falling_vwap(self):
        # 壓力 100.6：早盤在壓力上方（VWAP 高），回到壓力下方後
        # 09:26 觸壓，進場價 < VWAP 且 VWAP 向下 -> 做空進場。
        row = {"price": 100.0, "support": None, "resistance": 100.6}
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:19", 101.2, 101.0, 101.4),
            ("09:20", "09:25", 100.2, 100.0, 100.4),
            ("09:26", "09:26", 100.5, 100.3, 100.7),   # 觸壓通過
            ("09:27", "09:27", 98.0, 97.8, 98.2),      # +2.5% 停利
        ]))
        self.assertEqual(filtered, [])
        self.assertIsNotNone(trade)
        self.assertEqual(trade["dir"], "short")
        self.assertEqual(trade["entryTime"], "09:26")
        self.assertEqual(trade["entry"], 100.6)
        self.assertGreater(trade["pnl"], 0)

    def test_short_filtered_staying_beyond_not_recounted(self):
        # 壓力 100：觸壓但進場價在 VWAP 上方被擋；停留在壓力上方
        # 不重複計，回到壓力下方再觸才重判（第二次被擋），全程無交易。
        row = {"price": 99.0, "support": None, "resistance": 100.0}
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:24", 98.5, 98.3, 98.7),
            ("09:25", "09:25", 99.9, 99.7, 100.1),     # 觸壓被擋
            ("09:26", "09:26", 100.0, 99.8, 100.2),    # 仍在上方，不重計
            ("09:27", "09:27", 99.7, 99.5, 99.8),      # 回另一側
            ("09:28", "09:28", 99.9, 99.7, 100.1),     # 再觸重判被擋
            ("09:29", "09:35", 99.0, 98.8, 99.2),
        ]))
        self.assertIsNone(trade)
        self.assertEqual([f["time"] for f in filtered], ["09:25", "09:28"])
        self.assertTrue(all(f["dir"] == "short" for f in filtered))
        self.assertTrue(all("未低於VWAP" in f["reason"] for f in filtered))


class V4LongSupportBand(unittest.TestCase):
    def _run(self, support):
        return ud.judge({"price": 100.0, "support": support, "resistance": None}, bars([
            ("09:00", "09:24", support + 1, support + 0.8, support + 1.2),
            ("09:25", "09:25", support + 0.1, support - 0.1, support + 0.3),
            ("09:26", "09:30", support + 3, support + 2.8, support + 3.2),
        ]))
    def test_exact_minus3_allowed_by_v4(self):
        trade, filtered = self._run(97.0)
        self.assertTrue(all("v4" not in f["reason"] for f in filtered))
    def test_exact_minus5_blocked(self):
        trade, filtered = self._run(95.0)
        self.assertIsNone(trade)
        self.assertTrue(any("v4" in f["reason"] for f in filtered))
    def test_too_close_blocked(self):
        trade, filtered = self._run(98.0)
        self.assertIsNone(trade)
        self.assertTrue(any("v4" in f["reason"] for f in filtered))
    def test_too_deep_blocked(self):
        trade, filtered = self._run(94.0)
        self.assertIsNone(trade)
        self.assertTrue(any("v4" in f["reason"] for f in filtered))


class V4Arming(unittest.TestCase):
    def test_gap_above_resistance_fall_back_no_short(self):
        # 開高整根在壓力上方，跌回觸壓不空；整根跌回壓力下方後
        # 再往上觸壓才重判進場。
        row = {"price": 99.0, "support": None, "resistance": 100.0}
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:24", 101.0, 100.8, 101.2),   # 整根在壓力上方
            ("09:25", "09:25", 100.1, 99.9, 100.3),    # 跌回觸壓：不空、不計被擋
            ("09:26", "09:35", 99.5, 99.3, 99.7),      # 整根壓力下方 -> 武裝
            ("09:36", "09:36", 100.0, 99.8, 100.2),    # 再往上觸壓重判 -> 進場
            ("09:37", "09:37", 97.0, 96.8, 97.2),      # 停利
        ]))
        self.assertEqual(filtered, [])
        self.assertIsNotNone(trade)
        self.assertEqual(trade["entryTime"], "09:36")

    def test_gap_below_support_rise_back_no_long(self):
        # 支撐 96（距基準100為-4%合格）：開低整根在支撐下方，
        # 漲回觸撐不做多；整根回到支撐上方後再往下觸才重判。
        row = {"price": 100.0, "support": 96.0, "resistance": None}
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:24", 95.0, 94.8, 95.2),      # 整根在支撐下方
            ("09:25", "09:25", 95.9, 95.7, 96.1),      # 漲回觸撐：不做、不計被擋
            ("09:26", "09:35", 97.0, 96.8, 97.2),      # 整根支撐上方 -> 武裝
            ("09:36", "09:36", 96.1, 95.9, 96.3),      # 再往下觸撐重判
            ("09:37", "09:37", 99.0, 98.8, 99.2),
        ]))
        times = [f["time"] for f in filtered]
        self.assertNotIn("09:25", times)
        self.assertTrue(trade is not None and trade["entryTime"] == "09:36"
                        or times == ["09:36"])

    def test_inwindow_gap_over_resistance_no_short(self):
        # 盤中整根跳到壓力上方（未觸碰），再跌回觸壓也不空。
        row = {"price": 99.0, "support": None, "resistance": 100.0}
        trade, filtered = ud.judge(row, bars([
            ("09:00", "09:24", 99.0, 98.8, 99.2),
            ("09:25", "09:25", 101.0, 100.8, 101.2),   # 整根越壓力
            ("09:26", "09:26", 100.1, 99.9, 100.3),    # 跌回觸壓：不空
            ("09:27", "09:35", 100.5, 100.3, 100.7),
        ]))
        self.assertIsNone(trade)
        self.assertEqual(filtered, [])


class PrevFill(unittest.TestCase):
    def _daily(self, closes, highs=None, vols=None):
        out = []
        for i, c in enumerate(closes):
            out.append({"date": f"2026-11-{i + 1:02d}", "c": c,
                        "h": (highs[i] if highs else c + 0.5),
                        "l": c - 0.5,
                        "v": (vols[i] if vols else 1000 * (i + 1))})
        return out

    def test_missing_resistance_filled_by_basis_high(self):
        # 基準收100、基準日最高104；歷史收盤都在100下方且分散，
        # 大量K/多次碰觸都給不出壓力 -> 前高補位104。
        closes = [80 + i * 0.55 for i in range(34)] + [100.0]
        highs = [c + 0.4 for c in closes]
        highs[-1] = 104.0
        out = ud.compute_sr(self._daily(closes, highs))
        self.assertEqual(out["resistance"], 104.0)
        self.assertEqual(out["resistanceMeta"]["source"], "prev_high")

    def test_missing_support_filled_by_prev_close(self):
        # 基準收100、前一交易日收97；歷史收盤都在100上方分散，
        # 給不出支撐 -> 前收補位97。
        closes = [118 - i * 0.5 for i in range(33)] + [97.0, 100.0]
        vols = [(100 - i) * 1000 for i in range(len(closes))]
        out = ud.compute_sr(self._daily(closes, vols=vols))
        self.assertEqual(out["support"], 97.0)
        self.assertEqual(out["supportMeta"]["source"], "prev_close")

    def test_fill_rejected_outside_band_or_wrong_side(self):
        # 基準日最高109（>+8%）不補；前收101（不<基準收）不補。
        closes = [80 + i * 0.55 for i in range(33)] + [101.0, 100.0]
        highs = [c + 0.4 for c in closes]
        highs[-1] = 109.0
        out = ud.compute_sr(self._daily(closes, highs))
        if out["resistance"] is not None:
            self.assertNotEqual(out["resistanceMeta"]["source"], "prev_high")
        if out["support"] is not None:
            self.assertNotEqual(out["supportMeta"]["source"], "prev_close")




class Sizing300k(unittest.TestCase):
    def test_lots(self):
        self.assertEqual(ud.lots_for(50), 6)
        self.assertEqual(ud.lots_for(150), 2)
        self.assertEqual(ud.lots_for(151), 1)
        self.assertEqual(ud.lots_for(382.5), 1)
        self.assertEqual(ud.lots_for(66.7), 4)

    def test_1224_rerun_matches_command_center(self):
        # 2026-12-24 日期模擬30萬口徑：PWA公式總 -12,238（指揮艙 -12,242，費稅取整差4元）
        cases = [("short", 102.5, 104.55, -4526),
                 ("short", 382.5, 390.15, -8444),
                 ("short", 288, 280.8, 6606),
                 ("short", 66.7, 68.03, -5874)]
        for d, e, x, want in cases:
            self.assertEqual(ud.pnl(d, e, x), want, (d, e, x))
        self.assertEqual(sum(ud.pnl(d, e, x) for d, e, x, _ in cases), -12238)


class WeakFlipRebound(unittest.TestCase):
    # 壓力100、基準98；09:25前最高104.5（>壓力+3%），指數09:25 -1.76% 觸發。
    ROW = {"price": 98.0, "support": None, "resistance": 100.0}

    def _rebound_bars(self):
        return bars([
            ("09:00", "09:24", 104.0, 103.5, 104.5),   # 開高過壓力+3%
            ("09:25", "09:25", 100.2, 99.9, 100.4),    # 跌回觸壓，原路VWAP擋
            ("09:26", "09:26", 100.3, 100.1, 100.5),   # 未反彈+0.6%
            ("09:27", "09:27", 100.6, 100.2, 100.7),   # 反彈站回+0.6%進場
            ("09:28", "09:28", 103.5, 103.0, 103.8),   # 碰max(VWAP,+1%)出場
        ])

    def test_trigger_and_rebound_entry_exit_vwap(self):
        info = ud.weak_flip_trigger(self.ROW, self._rebound_bars(), -1.76)
        self.assertTrue(info["triggered"])
        trade, _ = ud.judge(self.ROW, self._rebound_bars(), -1.76)
        self.assertIsNotNone(trade)
        self.assertEqual(trade["src"], "flip-rebound")
        self.assertEqual(trade["entryTime"], "09:27")
        self.assertEqual(trade["entry"], 100.6)  # 壓力×1.006
        self.assertEqual(trade["reason"], "碰均價線停利（反彈確認）")
        self.assertGreater(trade["pnl"], 0)

    def test_no_trigger_index_not_weak_or_missing(self):
        for pct in (-0.5, None):
            info = ud.weak_flip_trigger(self.ROW, self._rebound_bars(), pct)
            self.assertFalse(info["triggered"])
            trade, _ = ud.judge(self.ROW, self._rebound_bars(), pct)
            self.assertIsNone(trade)  # 未觸發照舊：跌回觸壓不空、無flip多

    def test_no_trigger_pre_high_insufficient(self):
        b = bars([("09:00", "09:24", 102.0, 101.5, 102.9),  # 僅+2.9%
                  ("09:25", "09:25", 100.2, 99.9, 100.4),
                  ("09:27", "09:27", 100.6, 100.2, 100.7)])
        info = ud.weak_flip_trigger(self.ROW, b, -2.0)
        self.assertFalse(info["triggered"])
        trade, _ = ud.judge(self.ROW, b, -2.0)
        self.assertIsNone(trade)

    def test_rebound_invalid_break_1pct(self):
        b = bars([
            ("09:00", "09:24", 104.0, 103.5, 104.5),
            ("09:25", "09:25", 100.2, 99.9, 100.4),    # 觸壓
            ("09:26", "09:26", 99.2, 98.9, 99.5),      # 跌破壓力1%失效
            ("09:27", "09:30", 100.8, 100.3, 101.0),   # 之後反彈也不進
        ])
        trade, _ = ud.judge(self.ROW, b, -1.76)
        self.assertIsNone(trade)

    def test_triggered_no_short_all_day(self):
        # 觸發後整根跌回壓力下方再往上觸壓：照舊本可做空，觸發日封鎖。
        b = bars([
            ("09:00", "09:24", 104.0, 103.5, 104.5),
            ("09:25", "09:25", 100.2, 99.9, 100.4),
            ("09:26", "09:35", 99.0, 98.8, 99.2),      # 整根壓力下方
            ("09:36", "09:36", 100.0, 99.8, 100.2),    # 往上觸壓
            ("09:37", "09:40", 97.0, 96.8, 97.2),
        ])
        trade, _ = ud.judge(self.ROW, b, -1.76)
        self.assertIsNone(trade)

    def test_original_path_entry_and_normal_exit(self):
        # VWAP貼近壓力且上升：跌回觸壓原路通過，壓力價進場、2.5%停利。
        b = [{"t": "09:00", "h": 104.5, "l": 100.2, "c": 100.5, "v": 10}]
        b += bars([("09:01", "09:14", 100.1, 100.05, 100.3),
                   ("09:15", "09:24", 100.4, 100.2, 100.6),
                   ("09:25", "09:25", 100.1, 99.9, 100.3),
                   ("09:26", "09:26", 102.8, 102.5, 103.0)])
        trade, _ = ud.judge(self.ROW, b, -1.5)
        self.assertIsNotNone(trade)
        self.assertEqual(trade["src"], "flip")
        self.assertEqual(trade["entry"], 100.0)
        self.assertEqual(trade["exit"], 102.5)
        self.assertEqual(trade["reason"], "獲利2.5%出場")

    def test_rebound_exit_plus1pct_when_vwap_below(self):
        # 量集中在觸壓後，VWAP貼近100 < 進場×1.01，出場走+1%停利。
        b = [{"t": f"09:{m:02d}", "h": 104.5, "l": 103.5, "c": 104.0, "v": 10}
             for m in range(25)]
        b += [{"t": "09:25", "h": 100.4, "l": 99.9, "c": 100.0, "v": 100000},
              {"t": "09:26", "h": 100.7, "l": 100.2, "c": 100.6, "v": 100000},
              {"t": "09:27", "h": 101.8, "l": 101.0, "c": 101.7, "v": 100000}]
        trade, _ = ud.judge(self.ROW, b, -1.76)
        self.assertIsNotNone(trade)
        self.assertEqual(trade["src"], "flip-rebound")
        self.assertEqual(trade["exit"], round(100.6 * 1.01, 2))
        self.assertEqual(trade["reason"], "+1%停利（反彈確認）")

    def test_rebound_stop_loss_2pct(self):
        b = bars([
            ("09:00", "09:24", 104.0, 103.5, 104.5),
            ("09:25", "09:25", 100.2, 99.9, 100.4),
            ("09:26", "09:26", 100.6, 100.2, 100.7),   # 反彈進場100.6
            ("09:27", "09:27", 98.5, 98.4, 98.8),      # 跌破進場-2%
        ])
        trade, _ = ud.judge(self.ROW, b, -1.76)
        self.assertIsNotNone(trade)
        self.assertEqual(trade["exit"], round(100.6 * 0.98, 2))
        self.assertEqual(trade["reason"], "虧損2%停損")
        self.assertLess(trade["pnl"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
