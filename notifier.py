#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警分级 + PushPlus 推送。

设计原则：
1) 任何模块只要通过 activity.emit(..., level="warn"/"err") 上报，就会自动进入本模块；
2) 推送失败绝不影响主流程（全部 try/except 吞掉，只记状态）；
3) 同一类告警在去重窗口内只推一次；
4) 每天有推送上限，超了只落盘不推；入队时即记账（锁内原子），失败退款只退自己那笔；
5) PushPlus code=200 只代表「平台受理」，告警记录里如实标 pushed=True（已受理）与流水号，
   本地拦截/发送失败回填 pushed=False + why，绝不把「排队中」显示成「已推送」。

等级（数字越大越严重）：
    debug 10 / info 20 / notice 25 / warn 30 / error 40 / critical 50
"""
import contextlib
import fcntl
import json
import os
import re
import threading
import time
import uuid
import datetime
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
ALERTS = os.path.join(ROOT, "state", "alerts.jsonl")
PUSH_STATE = os.path.join(ROOT, "state", "push_state.json")
PUSH_STATUS = os.path.join(ROOT, "state", "push_status.json")
PUSH_GATE = os.path.join(ROOT, "state", "push_gate.json")
CONF = os.path.join(ROOT, "config.env")

LEVELS = {"debug": 10, "info": 20, "notice": 25, "warn": 30, "error": 40, "critical": 50}
CN = {"debug": "调试", "info": "信息", "notice": "提醒", "warn": "警告", "error": "错误", "critical": "严重"}
ICON = {"debug": "·", "info": "ℹ️", "notice": "🔔", "warn": "⚠️", "error": "❌", "critical": "🚨"}
COLOR = {"debug": "#888", "info": "#2b6cb0", "notice": "#2b6cb0",
         "warn": "#b7791f", "error": "#c53030", "critical": "#9b2c2c"}
HOST = "NAS→115 备份"
SEND_URL = "https://www.pushplus.plus/send"
MAX_ALERTS = 2000

# 兼容老代码的全局最近一次结果；selftest 与 _worker 各自读线程局部 _TLS.last，避免并发串号。
LAST = {}
_TLS = threading.local()

GATE_MIN_GAP = 15      # 两次测试之间至少隔 15 秒
GATE_MAX_PER_MIN = 5   # 1 分钟内最多 5 次


def _unquote(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        inner = v[1:-1]
        return inner.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\").replace("\\$", "$").replace("\\`", "`")
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1]
    return v


def _read_env_file():
    try:
        import nasutil
        return nasutil.read_env(CONF)
    except Exception:
        out = {}
        try:
            with open(CONF, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    out[k.strip()] = _unquote(v)
        except Exception:
            pass
        return out


def settings():
    """推送配置：config.env 为准，环境变量优先（便于临时覆盖）。"""
    cfg = _read_env_file()

    def g(key, default=""):
        return os.environ.get(key, cfg.get(key, default))

    token = (g("PUSHPLUS_TOKEN") or "").strip()
    lv = (g("PUSH_LEVEL", "warn") or "warn").strip().lower()
    if lv not in LEVELS:
        lv = "warn"
    try:
        daily = int(float(g("PUSH_DAILY_MAX", "30") or 30))
    except Exception:
        daily = 30
    daily = max(1, min(200, daily))
    try:
        dedupe = int(float(g("PUSH_DEDUPE_MIN", "30") or 30))
    except Exception:
        dedupe = 30
    dedupe = max(0, min(1440, dedupe))
    return {"token": token, "level": lv, "daily_max": daily, "dedupe_min": dedupe,
            "enabled": (g("PUSH_ENABLED", "1") or "1").strip() not in ("0", "false", "off")}


@contextlib.contextmanager
def _locked():
    d = os.path.dirname(PUSH_STATE) or "."
    os.makedirs(d, exist_ok=True)
    lp = os.path.join(d, ".push.lock")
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


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, obj):
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except Exception:
            pass


def _trim_unlocked(path=ALERTS, keep=MAX_ALERTS):
    try:
        if os.path.getsize(path) < 1024 * 1024:
            return
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if len(lines) > keep:
            tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(lines[-keep:])
            os.replace(tmp, path)
    except Exception:
        pass


def _trim(path=None, keep=MAX_ALERTS):
    try:
        with _locked():
            _trim_unlocked(path or ALERTS, keep)
    except Exception:
        pass


def status():
    st = _load(PUSH_STATUS, {})
    s = settings()
    return {"token_set": bool(s["token"]), "level": s["level"], "daily_max": s["daily_max"],
            "enabled": s["enabled"], "today_pushed": st.get("day_count", 0),
            "last": st.get("last") or None, "last_ok": st.get("last_ok"),
            "last_error": st.get("last_error", ""), "last_id": st.get("last_id", ""),
            "last_code": st.get("last_code")}


def recent(n=50):
    n = max(1, int(n))
    out = []
    try:
        with open(ALERTS, "rb") as f:
            pos = f.seek(0, os.SEEK_END)
            size = 256 * 1024
            while pos > 0 and len(out) < n:
                start = max(0, pos - size)
                f.seek(start)
                data = f.read(pos - start)
                if start > 0 and b"\n" in data:
                    data = data.split(b"\n", 1)[1]
                for line in reversed(data.decode("utf-8", "replace").splitlines()):
                    if not line.strip():
                        continue
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
                    if len(out) >= n:
                        break
                pos = start
    except Exception:
        return []
    return out


def _html(level, title, detail, extra=None):
    color = COLOR.get(level, "#333")
    rows = []
    if detail:
        rows.append('<div style="margin:8px 0;white-space:pre-wrap;word-break:break-all">%s</div>' % _esc(detail))
    if extra:
        for k, v in extra.items():
            rows.append('<div style="color:#555;font-size:12px">%s：%s</div>' % (_esc(str(k)), _esc(str(v))))
    rows.append('<div style="margin-top:10px;color:#888;font-size:12px">%s · %s</div>'
                % (_esc(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")), _esc(HOST)))
    return ('<div style="font-family:-apple-system,Segoe UI,sans-serif">'
            '<div style="font-size:15px;font-weight:600;color:%s">%s %s</div>%s</div>'
            % (color, ICON.get(level, ""), _esc(title), "".join(rows)))


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&#39;"))


CODE_HINT = {
    900: "账号当日推送次数已用尽，平台不再投递",
    902: "请求过于频繁，平台丢弃了这条",
    903: "token 无效（可能被重置或复制不全）",
    905: "账号未实名，平台禁止调用发送接口",
    999: "token 为空",
}


def _gate_ok():
    """本地限流（锁内读改写）：PushPlus 超频时不报错、只静默丢消息，所以先自己拦一道。"""
    with _locked():
        now = time.time()
        rec = _load(PUSH_GATE, {"ts": []})
        ts = []
        for x in (rec.get("ts") or []):
            try:
                ts.append(float(x))
            except Exception:
                pass
        ts = [t for t in ts if 0 <= now - t < 3600]
        if ts and now - max(ts) < GATE_MIN_GAP:
            return False, ("刚发过一条（不到 %d 秒）。PushPlus 对 1 分钟内超过 %d 次请求会**静默丢弃**，"
                           "再点也算没发。请等 %d 秒后再试。" % (GATE_MIN_GAP, GATE_MAX_PER_MIN,
                                                               max(1, int(GATE_MIN_GAP - (now - max(ts))) + 1)))
        if len([t for t in ts if now - t < 60]) >= GATE_MAX_PER_MIN:
            return False, ("1 分钟内已经发了 %d 次，到了 PushPlus 的频率上限，继续发只会被丢弃且不计投递。"
                           "请 1 分钟后再点。" % GATE_MAX_PER_MIN)
        ts.append(now)
        _save(PUSH_GATE, {"ts": ts[-50:]})
        return True, ""


PACE_ENABLED = True
RATE_MIN_GAP = 3.0        # 任意两次 PushPlus 请求至少间隔 3 秒
RATE_MAX_PER_WINDOW = 4   # 任意 60 秒窗口内最多 4 次（低于平台「1 分钟 5 次丢弃」红线）
RATE_WINDOW_SEC = 60.0


def _next_slot(slots, now):
    # 给定已预约槽位列表，返回满足间隔与窗口配额的最早时间点（纯函数，便于压测验证）
    # 注意：cand 必须严格单调前进——旧写法在「窗口长度接近/小于最小间隔」的参数组合下会来回振荡死循环。
    slots = sorted(float(x) for x in slots)
    cand = now
    if slots and cand - slots[-1] < RATE_MIN_GAP:
        cand = slots[-1] + RATE_MIN_GAP
    for _ in range(len(slots) + 2):
        win = [t for t in slots if cand - RATE_WINDOW_SEC < t <= cand]
        if len(win) < RATE_MAX_PER_WINDOW:
            return cand
        nxt = win[0] + RATE_WINDOW_SEC + 0.05
        if slots and nxt - slots[-1] < RATE_MIN_GAP:
            nxt = slots[-1] + RATE_MIN_GAP
        if nxt <= cand:
            nxt = cand + max(RATE_MIN_GAP, 0.05)
        cand = nxt
    return cand


def _wait_rate_slot():
    # 跨进程速率整形：锁内预约槽位、锁外等待。保证多进程并发告警不会撞穿 PushPlus 频率红线。
    if not PACE_ENABLED:
        return
    import fcntl
    st_dir = os.path.dirname(os.path.abspath(PUSH_STATE)) or "."
    try:
        os.makedirs(st_dir, exist_ok=True)
    except OSError:
        return
    rlock = os.path.join(st_dir, ".push_rate.lock")
    rfile = os.path.join(st_dir, "push_rate.json")
    cand = time.time()
    try:
        with open(rlock, "a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                now = time.time()
                slots = []
                try:
                    with open(rfile, encoding="utf-8") as f:
                        raw = json.load(f)
                    for x in (raw.get("slots") or []):
                        x = float(x)
                        if now - 120.0 < x < now + 300.0:
                            slots.append(x)
                except Exception:
                    slots = []
                cand = _next_slot(slots, now)
                slots.append(cand)
                slots = [x for x in slots if x > now - 180.0]
                tmp = "%s.tmp.%d.%d" % (rfile, os.getpid(), threading.get_ident())
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"slots": slots}, f)
                os.replace(tmp, rfile)
            finally:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
    except Exception:
        cand = time.time()
    delay = cand - time.time()
    if delay > 0:
        time.sleep(min(delay, 120.0))


def _record_last(d):
    _TLS.last = dict(d)
    LAST.clear()
    LAST.update(d)


def push(level, title, detail="", extra=None, token=None, ignore_enabled=False):
    """真正发一条 PushPlus；返回 (ok, msg)。

    token：临时指定 token（页面「发送测试」用，可以不先保存）；
    ignore_enabled：测试通道时忽略「启用推送」开关。
    """
    s = settings()
    tok = (token or s["token"] or "").strip()
    if not tok:
        return False, "未配置 PushPlus token（先到 pushplus.plus 复制 token 填进来）"
    if not s["enabled"] and not ignore_enabled:
        return False, "推送开关是关闭状态（设置页勾选「启用推送」并保存后才会推）"
    body = json.dumps({"token": tok,
                       "title": "[%s] %s" % (CN.get(level, level), title),
                       "content": _html(level, title, detail, extra),
                       "template": "html"}, ensure_ascii=False).encode("utf-8")
    last = ""
    for attempt in range(4):
        try:
            _wait_rate_slot()
            req = urllib.request.Request(SEND_URL, data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=6) as r:
                txt = r.read().decode("utf-8", "replace")
            try:
                j = json.loads(txt)
            except Exception:
                j = {"code": -1, "msg": txt[:120]}
            code = int(j.get("code", -1))
            if code == 200:
                _record_last({"id": str(j.get("data") or ""), "code": 200, "msg": "已受理"})
                return True, "ok"
            _record_last({"id": "", "code": code, "msg": str(j.get("msg") or "")[:120]})
            last = "PushPlus code=%s（%s）%s" % (code, CODE_HINT.get(code, "未知原因"),
                                               str(j.get("msg"))[:100])
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:120])
        if attempt < 3 and not PACE_ENABLED:
            time.sleep(0.5 * (attempt + 1))
    return False, last


def _mark_result(ok, err="", info=None):
    info = info if info is not None else (getattr(_TLS, "last", None) or LAST)
    with _locked():
        st = _load(PUSH_STATE, {})
        ps = _load(PUSH_STATUS, {})
        today = datetime.date.today().isoformat()
        ps.update({"last": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                   "last_ok": bool(ok), "last_error": "" if ok else str(err)[:200],
                   "last_id": (info or {}).get("id", ""), "last_code": (info or {}).get("code"),
                   "day": st.get("day") if st.get("day") == today else today,
                   "day_count": st.get("day_count", 0) if st.get("day") == today else 0})
        _save(PUSH_STATUS, ps)


def _record_outcome(aid, pushed, why):
    """回填 alerts.jsonl 里对应 aid 那一行的真实投递结果（原子重写）。"""
    if not aid:
        return
    try:
        with _locked():
            if not os.path.exists(ALERTS):
                return
            with open(ALERTS, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
            changed = False
            for i, line in enumerate(lines):
                if aid not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("aid") == aid:
                    obj["pushed"] = bool(pushed)
                    obj["why"] = str(why)[:200]
                    obj["done_ts"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    lines[i] = json.dumps(obj, ensure_ascii=False) + "\n"
                    changed = True
            if changed:
                tmp = "%s.tmp.%d.%d" % (ALERTS, os.getpid(), threading.get_ident())
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(lines)
                os.replace(tmp, ALERTS)
    except Exception:
        pass


def alert(level, title, detail="", key=None, source="", extra=None, dedupe_min=None):
    """记录 + 按阈值推送。永不抛异常。"""
    try:
        level = (level or "warn").lower()
        if level in ("err", "error"):
            level = "error"
        if level == "warning":
            level = "warn"
        if level not in LEVELS:
            level = "warn"
        s = settings()
        now = time.time()
        dk = key or ("%s:%s" % (source, re.sub(r"\d+", "#", title))[:80])
        aid = "%d-%d-%s" % (os.getpid(), int(now * 1000), uuid.uuid4().hex[:8])

        queued = False
        with _locked():
            pst = _load(PUSH_STATE, {})
            today = datetime.date.today().isoformat()
            if pst.get("day") != today:
                pst = {"day": today, "day_count": 0, "keys": {}}
            # 清理 48h 前的去重 key，防文件无限膨胀
            keys = pst.setdefault("keys", {})
            for k_old in list(keys.keys()):
                try:
                    if now - float((keys[k_old] or {}).get("ts", 0)) > 48 * 3600:
                        keys.pop(k_old, None)
                except Exception:
                    keys.pop(k_old, None)
            rec = keys.get(dk) or {}
            dedupe = dedupe_min if dedupe_min is not None else s["dedupe_min"]
            within = bool(rec) and (now - float(rec.get("ts", 0)) < dedupe * 60)

            should_push = (LEVELS[level] >= LEVELS[s["level"]]) and not within
            reason = ""
            if within:
                reason = "去重（%d 分钟内已推过）" % dedupe
            elif LEVELS[level] < LEVELS[s["level"]]:
                reason = "低于阈值 %s" % s["level"]
            elif not s["token"]:
                reason = "未配置 PushPlus token"
            elif not s["enabled"]:
                reason = "推送开关已关闭"
            elif int(pst.get("day_count", 0)) >= s["daily_max"]:
                reason = "今日推送已达上限 %d 条" % s["daily_max"]

            if should_push and not reason:
                queued = True
                keys[dk] = {"ts": now, "count": int(rec.get("count", 0)) + 1, "aid": aid}
                pst["day_count"] = int(pst.get("day_count", 0)) + 1
                _save(PUSH_STATE, pst)

            entry = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     "t": now, "lv": level, "cn": CN.get(level, level),
                     "title": str(title)[:200], "detail": str(detail)[:800],
                     "src": source, "aid": aid, "queued": queued,
                     "pushed": None if queued else False, "why": reason}
            if extra:
                entry["x"] = {k: str(v)[:200] for k, v in list(extra.items())[:10]}
            os.makedirs(os.path.dirname(ALERTS), exist_ok=True)
            with open(ALERTS, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _trim_unlocked(ALERTS)

        if queued:
            def _worker(_lv=level, _ti=title, _de=detail, _ex=extra, _k=dk, _aid=aid):
                try:
                    ok, msg = push(_lv, _ti, _de, _ex)
                except Exception as e:
                    ok, msg = False, "%s: %s" % (type(e).__name__, e)
                info = getattr(_TLS, "last", None) or {}
                if ok:
                    _mark_result(True, "", info)
                    mid = info.get("id") or ""
                    _record_outcome(_aid, True, "已交 PushPlus 受理" + ("（流水号 %s）" % mid if mid else "") +
                                    "；平台投递为异步，微信是否收到请在公众号确认")
                    return
                # 发送失败：退还配额、清掉去重标记（只清自己这一笔的，不误删后续重试写入的新记录）
                with _locked():
                    st = _load(PUSH_STATE, {})
                    today = datetime.date.today().isoformat()
                    if st.get("day") == today:
                        st["day_count"] = max(0, int(st.get("day_count", 0)) - 1)
                        k_rec = (st.get("keys") or {}).get(_k) or {}
                        if k_rec.get("aid") in (None, _aid):
                            st.get("keys", {}).pop(_k, None)
                        _save(PUSH_STATE, st)
                _mark_result(False, msg, info)
                _record_outcome(_aid, False, "发送失败：%s" % msg)

            try:
                threading.Thread(target=_worker, daemon=False).start()
            except Exception:
                _worker()
        return entry
    except Exception as e:
        return {"ok": False, "error": str(e)}


def selftest(token=None, level=None):
    """页面「发送测试」：无视阈值、去重与启用开关，直接推一条。"""
    s = settings()
    tok = (token or s["token"] or "").strip()
    if not tok:
        return {"ok": False, "msg": "还没填 PushPlus token（先到 pushplus.plus 复制 token 填进来）"}
    gate_ok, gate_msg = _gate_ok()
    if not gate_ok:
        return {"ok": False, "msg": gate_msg}
    now = datetime.datetime.now()
    stamp = now.strftime("%H:%M:%S")
    nonce = uuid.uuid4().hex[:4]
    _TLS.last = None  # 防止复用本线程上一次残留的 LAST 信息
    ok, msg = push("notice", "通道自检 %s %s" % (stamp, nonce),
                   "这是一条测试消息（编号 %s %s）。收到即说明微信侧通道正常。" % (stamp, nonce),
                   {"来源": "WebUI 手动测试", "编号": nonce},
                   token=tok, ignore_enabled=True)
    info = getattr(_TLS, "last", None) or {}
    _mark_result(ok, "" if ok else msg, info)
    if not ok:
        return {"ok": False, "msg": "发送失败：" + msg, "code": info.get("code")}
    mid = info.get("id") or ""
    note = "" if s["enabled"] else " 另外：推送开关目前是关闭的，正式告警仍不会推——勾选「启用推送」并保存后才生效。"
    return {"ok": True, "id": mid,
            "msg": "已交给 PushPlus（流水号 %s）。注意：平台返回成功只代表「已受理」，投递是异步的；"
                   "若 1 分钟内微信没反应，看下面「收不到怎么排查」。%s" % (mid or "—", note)}
