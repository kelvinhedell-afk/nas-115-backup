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
# 注意：不能裸子串匹配——「1405 个文件」不能命中 405，「时间窗口正常」不能命中窗口。
_RULES = [
    ("critical", ("数据损坏", "磁盘已满", "no space left", "恢复失败", "整卷回滚失败", "全部失败")),
    ("error", ("风控", "上传失败", "校验失败", "登录失效", "cookie 无效", "cookie 失效",
               "traceback", "无法连接", "认证失败", "重传失败", "核对失败")),
    ("warn", ("本轮停止", "跳过", "超时", "不一致", "缺失", "配额", "不在上传时间窗",
              "重试", "未完成", "冷却", "告警", "失败", "异常", "过期", "空间不足", "已达")),
]
_RE_HTTP_CODE = re.compile(r"(?<!\d)(405|429)(?!\d)")
_RE_ABORT = re.compile(r"(?<![a-z])abort(?:ed)?(?![a-z])", re.I)
# 明确表达「没有发生坏事」的正常统计短语：判级前先抹掉，避免「失败 0 次」被判成告警。
_ZERO_OK_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"失败\s*[率数次数]?\s*[:：=为]?\s*0(?!\d)",
        r"0\s*(?:个|条|次|项)?\s*(?:失败|错误|异常|不一致|缺失|跳过|警告|告警)",
        r"(?:不一致|缺失|错误|异常|跳过|警告|告警)\s*[:：=]?\s*0(?!\d)",
        r"0\s+(?:failed|errors?|warnings?)(?![a-z])",
        r"(?:failed|errors?|warnings?)\s*[:=]\s*0(?!\d)",
        r"无失败|无异常|无错误|没有失败|未失败",
    )
]


def classify(msg):
    s = str(msg)
    for pat in _ZERO_OK_PATTERNS:
        s = pat.sub(" ", s)
    low = s.lower()
    for lv, words in _RULES:
        for w in words:
            if w.lower() in low:
                return lv
    if _RE_HTTP_CODE.search(s):
        return "error"
    if _RE_ABORT.search(s):
        return "error"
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
