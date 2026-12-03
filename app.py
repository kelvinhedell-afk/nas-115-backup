#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS → 115 备份控制台（Python 标准库，无第三方依赖）"""
import base64, hmac, json, os, re, signal, subprocess, sys, time, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import notifier
except Exception:          # 缺模块也不能让 WebUI 起不来
    notifier = None

ROOT = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(ROOT, "config.env")
WEBC = os.path.join(ROOT, "web.conf")
SYNC = os.path.join(ROOT, "sync-to-115.sh")
SYNC_PY = os.path.join(ROOT, "sync_direct.py")
VENV_PY = os.path.join(ROOT, ".venv", "bin", "python")
PROG115 = os.path.join(ROOT, "state", "progress115.json")
COOKIES = os.path.join(ROOT, "state", "115_cookies.json")
QRIMG = os.path.join(ROOT, "state", "115_qr.png")
QRST = os.path.join(ROOT, "state", "qr_status.json")
CKST = os.path.join(ROOT, "state", "cookie_status.json")
QRPY = os.path.join(ROOT, "login_qr_web.py")
BLOCKF = os.path.join(ROOT, "state", "blocked_until")
LOGS = os.path.join(ROOT, "logs")
CRON = "/etc/cron.d/nas2-115"
UI = os.path.join(ROOT, "ui.html")
SEP = "\x1f"

DEFAULTS = dict(TARGET_ROOT="cd2:/115open/NAS备份", CD2_URL="http://127.0.0.1:19798/dav",
                CD2_USER="", CD2_PASS="", DELETE_EXTRA="0", TRANSFERS="2", CHECKERS="4",
                BWLIMIT="20M", SOURCE_DIRS="", EXCLUDES="@eaDir #recycle .DS_Store Thumbs.db *.tmp *.part",
                COMPARE_AFTER="1", UPLOAD_WINDOW="01:00-06:00", UPLOAD_RATE="3M",
                DUTY_ON="45", DUTY_OFF="15", DAILY_MAX_GB="40", REBOOT_WINDOW="", UPLINK_MBPS="150",
                PUSHPLUS_TOKEN="", PUSH_LEVEL="warn", PUSH_DAILY_MAX="30",
                PUSH_DEDUPE_MIN="30", PUSH_ENABLED="1")


def read_web():
    try:
        with open(WEBC, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"port": 8899, "user": "admin", "pass": ""}


