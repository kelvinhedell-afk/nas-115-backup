# -*- coding: utf-8 -*-
"""上传闸门：手动同步必须能立刻传，定时任务仍受窗口/配额约束。

真实场景（2026-12-03 20:16）：用户在晚上点「立即同步」，扫了 1 分钟目录
然后被「不在上传时间窗（01:00-06:00）」拦下，看起来像死循环。

运行：.venv/bin/python -m unittest tests.test_governor_manual -v
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)

import governor  # noqa: E402


def ts_at(y, mo, d, h, mi):
    return datetime.datetime(y, mo, d, h, mi).timestamp()


class GovernorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-gov-")
        self.state = os.path.join(self.tmp, "governor.json")
        self._manual = os.environ.pop("NAS2115_MANUAL", None)

    def tearDown(self):
        if self._manual is not None:
            os.environ["NAS2115_MANUAL"] = self._manual
        else:
            os.environ.pop("NAS2115_MANUAL", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def gov(self, **cfg):
        c = {"UPLOAD_WINDOW": "01:00-06:00", "UPLOAD_RATE": "10M",
             "DUTY_ON": 0, "DUTY_OFF": 0, "DAILY_MAX_GB": 400, "REBOOT_WINDOW": ""}
        c.update(cfg)
        return governor.Governor(c, self.state)

    # ---------- 时间窗判定 ----------
    def test_window_boundaries(self):
        g = self.gov()
        self.assertTrue(g.in_window(ts_at(2026, 12, 3, 2, 0)))
        self.assertTrue(g.in_window(ts_at(2026, 12, 3, 1, 0)), "起点含")
        self.assertFalse(g.in_window(ts_at(2026, 12, 3, 6, 0)), "终点不含")
        self.assertFalse(g.in_window(ts_at(2026, 12, 3, 20, 16)))

    def test_window_across_midnight(self):
        g = self.gov(UPLOAD_WINDOW="23:00-02:00")
        self.assertTrue(g.in_window(ts_at(2026, 12, 3, 23, 30)))
        self.assertTrue(g.in_window(ts_at(2026, 12, 3, 1, 0)))
        self.assertFalse(g.in_window(ts_at(2026, 12, 3, 12, 0)))

    def test_empty_window_means_all_day(self):
        g = self.gov(UPLOAD_WINDOW="")
        self.assertTrue(g.in_window(ts_at(2026, 12, 3, 20, 16)))

    # ---------- 手动 vs 定时 ----------
    def test_manual_bypasses_window_and_quota(self):
        os.environ["NAS2115_MANUAL"] = "1"
        g = self.gov(DAILY_MAX_GB=1)
        g.st["bytes"] = 5 * 1024 ** 3          # 今日早已超额
        g.in_window = lambda ts=None: False    # 且不在窗口
        logs = []
        self.assertTrue(g.wait_or_stop(logs.append), "手动同步必须放行")
        self.assertEqual(g.last_reason, "")
        self.assertTrue(any("手动同步" in x and "限速" in x for x in logs), "要说明只保留限速")
        st = g.status()
        self.assertTrue(st["manual"])
        self.assertIn("next_window", st)

    def test_scheduled_run_outside_window_stops_with_reason(self):
        g = self.gov()
        g.in_window = lambda ts=None: False
        logs = []
        self.assertFalse(g.wait_or_stop(logs.append))
        self.assertEqual(g.last_reason, "window")
        joined = "\n".join(logs)
        self.assertIn("不在上传时间窗", joined)
        self.assertIn("下一个窗口", joined, "要告诉用户下一次什么时候能传")

    def test_scheduled_run_over_quota_stops_with_reason(self):
        g = self.gov(DAILY_MAX_GB=1)
        g.st["bytes"] = 2 * 1024 ** 3
        g.in_window = lambda ts=None: True
        logs = []
        self.assertFalse(g.wait_or_stop(logs.append))
        self.assertEqual(g.last_reason, "quota")
        self.assertIn("明天 00:00", "\n".join(logs))

    def test_next_window_text_when_outside(self):
        g = self.gov()
        g.in_window = lambda ts=None: False
        txt = g.next_window_text()
        self.assertIn("下一个窗口 01:00", txt)
        self.assertIn("后", txt)

    def test_next_window_text_when_inside(self):
        g = self.gov()
        g.in_window = lambda ts=None: True
        self.assertIn("当前在窗口内", g.next_window_text())

    def test_manual_flag_rejects_zero_string(self):
        for v, expect in (("0", False), ("false", False), ("", False), ("1", True), ("yes", True)):
            os.environ["NAS2115_MANUAL"] = v
            self.assertEqual(self.gov().manual, expect, "NAS2115_MANUAL=%r" % v)


if __name__ == "__main__":
    unittest.main()
