#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一活动流：所有模块把「正在做什么」写进 state/activity.jsonl，界面统一展示。"""
import fcntl, json, os, time, datetime, contextlib

ROOT = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(ROOT, "state", "activity.jsonl")
MAX_LINES = 4000
LOCK_PATH = os.path.join(ROOT, "state", ".activity.lock")


@contextlib.contextmanager
def _locked():
    lp = os.path.join(os.path.dirname(PATH), ".activity.lock")
    os.makedirs(os.path.dirname(lp), exist_ok=True)
    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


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
        with _locked():
            with open(PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            _trim_unlocked()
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


def _trim_unlocked():
    try:
        if os.path.getsize(PATH) < 2 * 1024 * 1024:
            return
        with open(PATH, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-MAX_LINES:]
        tmp = "%s.tmp.%d" % (PATH, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            f.writelines(lines)
        os.replace(tmp, PATH)
    except Exception:
        pass


def _trim():
    try:
        with _locked():
            _trim_unlocked()
    except Exception:
        pass


def _read_last_block(f, pos, size):
    start = max(0, pos - size)
    f.seek(start)
    data = f.read(pos - start)
    if start > 0 and b"\n" in data:
        data = data.split(b"\n", 1)[1]
    return data.decode("utf-8", "replace").splitlines(), start


def tail(n=80, src=None):
    """按倒序返回最近 n 条；若过滤 src 后尾部不足，自动往前翻块直到凑够或文件开头。"""
    n = max(1, int(n or 80))
    out = []
    try:
        with open(PATH, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            size = 256 * 1024
            while pos > 0 and len(out) < n:
                lines, start = _read_last_block(f, pos, size)
                for line in reversed(lines):
                    if not line.strip():
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if src and r.get("src") != src:
                        continue
                    out.append(r)
                    if len(out) >= n:
                        break
                pos = start
    except Exception:
        pass
    return out
