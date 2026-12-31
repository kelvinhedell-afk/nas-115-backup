#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS -> 115 直传同步（官方 115 网页 API，不走 CloudDrive2 写入路径）。

不变量与铁律：
1. 只用普通文件（os.lstat + S_ISREG）：软链接 / FIFO / socket / 设备文件一律跳过，不跟随软链接。
2. mkdir 未返回有效正整数 cid 时，先回读父目录确认；仍拿不到就抛错记失败，绝不往 pid=0（网盘根目录）写。
3. 变更判定：远端有 sha1 就比 sha1；无 sha1 时用本地 local_hashes.json 的 (size, mtime_ns, sha1) 缓存判定，
   同尺寸内容变化也会重传；首次无基线的存量文件只记基线不重传（避免升级后全量重传 TB 级数据）。
4. 405/429 风控快速失败（Blocked）：统一在 main 内捕获、写冷却、停 ticker、刷索引、记 reason='blocked'、code=2。
5. 所有结果如实上报：errors>0 => reason='partial_error', code=5；窗口/配额停止 => reason='window'/'quota', code=4。
6. main() 正常返回 None，由 __main__ 根据 run_status.code 决定进程退出码；所有派生 state 文件跟随 PROG 目录
   （测试把 PROG 指到临时目录即可完全隔离）。
