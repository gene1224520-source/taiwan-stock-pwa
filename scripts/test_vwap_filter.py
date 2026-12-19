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
        row = {"price": 104.0, "support": 100.4, "resistance": None}  # V3 距離-3.46%合格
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


class V3LongSupportBand(unittest.TestCase):
    def _run(self, support):
        return ud.judge({"price": 100.0, "support": support, "resistance": None}, bars([
            ("09:00", "09:24", support + 1, support + 0.8, support + 1.2),
            ("09:25", "09:25", support + 0.1, support - 0.1, support + 0.3),
            ("09:26", "09:30", support + 3, support + 2.8, support + 3.2),
        ]))
    def test_exact_minus3_allowed_by_v3(self):
        trade, filtered = self._run(97.0)
        self.assertTrue(all("V3" not in f["reason"] for f in filtered))
    def test_exact_minus5_blocked(self):
        trade, filtered = self._run(95.0)
        self.assertIsNone(trade)
        self.assertTrue(any("V3" in f["reason"] for f in filtered))
    def test_too_close_blocked(self):
        trade, filtered = self._run(98.0)
        self.assertIsNone(trade)
        self.assertTrue(any("V3" in f["reason"] for f in filtered))
    def test_too_deep_blocked(self):
        trade, filtered = self._run(94.0)
        self.assertIsNone(trade)
        self.assertTrue(any("V3" in f["reason"] for f in filtered))


if __name__ == "__main__":
    unittest.main(verbosity=2)
