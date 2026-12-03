#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一分级日志。

所有模块的日志都走这里，统一格式：

    [2026-12-03 20:16:25] [警告] 不在上传时间窗（01:00-06:00）内，本轮停止

等级与 notifier 一致：debug / info / notice / warn / error / critical。
没显式给等级时按关键字判（保守：拿不准就是 info，别把正常信息标成告警）。
"""
import datetime
import os
import re

LEVELS = {"debug": 10, "info": 20, "notice": 25, "warn": 30, "error": 40, "critical": 50}
CN = {"debug": "调试", "info": "信息", "notice": "提醒", "warn": "警告", "error": "错误", "critical": "严重"}

# 关键字判级。顺序从重到轻，命中即返回。
_RULES = [
    ("critical", ("数据损坏", "磁盘已满", "no space left", "恢复失败", "整卷", "全部失败")),
    ("error", ("风控", "405", "上传失败", "校验失败", "登录失效", "cookie 无效", "cookie 失效",
               "traceback", "无法连接", "认证失败", "abort", "中止", "重传失败", "核对失败")),
    ("warn", ("停止", "跳过", "超时", "不一致", "缺失", "配额", "窗口", "重试", "未完成",
              "冷却", "告警", "失败", "异常", "过期", "空间不足", "已达")),
]


def classify(msg):
    s = str(msg).lower()
    for lv, words in _RULES:
        for w in words:
            if w.lower() in s:
                return lv
    return "info"


def fmt(msg, level=None, ts=None):
    lv = (level or classify(msg)).lower()
    if lv not in LEVELS:
        lv = "info"
    t = ts or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return "[%s] [%s] %s" % (t, CN[lv], str(msg)), lv


def _notify(level, msg):
    """日志行触发的推送：只推 error/critical，warn 由 activity/自检按去重节奏推，避免刷屏。"""
    if level not in ("error", "critical"):
        return
    try:
        import notifier
        notifier.alert(level, str(msg)[:80], str(msg), key="log:" + re.sub(r"\d+", "#", str(msg))[:80],
                       source="log", dedupe_min=30)
    except Exception:
        pass


def write(path, msg, level=None, echo=True, notify=True):
    """追加一行分级日志；返回 (line, level)。永不抛异常。"""
    line, lv = fmt(msg, level)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if echo:
        try:
            print(line, flush=True)
        except Exception:
            pass
    if notify:
        _notify(lv, msg)
    return line, lv


def daily(dirpath, prefix="sync"):
    return os.path.join(dirpath, "%s-%s.log" % (prefix, datetime.date.today().strftime("%Y%m%d")))
