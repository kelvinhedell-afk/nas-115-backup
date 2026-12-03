#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一活动流：所有模块把「正在做什么」写进 state/activity.jsonl，界面统一展示。"""
import json, os, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(ROOT, "state", "activity.jsonl")
MAX_LINES = 4000


def emit(source, action, detail="", level="info", extra=None,
         notify=True, key=None, dedupe_min=None):
    """写活动流；warn/err 级别会自动转成 PushPlus 告警（同一 key 在窗口内只推一次）。

    notify=False 用于纯界面刷新类的记录，不打扰用户。
    """
    rec = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "t": time.time(), "src": source, "act": action,
           "msg": str(detail)[:300], "lv": level}
    if extra:
        rec["x"] = extra
    try:
        os.makedirs(os.path.dirname(PATH), exist_ok=True)
        with open(PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _trim()
    except Exception:
        pass
    lv = str(level or "info").lower()
    if notify and lv in ("warn", "warning", "err", "error", "critical"):
        try:
            import notifier
            real = {"warning": "warn", "err": "error"}.get(lv, lv)
            notifier.alert(real, action, detail, key=key or ("%s|%s" % (source, action)),
                           source=source, extra=extra, dedupe_min=dedupe_min)
        except Exception:
            pass


def _trim():
    try:
        if os.path.getsize(PATH) < 2 * 1024 * 1024:
            return
        with open(PATH, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-MAX_LINES:]
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp, PATH)
    except Exception:
        pass


def tail(n=80, src=None):
    out = []
    try:
        with open(PATH, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-max(n * 3, 200):]
        for line in reversed(lines):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if src and r.get("src") != src:
                continue
            out.append(r)
            if len(out) >= n:
                break
    except Exception:
        pass
    return out
