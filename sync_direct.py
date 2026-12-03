#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS → 115 直传同步（官方接口：自建列目录/建目录，p115client 负责上传与秒传）"""
import fnmatch, json, os, subprocess, sys, time, datetime, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
from governor import Governor
import logkit

CONF = os.path.join(ROOT, "config.env")
CK = os.path.join(ROOT, "state", "115_cookies.json")
PROG = os.path.join(ROOT, "state", "progress115.json")
LOGS = os.path.join(ROOT, "logs")
SEP = "\x1f"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0 Safari/537.36"


def cfg():
    code = ('. "$1" >/dev/null 2>&1 || true; printf "%s\\x1f" "$SOURCE_DIRS" "$TARGET_ROOT" "$EXCLUDES" '
            '"$UPLOAD_WINDOW" "$UPLOAD_RATE" "$DUTY_ON" "$DUTY_OFF" "$DAILY_MAX_GB"')
    p = subprocess.run(["/bin/bash", "-c", code, "cfg", CONF], capture_output=True, timeout=10)
    parts = p.stdout.decode("utf-8", "replace").split(SEP)
    keys = ["SOURCE_DIRS", "TARGET_ROOT", "EXCLUDES",
            "UPLOAD_WINDOW", "UPLOAD_RATE", "DUTY_ON", "DUTY_OFF", "DAILY_MAX_GB"]
    d = {k: v.strip() for k, v in zip(keys, parts)}
    if os.environ.get("SYNC_SOURCES"):
        d["SOURCE_DIRS"] = os.environ["SYNC_SOURCES"]
    if os.environ.get("SYNC_TARGET"):
        d["TARGET_ROOT"] = os.environ["SYNC_TARGET"]
    return d


def target_parts(tr):
    t = (tr or "").strip()
    for pre in ("cd2:/115open", "cd2:/", "115open"):
        if t.startswith(pre):
            t = t[len(pre):]
            break
    return [x for x in t.split("/") if x]


def log(msg):
    """统一分级日志：形如 [2026-12-03 20:16:25] [警告] ..."""
    logkit.write(logkit.daily(LOGS), msg, echo=True)


RUN_STATUS = os.path.join(ROOT, "state", "run_status.json")
UPLOAD_BUSY = os.path.join(ROOT, "state", "upload_busy")   # 其它大任务上传中标记


def wait_upload_idle(limit=6 * 3600, log=print):
    """镜像上传期间让路，避免两条上行叠加（防 PCDN）"""
    if not os.path.exists(UPLOAD_BUSY):
        return True
    # 标记里存的是 pid：进程已退出说明是残留，直接清掉
    try:
        pid = int(open(UPLOAD_BUSY, encoding="utf-8").read().strip() or 0)
    except Exception:
        pid = 0
    if pid and not os.path.exists("/proc/%d" % pid):
        try:
            os.remove(UPLOAD_BUSY)
        except Exception:
            pass
        log("清理残留的上传占位标记（进程 %d 已退出）" % pid)
        return True
    log("检测到镜像上传进行中，主同步等待其完成…")
    t0 = time.time()
    while time.time() - t0 < limit and os.path.exists(UPLOAD_BUSY):
        time.sleep(60)
    if os.path.exists(UPLOAD_BUSY):
        log("等待超时，主同步继续")
        return False
    log("镜像上传已结束，主同步继续（等待 %d 分钟）" % ((time.time() - t0) // 60))
    return True


def set_run_status(reason, code, stat=None):
    """记录本轮结束原因，供页面展示（窗口结束/配额用尽/完成/风控）"""
    stat = stat or {}
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "reason": reason, "code": code,
            "files_done": stat.get("files_done"), "files_total": stat.get("files_total"),
            "bytes_done": stat.get("bytes_done"), "bytes_total": stat.get("bytes_total")}
    try:
        tmp = RUN_STATUS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, RUN_STATUS)
    except Exception:
        pass


def _act(action, msg="", lv="info"):
    try:
        import activity
        activity.emit("sync", action, msg, lv)
    except Exception:
        pass