def write_web(d):
    with open(WEBC, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.chmod(WEBC, 0o600)


def read_cfg():
    code = ('. "$1" >/dev/null 2>&1 || true; '
            'printf "%s\\x1f" "$TARGET_ROOT" "$CD2_URL" "$CD2_USER" "$CD2_PASS" '
            '"$DELETE_EXTRA" "$TRANSFERS" "$CHECKERS" "$BWLIMIT" "$SOURCE_DIRS" "$EXCLUDES" "$COMPARE_AFTER" '
            '"$UPLOAD_WINDOW" "$UPLOAD_RATE" "$DUTY_ON" "$DUTY_OFF" "$DAILY_MAX_GB" "$REBOOT_WINDOW" "$UPLINK_MBPS" '
            '"$PUSHPLUS_TOKEN" "$PUSH_LEVEL" "$PUSH_DAILY_MAX" "$PUSH_DEDUPE_MIN" "$PUSH_ENABLED"')
    parts = []
    try:
        p = subprocess.run(["/bin/bash", "-c", code, "cfg", CONF], capture_output=True, timeout=10)
        parts = p.stdout.decode("utf-8", "replace").split(SEP)
    except Exception:
        pass
    keys = ["TARGET_ROOT", "CD2_URL", "CD2_USER", "CD2_PASS", "DELETE_EXTRA",
            "TRANSFERS", "CHECKERS", "BWLIMIT", "SOURCE_DIRS", "EXCLUDES", "COMPARE_AFTER",
            "UPLOAD_WINDOW", "UPLOAD_RATE", "DUTY_ON", "DUTY_OFF", "DAILY_MAX_GB", "REBOOT_WINDOW",
            "UPLINK_MBPS", "PUSHPLUS_TOKEN", "PUSH_LEVEL", "PUSH_DAILY_MAX", "PUSH_DEDUPE_MIN",
            "PUSH_ENABLED"]
    cfg = dict(DEFAULTS)
    for k, v in zip(keys, parts):
        if v.strip() != "":
            cfg[k] = v
    return cfg


def write_cfg(cfg):
    q = lambda s: str(s).replace('"', "'").strip()
    body = ("# ===== NAS → 115 自动备份配置（WebUI 维护，也可手改）=====\n"
            "# 源：要备份的目录，每行一个\n"
            'SOURCE_DIRS="' + q(cfg["SOURCE_DIRS"]) + '"\n\n'
            "# 目标：115 里的目录（rclone 远端写法）\n"
            'TARGET_ROOT="' + q(cfg["TARGET_ROOT"]) + '"\n\n'
            "# CD2 WebDAV\n"
            'CD2_URL="' + q(cfg["CD2_URL"]) + '"\n'
            'CD2_USER="' + q(cfg["CD2_USER"]) + '"\n'
            'CD2_PASS="' + q(cfg["CD2_PASS"]) + '"\n\n'
            "# 排除的目录名/文件名模式，空格分隔\n"
            'EXCLUDES="' + q(cfg["EXCLUDES"]) + '"\n\n'
            "# 目标端多余文件是否删除（1=镜像删除，0=只增改）\n"
            "DELETE_EXTRA=" + str(int(str(cfg["DELETE_EXTRA"]).strip() or 0)) + "\n\n"
            "# 并发与限速\n"
            "TRANSFERS=" + str(int(str(cfg["TRANSFERS"]).strip() or 2)) + "\n"
            "CHECKERS=" + str(int(str(cfg["CHECKERS"]).strip() or 4)) + "\n"
            'BWLIMIT="' + q(cfg["BWLIMIT"]) + '"\n'
            "# 同步完成后自动核对（1=开）\n"
            "COMPARE_AFTER=" + str(int(str(cfg.get("COMPARE_AFTER", "1")).strip() or 1)) + "\n\n"
            "# ===== 上传节流（防运营商误判 PCDN）=====\n"
            'UPLOAD_WINDOW="' + q(cfg.get("UPLOAD_WINDOW", "01:00-06:00")) + '"\n'
            'UPLOAD_RATE="' + q(cfg.get("UPLOAD_RATE", "3M")) + '"\n'
            "DUTY_ON=" + str(int(str(cfg.get("DUTY_ON", "45")).strip() or 45)) + "\n"
            "DUTY_OFF=" + str(int(str(cfg.get("DUTY_OFF", "15")).strip() or 15)) + "\n"
            "DAILY_MAX_GB=" + str(int(float(str(cfg.get("DAILY_MAX_GB", "40")).strip() or 40))) + "\n"
            '# 路由器每日重启时段（如 "03:30-03:35"），空串=不处理\n'
            'REBOOT_WINDOW="' + q(cfg.get("REBOOT_WINDOW", "")) + '"\n'
            '# 家宽上行带宽（Mbps），用于页面显示占用比例\n'
            "UPLINK_MBPS=" + str(int(float(str(cfg.get("UPLINK_MBPS", "150")).strip() or 150))) + "\n\n"
            "# ===== 告警推送（PushPlus）=====\n"
            'PUSHPLUS_TOKEN="' + q(cfg.get("PUSHPLUS_TOKEN", "")) + '"\n'
            'PUSH_LEVEL="' + q(cfg.get("PUSH_LEVEL", "warn")) + '"\n'
            "PUSH_DAILY_MAX=" + str(int(float(str(cfg.get("PUSH_DAILY_MAX", "30")).strip() or 30))) + "\n"
            "PUSH_DEDUPE_MIN=" + str(int(float(str(cfg.get("PUSH_DEDUPE_MIN", "30")).strip() or 30))) + "\n"
            "PUSH_ENABLED=" + ("1" if str(cfg.get("PUSH_ENABLED", "1")).strip().lower()
                               not in ("0", "false", "off", "") else "0") + "\n")
    with open(CONF, "w", encoding="utf-8") as f:
        f.write(body)
    os.chmod(CONF, 0o600)


def _iter_procs():
    """遍历 /proc，产出 (pid, argv)。读不到命令行的进程（权限/已退出）跳过。"""
    for d in os.listdir("/proc"):
        if not d.isdigit() or d == str(os.getpid()):
            continue
        try:
            with open("/proc/" + d + "/cmdline", "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except Exception:
            continue
        if argv:
            yield int(d), argv


def procs_running(*names):
    """按命令行里的脚本文件名**精确匹配**，返回 pid 列表。

    不能拿「命令行字符串里包含 compare.py」来判断：只要有个 grep、tail、vim 或
    别的脚本的命令行里出现了同名字样，就会误判成「正在运行」，按钮会一直回
    「已经在进行中」，而实际什么都没跑。
    """
    want = set(names)
    out = []
    for pid, argv in _iter_procs():
        for a in argv[1:]:
            if os.path.basename(a) in want:
                out.append(pid)
                break
    return out


def proc_running(name):
    return bool(procs_running(name))


def syncing():
    return procs_running("sync-to-115.sh", "sync_direct.py")


def _spawn(args, out, env=None):
    try:
        return subprocess.Popen(args, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                start_new_session=True, cwd=ROOT,
                                env=dict(os.environ, **(env or {})))
    except Exception:
        return None


def start_sync(manual=True):
    """manual=True：网页上点「立即同步」，忽略上传时间窗/每日配额（限速仍生效）。"""
    pids = syncing()
    if pids:
        return False, "已经在同步中（PID " + ", ".join(str(p) for p in pids[:3]) + "），要重跑请先点“停止”"
    os.makedirs(LOGS, exist_ok=True)
    out = open(os.path.join(LOGS, "runner.out"), "ab")
    # 优先用 systemd 独立 scope 启动，这样重启 WebUI 不会杀掉正在跑的同步
    use_direct = os.path.exists(VENV_PY) and os.path.exists(SYNC_PY) and os.path.exists(COOKIES)
    cmdv = [VENV_PY, SYNC_PY] if use_direct else ["/bin/bash", SYNC]
    envv = {"NAS2115_MANUAL": "1"} if manual else {}
    unit = "nas2-115-sync-" + str(int(time.time()))
    note = "（手动：忽略时间窗/每日配额，限速仍生效）" if manual else "（定时：按时间窗与配额）"
    if os.geteuid() == 0 and os.path.exists("/usr/bin/systemd-run"):
        extra = ["--setenv=NAS2115_MANUAL=1"] if manual else []
        _spawn(["systemd-run", "--scope", "--collect", "-q", "--unit", unit] + extra +
               ["--"] + cmdv, out, envv)
        time.sleep(1.2)
        if syncing():
            return True, "已启动（直传 115，独立 scope: " + unit + "）" + note
    p = _spawn(cmdv, out, envv)
    time.sleep(0.8)
    if p:
        return True, "已启动（PID " + str(p.pid) + "）" + note
    return False, "启动失败"


def stop_sync():
    pids = syncing()
    if not pids:
        return False, "当前没有任务在跑"
    for pid in pids:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
    time.sleep(1.5)
    for pid in syncing():
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            pass
    return True, "已停止"


UNIT = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
        "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}


def _to_bytes(num, unit):
    try:
        return float(num) * UNIT.get(unit, 1)
    except Exception:
        return 0.0


def progress():
    try:
        with open(PROG115, encoding="utf-8") as f:
            p = json.load(f)
        age = time.time() - float(p.get("ts") or 0)
        if p.get("running") or age < 86400:
            sp = float(p.get("speed") or 0)
            if not (10240 < sp < 1e9):    # NaN/负数/过小/天文数字一律视为 0
                sp = 0.0
            eta = p.get("eta") or ""
            if sp <= 10240 or len(str(eta)) > 12:
                eta = ""
            return {"running": bool(p.get("running")), "src": p.get("src") or "",
                    "copied": p.get("files_done") or 0, "last_file": p.get("last_file") or "",
                    "current": p.get("current"), "recent": p.get("recent") or [],
                    "error_list": p.get("error_list") or [], "dirs": p.get("dirs") or [],
                    "skipped": p.get("skipped") or 0,
                    "stat": {"done": p.get("bytes_done") or 0, "total": p.get("bytes_total") or 0,
                             "percent": int(p.get("pct") or 0),
                             "speed": ("%.1f MB/s" % (sp / 1048576)) if sp else "",
                             "speed_bps": sp, "eta": eta, "stale": not bool(p.get("running"))},
                    "overall": {"done": p.get("bytes_done") or 0, "total": p.get("bytes_total") or 0,
                                "percent": int(p.get("pct") or 0),
                                "dir_index": p.get("dir_index") or 0,
                                "dir_count": p.get("dir_count") or len(p.get("dirs") or []),
                                "files_total": p.get("files_total") or 0}}
    except Exception:
        pass
    today = datetime.date.today().strftime("%Y%m%d")
    lp = os.path.join(LOGS, "sync-" + today + ".log")
    running = bool(syncing())
    if not os.path.exists(lp):
        return {"running": running}
    try:
        with open(lp, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return {"running": running}
    cur_src = ""
    idx = -1
    for i in range(len(lines) - 1, -1, -1):
        m = re.search(r"==> 同步 (.+?)  →", lines[i])
        if m:
            cur_src = m.group(1).strip()
            idx = i
            break
    seg = lines[idx:] if idx >= 0 else lines
    copied = sum(1 for l in seg if "Copied (" in l)
    last_file = ""
    for l in reversed(seg):
        m = re.search(r": (.+): Copied", l)
        if m:
            last_file = m.group(1)
            break
    st = {}
    for l in reversed(seg[-200:]):
        m = re.search(r"([\d.]+)\s*([KMGT]?i?B)\s*/\s*([\d.]+)\s*([KMGT]?i?B),\s*(\d+)%,\s*([\d.]+)\s*([KMGT]?i?B)/s,\s*ETA\s+(\S+)", l)
        if m:
            done = _to_bytes(m.group(1), m.group(2))
            total = _to_bytes(m.group(3), m.group(4))
            st = {"done": done, "total": total, "percent": int(m.group(5)),
                  "speed": m.group(6) + " " + m.group(7) + "/s",
                  "speed_bps": _to_bytes(m.group(6), m.group(7)),
                  "eta": m.group(8)}
            break
    overall = None
    try:
        c = read_cfg()
        cmpdata = read_compare() or {}
        sizes = {}
        for s in cmpdata.get("sources", []):
            sizes[s.get("src", "")] = s.get("local_bytes") or 0
        order = [x.strip() for x in c.get("SOURCE_DIRS", "").splitlines() if x.strip()]
        if order:
            base = 0.0
            for s in order:
                if s == cur_src:
                    break
                base += sizes.get(s, 0)
            total = sum(sizes.get(s, 0) for s in order) or 0
            done = base + (st.get("done") or 0)
            cur_files = 0
            for s in cmpdata.get("sources", []):
                if s.get("src") == cur_src:
                    cur_files = s.get("local_files") or 0
            overall = {"done": done, "total": total,
                       "percent": int(done * 100 / total) if total else 0,
                       "dir_index": (order.index(cur_src) + 1) if cur_src in order else 0,
                       "dir_count": len(order), "files_total": cur_files}
    except Exception:
        overall = None
    return {"running": running, "src": cur_src, "copied": copied,
            "last_file": last_file, "stat": st, "overall": overall}


SNAP_DB = "/var/apps/trim.snapshots/var/db/snapshots.db"
_SNAP_CACHE = {"at": 0, "v": None}


SNAP_EXPECT_FREQ = "daily"
SNAP_EXPECT_KEEP = 7


def _snap_alerts(p):
    """快照策略漂移检测：期望 每天 + 保留>=7"""
    a = []
    if not p or p.get("err"):
        return ["无法读取快照计划：%s" % (p or {}).get("err", "未知")]
    if str(p.get("status") or "") != "active":
        a.append("定时快照已被停用（status=%s）" % p.get("status"))
    if str(p.get("frequency") or "") != SNAP_EXPECT_FREQ:
        a.append("快照频率已变为 %s（期望每天），回滚窗口会变长" % p.get("frequency"))
    keep = int(p.get("keep") or 0)
    if keep < 3:
        a.append("只保留 %d 份快照，可回滚窗口过短" % keep)
    elif keep < SNAP_EXPECT_KEEP:
        a.append("保留 %d 份，少于期望的 %d 份" % (keep, SNAP_EXPECT_KEEP))
    if str(p.get("latest_status") or "") not in ("success", ""):
        a.append("上次快照状态为 %s" % p.get("latest_status"))
    ts = p.get("latest_ts") or 0
    if ts:
        age_h = (time.time() - ts) / 3600.0
        p["latest_age_hours"] = round(age_h, 1)
        if age_h > 26:
            a.append("最新快照已 %.0f 小时未更新" % age_h)
    return a


def snapshot_policy():
    """读取飞牛快照的执行计划与保留策略（只读 sqlite）"""
    if time.time() - _SNAP_CACHE["at"] < 60 and _SNAP_CACHE["v"]:
        return _SNAP_CACHE["v"]
    out = {}
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % SNAP_DB, uri=True)
        cur = con.cursor()
        row = list(cur.execute("select frequency, week_days, daily_start_at, repeat_seconds, status "
                               "from storage_snapshot_plans where storage_path='/vol1' limit 1"))
        if row:
            f, wd, start, rep, st = row[0]
            out.update({"frequency": f, "week_days": wd, "start": int(start),
                        "repeat": int(rep), "status": st})
        r2 = list(cur.execute("select type, value from storage_snapshot_remain_strategies "
                              "where storage_path='/vol1' limit 1"))
        if r2:
            out.update({"keep_type": r2[0][0], "keep": int(r2[0][1])})
        n = list(cur.execute("select count(*) from storage_snapshots where storage_path='/vol1'"))
        out["count"] = int(n[0][0]) if n else 0
        last = list(cur.execute("select name, generated_at, status from storage_snapshots "
                                "where storage_path='/vol1' order by generated_at desc limit 1"))
        if last:
            out.update({"latest": last[0][0], "latest_ts": int(last[0][1]), "latest_status": last[0][2]})
        con.close()
    except Exception as e:
        out["err"] = str(e)[:80]
    out["alerts"] = _snap_alerts(out)
    _SNAP_CACHE.update({"at": time.time(), "v": out})
    return out


RESTORE_INBOX = os.environ.get("RESTORE_INBOX", "/vol1/恢复包")


def restore_scan(d):
    out = {"dir": d, "files": [], "counts": {}}
    try:
        names = sorted(os.listdir(d))
    except Exception as e:
        out["err"] = str(e)[:100]
        return out
    rx = {"snapshot": r"^snap-(?:root|1000|1001|1002)-.*\.tar\.zst$",
          "config": r"^sysconfig-.*\.tar\.zst$",
          "settings": r"^[0-9a-f]{12}-.*\.bin$",
          "manifest": r"\.manifest\.jsonl\.zst$"}
    for n in names:
        p = os.path.join(d, n)
        if not os.path.isfile(p):
            continue
        kind = "other"
        for k, r in rx.items():
            if re.search(r, n):
                kind = k
                break
        out["files"].append({"name": n, "kind": kind, "size": os.path.getsize(p)})
        out["counts"][kind] = out["counts"].get(kind, 0) + 1
    return out


def proc_alive_py(name):
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/" + d + "/cmdline", "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except Exception:
            continue
        if argv and any(os.path.basename(a) == name for a in argv[1:]):
            return True
    return False


def restore_running():
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/" + d + "/cmdline", "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except Exception:
            continue
        if argv and "python" in os.path.basename(argv[0]) and \
                any(os.path.basename(x) == "restore.py" for x in argv[1:]):
            return True
    return False


def health():
    """一键体检：返回每个子系统的 ok/warn/fail 与原因"""
    c = read_cfg()
    items = []
    now = time.time()

    def add(name, level, detail):
        items.append({"name": name, "level": level, "detail": detail})

    # WebUI
    add("WebUI", "ok", "端口 %s 正常" % c.get("port", read_web().get("port", 8899)))

    # 同步
    pids = syncing()
    prog = read_json(os.path.join(ROOT, "state", "progress115.json"), {}) or {}
    if pids:
        add("主同步", "ok", "运行中 %.1f%%（%s/%s）" % (prog.get("pct") or 0,
                                                   prog.get("files_done"), prog.get("files_total")))
    else:
        rs = read_json(os.path.join(ROOT, "state", "run_status.json"), {}) or {}
        lvl = "ok" if rs.get("reason") == "done" else ("warn" if rs.get("reason") else "warn")
        add("主同步", lvl, "空闲；上次：%s %s" % (rs.get("ts", "-"), rs.get("reason", "无记录")))

    # 镜像
    si = read_json(os.path.join(ROOT, "state", "snapshot_image.json"), {}) or {}
    st = si.get("stage") or "-"
    if st == "uploading":
        add("快照镜像", "ok", "上传中（%s 开始）" % si.get("upload_started", "-"))
    elif st in ("done",):
        add("快照镜像", "ok", "已完成并校验通过（%s）" % si.get("finished", "-"))
    elif st in ("error", "verify_failed", "window_over"):
        add("快照镜像", "fail", "%s：%s" % (st, str(si.get("err", ""))[:80]))
    elif st == "waiting_window":
        add("快照镜像", "ok", "等待窗口（计划 %s）" % si.get("waiting_for", "01:00"))
    else:
        add("快照镜像", "warn", st)

    # 系统配置备份
    sy = read_json(os.path.join(ROOT, "state", "system_backup.json"), {}) or {}
    ts = sy.get("ts")
    if ts:
        age_h = (now - datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp()) / 3600
        lvl = "ok" if (sy.get("ok") and age_h < 48) else "warn"
        add("系统配置备份", lvl, "%s 前，%s" % (round(age_h, 1),
                                           "全部校验通过" if sy.get("ok") else "有未通过项"))
    else:
        add("系统配置备份", "warn", "还没有记录")

    # 快照策略
    sp = snapshot_policy() or {}
    al = sp.get("alerts") or []
    add("飞牛快照", "warn" if al else "ok",
        "%s 保留 %s 份，现有 %s 份%s" % (sp.get("frequency", "-"), sp.get("keep", "-"),
                                     sp.get("count", "-"), ("；" + "；".join(al[:2])) if al else ""))

    # 115 登录 / 冷却
    ck = read_json(CKST, None)
    add("115 登录", "ok" if ck else "fail", "Cookie 已保存" if ck else "没有 Cookie")
    bl = blocked_left()
    add("风控冷却", "warn" if bl else "ok", ("剩余 %d 分钟" % (bl // 60)) if bl else "无冷却")

    # 定时
    line = ""
    try:
        with open(CRON, encoding="utf-8") as f:
            line = f.read().strip()
    except Exception:
        pass
    add("定时任务", "ok" if line else "fail", line.split(" root ")[0] if line else "未配置")

    bad = [i for i in items if i["level"] == "fail"]
    warns = [i for i in items if i["level"] == "warn"]
    return {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "items": items,
            "ok": not bad, "fail": len(bad), "warn": len(warns)}


def gov_status(c):
    st = read_json(os.path.join(ROOT, "state", "governor.json"), {}) or {}
    def size(s):
        s = str(s or "").upper().strip()
        m = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
        return int(float(s[:-1]) * m[s[-1]]) if s and s[-1] in m else 0
    today = datetime.date.today().isoformat()
    used = st.get("bytes", 0) if st.get("day") == today else 0
    return {"window": (c.get("UPLOAD_WINDOW") or "").strip(),
            "rate": size(c.get("UPLOAD_RATE")),
            "bytes_today": used,
            "daily_max": int(float(c.get("DAILY_MAX_GB") or 0) * 1024 ** 3),
            "duty_on": int(c.get("DUTY_ON") or 0), "duty_off": int(c.get("DUTY_OFF") or 0),
            "reboot": (c.get("REBOOT_WINDOW") or "").strip(),
            "uplink_mbps": float(c.get("UPLINK_MBPS") or 0)}


def test115():
    try:
        p = subprocess.run([VENV_PY, os.path.join(ROOT, "test115.py")],
                           capture_output=True, text=True, timeout=60)
        j = json.loads((p.stdout or "{}").strip().splitlines()[-1])
        return bool(j.get("ok")), j.get("msg", "")
    except Exception as e:
        return False, "测试失败：" + str(e)[:160]


def blocked_left():
    try:
        with open(BLOCKF, encoding="utf-8") as f:
            until = float(f.read().strip() or 0)
    except Exception:
        return 0
    return max(0, int(until - time.time()))


def qr_running():
    return proc_running("login_qr_web.py")


def start_qr():
    if qr_running():
        return False, "扫码登录已在进行中"
    if not os.path.exists(VENV_PY):
        return False, "缺少 python 环境（.venv）"
    try:
        os.remove(QRST)
    except Exception:
        pass
    out = open(os.path.join(LOGS, "qr.log"), "ab")
    subprocess.Popen([VENV_PY, QRPY], stdout=out, stderr=out,
                     stdin=subprocess.DEVNULL, start_new_session=True, cwd=ROOT)
    time.sleep(1.0)
    return True, "二维码已生成，请用 115 App 扫码"


def read_json(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def cookie_check():
    ok, msg = test115()
    data = {"ok": ok, "msg": msg, "ts": time.time()}
    try:
        tmp = CKST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, CKST)
    except Exception:
        pass
    return data


def cookie_watch():
    while True:
        try:
            cookie_check()
        except Exception:
            pass
        time.sleep(300)


def comparing():
    return proc_running("compare.py")


def start_compare():
    if comparing():
        return False, "核对已经在进行中"
    os.makedirs(LOGS, exist_ok=True)
    out = open(os.path.join(LOGS, "compare.log"), "ab")
    p = subprocess.Popen([VENV_PY, os.path.join(ROOT, "compare.py")],
                         stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                         start_new_session=True, cwd=ROOT)
    time.sleep(0.5)
    return True, "已开始核对（后台运行，PID " + str(p.pid) + "）"


def read_compare():
    try:
        with open(os.path.join(ROOT, "state", "compare.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


COMPARE_PROGRESS = os.path.join(ROOT, "state", "compare_progress.json")


def read_compare_progress():
    """核对实时进度（阶段 / 当前文件 / 计数 / ETA），由 compare.py 每 0.5 秒写一次"""
    try:
        with open(COMPARE_PROGRESS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def mark_compare_aborted(reason="已手动中止"):
    """核对进程被 kill 时来不及写收尾，这里补一条，避免界面一直显示"进行中" """
    p = read_compare_progress()
    if not p or not p.get("running"):
        return False
    p["running"] = False
    p["phase"] = "aborted"
    p["phase_label"] = "已中止"
    p["msg"] = reason
    p["eta"] = 0
    try:
        tmp = COMPARE_PROGRESS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(p, f, ensure_ascii=False)
        os.replace(tmp, COMPARE_PROGRESS)
    except Exception:
        return False
    return True


def cron_state():
    try:
        with open(CRON, encoding="utf-8") as f:
            first = f.read().strip().splitlines()[0]
        m = re.match(r"^(\d+)\s+\*\s+\*\s+\*\s+\*\s+root\s+", first)
        if m:
            return {"enabled": True, "mode": "hourly", "hour": 0, "minute": int(m.group(1)), "line": first}
        m = re.match(r"^(\d+)\s+(\d+)\s+\*\s+\*\s+\*\s+root\s+", first)
        if m:
            return {"enabled": True, "mode": "daily", "hour": int(m.group(2)), "minute": int(m.group(1)), "line": first}
    except Exception:
        pass
    return {"enabled": False, "mode": "daily", "hour": 3, "minute": 0, "line": ""}


CRON_DESIRED = os.path.join(ROOT, "state", "cron_desired.json")


def ensure_cron():
    """启动时校正 /etc/cron.d：防止定时被外部写回默认值（曾发生 01:10 被重置成 07:20）"""
    if os.geteuid() != 0:
        return
    try:
        d = read_json(CRON_DESIRED, None)
        if not d:
            return
        exp = None
        if d.get("enabled"):
            mi, h = int(d.get("minute", 0)), int(d.get("hour", 1))
            line = ("%d * * * * root " % mi) if d.get("mode") == "hourly" else ("%d %d * * * root " % (mi, h))
            exp = line + (VENV_PY + " " + SYNC_PY if os.path.exists(VENV_PY) else "/bin/bash " + SYNC) + "\n"
        cur = ""
        if os.path.exists(CRON):
            with open(CRON, encoding="utf-8") as f:
                cur = f.read()
        if exp and cur != exp:
            with open(CRON, "w", encoding="utf-8") as f:
                f.write(exp)
            os.chmod(CRON, 0o644)
            log_line = "[%s] 定时已按记录校正" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            try:
                with open(os.path.join(LOGS, "cron-fix.log"), "a", encoding="utf-8") as f:
                    f.write(log_line)
            except Exception:
                pass
    except Exception:
        pass


INC_CRON = "/etc/cron.d/nas2-115-inc"


def ensure_inc_cron():
    """每天 03:30 跑一次快照增量（窗口内、主同步之后）"""
    if os.geteuid() != 0:
        return
    try:
        want = ("30 3 * * * root %s %s --vol root --incremental >/dev/null 2>&1\n"
                % (VENV_PY, os.path.join(ROOT, "snapshot_image.py")))
        cur = ""
        if os.path.exists(INC_CRON):
            with open(INC_CRON, encoding="utf-8") as f:
                cur = f.read()
        if cur != want:
            with open(INC_CRON, "w", encoding="utf-8") as f:
                f.write(want)
            os.chmod(INC_CRON, 0o644)
    except Exception:
        pass


def set_cron(enabled, hour, minute, mode="daily"):
    if os.geteuid() != 0:
        return False, "需要 WebUI 以 root 运行才能修改定时任务"
    if enabled:
        h, mi = int(hour), int(minute)
        if os.path.exists(VENV_PY) and os.path.exists(SYNC_PY) and os.path.exists(COOKIES):
            cmdline = VENV_PY + " " + SYNC_PY
        else:
            cmdline = "/bin/bash " + SYNC
        if mode == "hourly":
            line = str(mi) + " * * * * root " + cmdline + "\n"
            text = "已设为每小时第 %d 分钟" % mi
        else:
            line = str(mi) + " " + str(h) + " * * * root " + cmdline + "\n"
            text = "已设为每天 %02d:%02d" % (h, mi)
        with open(CRON, "w", encoding="utf-8") as f:
            f.write(line)
        os.chmod(CRON, 0o644)
        try:
            tmp = CRON_DESIRED + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "hour": h, "minute": mi, "mode": mode}, f)
            os.replace(tmp, CRON_DESIRED)
        except Exception:
            pass
        return True, text
    if os.path.exists(CRON):
        os.remove(CRON)
    return True, "已关闭定时任务"


def tail(path, n=150):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            data = f.read().decode("utf-8", "replace").splitlines()
        return "\n".join(data[-n:])
    except Exception as e:
        return "（读取失败：" + str(e) + "）"


def ensure_remote():
    cfg = read_cfg()
    rc = os.path.join(ROOT, "state", "rclone.conf")
    os.makedirs(os.path.dirname(rc), exist_ok=True)
    obs = subprocess.run(["rclone", "obscure", cfg["CD2_PASS"]], capture_output=True, text=True).stdout.strip()
    subprocess.run(["rclone", "--config", rc, "config", "create", "cd2", "webdav",
                    "url=" + cfg["CD2_URL"], "vendor=other", "user=" + cfg["CD2_USER"],
                    "pass=" + obs, "--non-interactive"], capture_output=True, timeout=25)
    return rc


def remote_dirs(path):
    rc = ensure_remote()
    base = (path or "cd2:/").strip()
    if not base.startswith("cd2:"):
        base = "cd2:/"
    base = base.rstrip("/")
    if base == "cd2:":
        base = "cd2:/"
    try:
        p = subprocess.run(["rclone", "--config", rc, "lsf", "--dirs-only", base],
                           capture_output=True, text=True, timeout=45)
    except Exception as e:
        return [], "", str(e)
    if p.returncode != 0:
        return [], base, (p.stderr or "列目录失败").strip()[-300:]
    dirs = []
    for name in sorted(p.stdout.splitlines()):
        name = name.strip().rstrip("/")
        if not name:
            continue
        dirs.append({"name": name, "path": (base + "/" + name) if base != "cd2:/" else ("cd2:/" + name)})
    parent = "cd2:/"
    if base != "cd2:/":
        up = base.rsplit("/", 1)[0]
        parent = up if up != "cd2:" else "cd2:/"
    return dirs, parent, ""


def rclone_test():
    rc = ensure_remote()
    p = subprocess.run(["rclone", "--config", rc, "lsf", "--dirs-only", "cd2:/"],
                       capture_output=True, text=True, timeout=40)
    if p.returncode == 0:
        names = [x.rstrip("/") for x in p.stdout.splitlines() if x.strip()]
        return True, "连接正常，115 根目录：" + ("、".join(names) if names else "（空）")
    return False, (p.stderr or "连接失败").strip()[-400:]


SKIP_DIRS = ("/proc", "/sys", "/dev", "/run", "/snap")


def list_dirs(path):
    base = os.path.realpath(path or "/vol1/1000")
    if any(base == s or base.startswith(s + "/") for s in SKIP_DIRS):
        return [], base, "系统目录不允许浏览"
    items = []
    try:
        names = sorted(os.listdir(base))
    except Exception as e:
        return [], base, str(e)
    for name in names:
        full = os.path.join(base, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                items.append({"name": name, "path": full})
        except Exception:
            pass
    parent = os.path.dirname(base)
    if len(base) <= 1:
        parent = base
    return items[:400], parent, ""


class Handler(BaseHTTPRequestHandler):
    server_version = "nas2-115"

    def log_message(self, *a):
        pass

    def _auth_ok(self):
        w = read_web()
        if not w.get("pass"):
            return True
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        return hmac.compare_digest(u, w.get("user", "admin")) and hmac.compare_digest(p, w["pass"])

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _need_auth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="NAS2-115"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _norm(self):
        """剥掉 fnOS 网关前缀 /app/nas2-115，返回应用内部路径"""
        p = self.path or "/"
        pre = os.environ.get("NAS2115_PREFIX", "/app/nas2-115")
        if pre and (p == pre or p.startswith(pre + "/") or p.startswith(pre + "?")):
            p = p[len(pre):] or "/"
            if not p.startswith("/"):
                p = "/" + p
        return p

    def do_GET(self):
        pre = os.environ.get("NAS2115_PREFIX", "/app/nas2-115")
        if pre and self.path.split("?", 1)[0] == pre:
            # 补尾斜杠，保证页面里相对 URL 解析到 /app/nas2-115/ 下
            self.send_response(301)
            self.send_header("Location", pre + "/" + (("?" + self.path.split("?", 1)[1]) if "?" in self.path else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._auth_ok():
            return self._need_auth()
        try:
            u = urlparse(self._norm())
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                with open(UI, encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/state":
                pids = syncing()
                logs = []
                if os.path.isdir(LOGS):
                    def _mt(n):
                        try:
                            return os.path.getmtime(os.path.join(LOGS, n))
                        except OSError:
                            return 0
                    logs = sorted([x for x in os.listdir(LOGS) if x.endswith((".log", ".out"))], key=_mt)[-30:]
                    today_log = "sync-" + datetime.date.today().strftime("%Y%m%d") + ".log"
                    if os.path.exists(os.path.join(LOGS, today_log)) and today_log not in logs:
                        logs.append(today_log)
                return self._send(200, {"cfg": read_cfg(), "cron": cron_state(), "running": bool(pids),
                                        "pids": pids, "is_root": os.geteuid() == 0, "logs": logs,
                                        "web": {"user": read_web().get("user", "admin")},
                                        "progress": progress(),
                                        "cookie": read_json(CKST, None),
                                        "blocked_left": blocked_left(),
                                        "system": read_json(os.path.join(ROOT, "state", "system_backup.json"), None),
                                        "system_verify": read_json(os.path.join(ROOT, "state", "verify_system.json"), None),
                                        "governor": gov_status(read_cfg()),
                                        "run_status": read_json(os.path.join(ROOT, "state", "run_status.json"), None),
                                        "snapshot_policy": snapshot_policy(),
                                        "drill": read_json(os.path.join(ROOT, "state", "drill.json"), None),
                                        "repair": read_json(os.path.join(ROOT, "state", "repair.json"), None),
                                        "verify_image": read_json(os.path.join(ROOT, "state", "verify_image.json"), None),
                                        "snapshot_image": read_json(os.path.join(ROOT, "state", "snapshot_image.json"), None),
                                        "restore": read_json(os.path.join(ROOT, "state", "restore.json"), None),
                                        "restore_progress": read_json(os.path.join(ROOT, "state", "restore_progress.json"), None),
                                        "restore_running": restore_running(),
                                        "restore_inbox": RESTORE_INBOX,
                                        "notify": notifier.status() if notifier else {"token_set": False},
                                        "alerts": notifier.recent(12) if notifier else [],
                                        "today": "sync-" + datetime.date.today().strftime("%Y%m%d") + ".log"})
            if u.path == "/api/alerts":
                try:
                    n = int((q.get("n") or ["50"])[0] or 50)
                except Exception:
                    n = 50
                return self._send(200, {"ok": True, "items": notifier.recent(max(1, min(n, 300))) if notifier else []})
            if u.path == "/api/log":
                name = (q.get("f") or [""])[0]
                if not re.match(r"^[\w.\-]+$", name):
                    return self._send(400, {"ok": False, "msg": "非法文件名"})
                return self._send(200, {"ok": True, "name": name, "text": tail(os.path.join(LOGS, name))})
            if u.path == "/api/fs":
                p = (q.get("p") or ["/vol1/1000"])[0]
                dirs, parent, err = list_dirs(p)
                return self._send(200, {"ok": not err, "path": os.path.realpath(p), "parent": parent,
                                        "dirs": dirs, "msg": err})
            if u.path == "/api/health":
                return self._send(200, health())
            if u.path == "/api/selfcheck":
                d = read_json(os.path.join(ROOT, "state", "selfcheck.json"), None)
                hist = []
                try:
                    with open(os.path.join(ROOT, "state", "selfcheck_hist.jsonl"), encoding="utf-8") as f:
                        hist = [json.loads(x) for x in f.readlines()[-40:] if x.strip()]
                except Exception:
                    pass
                return self._send(200, {"cur": d, "hist": hist})
            if u.path == "/api/activity":
                try:
                    import activity
                    items = activity.tail(int((q.get("n") or ["80"])[0]))
                except Exception:
                    items = []
                return self._send(200, {"items": items})
            if u.path == "/api/restore/remote":
                vol = (q.get("vol") or ["root"])[0]
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                try:
                    import doh
                    from p115client import P115Client
                    from sync_direct import Api, CK
                    ck = json.load(open(CK, encoding="utf-8"))
                    api = Api(ck)
                    pid = 0
                    for seg in ("NAS备份", "系统快照", vol):
                        nxt = None
                        for it in api.items(pid):
                            if it["n"] == seg and it.get("cid"):
                                nxt = int(it["cid"])
                                break
                        if not nxt:
                            return self._send(200, {"ok": True, "vol": vol, "files": [],
                                                    "msg": "115 上还没有该卷的镜像（%s）" % "/".join(("系统快照", vol))})
                        pid = nxt
                    files = [{"name": i["n"], "size": int(i.get("s") or 0)}
                             for i in api.items(pid) if re.match(r"^snap-%s-.*\.tar\.zst$" % vol, i["n"])]
                    files.sort(key=lambda x: x["name"], reverse=True)
                    return self._send(200, {"ok": True, "vol": vol, "files": files[:10]})
                except Exception as e:
                    return self._send(200, {"ok": False, "msg": "查询失败：%s" % str(e)[:120]})
            if u.path == "/api/restore/scan":
                return self._send(200, restore_scan((q.get("dir") or [RESTORE_INBOX])[0]))
            if u.path == "/api/probe":
                try:
                    p = subprocess.run([VENV_PY, os.path.join(ROOT, "probe_system.py")],
                                       capture_output=True, text=True, timeout=280)
                    return self._send(200, {"ok": True, "out": (p.stdout or p.stderr)[:8000]})
                except Exception as e:
                    return self._send(200, {"ok": False, "out": str(e)[:200]})
            if u.path == "/api/progress":
                return self._send(200, {"ok": True, "running": bool(syncing()),
                                        "progress": progress(),
                                        "cookie": read_json(CKST, None)})
            if u.path == "/api/qr.png":
                try:
                    with open(QRIMG, "rb") as f:
                        data = f.read()
                except Exception:
                    return self._send(404, {"ok": False, "msg": "还没有二维码"})
                return self._send(200, data, "image/png")
            if u.path == "/api/qr":
                st = read_json(QRST, {"state": "idle", "msg": "未开始"})
                return self._send(200, {"ok": True, "running": qr_running(), "status": st})
            if u.path == "/api/compare/progress":
                prg = read_compare_progress()
                run = comparing()
                # 进程没了但进度还写着 running：说明被杀/断电，标记成中断，别让界面一直转
                if prg and prg.get("running") and not run:
                    mark_compare_aborted("核对进程已结束（未跑完）")
                    prg = read_compare_progress()
                return self._send(200, {"ok": True, "running": run,
                                        "progress": prg, "data": read_compare()})
            if u.path == "/api/compare":
                return self._send(200, {"ok": True, "running": comparing(),
                                        "data": read_compare(),
                                        "progress": read_compare_progress()})
            if u.path == "/api/remote":
                p = (q.get("p") or ["cd2:/"])[0]
                dirs, parent, err = remote_dirs(p)
                return self._send(200, {"ok": not err, "path": p, "parent": parent,
                                        "dirs": dirs, "msg": err})
            return self._send(404, {"ok": False, "msg": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "msg": str(e)})

    def do_POST(self):
        if not self._auth_ok():
            return self._need_auth()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"ok": False, "msg": "请求体不是合法 JSON"})
        pth = urlparse(self._norm()).path
        try:
            if pth == "/api/config":
                cur = read_cfg()
                for k in cur:
                    if k in data:
                        cur[k] = data[k]
                write_cfg(cur)
                return self._send(200, {"ok": True, "msg": "配置已保存，下一轮同步生效"})
            if pth == "/api/run":
                return self._send(200, dict(zip(("ok", "msg"),
                                                start_sync(manual=bool(data.get("manual", True))))))
            if pth == "/api/notify/test":
                if not notifier:
                    return self._send(200, {"ok": False, "msg": "推送模块缺失"})
                # 允许页面把「刚粘贴但还没保存」的 token 带过来直接测，避免"先保存才能测"的绕路
                tok = str(data.get("token") or "").strip()
                lv = str(data.get("level") or "").strip().lower()
                return self._send(200, notifier.selftest(token=tok or None, level=lv or None))
            if pth == "/api/notify/save":
                cur = read_cfg()
                m = {"token": "PUSHPLUS_TOKEN", "level": "PUSH_LEVEL",
                     "daily_max": "PUSH_DAILY_MAX", "dedupe_min": "PUSH_DEDUPE_MIN",
                     "enabled": "PUSH_ENABLED"}
                changed = 0
                for src, dst in m.items():
                    if src not in data:
                        continue
                    val = str(data[src]).strip()
                    # 空 token 默认表示「保持不变」：页面上 token 会被读到、不会无故空白，
                    # 保存其它字段时不该顺手把已存的 token 抹掉。要清除必须显式 clear_token。
                    if dst == "PUSHPLUS_TOKEN" and not val and not data.get("clear_token"):
                        if (cur.get("PUSHPLUS_TOKEN") or "").strip():
                            continue
                    cur[dst] = val
                    changed += 1
                if not changed:
                    return self._send(400, {"ok": False, "msg": "没有可保存的字段"})
                write_cfg(cur)
                kept = "（token 保持不变）" if ("token" in data and not str(data.get("token") or "").strip()
                                            and not data.get("clear_token")) else ""
                return self._send(200, {"ok": True, "msg": "告警设置已保存" + kept})
            if pth == "/api/stop":
                return self._send(200, dict(zip(("ok", "msg"), stop_sync())))
            if pth == "/api/compare/repair":
                if proc_alive_py("repair.py"):
                    return self._send(200, {"ok": False, "msg": "重传任务已在运行"})
                out = open(os.path.join(LOGS, "repair.out"), "ab")
                subprocess.Popen([VENV_PY, os.path.join(ROOT, "repair.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "已启动重传（删远端 → 重传 → 复验）"})
            if pth == "/api/selfcheck/run":
                if proc_alive_py("selfcheck.py"):
                    return self._send(200, {"ok": False, "msg": "自检正在运行"})
                out = open(os.path.join(LOGS, "selfcheck.out"), "ab")
                subprocess.Popen([VENV_PY, os.path.join(ROOT, "selfcheck.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "自检已启动"})
            if pth == "/api/restore/start":
                bundle = (data.get("dir") or RESTORE_INBOX).strip()
                mode = (data.get("mode") or "dry").strip()
                from115 = bool(data.get("from115"))
                vol = (data.get("vol") or "root").strip()
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                if not from115 and not os.path.isdir(bundle):
                    return self._send(400, {"ok": False, "msg": "目录不存在：" + bundle})
                if restore_running():
                    return self._send(200, {"ok": False, "msg": "已有恢复任务在运行"})
                args = [VENV_PY, os.path.join(ROOT, "restore.py"), "--bundle", bundle, "--target", "/vol1"]
                if from115:
                    args += ["--from-115", "--vol", vol]
                if mode == "check":
                    args.append("--check-only")
                elif mode == "apply":
                    args.append("--apply-live")
                out = open(os.path.join(LOGS, "restore-runner.out"), "ab")
                subprocess.Popen(args, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                label = {"check": "仅检查", "dry": "预演恢复", "apply": "正式恢复"}.get(mode, mode)
                if from115:
                    label = "从 115 下载 + " + label
                return self._send(200, {"ok": True, "msg": "已启动：" + label})
            if pth == "/api/snapshot_image":
                vol = (data.get("vol") or "root").strip()
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                args = [VENV_PY, os.path.join(ROOT, "snapshot_image.py"), "--vol", vol]
                if data.get("manifest_only"):
                    args.append("--manifest-only")
                if data.get("resume"):
                    args.append("--upload-only")
                if data.get("incremental"):
                    args.append("--incremental")
                out = open(os.path.join(LOGS, "snapshot-image.out"), "ab")
                subprocess.Popen(args,
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "镜像任务已启动（打包 → 等窗口 → 上传）"})
            if pth == "/api/drill":
                out = open(os.path.join(LOGS, "drill-runner.out"), "ab")
                subprocess.Popen([VENV_PY, os.path.join(ROOT, "drill.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "恢复演练已启动（约 1-2 分钟）"})
            if pth == "/api/verify_system":
                out = open(os.path.join(LOGS, "system-runner.out"), "ab")
                subprocess.Popen([VENV_PY, os.path.join(ROOT, "verify_system.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "回读校验已启动（约 10 秒）"})
            if pth == "/api/system_backup":
                if proc_running("backup_system.py"):
                    return self._send(200, {"ok": False, "msg": "系统备份已在运行"})
                out = open(os.path.join(LOGS, "system-runner.out"), "ab")
                subprocess.Popen([VENV_PY, os.path.join(ROOT, "backup_system.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT)
                time.sleep(1.0)
                return self._send(200, {"ok": True, "msg": "系统备份已启动（后台运行，约 1-2 分钟）"})
            if pth == "/api/unblock":
                try:
                    os.remove(BLOCKF)
                except Exception:
                    pass
                return self._send(200, {"ok": True, "msg": "已清除风控冷却，可以重新同步/核对了"})
            if pth == "/api/qr/stop":
                killed = 0
                for pid in procs_running("login_qr_web.py"):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        killed += 1
                    except Exception:
                        pass
                if killed:
                    try:
                        with open(QRST, "w", encoding="utf-8") as f:
                            json.dump({"state": "idle", "msg": "已停止，可重新生成", "ts": time.time()}, f)
                    except Exception:
                        pass
                return self._send(200, {"ok": True, "msg": ("已停止 %d 个扫码进程" % killed) if killed else "没有在跑的扫码进程"})
            if pth == "/api/qr/start":
                ok, msg = start_qr()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/cookie":
                raw = (data.get("raw") or "").strip()
                if "UID=" not in raw:
                    return self._send(400, {"ok": False, "msg": "Cookie 里没找到 UID=，请复制完整的一条"})
                ck = {}
                for part in raw.split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k = k.strip()
                        if k in ("UID", "CID", "SEID", "KID"):
                            ck[k] = v.strip()
                if not ck.get("UID") or not ck.get("SEID"):
                    return self._send(400, {"ok": False, "msg": "缺少 UID 或 SEID"})
                os.makedirs(os.path.dirname(COOKIES), exist_ok=True)
                with open(COOKIES, "w", encoding="utf-8") as f:
                    json.dump(ck, f, ensure_ascii=False, indent=1)
                os.chmod(COOKIES, 0o600)
                ok, msg = cookie_check()
                return self._send(200, {"ok": ok, "msg": ("Cookie 已保存；" + msg)})
            if pth == "/api/test115":
                ok, msg = test115()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/compare/stop":
                killed = 0
                for pid in procs_running("compare.py"):
                    try:
                        os.kill(pid, signal.SIGKILL)
                        killed += 1
                    except Exception:
                        pass
                try:
                    os.remove(os.path.join(ROOT, "state", "compare.json"))
                except Exception:
                    pass
                mark_compare_aborted("已手动中止（进度停在当前这一步）")
                try:
                    import activity
                    activity.emit("compare", "核对已中止", "用户手动停止核对进程", "warn")
                except Exception:
                    pass
                return self._send(200, {"ok": True, "msg": ("已终止 %d 个核对进程" % killed) if killed else "没有在跑的核对"})
            if pth == "/api/compare":
                ok, msg = start_compare()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/cron":
                ok, msg = set_cron(bool(data.get("enabled")), data.get("hour", 3),
                                   data.get("minute", 0), data.get("mode", "daily"))
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/test":
                ok, msg = rclone_test()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/webconf":
                u = (data.get("user") or "").strip()
                p = data.get("pass") or ""
                if len(u) < 2:
                    return self._send(400, {"ok": False, "msg": "用户名至少 2 个字符"})
                if len(p) < 6:
                    return self._send(400, {"ok": False, "msg": "密码至少 6 位"})
                w = read_web()
                w["user"] = u
                w["pass"] = p
                write_web(w)
                return self._send(200, {"ok": True, "msg": "已保存，请用新账号重新登录"})
            if pth == "/api/restart":
                import threading
                def _do():
                    time.sleep(1.0)
                    # 只有 systemd 托管（Restart=always）时才允许退出等待拉起；
                    # 应用中心托管时必须原地 re-exec，否则进程死掉没人拉起。
                    active = False
                    try:
                        active = subprocess.run(["systemctl", "is-active", "nas2-115-web"],
                                                capture_output=True, text=True, timeout=5).stdout.strip() == "active"
                    except Exception:
                        active = False
                    if active and os.geteuid() == 0:
                        os._exit(0)
                    os.execv(sys.executable, [sys.executable, os.path.join(ROOT, "app.py")])
                threading.Thread(target=_do, daemon=True).start()
                return self._send(200, {"ok": True, "msg": "服务正在重启，3 秒后刷新页面"})
            return self._send(404, {"ok": False, "msg": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "msg": str(e)})


def serve_unix(path):
    """在 unix socket 上再开一份 HTTP 服务，供 fnOS 统一网关（/app/<appname>/）反代"""
    import socketserver, threading

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True

    try:
        if os.path.exists(path):
            os.remove(path)
        srv = UnixServer(path, Handler)
        os.chmod(path, 0o777)
    except Exception as e:
        print("unix socket failed: %s" % e, flush=True)
        return
    print("listening on unix:" + path, flush=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def main():
    w = read_web()
    port = int(w.get("port", 8899))
    import threading
    ensure_cron()
    ensure_inc_cron()
    threading.Thread(target=cookie_watch, daemon=True).start()
    sock = os.environ.get("NAS2115_SOCKET") or ""
    if sock:
        serve_unix(sock)
    if os.environ.get("NAS2115_NO_TCP") == "1":
        print("tcp disabled", flush=True)
        while True:
            time.sleep(3600)
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("listening on 0.0.0.0:" + str(port), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
