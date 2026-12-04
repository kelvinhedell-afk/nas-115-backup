#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""告警分级 + PushPlus 推送。

设计原则：
1) 任何模块只要通过 activity.emit(..., level="warn"/"err") 上报，就会自动进入本模块，
   不需要每个脚本自己写推送逻辑；
2) 推送失败绝不影响主流程（全部 try/except 吞掉，只记状态）；
3) 同一类告警在去重窗口内只推一次，避免每 15 分钟自检把手机刷屏；
4) 每天有推送上限，超了只落盘不推；
5) 没有配置 token 时照样记录告警，页面能看到，配好 token 后不影响历史。

等级（数字越大越严重）：
    debug 10 / info 20 / notice 25 / warn 30 / error 40 / critical 50
"""
import json
import os
import re
import time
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

# 最近一次发送的细节（流水号 / 平台返回码），push() 写、_mark_result() 落盘。
LAST = {}

# PushPlus 平台自己的硬限制（官方文档：1 分钟 5 次请求；相同内容 1 小时 3 条）。
# 超过时接口仍然返回 code=200 + 流水号，但消息**不会**投递——所以本地必须自己拦。
GATE_MIN_GAP = 15      # 两次测试之间至少隔 15 秒
GATE_MAX_PER_MIN = 5   # 1 分钟内最多 5 次

ALERT_KEYS = ("debug", "info", "notice", "warn", "error", "critical")


def _read_env_file():
    out = {}
    try:
        with open(CONF, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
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
    try:
        dedupe = int(float(g("PUSH_DEDUPE_MIN", "30") or 30))
    except Exception:
        dedupe = 30
    return {"token": token, "level": lv, "daily_max": daily, "dedupe_min": dedupe,
            "enabled": (g("PUSH_ENABLED", "1") or "1").strip() not in ("0", "false", "off")}


def _load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _trim(path, keep=MAX_ALERTS):
    try:
        if os.path.getsize(path) < 1024 * 1024:
            return
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        if len(lines) > keep:
            with open(path, "w", encoding="utf-8") as f:
                f.writelines(lines[-keep:])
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
    try:
        with open(ALERTS, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-max(1, int(n)):]
    except Exception:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return list(reversed(out))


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
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


CODE_HINT = {
    900: "账号当日推送次数已用尽，平台不再投递",
    902: "请求过于频繁，平台丢弃了这条",
    903: "token 无效（可能被重置或复制不全）",
    905: "账号未实名，平台禁止调用发送接口",
    999: "token 为空",
}


def _gate_ok():
    """本地限流：PushPlus 超频时不报错、只静默丢消息，所以先自己拦一道。"""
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
                       "再点也算没发。请等 %d 秒后再试。" % (GATE_MIN_GAP, GATE_MAX_PER_MIN, GATE_MIN_GAP))
    if len([t for t in ts if now - t < 60]) >= GATE_MAX_PER_MIN:
        return False, ("1 分钟内已经发了 %d 次，到了 PushPlus 的频率上限，继续发只会被丢弃且不计投递。"
                       "请 1 分钟后再点。" % GATE_MAX_PER_MIN)
    ts.append(now)
    _save(PUSH_GATE, {"ts": ts[-50:]})
    return True, ""


def push(level, title, detail="", extra=None, token=None, ignore_enabled=False):
    """真正发一条 PushPlus；返回 (ok, msg)。

    token：临时指定 token（页面「发送测试」用，可以不先保存）；
    ignore_enabled：测试通道时忽略「启用推送」开关——开关关着也该能验证 token 是否可用。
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
    for attempt in range(2):
        try:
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
                # data 是消息流水号。注意：200 只代表「平台受理了请求」，
                # 投递是异步的，也可能被微信侧挡住——不要当成「用户已收到」。
                LAST.clear()
                LAST.update({"id": str(j.get("data") or ""), "code": 200, "msg": "已受理"})
                return True, "ok"
            LAST.clear()
            LAST.update({"id": "", "code": code, "msg": str(j.get("msg") or "")[:120]})
            last = "PushPlus code=%s（%s）%s" % (code, CODE_HINT.get(code, "未知原因"),
                                               str(j.get("msg"))[:100])
        except Exception as e:
            last = "%s: %s" % (type(e).__name__, str(e)[:120])
        time.sleep(1.5 * (attempt + 1))
    return False, last