BLOCK_FILE = os.path.join(ROOT, "state", "blocked_until")


def blocked_left():
    """返回剩余冷却秒数（0 表示未冷却）"""
    try:
        with open(BLOCK_FILE, encoding="utf-8") as f:
            until = float(f.read().strip() or 0)
    except Exception:
        return 0
    return max(0, int(until - time.time()))


def set_blocked(minutes=120):
    os.makedirs(os.path.dirname(BLOCK_FILE), exist_ok=True)
    try:
        with open(BLOCK_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time() + minutes * 60)))
    except Exception:
        pass


class Blocked(Exception):
    """115 风控拦截（405/429），应尽快中止本轮"""
    pass


class Api:
    def __init__(self, cookies):
        self.cookie = "; ".join("%s=%s" % (k, v) for k, v in cookies.items())
        self.last = 0.0
        self.gap = float(os.environ.get("API_GAP", "0.35"))

    def _pace(self):
        dt = time.time() - self.last
        if dt < self.gap:
            time.sleep(self.gap - dt)
        self.last = time.time()

    def _retry(self, fn, tries=5):
        last = None
        for i in range(tries):
            self._pace()
            try:
                return fn()
            except Exception as e:
                last = e
                code = getattr(e, "code", 0) or 0
                if code in (405, 429, 403):
                    # 风控：短暂退避后快速失败，避免整轮卡死
                    time.sleep(5)
                    raise Blocked("115 返回 %d，可能被风控限流" % code)
                wait = 1.0 * (2 ** i)
                if i == tries - 1:
                    break
                time.sleep(wait)
        raise last

    def _get(self, path):
        def do():
            req = urllib.request.Request("https://webapi.115.com" + path,
                                         headers={"Cookie": self.cookie, "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        return self._retry(do)

    def _form(self, path, data):
        def do():
            body = urllib.parse.urlencode(data).encode()
            req = urllib.request.Request("https://webapi.115.com" + path, data=body,
                                         headers={"Cookie": self.cookie, "User-Agent": UA,
                                                  "Content-Type": "application/x-www-form-urlencoded"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        return self._retry(do)

    def items(self, cid, limit=1000):
        """返回原始条目列表（含 cid/s/n），按页取到短页为止

        翻页做四重保护，避免 115 偶发忽略 offset 时死循环：
        空页即停、重复页即停、达到服务端 count 即停、最多 500 页。
        """
        out = []
        off = 0
        pages = 0
        seen = set()
        while True:
            pages += 1
            q = urllib.parse.urlencode({"aid": 1, "cid": cid, "o": "file_name", "asc": 1,
                                        "offset": off, "show_dir": 1, "limit": limit, "format": "json"})
            d = self._get("/files?" + q)
            if not d.get("state"):
                raise RuntimeError("列目录失败: %s" % str(d)[:150])
            data = d.get("data") or []
            if not data:
                break
            keys = [str(it.get("fid") or it.get("cid") or it.get("n")) for it in data]
            if seen and keys[0] in seen:
                log("列目录翻页未推进（cid=%s 第 %d 页与前面重复），停止翻页" % (cid, pages))
                break
            seen.update(keys)
            out.extend(data)
            off += len(data)
            if len(data) < limit:
                break
            cnt = int(d.get("count") or 0)
            if cnt and off >= cnt:
                break
            if pages >= 500:
                log("列目录超过 500 页（cid=%s），停止翻页以免死循环" % cid)
                break
        return out

    def index(self, cid):
        """返回 {名字: (cid, size)}，目录 size 为 -1"""
        m = {}
        for it in self.items(cid):
            m[it["n"]] = (int(it.get("cid") or 0),
                          -1 if it.get("s") is None else int(it.get("s") or 0))
        return m

    def listing(self, cid):
        """返回 {name: size}，目录记 -1"""
        out = {}
        for it in self.items(cid):
            out[it["n"]] = -1 if it.get("s") is None else int(it.get("s") or 0)
        return out

    def mkdir(self, pid, name):
        d = self._form("/files/add", {"pid": pid, "cname": name})
        if d.get("state"):
            return int(d.get("cid") or d.get("cname_id") or 0)
        # 已存在之类：回查一次
        for it in self.items(pid):
            if it["n"] == name and it.get("cid"):
                return int(it["cid"])
        raise RuntimeError("建目录失败 %s: %s" % (name, str(d)[:150]))


LAST_SAVE = [0.0]


class Sync:
    def __init__(self, api, client, excludes):
        self.api = api
        self.c = client
        self.ex = excludes
        self.ids = {(): 0}
        self.maps = {}
        self.events = []
        self.stat = {"ts": time.time(), "running": True, "src": "", "last_file": "",
                     "files_total": 0, "files_done": 0, "bytes_total": 0, "bytes_done": 0,
                     "speed": 0, "eta": "", "errors": 0, "pct": 0,
                     "current": None, "recent": [], "error_list": [], "dirs": [],
                     "skipped": 0, "started": time.time()}

    def skipped(self, name):
        return any(fnmatch.fnmatch(name, p) for p in self.ex)

    def dirid(self, parts):
        parts = tuple(parts)
        if parts in self.ids:
            return self.ids[parts]
        parent = self.dirid(parts[:-1])
        idx = self.map(parent)
        name = parts[-1]
        ent = idx.get(name)
        if ent and ent[1] == -1 and ent[0]:
            cid = ent[0]
        else:
            cid = self.api.mkdir(parent, name)
            idx[name] = (cid, -1)
        self.ids[parts] = cid
        return cid

    def map(self, cid):
        if cid not in self.maps:
            self.maps[cid] = self.api.index(cid)
        return self.maps[cid]

    def dump_index(self):
        """把本次同步看到的远程目录索引落盘，核对可直接复用"""
        idx = {}
        for parts, cid in self.ids.items():
            if not parts:
                continue
            m = self.maps.get(cid, {})
            idx["/".join(parts)] = {k: (v[1] if isinstance(v, tuple) else v) for k, v in m.items()}
        data = {"ts": time.time(), "index": idx}
        p = os.path.join(ROOT, "state", "remote_index.json")
        try:
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, p)
        except Exception:
            pass

    def save(self):
        st = self.stat
        st["ts"] = time.time()
        if st["bytes_total"]:
            st["pct"] = round(st["bytes_done"] * 100.0 / st["bytes_total"], 2)
        try:
            tmp = PROG + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, PROG)
        except Exception:
            pass


def main():
    import fcntl
    lock_path = os.path.join(ROOT, "state", ".sync.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    lf = open(lock_path, "w")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        log("已有同步进程在跑，本次退出")
        return
    left = blocked_left()
    if left > 0:
        log("115 风控冷却中，还剩 %d 分钟，本轮跳过（%s 后自动恢复）" % (
            left // 60, time.strftime("%H:%M", time.localtime(time.time() + left))))
        return
    c = cfg()
    ck = json.load(open(CK, encoding="utf-8"))
    api = Api(ck)
    client = P115Client(cookies=ck)
    base = target_parts(c["TARGET_ROOT"])
    sources = [x.strip() for x in c["SOURCE_DIRS"].splitlines() if x.strip()]
    s = Sync(api, client, [x for x in c["EXCLUDES"].split() if x])
    gov = Governor(c, os.path.join(ROOT, "state", "governor.json"))
    wait_upload_idle(log=log)
    log("上传策略：窗口 %s｜限速 %s B/s｜占空比 %s/%s 分钟｜每日上限 %.0f GB" % (
        gov.window or "全天", gov.rate, (gov.on or 0) // 60, (gov.off or 0) // 60,
        (gov.daily or 0) / 1024 ** 3))

    plan = []
    tf = tb = 0
    for src in sources:
        if not os.path.isdir(src):
            log("跳过（不存在）: %s" % src)
            continue
        n = b = 0
        for bd, dirs, names in os.walk(src):
            dirs[:] = [d for d in dirs if not s.skipped(d)]
            for name in names:
                if s.skipped(name):
                    continue
                try:
                    n += 1
                    b += os.path.getsize(os.path.join(bd, name))
                except Exception:
                    pass
        plan.append((src, n, b))
        tf += n
        tb += b
    def ticker():
        while True:
            time.sleep(1)
            if not s.stat.get("running"):
                continue
            now = time.time()
            t0 = s.stat.get("up_t0") or now
            cut = now - 15
            s.events = [e for e in s.events if e[0] >= cut]
            win = max(1.0, min(15.0, now - t0))
            sp = sum(b for _, b in s.events) / win if s.events else 0
            prev = s.stat.get("speed") or 0
            if sp <= 0:
                sp = 0.0                      # 窗口内无流量 → 直接归零，避免 EMA 衰减成天文数字
            elif prev > 0:
                sp = 0.65 * prev + 0.35 * sp  # 指数平滑，只有真有流量时才平滑
            s.stat["speed"] = sp
            left = (s.stat.get("bytes_total") or 0) - (s.stat.get("bytes_done") or 0)
            if sp > 10240 and left > 0:       # 低于 10KB/s 不报 ETA，避免算出荒谬值
                eta_min = int(left / sp / 60)
                s.stat["eta"] = ("%d 分钟" % eta_min) if eta_min < 600 else ""
            else:
                s.stat["eta"] = ""
            s.save()
    import threading as _th
    _th.Thread(target=ticker, daemon=True).start()
    s.stat.update({"files_total": tf, "bytes_total": tb,
                   "dirs": [{"src": x[0], "files_total": x[1], "files_done": 0,
                             "bytes_total": x[2], "bytes_done": 0} for x in plan]})
    log("总计划: %d 个目录, %d 个文件, %.1f GB" % (len(plan), tf, tb / 1024.0 ** 3))
    _act("开始同步", "%d 个目录, %d 个文件, %.0f GB" % (len(plan), tf, tb / 1024 ** 3))

    t0 = time.time()
    LAST_SAVE[0] = t0
    df = db = 0
    ci = -1
    for src, n, b in plan:
        ci += 1
        name = os.path.basename(src.rstrip("/"))
        s.stat["src"] = src
        log("==> 同步 %s  →  /%s/%s" % (src, "/".join(base), name))
        s.stat["dir_index"] = ci + 1
        s.stat["dir_count"] = len(plan)
        s.save()
        root_parts = base + [name]
        s.dirid(root_parts)
        for bd, dirs, names in os.walk(src):
            dirs[:] = [d for d in dirs if not s.skipped(d)]
            rel = os.path.relpath(bd, src)
            sub = [] if rel == "." else [p for p in rel.split(os.sep) if p]
            parts = root_parts + sub
            if not names:
                continue
            try:
                cid = s.dirid(parts)
                rmap = s.map(cid)
            except Blocked as e:
                set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
                log("115 风控拦截，本轮中止：%s（已进入冷却）" % str(e)[:80])
                s.stat.update({"running": False})
                s.save()
                return
            except Exception as e:
                log("目录失败 %s: %s" % ("/".join(parts), str(e)[:120]))
                s.stat["errors"] += 1
                continue
            for fname in names:
                if s.skipped(fname):
                    continue
                full = os.path.join(bd, fname)
                try:
                    size = os.path.getsize(full)
                except Exception:
                    continue
                ent = rmap.get(fname)
                if ent and ent[1] == size:
                    df += 1
                    db += size
                    s.stat["skipped"] = s.stat.get("skipped", 0) + 1
                    s.stat["files_done"] = df
                    s.stat["bytes_done"] = db
                    # 目录级进度也要累加（增量备份时绝大多数文件走这条路，
                    # 旧代码只在上传分支更新，导致"目录进度"长期停在 0）
                    if ci >= 0:
                        d0 = s.stat["dirs"][ci]
                        d0["files_done"] += 1
                        d0["bytes_done"] += size
                    if s.stat.get("bytes_total"):
                        s.stat["pct"] = round(db * 100.0 / s.stat["bytes_total"], 2)
                    continue
                if not gov.wait_or_stop(log):
                    s.stat.update({"running": False})
                    s.save()
                    reason = getattr(gov, "last_reason", "") or "deferred"
                    left_f = max(0, (s.stat.get("files_total") or 0) - (s.stat.get("files_done") or 0))
                    left_b = max(0, (s.stat.get("bytes_total") or 0) - (s.stat.get("bytes_done") or 0))
                    if reason == "window":
                        why = "不在上传时间窗（%s）内" % (gov.window or "全天")
                        when = gov.next_window_text()
                    elif reason == "quota":
                        why = "已达今日上传配额 %.0f GB" % ((gov.daily or 0) / 1024 ** 3)
                        when = "明天 00:00 配额重置后可继续"
                    else:
                        why = "上传节流条件不满足"
                        when = gov.next_window_text()
                    tail = "还剩 %d 个文件 / %.1f GB 待传；%s" % (left_f, left_b / 1024 ** 3, when)
                    log("[WARN] 本轮停止：%s，%s" % (why, tail))
                    set_run_status(reason, 4, s.stat)
                    activity.emit("sync", "本轮自动停止", "%s，%s" % (why, tail), "warn",
                                  {"reason": reason, "files_left": left_f,
                                   "gb_left": round(left_b / 1024 ** 3, 2), "next": when})
                    raise SystemExit(4)
                relname = "/".join(sub + [fname]) if sub else fname
                s.stat["current"] = {"name": relname, "size": size, "started": time.time(),
                                     "src": src}
                s.save()
                t_file = time.time()
                upload_ok = False
                try:
                    r = None
                    # 大文件必须分片（partsize=0 单请求会被服务端中断），小文件单请求更快
                    ups = {"partsize": 64 * 1024 * 1024} if size > 64 * 1024 * 1024 else {}
                    for attempt in range(6):
                        try:
                            r = client.upload_file(full, pid=cid, **ups)
                            break
                        except Blocked:
                            raise
                        except Exception as ue:
                            if attempt == 5:
                                raise
                            log("上传失败（第 %d 次）%s：%s" % (attempt + 1, relname, str(ue)[:200]))
                            if not gov.wait_online(900, log):
                                raise
                            time.sleep(5.0 * (attempt + 1))
                    if isinstance(r, (bytes, bytearray)):
                        try:
                            r = json.loads(r.decode("utf-8", "replace"))
                        except Exception:
                            r = {}
                    if not isinstance(r, dict) or not r.get("state"):
                        s.stat["errors"] += 1
                        msg = "失败 " + relname + ": " + str(r)[:120]
                        log(msg)
                        s.stat["error_list"] = (s.stat["error_list"] + [msg])[-10:]
                        s.stat["recent"] = (s.stat["recent"] + [{
                            "name": relname, "size": size, "st": "fail", "at": time.time(),
                            "secs": round(time.time() - t_file, 1)}])[-40:]
                    else:
                        rmap[fname] = (0, size)
                        upload_ok = True
                        s.stat["recent"] = (s.stat["recent"] + [{
                            "name": relname, "size": size, "st": "ok", "at": time.time(),
                            "secs": round(time.time() - t_file, 1)}])[-40:]
                except Blocked as e:
                    set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
                    log("115 风控拦截，本轮中止：%s（已进入冷却）" % str(e)[:80])
                    s.stat.update({"running": False})
                    s.save()
                    return
                except Exception as e:
                    s.stat["errors"] += 1
                    msg = "异常 " + relname + " [" + type(e).__name__ + "]: " + str(e)[:180]
                    log(msg)
                    s.stat["error_list"] = (s.stat["error_list"] + [msg])[-10:]
                    s.stat["recent"] = (s.stat["recent"] + [{
                        "name": relname, "size": size, "st": "fail", "at": time.time(),
                        "secs": round(time.time() - t_file, 1)}])[-40:]
                if upload_ok:
                    gov.pace(size, time.time() - t_file)
                    gov.add(size)
                s.stat["current"] = None
                if ci >= 0:
                    d0 = s.stat["dirs"][ci]
                    d0["files_done"] += 1
                    d0["bytes_done"] += size
                    d0["fail"] = d0.get("fail", 0) + (0 if upload_ok else 1)
                df += 1
                db += size
                nowt = time.time()
                if not s.stat.get("up_t0"):
                    s.stat["up_t0"] = nowt
                if upload_ok:
                    s.stat["up_bytes"] = (s.stat.get("up_bytes") or 0) + size
                    s.events.append((nowt, size))
                # 滑动窗口（15 秒）速率，比累计平均更灵敏
                cut = nowt - 15
                s.events = [e for e in s.events if e[0] >= cut]
                win = max(1.0, min(15.0, nowt - (s.stat.get("up_t0") or nowt)))
                sp = sum(b for _, b in s.events) / win
                s.stat.update({"files_done": df, "bytes_done": db, "speed": sp if sp > 10240 else 0,
                               "last_file": fname,
                               "eta": ("%d 分钟" % int((tb - db) / sp / 60)) if sp else ""})
                now = time.time()
                if now - LAST_SAVE[0] > 5:
                    LAST_SAVE[0] = now
                    s.save()
    s.stat.update({"running": False, "files_done": df, "bytes_done": db})
    s.save()
    s.dump_index()
    set_run_status("done", 0, s.stat)
    _act("同步完成", "处理 %d 个文件，失败 %d" % (df, s.stat.get("errors", 0)),
         "warn" if s.stat.get("errors") else "info")

    # 同步完成后自动核对（COMPARE_AFTER=1 且不在风控冷却中）
    try:
        if os.environ.get("COMPARE_AFTER", "1") == "1" and blocked_left() <= 0:
            log("开始核对本地与 115 的差异…")
            t_cmp = time.time()
            p = subprocess.run([sys.executable, os.path.join(ROOT, "compare.py")],
                               capture_output=True, text=True, timeout=3600)
            out = (p.stdout or p.stderr or "").strip().splitlines()
            log("核对结束（退出码 %d，%.1f 分钟）：%s" % (
                p.returncode, (time.time() - t_cmp) / 60, (out[-1][:120] if out else "")))
        elif blocked_left() > 0:
            log("115 风控冷却中，跳过核对")
    except Exception as e:
        log("核对失败：%s" % str(e)[:150])

    # 同步结束后自动备份系统状态（应用配置 + 系统设置导出包）
    if os.environ.get("SYSTEM_BACKUP", "1") == "1":
        try:
            log("开始系统状态备份…")
            p = subprocess.run([sys.executable, os.path.join(ROOT, "backup_system.py")],
                               capture_output=True, text=True, timeout=1800)
            tail = (p.stdout or p.stderr or "").strip().splitlines()[-1:] or [""]
            log("系统状态备份结束（退出码 %d）：%s" % (p.returncode, tail[0][:120]))
        except Exception as e:
            log("系统状态备份失败：%s" % str(e)[:150])
    log("本轮结束：处理 %d 个文件（跳过已存在 %d），失败 %d" % (
        df, s.stat.get("skipped", 0), s.stat["errors"]))


if __name__ == "__main__":
    try:
        main()
    except Blocked as e:
        set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
        log("115 风控拦截，本轮中止：%s（已进入 %s 分钟冷却）" % (str(e)[:100], os.environ.get("COOLDOWN_MIN", "120")))
        set_run_status("blocked", 2)
        _act("115 风控中止", str(e)[:80], "error")
        try:
            p = os.path.join(ROOT, "state", "progress115.json")
            d = json.load(open(p, encoding="utf-8"))
            d["running"] = False
            json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception:
            pass
        raise SystemExit(2)
    except Exception as e:
        import traceback
        log("同步异常退出: %s" % str(e)[:200])
        try:
            p = os.path.join(ROOT, "state", "progress115.json")
            d = json.load(open(p, encoding="utf-8"))
            d["running"] = False
            json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False)
        except Exception:
            pass
        traceback.print_exc()
        raise SystemExit(1)
