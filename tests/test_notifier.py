# -*- coding: utf-8 -*-
"""告警分级 + PushPlus 推送的离线测试（不出网、不碰真实 state/）。

钉住三件真实事故：
1) 日配额若等推送完成才计数，连续多条告警会突破上限（实测 daily_max=2 发了 3 条）；
2) 推送失败必须退还配额并清去重标记，否则一次网络抖动就永久静音；
3) activity.emit 是告警总入口：warn/error 必须转成告警，notify=False 不能推。

运行：.venv/bin/python -m unittest tests.test_notifier -v
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)
sys.path.insert(0, HERE)

import activity  # noqa: E402
import notifier as nt  # noqa: E402

ENV_KEYS = ("PUSHPLUS_TOKEN", "PUSH_LEVEL", "PUSH_DAILY_MAX", "PUSH_DEDUPE_MIN", "PUSH_ENABLED")


class NotifierCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-nt-")
        os.makedirs(os.path.join(self.tmp, "state"))
        self._saved = {k: getattr(nt, k) for k in ("ALERTS", "PUSH_STATE", "PUSH_STATUS",
                                                  "PUSH_GATE", "CONF", "push")}
        self._act_path = activity.PATH
        st = os.path.join(self.tmp, "state")
        nt.ALERTS = os.path.join(st, "alerts.jsonl")
        nt.PUSH_STATE = os.path.join(st, "push_state.json")
        nt.PUSH_STATUS = os.path.join(st, "push_status.json")
        nt.PUSH_GATE = os.path.join(st, "push_gate.json")
        nt.CONF = os.path.join(self.tmp, "config.env")
        activity.PATH = os.path.join(st, "activity.jsonl")

        self.sent = []
        self.ok = True
        self.fail_msg = "boom"

        def fake_push(level, title, detail="", extra=None, **kw):
            self.sent.append({"lv": level, "title": title, "detail": detail, "kw": kw})
            return (True, "ok") if self.ok else (False, self.fail_msg)

        nt.PACE_ENABLED = False
        nt.push = fake_push

        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ.update({"PUSHPLUS_TOKEN": "tok", "PUSH_LEVEL": "warn",
                           "PUSH_DAILY_MAX": "30", "PUSH_DEDUPE_MIN": "30", "PUSH_ENABLED": "1"})

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for k, v in self._saved.items():
            setattr(nt, k, v)
        activity.PATH = self._act_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- 工具 ----------
    def wait_sent(self, n, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end and len(self.sent) < n:
            time.sleep(0.02)
        time.sleep(0.05)
        return len(self.sent)

    def push_state(self):
        with open(nt.PUSH_STATE, encoding="utf-8") as f:
            return json.load(f)

    def alerts(self):
        try:
            with open(nt.ALERTS, encoding="utf-8") as f:
                return [json.loads(x) for x in f if x.strip()]
        except FileNotFoundError:
            return []

    # ---------- 阈值 ----------
    def test_below_threshold_is_recorded_but_not_pushed(self):
        os.environ["PUSH_LEVEL"] = "error"
        e = nt.alert("warn", "普通提醒", "这条不该打扰用户", key="k1")
        self.assertTrue(self.wait_sent(0, timeout=0.4) == 0)
        self.assertFalse(e["queued"])
        self.assertIn("低于阈值", e["why"])
        self.assertEqual(len(self.alerts()), 1, "低于阈值也要留下记录，页面才能看到")

    # ---------- 去重 ----------
    def test_same_key_pushes_once_within_window(self):
        nt.alert("warn", "窗口结束", "还剩 3 个文件", key="sync|window")
        self.assertEqual(self.wait_sent(1), 1)
        e2 = nt.alert("warn", "窗口结束", "还剩 3 个文件", key="sync|window")
        time.sleep(0.2)
        self.assertEqual(len(self.sent), 1, "同一 key 在去重窗口内只能推一次")
        self.assertIn("去重", e2["why"])

    def test_different_keys_both_push(self):
        nt.alert("warn", "A", "", key="a")
        nt.alert("error", "B", "", key="b")
        self.assertEqual(self.wait_sent(2), 2)

    # ---------- 日上限（必须在入队时记账） ----------
    def test_daily_cap_counts_at_enqueue(self):
        os.environ["PUSH_DAILY_MAX"] = "2"
        for i in range(3):
            nt.alert("warn", "第 %d 条" % i, "", key="k%d" % i)
        self.assertEqual(self.wait_sent(2), 2, "上限 2 就只能推 2 条")
        time.sleep(0.3)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.push_state()["day_count"], 2)
        last = self.alerts()[-1]
        self.assertIn("上限", last["why"])

    # ---------- 失败退还 ----------
    def test_failed_push_refunds_quota_and_allows_retry(self):
        self.ok = False
        e = nt.alert("error", "推送失败的告警", "", key="retry-me")
        self.assertEqual(self.wait_sent(1), 1)
        time.sleep(0.3)
        self.assertEqual(self.push_state()["day_count"], 0, "失败必须退还配额")
        self.assertNotIn("retry-me", self.push_state().get("keys", {}), "失败必须清掉去重标记")
        self.assertFalse(nt.status()["last_ok"])

        self.ok = True
        nt.alert("error", "推送失败的告警", "", key="retry-me")
        self.assertEqual(self.wait_sent(2), 2, "下次同类告警应该还能再试")
        self.assertNotIn("本类告警已静音", json.dumps(self.alerts(), ensure_ascii=False))

    # ---------- 未配置 token ----------
    def test_no_token_records_but_does_not_push(self):
        os.environ["PUSHPLUS_TOKEN"] = ""
        e = nt.alert("critical", "磁盘快满了", "/vol1 剩余 2%")
        time.sleep(0.2)
        self.assertEqual(len(self.sent), 0)
        self.assertIn("token", e["why"])
        self.assertEqual(len(self.alerts()), 1)

    def test_disabled_switch_blocks_push(self):
        os.environ["PUSH_ENABLED"] = "0"
        e = nt.alert("warn", "关掉推送时", "", key="off")
        time.sleep(0.2)
        self.assertEqual(len(self.sent), 0)
        self.assertFalse(e["queued"])
        self.assertIn("关闭", e["why"])

    # ---------- 关掉开关也要能测通道（2026-12-03 用户实测踩到）----------
    def test_selftest_still_sends_when_switch_off(self):
        """「发送测试」是验证 token 能否送达，不该被启用开关拦住；
        开关关着只该在结果里提示，不该直接报「推送已关闭」让人无从下手。"""
        os.environ["PUSH_ENABLED"] = "0"
        j = nt.selftest(token="tok")
        self.assertTrue(j["ok"], j)
        self.assertEqual(len(self.sent), 1, "开关关着也要发出去，否则没法验证 token")
        self.assertIn("开关", j["msg"])

    def test_selftest_blocks_rapid_refire(self):
        """连点测试不能装成功：PushPlus 超频只会静默丢消息，所以要本地拦住并说明白。"""
        j1 = nt.selftest(token="tok")
        self.assertTrue(j1["ok"], j1)
        j2 = nt.selftest(token="tok")
        self.assertFalse(j2["ok"], "15 秒内的第二次必须被拦住")
        self.assertEqual(len(self.sent), 1, "被拦住的那次不该真的发出去")
        self.assertIn("静默", j2["msg"])

    def test_selftest_content_changes_between_calls(self):
        """相同内容 1 小时 3 条会被平台丢弃：测试文案必须每次不同。"""
        self._saved_gap = nt.GATE_MIN_GAP
        nt.GATE_MIN_GAP = 0
        try:
            nt.selftest(token="tok")
            time.sleep(0.01)
            nt.selftest(token="tok")
        finally:
            nt.GATE_MIN_GAP = self._saved_gap
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(self.sent[0]["title"], self.sent[1]["title"],
                            "两次测试的标题必须不同，否则会撞平台的「相同内容」限制")

    def test_selftest_accepts_unsaved_token(self):
        j = nt.selftest(token="fresh-from-page")
        self.assertTrue(j["ok"], j)
        self.assertEqual(self.sent[0]["kw"].get("token"), "fresh-from-page")

    def test_push_disabled_message_is_actionable(self):
        """关掉开关时错误信息要告诉人下一步点什么，不能只说「推送已关闭」。"""
        os.environ["PUSH_ENABLED"] = "0"
        real_push = self._saved["push"]
        ok, msg = real_push("warn", "x")
        self.assertFalse(ok)
        self.assertIn("启用推送", msg)

    # ---------- activity 是总入口 ----------
    def test_activity_warn_reaches_notifier(self):
        calls = []
        orig = nt.alert
        nt.alert = lambda *a, **kw: calls.append((a, kw))
        try:
            activity.emit("sync", "本轮自动停止", "不在上传时间窗内", "warn")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][0], "warn")
            self.assertEqual(calls[0][1].get("source"), "sync")

            activity.emit("sync", "普通进展", "已上传 10 个文件", "info")
            self.assertEqual(len(calls), 1, "info 不该触发告警")

            activity.emit("selfcheck", "18 项检查完成", "全绿", "warn", notify=False)
            self.assertEqual(len(calls), 1, "notify=False 的控制类记录不该推送")

            activity.emit("sync", "115 风控", "405", "error")
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][0][0], "error")
        finally:
            nt.alert = orig


if __name__ == "__main__":
    unittest.main()