def _mark_result(ok, err=""):
    st = _load(PUSH_STATE, {})
    ps = _load(PUSH_STATUS, {})
    ps.update({"last": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "last_ok": bool(ok), "last_error": "" if ok else str(err)[:200],
               "last_id": LAST.get("id", ""), "last_code": LAST.get("code"),
               "day": st.get("day"), "day_count": st.get("day_count", 0)})
    _save(PUSH_STATUS, ps)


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

        pst = _load(PUSH_STATE, {})
        today = datetime.date.today().isoformat()
        if pst.get("day") != today:
            pst = {"day": today, "day_count": 0, "keys": {}}
        rec = pst.setdefault("keys", {}).get(dk) or {}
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

        queued = False
        if should_push and not reason:
            # 后台线程发送：推送慢/超时绝不能拖住同步主循环
            queued = True
            # 配额与去重必须在「入队时」记账：推送在后台线程里跑，
            # 若等线程发完再计数，连续多条告警会同时看到旧计数而突破上限。
            pst.setdefault("keys", {})[dk] = {"ts": now, "count": int(rec.get("count", 0)) + 1}
            pst["day_count"] = int(pst.get("day_count", 0)) + 1
            _save(PUSH_STATE, pst)

            def _worker(_lv=level, _ti=title, _de=detail, _ex=extra, _k=dk):
                ok, msg = push(_lv, _ti, _de, _ex)
                if ok:
                    _mark_result(True)
                    return
                # 发送失败：退还配额、清掉去重标记，下次同类告警还能再试
                st = _load(PUSH_STATE, {})
                st["day_count"] = max(0, int(st.get("day_count", 0)) - 1)
                st.get("keys", {}).pop(_k, None)
                _save(PUSH_STATE, st)
                _mark_result(False, msg)

            # 非守护线程：python 退出时会等它发完（最多十几秒），
            # 用守护线程的话解释器收尾时可能把正在做 SSL 的线程直接掐掉（实测出现过 segfault）。
            try:
                import threading
                threading.Thread(target=_worker, daemon=False).start()
            except Exception:
                _worker()
        entry = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                 "t": now, "lv": level, "cn": CN.get(level, level),
                 "title": str(title)[:200], "detail": str(detail)[:800],
                 "src": source, "queued": queued, "pushed": None if queued else False,
                 "why": reason}
        if extra:
            entry["x"] = {k: str(v)[:200] for k, v in list(extra.items())[:10]}
        os.makedirs(os.path.dirname(ALERTS), exist_ok=True)
        with open(ALERTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _trim(ALERTS)
        return entry
    except Exception as e:
        return {"ok": False, "error": str(e)}


def selftest(token=None, level=None):
    """页面「发送测试」：无视阈值、去重与启用开关，直接推一条。

    token 可传页面里刚粘贴、尚未保存的值；level 目前只用于将来按等级试推，留参备用。
    """
    s = settings()
    tok = (token or s["token"] or "").strip()
    if not tok:
        return {"ok": False, "msg": "还没填 PushPlus token（先到 pushplus.plus 复制 token 填进来）"}
    gate_ok, gate_msg = _gate_ok()
    if not gate_ok:
        return {"ok": False, "msg": gate_msg}
    # 内容每次都带时间戳+随机码：PushPlus 对「相同内容 1 小时 3 条」会静默丢弃，
    # 反复点测试如果发的是同一段文字，第 4 次起接口仍返回成功、微信却没有。
    now = datetime.datetime.now()
    stamp = now.strftime("%H:%M:%S")
    nonce = "%04x" % (int(time.time() * 1000) % 0xFFFF)
    ok, msg = push("notice", "通道自检 %s %s" % (stamp, nonce),
                   "这是一条测试消息（编号 %s %s）。收到即说明微信侧通道正常。" % (stamp, nonce),
                   {"来源": "WebUI 手动测试", "编号": nonce},
                   token=tok, ignore_enabled=True)
    _mark_result(ok, "" if ok else msg)
    if not ok:
        return {"ok": False, "msg": "发送失败：" + msg, "code": LAST.get("code")}
    mid = LAST.get("id") or ""
    note = "" if s["enabled"] else " 另外：推送开关目前是关闭的，正式告警仍不会推——勾选「启用推送」并保存后才生效。"
    return {"ok": True, "id": mid,
            "msg": "已交给 PushPlus（流水号 %s）。注意：平台返回成功只代表「已受理」，投递是异步的；"
                   "若 1 分钟内微信没反应，看下面「收不到怎么排查」。%s" % (mid or "—", note)}