"""
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import doh  # noqa: E402
doh.install()
from p115client import P115Client  # noqa: E402
from governor import Governor  # noqa: E402
import logkit  # noqa: E402
import activity as act  # noqa: E402
import nasutil  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(ROOT, "config.env")
CK = os.path.join(ROOT, "state", "115_cookies.json")
LOGS = os.path.join(ROOT, "logs")
PROG = os.path.join(ROOT, "state", "progress115.json")
RUN_STATUS = os.path.join(ROOT, "state", "run_status.json")
UPLOAD_BUSY = os.path.join(ROOT, "state", "upload_busy")
BLOCK_FILE = os.path.join(ROOT, "state", "blocked_until")
INDEX_OUT = os.path.join(ROOT, "state", "remote_index.json")

DEFAULTS = {
    "SOURCE_DIRS": "/vol1/1000",
    "TARGET_ROOT": "115open/NAS备份",
    "EXCLUDES": "#recycle,@eaDir,@restore-*,_sysbackup,node_modules,.git,__pycache__",
    "UPLOAD_WINDOW": "01:00-06:00",
    "UPLOAD_RATE": "10M",
    "DUTY_ON": "50",
    "DUTY_OFF": "20",
    "DAILY_MAX_GB": "0",
    "CMP_AFTER": "1",
    "SYSTEM_BACKUP": "1",
    "DELETE_EXTRA": "0",
}

RETRY_BASE_SEC = 5.0
UPLOAD_TRIES = 4


# ---------------- 派生状态路径（运行期读取 PROG，便于测试隔离） ----------------
def _state_dir():
    d = os.path.dirname(os.path.abspath(PROG))
    return d or os.path.join(ROOT, "state")


def _spath(name):
    return os.path.join(_state_dir(), name)


def _run_status_path():
    return _spath("run_status.json")


def _index_out_path():
    return _spath("remote_index.json")


def _block_path():
    return BLOCK_FILE


def wait_upload_idle(limit=None):
    """镜像上传期间让路，避免两条上行叠加抢占带宽/触发 PCDN 抖动。
    占位标记内是 pid：进程已退出或不是 snapshot_image.py 即视为残留并清理。
    返回 True 表示可以继续，False 表示等待超时（超时后也不覆盖别人的标记）。"""
    if limit is None:
        limit = 900 if os.environ.get("NAS2115_MANUAL") == "1" else 6 * 3600
    bp = _spath("upload_busy")

    def _owner():
        try:
            with open(bp, encoding="utf-8") as f:
                return int(f.read().strip() or 0)
        except Exception:
            return 0

    def _clear_if_owner(pid):
        try:
            with open(bp, encoding="utf-8") as f:
                cur = f.read().strip()
            if cur == str(pid):
                os.remove(bp)
        except OSError:
            pass

    if not os.path.exists(bp):
        return True
    pid = _owner()
    if pid and pid != os.getpid() and not nasutil.pid_matches_script(pid, "snapshot_image.py"):
        _clear_if_owner(pid)
        log("清理残留的上传占位标记（进程 %d 已退出或不是镜像任务）" % pid)
        return True
    if pid == os.getpid():
        return True
    log("检测到镜像上传进行中（pid %d），主同步等待其完成…" % pid)
    _act("同步等待镜像上传", "镜像打包上传进行中，主同步先让路避免上行拥塞", "info")
    t0 = time.time()
    while time.time() - t0 < limit:
        if not os.path.exists(bp):
            log("镜像上传已结束，主同步继续（等待 %d 分钟）" % ((time.time() - t0) // 60))
            return True
        cur = _owner()
        if cur and cur != os.getpid() and not nasutil.pid_matches_script(cur, "snapshot_image.py"):
            _clear_if_owner(cur)
            log("上传占位标记已过期（进程 %d 不存在），主同步继续" % cur)
            return True
        time.sleep(15)
    log("等待镜像上传超时（%d 分钟），主同步继续" % (limit // 60))
    return False


def _uplink_rate_bytes(s):
    """UPLOAD_RATE='10M'/'10MB'/'512K'/'10mbps' -> bytes/s；<=0 表示不限速。"""
    t = str(s or "").strip().upper()
    if not t or t in ("0", "0M", "UNLIMIT", "UNLIMITED", "OFF", "NONE"):
        return 0
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)B?(PS)?$", t)
    if not m:
        return 10 * 1024 * 1024
    v = float(m.group(1))
    unit = m.group(2)
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[unit]
    return int(v * mult)


def cfg():
    c = dict(DEFAULTS)
    for k, v in nasutil.read_env(CONF).items():
        if v == "" and k in ("SOURCE_DIRS", "TARGET_ROOT"):
            continue
        c[k] = v
    env_s = os.environ.get("SYNC_SOURCES")
    env_t = os.environ.get("SYNC_TARGET")
    if env_s is not None:
        c["SOURCE_DIRS"] = env_s
    if env_t is not None:
        c["TARGET_ROOT"] = env_t
    return c


def target_parts(s_or_c):
    t = s_or_c.get("TARGET_ROOT", "") if isinstance(s_or_c, dict) else s_or_c
    t = str(t or "").strip().replace("\\", "/")
    if t.startswith("cd2:"):
        t = t[4:]
    t = t.strip("/")
    parts = [p for p in t.split("/") if p and p not in (".", "..")]
    if parts and parts[0] in ("115open", "115"):
        parts = parts[1:]
    return parts


def log(msg):
    os.makedirs(LOGS, exist_ok=True)
    p = os.path.join(LOGS, "sync-" + time.strftime("%Y%m%d") + ".log")
    try:
        # 告警推送统一走 activity.emit → notifier（单一入口，避免日志与活动流双推同一件事）
        logkit.write(p, msg, notify=False)
    except Exception:
        with open(p, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%F %T"), msg))


def _act(title, detail="", level="info"):
    try:
        act.emit("sync", title, detail, level)
    except Exception:
        pass


def blocked_left():
    try:
        with open(_block_path()) as f:
            until = float(f.read().strip() or 0)
        return max(0, int(until - time.time()))
    except Exception:
        return 0


def set_blocked(minutes=120):
    try:
        m = float(minutes)
    except Exception:
        m = 120.0
    m = max(1.0, min(m, 24 * 60))
    try:
        nasutil.atomic_write_text(_block_path(), str(time.time() + m * 60))
    except Exception:
        pass


def clear_blocked():
    try:
        os.remove(_block_path())
    except OSError:
        pass


def set_run_status(reason, code=0, extra=None):
    d = {
        "ts": time.strftime("%F %T"),
        "ts_epoch": time.time(),
        "time": time.strftime("%F %T"),
        "reason": reason,
        "code": int(code),
        "ok": int(code) == 0 and reason == "done",
    }
    if extra:
        for k in ("files_done", "files_total", "bytes_done", "bytes_total", "errors", "msg"):
            if k in extra and extra[k] is not None:
                d[k] = extra[k]
        if extra.get("msg"):
            d["msg"] = str(extra["msg"])[:300]
    try:
        nasutil.atomic_write_json(_run_status_path(), d)
    except Exception:
        pass


def sha1_file(path, chunk=1024 * 1024):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------- 115 API 封装 ----------------
_RISK_CODE_RE = re.compile(r"(?<!\d)(405|429)(?!\d)")


def _resp_risk(r):
    if not isinstance(r, dict):
        return False
    for k in ("code", "errno", "status", "http_code"):
        try:
            if r.get(k) is not None and int(r.get(k)) in (405, 429):
                return True
        except Exception:
            pass
    msg = str(r.get("error") or r.get("msg") or r.get("message") or "")
    return bool(_RISK_CODE_RE.search(msg)) or ("Too Many Requests" in msg) or ("请求过于频繁" in msg)


def _err_risk(e):
    for attr in ("status_code", "status", "code"):
        v = getattr(e, attr, None)
        try:
            if v is not None and int(v) in (403, 405, 429):
                return True
        except Exception:
            pass
    resp = getattr(e, "response", None)
    rc = getattr(resp, "status_code", None)
    if rc in (403, 405, 429):
        return True
    s = str(e)
    if re.search(r"(?:HTTP[/\s]*|status(?:_code)?[=:\s]+)(403|405|429)\b", s, re.I):
        return True
    return bool(_RISK_CODE_RE.search(s)) or ("Too Many Requests" in s) or ("请求过于频繁" in s)


class Blocked(Exception):
    pass


class Api:
    def __init__(self, ckpath=CK, gap=None):
        # 兼容两种调用习惯：传 cookies dict（历史调用方）或 cookies json 路径
        if isinstance(ckpath, dict):
            ck = ckpath
            self.ckpath = None
        else:
            with open(ckpath, encoding="utf-8") as f:
                ck = json.load(f)
            self.ckpath = ckpath
        self.ck = ck
        self.c = P115Client(ck)
        self.gap = float(gap if gap is not None else os.environ.get("API_GAP", "0.35"))
        self._next = 0.0
        self._plock = threading.Lock()
        self.shas = {}
        self.multi = {}
        self.fids = {}

    def _pace(self):
        if self.gap <= 0:
            return
        with self._plock:
            now = time.monotonic()
            if self._next > now:
                time.sleep(self._next - now)
            self._next = max(time.monotonic(), self._next) + self.gap

    def _req(self, method, url, **kw):
        self._pace()
        return self.c.request(url, method=method, **kw)

    def _webapi(self, path, params=None, data=None, method="GET"):
        url = "https://webapi.115.com" + path
        last = None
        for i in range(4):
            self._pace()
            try:
                # P115Client 没有 .get/.post 方法，必须走 .request(url, method=..., params=/data=...)
                if method == "GET":
                    r = self.c.request(url, method="GET", params=dict(params or {}), timeout=40)
                else:
                    r = self.c.request(url, method="POST", data=dict(data or {}), params=dict(params or {}), timeout=40)
            except Exception as e:
                if isinstance(e, Blocked) or _err_risk(e):
                    raise Blocked("115 风控限流（%s）: %s" % (path, str(e)[:120])) from e
                last = e
                if i < 3:
                    time.sleep(min(10.0, 2.0 * (2 ** i)))
                continue
            code = getattr(r, "status_code", None)
            if code in (405, 429):
                raise Blocked("115 风控 HTTP %s (%s)" % (code, path))
            try:
                if isinstance(r, dict):
                    d = r
                elif hasattr(r, "json") and callable(r.json):
                    d = r.json()
                elif isinstance(r, (bytes, str)):
                    d = json.loads(r)
                else:
                    raise ValueError("响应类型异常: %s" % type(r).__name__)
            except Exception as e:
                last = e
                if i < 3:
                    time.sleep(min(10.0, 2.0 * (2 ** i)))
                continue
            if not isinstance(d, dict):
                last = ValueError("响应不是 JSON 对象: %s" % str(d)[:80])
                if i < 3:
                    time.sleep(min(10.0, 2.0 * (2 ** i)))
                continue
            if not d.get("state", True) and _resp_risk(d):
                raise Blocked("115 风控响应 (%s): %s" % (path, str(d)[:120]))
            return d
        raise RuntimeError("115 请求失败 %s: %s" % (path, last))

    def _form(self, path, data):
        return self._webapi(path, data=data, method="POST")

    def items(self, cid, limit=1000):
        """完整分页拉取目录；四重防死循环，且 state=False/非列表一律抛错绝不当作空目录。"""
        out, offset, seen = [], 0, set()
        limit = max(1, min(int(limit or 1000), 1150))
        for page in range(1, 501):
            d = self._webapi("/files", params={"aid": 1, "cid": cid, "o": "file_name", "asc": 1,
                                               "offset": offset, "show_dir": 1, "limit": limit, "format": "json"})
            if not d.get("state"):
                raise RuntimeError("列目录失败 cid=%s: %s" % (cid, str(d.get("error") or d.get("msg") or d)[:150]))
            lst = d.get("data")
            if lst is None:
                lst = []
            if not isinstance(lst, list):
                raise RuntimeError("列目录响应 data 非列表 cid=%s" % cid)
            if not lst:
                break
            keys = [str(it.get("fid") or it.get("cid") or it.get("id") or it.get("n")) for it in lst if isinstance(it, dict)]
            if keys and keys[0] in seen:
                break
            seen.update(keys)
            out.extend(lst)
            offset += len(lst)
            try:
                cnt = int(d.get("count")) if d.get("count") is not None else None
            except Exception:
                cnt = None
            if len(lst) < limit:
                break
            if cnt is not None and cnt >= 0 and len(out) >= cnt:
                break
        return out

    def index(self, cid):
        m = {}
        sh = {}
        multi = {}
        fids = {}
        for it in self.items(cid):
            n = it.get("n") or it.get("name")
            if not n:
                continue
            c = int(it.get("cid") or it.get("id") or 0)
            is_dir = ("s" not in it or it.get("s") is None) and ("cid" in it or it.get("fid") is None)
            if "s" in it:
                s = it.get("s")
                is_dir = s is None
            sz = -1 if is_dir else int(it.get("s") or it.get("size") or 0)
            m[n] = (c, sz)
            sha = str(it.get("sha") or it.get("sha1") or "").upper()
            if sha:
                sh[n] = sha
            fid = it.get("fid")
            try:
                fid = int(fid) if fid not in (None, "") else None
            except Exception:
                fid = None
            multi.setdefault(n, []).append({"cid": c, "size": sz, "sha": sha, "fid": fid})
            if fid is not None:
                fids.setdefault(n, []).append(fid)
        self.shas[int(cid)] = sh
        self.multi[int(cid)] = multi
        self.fids[int(cid)] = fids
        return m

    def listing(self, cid):
        return self.items(cid)

    def mkdir(self, pid, name):
        d = self._form("/files/add", {"pid": pid, "cname": name})
        cid = 0
        if isinstance(d, dict) and d.get("state"):
            try:
                cid = int(d.get("cid") or d.get("cname_id") or 0)
            except Exception:
                cid = 0
        if cid <= 0:
            # 目录已存在或接口未回 cid：回读父目录按名字找
            for it in self.items(pid):
                iname = it.get("n") or it.get("name")
                if iname == name and (it.get("s") is None or "s" not in it):
                    try:
                        cid = int(it.get("cid") or it.get("id") or 0)
                    except Exception:
                        cid = 0
                    if cid > 0:
                        break
        if cid <= 0:
            raise RuntimeError("创建/定位远端目录失败（拒绝回落到根目录 pid=0）：pid=%s name=%s" % (pid, name))
        return cid


# ---------------- 同步执行器 ----------------
class Sync:
    def __init__(self, c):
        self.c = c
        self.excl = [x.strip() for x in re.split(r"[,\s]+", c.get("EXCLUDES", "")) if x.strip()]
        self.gov = Governor(c, _spath("governor.json"))
        if os.environ.get("NAS2115_MANUAL") == "1":
            self.gov.manual = True
        self.api = Api(CK)
        self.client = P115Client(getattr(self.api, "ck", CK))
        self.self_roots = {os.path.realpath(os.path.dirname(os.path.abspath(__file__)))}
        if os.path.isdir("/vol1/@appdata/nas2-115"):
            self.self_roots.add(os.path.realpath("/vol1/@appdata/nas2-115"))
        self.maps = {}
        self.dirs = {}
        self.stat = {
            "running": True, "ts": time.time(), "start_ts": time.time(),
            "files_total": 0, "files_done": 0, "bytes_total": 0, "bytes_done": 0,
            "errors": 0, "skipped": 0, "nonreg_skipped": 0, "uploaded": 0,
            "current": "准备中…", "phase": "scan", "reason": "", "error_list": [],
            "speed": 0.0, "sources": {}, "elapsed": 0,
            "eta": "", "eta_seconds": 0, "target": "",
        }
        self._save_lock = threading.Lock()
        self._hc_path = _spath("local_hashes.json")
        self._hc_lock = threading.Lock()
        self.hcache = {}
        for hp in (self._hc_path, _spath("compare_sha_cache.json")):
            try:
                with open(hp, encoding="utf-8") as f:
                    hc = json.load(f)
                if isinstance(hc, dict):
                    self.hcache.update(hc)
            except Exception:
                pass
        self._hc_dirty = 0

    def save(self):
        with self._save_lock:
            self.stat["ts"] = time.time()
            self.stat["elapsed"] = int(time.time() - self.stat["start_ts"])
            nasutil.atomic_write_json(PROG, self.stat)

    def save_hcache(self, force=False):
        with self._hc_lock:
            if not force and self._hc_dirty < 20:
                return
            try:
                nasutil.atomic_write_json(self._hc_path, self.hcache)
                self._hc_dirty = 0
            except Exception:
                pass

    def hc_get(self, full):
        with self._hc_lock:
            return self.hcache.get(full)

    def hc_put(self, full, size, mtime_ns, sha):
        with self._hc_lock:
            self.hcache[full] = {"size": int(size), "mtime_ns": int(mtime_ns), "sha1": sha}
            self._hc_dirty += 1
        self.save_hcache(force=False)

    def skipped(self, name):
        b = str(name or "").replace("\\", "/").strip("/")
        if not b or b == ".":
            return False
        segs = b.split("/")
        for p in self.excl:
            p = p.strip().rstrip("/")
            if p.startswith("./"):
                p = p[2:]
            if not p:
                continue
            if "/" in p:
                if b == p or b.startswith(p + "/"):
                    return True
                continue
            for seg in segs:
                if seg == p:
                    return True
                if ("*" in p or "?" in p) and fnmatch.fnmatch(seg, p):
                    return True
        return False

    def is_self_path(self, full):
        try:
            rp = os.path.realpath(full)
        except Exception:
            return False
        for sr in self.self_roots:
            if rp == sr or rp.startswith(sr + os.sep):
                return True
        return False

    def map(self, cid):
        cid = int(cid)
        if cid not in self.maps:
            self.maps[cid] = self.api.index(cid)
        return self.maps[cid]

    def _remote_files(self, cid, name):
        """返回远端同名的普通文件条目列表（含 fid/size/sha），目录与无 size 项不计。"""
        try:
            lst = (getattr(self.api, "multi", {}) or {}).get(int(cid), {}).get(name) or []
        except Exception:
            lst = []
        out = []
        for e in lst:
            try:
                if int(e.get("size", -1)) >= 0:
                    out.append(e)
            except Exception:
                continue
        return out

    @staticmethod
    def _remote_fid(r):
        if not isinstance(r, dict):
            return None
        for src in (r, r.get("data") if isinstance(r.get("data"), dict) else {}):
            for k in ("file_id", "fid", "fileid"):
                v = src.get(k)
                if v not in (None, ""):
                    try:
                        return int(v)
                    except Exception:
                        return v
        return None

    def _delete_old_remote(self, cid, name, entries, keep_fid=None):
        """把同名旧文件移入 115 回收站（只删 entries 里的 fid，绝不碰 keep_fid）。"""
        fids = []
        for e in entries or []:
            f = e.get("fid")
            if f is None:
                continue
            try:
                f = int(f)
            except Exception:
                pass
            if keep_fid is not None and str(f) == str(keep_fid):
                continue
            if f not in fids:
                fids.append(f)
        if not fids:
            return True
        if not hasattr(self.client, "fs_delete"):
            return True
        try:
            if hasattr(self.api, "_pace"):
                self.api._pace()
            r = self.client.fs_delete(fids)
            if isinstance(r, dict) and not r.get("state", True):
                raise RuntimeError(str(r.get("msg") or r.get("error") or r)[:120])
        except Blocked:
            raise
        except Exception as e:
            msg = "清理同名旧文件失败 %s: %s" % (name, str(e)[:120])
            log(msg)
            self.stat["errors"] += 1
            self.stat["error_list"].append(msg[:200])
            return False
        try:
            mm = (getattr(self.api, "multi", {}) or {}).get(int(cid), {}).get(name)
            if isinstance(mm, list):
                drop = {str(x) for x in fids}
                mm[:] = [e for e in mm if str(e.get("fid")) not in drop]
            ff = (getattr(self.api, "fids", {}) or {}).get(int(cid), {}).get(name)
            if isinstance(ff, list):
                drop = {str(x) for x in fids}
                ff[:] = [x for x in ff if str(x) not in drop]
        except Exception:
            pass
        return True

    def _apply_kept(self, cid, name, keep):
        try:
            self.maps[int(cid)][name] = (int(keep.get("cid") or 0), int(keep.get("size", -1)))
        except Exception:
            pass
        try:
            sh = self.api.shas.setdefault(int(cid), {})
            sha = (keep.get("sha") or "").upper()
            if sha:
                sh[name] = sha
            else:
                sh.pop(name, None)
        except Exception:
            pass
        try:
            self.api.multi.setdefault(int(cid), {})[name] = [keep]
            if keep.get("fid") is not None:
                self.api.fids.setdefault(int(cid), {})[name] = [keep.get("fid")]
        except Exception:
            pass

    def _reconcile_dups(self, cid, name, size, mtime_ns, full):
        """远端同名文件多于 1 条时：有匹配本地的保留并删旧件，否则交给上传后清理。"""
        lst = self._remote_files(cid, name)
        if len(lst) <= 1:
            return (lst[0] if lst else None), False, False
        lsha = None
        match = None
        for e in lst:
            if int(e.get("size", -1)) != size:
                continue
            esha = (e.get("sha") or "").lower()
            if not esha:
                continue
            if lsha is None:
                rec = self.hc_get(full)
                if rec and rec.get("size") == size and rec.get("mtime_ns") == mtime_ns and rec.get("sha1"):
                    lsha = rec["sha1"]
                else:
                    try:
                        lsha = sha1_file(full)
                    except Exception:
                        lsha = ""
                    if lsha:
                        self.hc_put(full, size, mtime_ns, lsha)
            if lsha and esha == lsha:
                match = e
                break
        if match is None:
            for e in lst:
                if int(e.get("size", -1)) == size and not (e.get("sha") or "").strip():
                    match = e
                    break
        if match is None:
            return None, True, False
        old = [e for e in lst if e is not match]
        ok = self._delete_old_remote(cid, name, old, keep_fid=match.get("fid"))
        self._apply_kept(cid, name, match)
        return match, True, ok

    def dirid(self, parts):
        parts = [str(x) for x in parts if x]
        if not parts:
            return 0
        key = "/".join(parts)
        if key in self.dirs and self.dirs[key]:
            return self.dirs[key]
        parent_cid = 0
        cur = []
        for idx, name in enumerate(parts):
            cur.append(name)
            pkey = "/".join(cur)
            cached = self.dirs.get(pkey)
            if cached:
                parent_cid = int(cached)
                continue
            m = self.map(parent_cid) if parent_cid else self.map(0)
            ent = m.get(name)
            cid = 0
            if ent and ent[1] == -1 and ent[0]:
                cid = int(ent[0])
            else:
                new_cid = self.api.mkdir(parent_cid, name)
                try:
                    new_cid = int(new_cid or 0)
                except Exception:
                    new_cid = 0
                if new_cid <= 0:
                    try:
                        e2 = (self.api.index(parent_cid) or {}).get(name)
                        if e2 and e2[1] == -1 and e2[0]:
                            new_cid = int(e2[0])
                    except Blocked:
                        raise
                    except Exception:
                        pass
                if new_cid <= 0:
                    raise RuntimeError("建目录未返回有效 cid，已拒绝继续（防误写根目录）: %s" % pkey)
                cid = new_cid
            if cid <= 0:
                raise RuntimeError("目录 cid 无效: %s" % pkey)
            self.dirs[pkey] = cid
            pm = self.maps.get(parent_cid)
            if isinstance(pm, dict):
                pm[name] = (cid, -1)
            parent_cid = cid
        self.dirs[key] = parent_cid
        return parent_cid

    def dump_index(self):
        try:
            flat, dirs = {}, {}
            for parts_key, cid in self.dirs.items():
                m = self.maps.get(int(cid)) or {}
                files = {k: v[1] for k, v in m.items() if v and v[1] != -1}
                dirs[parts_key] = {"cid": cid, "files": files}
                if parts_key.count("/") >= 1:
                    flat[parts_key] = files
            nasutil.atomic_write_json(_index_out_path(), {"ts": time.time(), "index": flat, "dirs": dirs})
        except Exception as e:
            log("写远端索引快照失败: %s" % e)

    def should_skip_upload(self, full, size, mtime_ns, name, cid, ent):
        """True=无需上传（跳过）；False=需要上传。远端有 sha 比 sha，否则用本地哈希缓存。"""
        dup_match, had_dups, _ok = self._reconcile_dups(cid, name, size, mtime_ns, full)
        if had_dups:
            if dup_match is None:
                return False
            ent = (int(dup_match.get("cid") or 0), int(dup_match.get("size", -1)))
        if not ent or ent[1] != size:
            return False
        rsha = ""
        try:
            rsha = (getattr(self.api, "shas", {}) or {}).get(int(cid), {}).get(name, "")
        except Exception:
            rsha = ""
        rec = self.hc_get(full)
        if rsha:
            rsha = rsha.lower()
            if rec and rec.get("size") == size and rec.get("mtime_ns") == mtime_ns and rec.get("sha1"):
                lsha = rec["sha1"]
            else:
                lsha = sha1_file(full)
                self.hc_put(full, size, mtime_ns, lsha)
            return lsha == rsha
        # 远端无 sha 字段（如部分测试桩）：用本地缓存判定
        if rec and rec.get("size") == size and rec.get("mtime_ns") == mtime_ns:
            return True
        if rec is None or not rec.get("sha1"):
            # 首次无基线且 size 与远端一致：记录基线（sha 待下次变更时重算），跳过以避免全量重传
            self.hc_put(full, size, mtime_ns, None)
            return True
        lsha = sha1_file(full)
        if lsha == rec.get("sha1"):
            self.hc_put(full, size, mtime_ns, lsha)
            return True
        return False


def _defer_reason(gov):
    r = getattr(gov, "last_reason", "") or ""
    if "quota" in r:
        return "quota"
    if "duty" in r or "reboot" in r:
        return r
    return "window"


def main():
    # 1) 并发 flock：防两个同步同时跑
    os.makedirs(_state_dir(), exist_ok=True)
    lock_path = _spath(".sync.lock")
    lf = open(lock_path, "w")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lf.close()
        log("已有另一个同步进程在运行（.sync.lock 被占用），本次退出")
        set_run_status("already_running", 4, {"msg": "已有同步进程在运行"})
        return None

    # 2) 冷却期检查（不碰 115）
    left = blocked_left()
    if left > 0:
        log("115 风控冷却中（剩余 %d 分钟），本轮跳过" % ((left + 59) // 60))
        _act("同步跳过：115 冷却中", "剩余约 %d 分钟" % ((left + 59) // 60), "warn")
        set_run_status("cooldown", 4, {"msg": "115 冷却中，剩余约 %d 分钟" % ((left + 59) // 60)})
        lf.close()
        return None

    # 2.5) 若快照镜像正在上传，先让路（旧版行为，避免 01:10 主同步与 03:30 镜像并发上行）
    try:
        wait_upload_idle()
    except Exception as _we:
        log("等待镜像上传让路检查出错（忽略）：%s" % str(_we)[:120])

    c = cfg()
    s = Sync(c)
    stop_ev = threading.Event()

    def ticker():
        t0 = time.time()
        b0 = s.stat["bytes_done"]
        samples = [(t0, b0)]
        ema = 0.0
        while not stop_ev.wait(1.0):
            if not s.stat.get("running"):
                break
            now = time.time()
            bn = s.stat["bytes_done"]
            samples.append((now, bn))
            samples[:] = [x for x in samples if now - x[0] <= 15.0] or samples[-1:]
            dt = now - samples[0][0]
            inst = (bn - samples[0][1]) / dt if dt > 0.2 else 0.0
            ema = inst if ema <= 0 else (0.65 * ema + 0.35 * inst)
            s.stat["speed"] = max(0.0, ema)
            rem = float(s.stat.get("bytes_total") or 0) - float(s.stat.get("bytes_done") or 0)
            if ema > 10240 and rem > 0:
                es = int(rem / ema)
                s.stat["eta_seconds"] = es
                s.stat["eta"] = "%02d:%02d:%02d" % (es // 3600, (es % 3600) // 60, es % 60)
            else:
                s.stat["eta_seconds"] = 0
                s.stat["eta"] = ""
            try:
                s.save()
            except Exception:
                pass

    th = threading.Thread(target=ticker, name="sync-ticker", daemon=True)
    th.start()
    os.makedirs(LOGS, exist_ok=True)
    try:
        bp0 = _spath("upload_busy")
        cur_owner = ""
        try:
            with open(bp0, encoding="utf-8") as bf:
                cur_owner = bf.read().strip()
        except OSError:
            cur_owner = ""
        # 只在自己是占位主人或没有标记时写，绝不覆盖镜像任务正在使用的标记
        if not cur_owner or cur_owner == str(os.getpid()):
            with open(bp0, "w") as bf:
                bf.write(str(os.getpid()))
    except OSError:
        pass

    rc_reason, rc_code = "done", 0
    walk_err_seen = set()

    def _on_walk_err(e):
        fn = getattr(e, 'filename', None) or ''
        key = (fn, getattr(e, 'errno', None))
        if key in walk_err_seen:
            return
        walk_err_seen.add(key)
        msg = '目录读取失败（权限/IO），其中文件本轮未备份：%s (%s)' % (fn or '?', e.strerror or str(e))
        s.stat["errors"] += 1
        s.stat["error_list"].append(msg[:200])
        log(msg)
    try:
        sources = [x.strip() for x in re.split(r"[\n,]+", c.get("SOURCE_DIRS", "")) if x.strip()]
        seen_bn = {}
        uniq_sources = []
        for src in sources:
            bn = os.path.basename(src.rstrip("/")) or "root"
            if bn in seen_bn and os.path.realpath(seen_bn[bn]) != os.path.realpath(src):
                msg = "源目录重名冲突：%s 与 %s 同名 %s，已跳过后者（请改用不同目录名或分开配置）" % (seen_bn[bn], src, bn)
                log(msg)
                _act("源目录重名已跳过", msg, "warn")
                s.stat["errors"] += 1
                s.stat["error_list"].append(msg[:200])
                continue
            seen_bn[bn] = src
            uniq_sources.append(src)
        sources = uniq_sources

        # 预扫描普通文件统计（跳过软链接/特殊文件，跳过排除目录）
        for src in sources:
            s.stat["sources"].setdefault(src, {"files": 0, "bytes": 0, "done": 0, "fail": 0})
        tot_f, tot_b = 0, 0
        for src in sources:
            if not os.path.isdir(src):
                msg = "源目录不存在或不是目录：%s" % src
                log(msg)
                s.stat["errors"] += 1
                s.stat["error_list"].append(msg[:200])
                continue
            for bd, dirs, files in os.walk(src, onerror=_on_walk_err):
                dirs[:] = [d for d in dirs
                           if not s.skipped(os.path.join(os.path.relpath(bd, src), d) if os.path.relpath(bd, src) != "." else d)
                           and not os.path.islink(os.path.join(bd, d))
                           and not s.is_self_path(os.path.join(bd, d))]
                rel_d = os.path.relpath(bd, src)
                for fn in files:
                    if s.skipped(fn) or s.is_self_path(os.path.join(bd, fn)):
                        continue
                    full = os.path.join(bd, fn)
                    if not nasutil.is_regular_nonlink(full):
                        s.stat["nonreg_skipped"] += 1
                        continue
                    try:
                        sz = os.lstat(full).st_size
                    except OSError:
                        continue
                    tot_f += 1
                    tot_b += sz
        s.stat["files_total"] = tot_f
        s.stat["bytes_total"] = tot_b
        s.stat["phase"] = "upload"
        s.stat["current"] = "开始上传"
        s.save()
        log("开始直传：源=%s 目标=%s 文件=%d 字节=%d" % (sources, target_parts(c), tot_f, tot_b))

        root_parts = target_parts(c) or ["NAS备份"]
        for src in sources:
            if not os.path.isdir(src):
                continue
            src_bn = os.path.basename(src.rstrip("/")) or "root"
            sstat = s.stat["sources"][src]
            rparts = root_parts + [src_bn]
            try:
                s.dirid(rparts)
            except Blocked:
                raise
            except Exception as e:
                msg = "远端根目录创建失败 %s: %s" % (src, str(e)[:120])
                log(msg)
                s.stat["errors"] += 1
                s.stat["error_list"].append(msg[:200])
                sstat["fail"] += 1
                continue

            for bd, dirs, files in os.walk(src, onerror=_on_walk_err):
                rel = os.path.relpath(bd, src)
                sub0 = rel
                sub = "" if rel == "." else rel
                dirs[:] = sorted(d for d in dirs
                                 if not s.skipped(os.path.join(sub0, d) if sub0 != "." else d)
                                 and not os.path.islink(os.path.join(bd, d))
                                 and not s.is_self_path(os.path.join(bd, d)))
                names = sorted(files)
                reg_names = []
                for fn in names:
                    if s.skipped(fn) or s.is_self_path(os.path.join(bd, fn)):
                        continue
                    full0 = os.path.join(bd, fn)
                    if nasutil.is_regular_nonlink(full0):
                        reg_names.append(fn)

                if sub:
                    try:
                        cid = s.dirid(rparts + sub.split("/"))
                        rmap = s.map(cid)
                    except Blocked:
                        raise
                    except Exception as e:
                        nfail = max(1, len(reg_names))
                        s.stat["errors"] += nfail
                        sstat["fail"] += nfail
                        msg = "目录失败 %s: %s（%d 个文件未传，下轮重试）" % ((src_bn + "/" + sub).strip("/"), str(e)[:80], nfail)
                        log(msg)
                        s.stat["error_list"].append(msg[:200])
                        continue
                else:
                    cid = s.dirs.get("/".join(rparts))
                    rmap = s.map(cid)

                # 远端已有子目录名若与本地文件同名（类型冲突），按失败计数
                for fname in reg_names:
                    full = os.path.join(bd, fname)
                    try:
                        st = os.lstat(full)
                        size, mtime_ns = st.st_size, st.st_mtime_ns
                    except OSError as e:
                        s.stat["errors"] += 1
                        sstat["fail"] += 1
                        s.stat["error_list"].append("读取本地文件失败 %s: %s" % (full, str(e)[:60]))
                        continue

                    # 闸门检查（窗口/日配额/占空比；手动模式已在 Governor 内放行窗口/配额）
                    gate_ok = True
                    try:
                        gate_ok = bool(s.gov.wait_or_stop())
                    except TypeError:
                        gate_ok = bool(s.gov.wait_or_stop(size))
                    if not gate_ok:
                        rc_reason = _defer_reason(s.gov)
                        rc_code = 4
                        s.stat["msg"] = "因%s暂停/结束本轮（已传 %d/%d）" % (rc_reason, s.stat["files_done"], tot_f)
                        log("到达限制（%s），本轮结束" % rc_reason)
                        break

                    ent = rmap.get(fname)
                    rel_show = (src_bn + ("/" + sub if sub else "") + "/" + fname)
                    tgt_show = "/".join(root_parts + [rel_show])
                    s.stat["current"] = {"name": rel_show, "size": size,
                                          "started": time.time(), "target": tgt_show}
                    s.stat["target"] = tgt_show
                    try:
                        if s.should_skip_upload(full, size, mtime_ns, fname, cid, ent):
                            s.stat["skipped"] += 1
                            s.stat["files_done"] += 1
                            s.stat["bytes_done"] += size
                            sstat["done"] += 1
                            sstat["bytes"] = sstat.get("bytes", 0) + size
                            sstat["files"] = sstat.get("files", 0) + 1
                            continue
                        try:
                            s.gov.wait_online()
                        except Exception:
                            pass
                        old_remote = s._remote_files(cid, fname)
                        ok = False
                        last_err = ""
                        up_sha = None
                        tries = max(1, min(int(UPLOAD_TRIES), 6))
                        t_up = time.time()
                        for attempt in range(tries):
                            try:
                                r = self_client_upload(s.client, full, cid)
                                if isinstance(r, dict) and r.get("state"):
                                    ok = True
                                    up_sha = str(r.get("sha") or r.get("sha1") or "").lower() or None
                                    break
                                if _resp_risk(r):
                                    raise Blocked("上传触发 115 风控: %s" % str(r)[:100])
                                last_err = str((r or {}).get("msg") or (r or {}).get("error") or r)[:120] if isinstance(r, dict) else str(r)[:120]
                                # state=False 是服务端明确拒绝（非网络抖动），立即计失败，下轮再试
                                break
                            except Blocked:
                                raise
                            except Exception as ue:
                                if _err_risk(ue):
                                    raise Blocked("上传触发 115 风控: %s" % str(ue)[:100])
                                last_err = str(ue)[:120]
                                if attempt < tries - 1 and RETRY_BASE_SEC > 0:
                                    time.sleep(RETRY_BASE_SEC * (attempt + 1))
                        if ok:
                            try:
                                st2 = os.lstat(full)
                                mtime_ns = st2.st_mtime_ns
                                size = st2.st_size
                            except OSError:
                                pass
                            if not up_sha:
                                try:
                                    up_sha = sha1_file(full)
                                except Exception:
                                    up_sha = None
                            new_fid = s._remote_fid(r)
                            if old_remote:
                                if new_fid is None:
                                    # 覆盖已有同名文件：回读目录，找出上传后新出现的 fid（仅此场景调用，频率低）
                                    try:
                                        after = s.api.items(cid)
                                        old_fids = {str(e.get("fid")) for e in old_remote if e.get("fid") is not None}
                                        cands = []
                                        for it2 in after:
                                            n2 = it2.get("n") or it2.get("name")
                                            if n2 != fname:
                                                continue
                                            f2 = it2.get("fid")
                                            if f2 is not None and str(f2) not in old_fids:
                                                cands.append(it2)
                                        if len(cands) == 1:
                                            new_fid = cands[0].get("fid")
                                    except Blocked:
                                        raise
                                    except Exception as ce:
                                        log("上传后回读目录失败 %s: %s" % (fname, str(ce)[:100]))
                                if new_fid is None:
                                    msg = "上传成功但无法确认新文件 fid，暂不清理旧同名文件: %s" % fname
                                    log(msg)
                                    s.stat["errors"] += 1
                                    s.stat["error_list"].append(msg[:200])
                                else:
                                    s._delete_old_remote(cid, fname, old_remote, keep_fid=new_fid)
                                    try:
                                        s._apply_kept(cid, fname, {"cid": 0, "size": size, "sha": (up_sha or "").upper(), "fid": new_fid})
                                    except Exception:
                                        pass
                            else:
                                try:
                                    s._apply_kept(cid, fname, {"cid": 0, "size": size, "sha": (up_sha or "").upper(), "fid": new_fid})
                                except Exception:
                                    pass
                            s.hc_put(full, size, mtime_ns, up_sha)
                            rmap[fname] = (0, size)
                            s.stat["uploaded"] += 1
                            s.stat["files_done"] += 1
                            s.stat["bytes_done"] += size
                            try:
                                s.gov.add(size)
                                s.gov.pace(size, max(0.001, time.time() - t_up))
                            except Exception:
                                pass
                            sstat["done"] += 1
                            sstat["files"] = sstat.get("files", 0) + 1
                            sstat["bytes"] = sstat.get("bytes", 0) + size
                            if s.stat["uploaded"] % 25 == 0:
                                log("已上传 %d 个文件（%.1f MB）" % (s.stat["uploaded"], s.stat["bytes_done"] / 1048576.0))
                        else:
                            s.stat["errors"] += 1
                            sstat["fail"] += 1
                            msg = "上传失败 %s: %s" % (rel_show, last_err)
                            log(msg)
                            s.stat["error_list"].append(msg[:200])
                    except Blocked:
                        raise
                    except Exception as fe:
                        s.stat["errors"] += 1
                        sstat["fail"] += 1
                        msg = "文件处理异常 %s: %s" % (rel_show, str(fe)[:120])
                        log(msg)
                        s.stat["error_list"].append(msg[:200])
                if rc_code == 4:
                    break
                s.save()
            if rc_code == 4:
                break

        s.save_hcache(force=True)
        if rc_code == 0:
            if s.stat["errors"] > 0:
                rc_reason, rc_code = "partial_error", 5
            else:
                rc_reason, rc_code = "done", 0
        s.stat["reason"] = rc_reason
        s.stat["msg"] = s.stat.get("msg") or (
            "完成：上传 %d，跳过 %d，失败 %d" % (s.stat["uploaded"], s.stat["skipped"], s.stat["errors"])
        )
        log("同步结束 reason=%s 上传=%d 跳过=%d 失败=%d" % (rc_reason, s.stat["uploaded"], s.stat["skipped"], s.stat["errors"]))
        set_run_status(rc_reason, rc_code, s.stat)
        if rc_code == 0:
            _act("同步完成", "上传 %d 个文件，跳过 %d 个" % (s.stat["uploaded"], s.stat["skipped"]), "info")
        elif rc_code == 5:
            _act("同步完成但有失败项", "失败 %d 项（详见日志/核对页），下轮会自动重试" % s.stat["errors"], "warn")

        # 同步后自动核对 / 系统备份：仅在真正跑过同步（非窗口直接 defer）且脚本存在时执行
        if rc_reason in ("done", "partial_error"):
            env = dict(os.environ, NAS2115_FROM_SYNC="1")
            cmp_local = os.path.join(ROOT, "compare.py")
            hermetic = os.path.dirname(os.path.abspath(PROG)) == os.path.join(os.path.abspath(ROOT), "state")
            if str(c.get("CMP_AFTER", "1")) == "1" and hermetic and os.path.isfile(cmp_local):
                try:
                    log("开始同步后自动核对…")
                    subprocess.Popen([sys.executable, cmp_local], env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True, close_fds=True)
                except Exception as ce:
                    log("自动核对异常: %s" % ce)
            bs_local = os.path.join(ROOT, "backup_system.py")
            if str(c.get("SYSTEM_BACKUP", "1")) == "1" and hermetic and os.path.isfile(bs_local):
                try:
                    subprocess.Popen([sys.executable, bs_local], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True, close_fds=True)
                except Exception as be:
                    log("系统备份异常: %s" % be)
    except Blocked as e:
        try:
            s.save_hcache(force=True)
        except Exception:
            pass
        s.stat["reason"] = "blocked"
        s.stat["msg"] = "115 风控拦截：%s" % str(e)[:120]
        set_blocked(int(os.environ.get("COOLDOWN_MIN", "120") or 120))
        set_run_status("blocked", 2, s.stat)
        log("115 风控拦截，本轮中止并进入冷却：%s" % str(e)[:120])
        _act("115 风控中止", str(e)[:120], "error")
    except Exception as e:
        import traceback
        s.stat["reason"] = "error"
        s.stat["msg"] = "同步异常中止: %s" % str(e)[:200]
        set_run_status("error", 1, s.stat)
        log("同步异常中止：%s\n%s" % (e, traceback.format_exc()[-800:]))
        _act("同步异常中止", str(e)[:120], "error")
        rc_reason, rc_code = "error", 1
    finally:
        s.stat["running"] = False
        s.stat["ts"] = time.time()
        if not s.stat.get("reason"):
            s.stat["reason"] = rc_reason
        stop_ev.set()
        try:
            th.join(timeout=2.5)
        except Exception:
            pass
        try:
            s.save()
        except Exception:
            pass
        try:
            s.dump_index()
        except Exception:
            pass
        try:
            bp = _spath("upload_busy")
            with open(bp, encoding="utf-8") as bf:
                owner = bf.read().strip()
            if owner == str(os.getpid()):
                os.remove(bp)
        except OSError:
            pass
        lf.close()
    return None


def self_client_upload(client, full, cid):
    # p115client 兼容：upload_file(path, pid=...)
    return client.upload_file(full, pid=cid)


if __name__ == "__main__":
    main()
    code = 0
    try:
        with open(_run_status_path(), encoding="utf-8") as f:
            code = int(json.load(f).get("code", 0))
    except Exception:
        code = 1
    raise SystemExit(code)
