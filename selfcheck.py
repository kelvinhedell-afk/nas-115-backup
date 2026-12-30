#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自检 + 自愈：每 15 分钟跑一次，检查 14 组子系统健康度，安全的项自动修，其余如实标 warn/fail。

铁律落实：
  - 进程匹配只用 nasutil.procs_by_script（精确脚本 basename），绝不子串匹配 cmdline；
  - 绝不删除 flock 锁文件（.sync.lock 等）：flock 随进程退出由内核释放，unlink 会导致双进程并发；
  - 重启 WebUI 优先走 App Center 的 cmd/main start（带 NAS2115_SOCKET/NAS2115_DATA），
    绝不带旧进程未死就 Popen 叠加一个抢端口/抢 socket 的孤儿进程；
  - 定时任务禁用时清除残留 cron 文件，启用时支持 hourly/daily，原子替换且精确比对整行；
  - 告警判定看真实字段（ok/failed/missing/differ/stale/cookie_status/verify_system 等），杜绝假绿。
"""
import datetime, fcntl, json, os, signal, socket, subprocess, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from nasutil import atomic_write_text, atomic_write_json, procs_by_script, pid_matches_script

STATE = os.path.join(ROOT, "state", "selfcheck.json")
HIST = os.path.join(ROOT, "state", "selfcheck_hist.jsonl")
LOGS = os.path.join(ROOT, "logs")
CRON_DIR = os.environ.get("SELFCHECK_CRON_DIR", "/etc/cron.d")
CRON = os.path.join(CRON_DIR, "nas2-115")
INC_CRON = os.path.join(CRON_DIR, "nas2-115-inc")
SELF_CRON = os.path.join(CRON_DIR, "nas2-115-self")
SYS_CRON = os.path.join(CRON_DIR, "nas2-115-sys")
VENV = os.path.join(ROOT, ".venv/bin/python")
SNAP_DB = "/var/apps/trim.snapshots/var/db/snapshots.db"
VOL1_ROOT = "/vol1"

checks, fixes = [], []


def add(cid, name, level, detail, fix=None):
    assert level in ("ok", "warn", "fail"), "非法自检等级: %r" % level
    checks.append({"id": cid, "name": name, "level": level, "detail": str(detail)[:300]})
    if fix:
        fixes.append({"id": cid, "action": str(fix)[:200]})


def emit(act, msg, lv="info", notify=False, key=None, dedupe_min=None):
    try:
        import activity
        activity.emit("selfcheck", act, msg, lv, notify=notify, key=key, dedupe_min=dedupe_min)
    except Exception:
        pass


def read_json(p, dflt=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return dflt


def age_hours(ts, now=None):
    """支持 epoch 秒（int/float）、数字字符串与 'YYYY-MM-DD HH:MM:SS'。"""
    now = time.time() if now is None else now
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)):
        return (now - float(ts)) / 3600.0 if float(ts) > 0 else None
    s = str(ts).strip()
    try:
        f = float(s)
        if f > 1000000000:
            return (now - f) / 3600.0
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return (now - datetime.datetime.strptime(s[:19], fmt).timestamp()) / 3600.0
        except Exception:
            pass
    return None


def proc_alive(name):
    """精确脚本名匹配的 pid（找不到返回 0）。"""
    ps = procs_by_script(name)
    return ps[0][0] if ps else 0


def port_open(port=None):
    port = int(port or _web_port())
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=3)
        s.close()
        return True
    except Exception:
        return False


def _web_port():
    w = read_json(os.path.join(ROOT, "web.conf"), {}) or {}
    try:
        p = int(w.get("port", 8899))
        return p if 1 <= p <= 65535 else 8899
    except Exception:
        return 8899


def _app_py_real():
    return os.path.realpath(os.path.join(ROOT, "app.py"))


def _our_web_pids():
    target = _app_py_real()
    out = []
    for pid, argv in procs_by_script("app.py"):
        for a in argv[1:]:
            cand = a if os.path.isabs(a) else os.path.join("/proc/%d/cwd" % pid, a)
            if a.endswith("app.py") and os.path.realpath(cand) == target:
                out.append(pid)
                break
    return out


def _apcenter_ctl():
    """若本实例就是应用中心托管的 /var/apps/nas2-115，返回 cmd/main 路径。"""
    for base in ("/var/apps/nas2-115",):
        ctl = os.path.join(base, "cmd", "main")
        t_app = os.path.join(base, "target", "app", "app.py")
        if os.path.isfile(ctl) and os.path.exists(t_app):
            try:
                if os.path.realpath(t_app) == _app_py_real():
                    return ctl
            except OSError:
                pass
    return None


def _restart_web():
    """安全重启本实例 WebUI：优先 App Center main；否则只杀确认是本目录 app.py 的进程再拉起。"""
    py = VENV if os.path.isfile(VENV) else sys.executable
    app_py = os.path.join(ROOT, "app.py")
    ctl = _apcenter_ctl()
    if ctl:
        # 先让 ctl stop 停掉它自己的进程（main stop 内部已修精确校验），再 start
        try:
            subprocess.run(["bash", ctl, "stop"], capture_output=True, timeout=45,
                           env=dict(os.environ))
        except Exception:
            pass
        p = subprocess.run(["bash", ctl, "start"], capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError("cmd/main start 返回 %d：%s" % (p.returncode, (p.stderr or p.stdout or "")[-120:]))
        return "已通过应用中心脚本重启"

    # 非 App Center：只终止精确属于本目录 app.py 的进程
    for pid in _our_web_pids():
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 8
    while time.time() < deadline and _our_web_pids():
        time.sleep(0.3)
    for pid in _our_web_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)
    env = dict(os.environ)
    env.pop("NAS2115_NO_TCP", None)
    env["NAS2115_DATA"] = env.get("NAS2115_DATA") or (os.path.realpath(os.path.join(ROOT, "state")) if os.path.isdir(os.path.join(ROOT, "state")) else os.path.join(ROOT, "state"))
    # state 目录若软链接到 DATA/state，则 DATA 取其父目录
    st_real = os.path.realpath(os.path.join(ROOT, "state"))
    if os.path.basename(st_real) == "state":
        env["NAS2115_DATA"] = os.path.dirname(st_real)
    logf = open(os.path.join(ROOT, "logs", "web-restart.log"), "ab") if os.path.isdir(os.path.join(ROOT, "logs")) else subprocess.DEVNULL
    try:
        subprocess.Popen([py, app_py], cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT,
                         start_new_session=True, env=env)
    finally:
        if logf is not subprocess.DEVNULL:
            logf.close()
    return "已重新拉起本实例 app.py"


# ---------- C1 应用 ----------
def c1():
    port = _web_port()
    pids = _our_web_pids()
    ok_tcp = port_open(port)
    ctl = _apcenter_ctl()
    sock_path = os.path.join(os.path.dirname(os.path.dirname(ctl)), "target", "nas2-115.sock") if ctl else ""
    sock_ok = bool(sock_path and os.path.exists(sock_path))
    # 纯 unix socket 模式（NAS2115_NO_TCP=1）也应视为正常，避免每 15 分钟误重启
    sock_alive = False
    for spath in ([sock_path] if sock_path else []) + [os.path.join(os.path.dirname(ROOT), "nas2-115.sock")]:
        if spath and os.path.exists(spath):
            try:
                us = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                us.settimeout(2)
                us.connect(spath)
                us.close()
                sock_alive = True
                break
            except Exception:
                pass
    if pids and (ok_tcp or sock_alive):
        how = ("端口 %d 正常" % port) if ok_tcp else ("unix socket 正常（TCP 未启用）" if not ok_tcp else "正常")
        add("C1", "应用进程", "ok", "pid %s，%s" % (pids[0], how))
        return
    if not pids and sock_ok and not ctl:
        add("C1", "应用进程", "warn", "socket 文件残留但进程已退出")
        return
    detail = ("进程 %s 在但端口 %d 不通" % (pids, port)) if pids else ("进程未运行（端口 %d 也不通）" % port)
    add("C1", "应用进程", "fail", detail, "安全重启本实例 WebUI")
    try:
        how = _restart_web()
        time.sleep(3)
        ok2 = port_open(port)
        emit("C1 自愈", "%s，重启后端口%s通" % (how, "" if ok2 else "仍不"), "warn" if ok2 else "error", notify=not ok2)
        if ok2:
            # 更新最后一条为修复后状态
            checks[-1]["level"] = "ok"
            checks[-1]["detail"] = detail + " → 已自动恢复（%s）" % how
        else:
            checks[-1]["detail"] = detail + " → 已尝试拉起但端口仍不通，请查看日志"
    except Exception as e:
        checks[-1]["detail"] = detail + " → 自愈失败：%s" % str(e)[:80]


# ---------- C2 定时 ----------
def _write_cron_atomic(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    try:
        atomic_write_text(tmp, content, mode=0o644)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _active_lines(text):
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]


def _cron_fields_ok(line, want_script, want_args_tail):
    """精确校验 cron 行：5 个时间字段合法 + 第 6 字段 root + 脚本路径 basename 正确 + 参数含指定尾巴。"""
    parts = line.split()
    if len(parts) < 7:
        return False
    if parts[5] != "root":
        return False
    # 解释器可能是 .venv/bin/python（wrapper 脚本）或 python3.12，参数里必须含目标脚本绝对路径
    if want_script not in parts[6:]:
        return False
    tail = " ".join(parts[parts.index(want_script) + 1:])
    return tail == want_args_tail


def _desired_sync_line(d):
    mi = max(0, min(59, int(d.get("minute", 0) or 0)))
    h = max(0, min(23, int(d.get("hour", 1) or 0)))
    mode = d.get("mode", "daily")
    sched = ("%d * * * *" % mi) if mode == "hourly" else ("%d %d * * *" % (mi, h))
    return "%s root %s %s" % (sched, VENV, os.path.join(ROOT, "sync_direct.py"))


def c2():
    d = read_json(os.path.join(ROOT, "state", "cron_desired.json"), None)
    try:
        cur = open(CRON, encoding="utf-8").read()
    except Exception:
        cur = ""
    lines = _active_lines(cur)
    sync_script = os.path.join(ROOT, "sync_direct.py")
    if d is None:
        # 无期望记录：保留现状，只要定时存在且指向本目录 sync_direct.py 即视为正常
        good = bool(lines) and any(_cron_fields_ok(l, sync_script, "") for l in lines)
        add("C2", "主同步定时", "ok" if good else "warn",
            ("已有定时（无期望配置文件）：" + lines[0].split(" root ")[0]) if good else "未找到主同步定时且 cron_desired.json 缺失，未擅自创建")
    elif not d.get("enabled"):
        if any(sync_script in l for l in lines) and os.path.exists(CRON):
            try:
                # 只清理内容确实指向本脚本的任务文件，别删别的程序同名文件
                _write_cron_atomic(CRON, "# disabled by nas2-115 selfcheck (user disabled schedule)\n")
                add("C2", "主同步定时", "ok", "已禁用，已清理残留的定时行", "清理残留主同步定时")
                emit("C2 自愈", "用户已禁用主同步定时，已清理残留 cron 行", "info", notify=False)
            except Exception as e:
                add("C2", "主同步定时", "fail", "禁用状态下清理残留 cron 失败：%s" % str(e)[:80])
        else:
            add("C2", "主同步定时", "ok", "已禁用（无残留定时）")
    else:
        want = _desired_sync_line(d)
        want_norm = " ".join(want.split())
        cur_norm = [" ".join(l.split()) for l in lines]
        if cur_norm == [want_norm]:
            add("C2", "主同步定时", "ok", want.split(" root ")[0])
        else:
            try:
                _write_cron_atomic(CRON, want + "\n")
                add("C2", "主同步定时", "ok", "%s（已按设置自动纠正）" % want.split(" root ")[0], "重写主同步 cron")
                emit("C2 自愈", "主同步定时与设置不一致，已按期望纠正为 %s" % want.split(" root ")[0], "info", notify=False)
            except Exception as e:
                add("C2", "主同步定时", "fail", "纠正定时失败：%s" % str(e)[:80])

    inc_want = "30 3 * * * root %s %s --vol root --incremental" % (VENV, os.path.join(ROOT, "snapshot_image.py"))
    self_want = "*/15 * * * * root %s %s" % (VENV, os.path.join(ROOT, "selfcheck.py"))
    sys_want = "30 4 * * 0 root %s %s" % (VENV, os.path.join(ROOT, "backup_system.py"))
    for path, label, want, script in (
            (INC_CRON, "增量定时", inc_want, os.path.join(ROOT, "snapshot_image.py")),
            (SELF_CRON, "自检定时", self_want, os.path.join(ROOT, "selfcheck.py")),
            (SYS_CRON, "系统备份定时", sys_want, os.path.join(ROOT, "backup_system.py"))):
        try:
            have = open(path, encoding="utf-8").read()
        except Exception:
            have = ""
        hl = _active_lines(have)
        exact = len(hl) == 1 and " ".join(hl[0].split()) == " ".join(want.split())
        if exact:
            add("C2", label, "ok", hl[0].split(" root ")[0])
        else:
            try:
                _write_cron_atomic(path, want + "\n")
                add("C2", label, "ok", "%s（已自动补齐）" % want.split(" root ")[0], "重建%s" % label)
                emit("C2 自愈", "%s缺失或内容不符，已原子重建为 %s" % (label, want.split(" root ")[0]), "info", notify=False)
            except Exception as e:
                add("C2", label, "fail", "重建失败：%s" % str(e)[:80])


# ---------- C3 115 ----------
def c3():
    ck = read_json(os.path.join(ROOT, "state", "115_cookies.json"), None)
    ckst = read_json(os.path.join(ROOT, "state", "cookie_status.json"), {}) or {}
    if not ck or not isinstance(ck, dict):
        add("C3", "115 登录", "fail", "没有可用的 Cookie，请到备份页扫码登录")
    elif ckst.get("ok") is False:
        add("C3", "115 登录", "fail", "Cookie 已失效：%s（请重新扫码）" % str(ckst.get("msg") or "")[:100])
    else:
        add("C3", "115 登录", "ok", "Cookie 已保存且最近验证正常" if ckst.get("ok") else "Cookie 已保存（尚未做最近在线验证）")
    bpath = os.path.join(ROOT, "state", "blocked_until")
    try:
        raw = open(bpath, encoding="utf-8").read().strip()
        left = int(float(raw) - time.time())
    except Exception:
        left = 0
    if left > 0:
        add("C3", "风控冷却", "warn", "115 风控冷却中，剩余 %d 分钟（期间云端接口暂停）" % (left // 60))
    else:
        add("C3", "风控冷却", "ok", "无冷却")
        if os.path.exists(bpath):
            try:
                os.remove(bpath)
                emit("C3 自愈", "清理已过期的风控冷却文件", "info", notify=False)
            except OSError:
                pass


# ---------- C4 同步 ----------
def c4():
    p = read_json(os.path.join(ROOT, "state", "progress115.json"), {}) or {}
    running = bool(proc_alive("sync_direct.py"))
    rs = read_json(os.path.join(ROOT, "state", "run_status.json"), {}) or {}
    age = age_hours(rs.get("ts") or rs.get("time"))
    if running:
        p_age = age_hours(p.get("updated_ts") or p.get("ts_epoch") or p.get("ts"))
        if p_age is None:
            try:
                p_age = age_hours(os.path.getmtime(os.path.join(ROOT, "state", "progress115.json")))
            except OSError:
                pass
        if p_age is not None and p_age > 2:
            add("C4", "主同步", "warn", "进程在运行（pid %s），但进度已 %.1f 小时未更新，疑似卡住" % (proc_alive("sync_direct.py"), p_age))
        else:
            add("C4", "主同步", "ok", "正在运行，进度 %.1f%%" % float(p.get("pct") or p.get("percent") or 0))
        return
    if age is None:
        add("C4", "主同步", "warn", "还没有运行记录")
        return
    reason = str(rs.get("reason") or "")
    if age > 30:
        add("C4", "主同步", "warn", "%.1f 小时没有新的主同步轮次（可能窗口/定时未触发）" % age)
    elif reason in ("window", "quota"):
        add("C4", "主同步", "warn", "%.1f 小时前的一轮因「%s」到点暂停（未完成全量，稍后窗口继续）" % (age, "上传窗口" if reason == "window" else "每日配额"))
    elif reason in ("blocked", "cooldown"):
        add("C4", "主同步", "warn", "%.1f 小时前的一轮遇 115 风控冷却未执行/未完成" % age)
    elif reason == "already_running":
        add("C4", "主同步", "warn", "%.1f 小时前定时启动时已有同步在跑（跳过重复启动）" % age)
    elif reason in ("error", "exception") or rs.get("ok") is False:
        add("C4", "主同步", "warn", "%.1f 小时前的一轮未正常完成（reason=%s，code=%s）" % (age, reason, rs.get("code")))
    else:
        add("C4", "主同步", "ok", "上次 %.1f 小时前（%s）" % (age, reason or "done"))


# ---------- C5 镜像/增量 ----------
ACTIVE_STAGES = ("packing", "packing_delta", "hashing", "uploading", "verify")


def c5():
    si = read_json(os.path.join(ROOT, "state", "snapshot_image.json"), {}) or {}
    st = si.get("stage")
    img_running = bool(proc_alive("snapshot_image.py"))
    pending = None
    try:
        import image_resume
        fn = getattr(image_resume, "pending_info", None)
        if fn:
            pending = fn()
    except Exception:
        pending = None
    has_pending = isinstance(pending, dict)
    src = si if st == "window_over" else (pending if has_pending else si)
    if st in ACTIVE_STAGES and not img_running:
        add("C5", "快照镜像", "fail",
            "上次停在「%s」，但 snapshot_image.py 进程已不在（可能被内存不足 OOM 杀掉或重启中断），请到「备份」页续传/重跑" % st,
            "标记中断待重跑")
    elif st == "window_over" or has_pending:
        resumed = None
        rr = None
        if not img_running and not src.get("incremental") and not src.get("user_stopped"):
            try:
                import image_resume
                rr = image_resume.maybe_resume()
                if rr.get("resumed"):
                    img_running = True
                    resumed = rr
            except Exception as e:
                add("C5", "快照镜像", "warn", "自动续传检查异常：%s" % str(e)[:100])
        if resumed:
            add("C5", "快照镜像", "ok", "窗口暂停后已自动续传（pid %s，原定 %s）" % (
                resumed.get("pid"), src.get("resume_after") or "—"))
        elif st != "window_over":
            add("C5", "快照镜像", "ok" if img_running else "warn",
                "有待续传的全量镜像（vol=%s，当前 state=%s）：%s" % (
                    src.get("vol"), st, (rr or {}).get("why") or "等待续传"))
        else:
            why = ("增量任务不自动续传" if src.get("incremental") else
                   ("用户已停止，不自动续传" if src.get("user_stopped") else
                    ("等待 root 增量让路结束/窗口恢复" if (src.get("yielded_for_root") or src.get("resume_after")) else
                     "等待人工续传")))
            add("C5", "快照镜像", "ok" if img_running else "warn",
                "窗口暂停（%s）：%s" % (st, why))
    elif st == "error":
        add("C5", "快照镜像", "fail", "上次失败：%s" % str(si.get("err") or si.get("error"))[:120])
    elif st in ("verify_failed", "blocked"):
        add("C5", "快照镜像", "warn", "上次未成功完成（stage=%s）：%s" % (st, str(si.get("err") or "")[:100]))
    elif st == "done":
        age = age_hours(si.get("finished"))
        kind = "增量" if si.get("incremental") else "基线"
        lv = "ok" if (age is not None and age < 48) else "warn"
        add("C5", "快照镜像", lv, "最近%s完成于 %s（%s）" % (kind, si.get("finished"), ("%.1f 小时前" % age) if age is not None else "时间未知"))
    elif st in ("waiting_window", "packed"):
        add("C5", "快照镜像", "ok" if img_running else "warn",
            "等待上传窗口（%s）%s" % (st, "，进程运行中" if img_running else "，但打包进程当前未在运行"))
    else:
        add("C5", "快照镜像", "warn", "没有镜像记录" if not st else str(st))

    ch = read_json(os.path.join(ROOT, "state", "snap_chain.json"), {}) or {}
    root = ch.get("root") or {}
    incs = root.get("increments") or []
    if not root.get("base"):
        add("C5", "增量链", "warn", "尚未建立镜像基线")
    else:
        last_inc_ts = (incs[-1].get("ts") if incs and isinstance(incs[-1], dict) else None) or root.get("updated")
        iage = age_hours(last_inc_ts)
        if iage is None:
            add("C5", "增量链", "warn", "基线 %s，增量 %d 个，但最后增量时间未知" % (str(root["base"])[:36], len(incs)))
        elif iage > 36:
            add("C5", "增量链", "warn",
                "已 %.1f 小时没有成功的新增量（应每天 03:30 一次；若持续多天请检查增量是否被 OOM 中断），基线 %s" % (iage, str(root["base"])[:28]))
        else:
            add("C5", "增量链", "ok", "基线 %s，增量 %d 个（最近 %.1f 小时前）" % (str(root["base"])[:32], len(incs), iage))


# ---------- C6 系统配置备份 ----------
def c6():
    sy = read_json(os.path.join(ROOT, "state", "system_backup.json"), {}) or {}
    age = age_hours(sy.get("ts") or sy.get("ts_epoch"))
    if age is None:
        add("C6", "系统配置备份", "warn", "没有记录")
        return
    stale_days = sy.get("sysrestore_age_days")
    is_stale = bool(sy.get("stale")) or (isinstance(stale_days, (int, float)) and stale_days > 30)
    if sy.get("ok") is False:
        last_err = sy.get("last_error") or "部分产物上传/校验未通过"
        add("C6", "系统配置备份", "warn", "%.1f 小时前运行，未全部通过：%s" % (age, str(last_err)[:100]))
    elif is_stale:
        add("C6", "系统配置备份", "warn",
            "备份任务正常（%.1f 小时前），但飞牛系统配置备份（_sysbackup/sys）已 %s 天未更新（飞牛每天 00:00 自动导出，请检查系统备份服务）" % (
                age, ("%.1f" % stale_days) if isinstance(stale_days, (int, float)) else "未知"))
    elif age > 48:
        add("C6", "系统配置备份", "warn", "%.1f 小时未更新" % age)
    else:
        add("C6", "系统配置备份", "ok", "%.1f 小时前，全部通过" % age)


# ---------- C7 核对 ----------
def c7():
    d = read_json(os.path.join(ROOT, "state", "compare.json"), {}) or {}
    age = age_hours(d.get("ts") or d.get("ts_epoch"))
    sources = d.get("sources") or []
    if age is None:
        add("C7", "文件核对", "warn", "还没有核对记录")
        return
    if d.get("skipped") or d.get("blocked"):
        add("C7", "文件核对", "warn", "上次核对因 115 风控中止（无一致性结论，不能视为正常）")
        return
    if d.get("done") is False:
        add("C7", "文件核对", "warn", "上次核对未跑完（%.1f 小时前中止），结果仅供参考" % age)
        return
    if age > 30:
        add("C7", "文件核对", "warn", "%.1f 小时未核对" % age)
        return
    err_srcs = [s for s in sources if s.get("error") or (s.get("ok") is False and not s.get("failed"))]
    miss = sum(int((s.get("counts") or {}).get("missing") or 0) for s in sources)
    diff = sum(int((s.get("counts") or {}).get("differ") or 0) for s in sources)
    if err_srcs:
        add("C7", "文件核对", "fail", "%d 个源目录读取失败（如 %s：%s）" % (len(err_srcs), err_srcs[0].get("src", "?"), str(err_srcs[0].get("error"))[:60]))
    elif miss or diff:
        add("C7", "文件核对", "warn", "%.1f 小时前核对：云端待上传 %d 个、大小不一致 %d 个" % (age, miss, diff))
    elif not sources:
        add("C7", "文件核对", "warn", "核对记录里没有源目录结果")
    else:
        add("C7", "文件核对", "ok", "%.1f 小时前，%d 个目录全部一致" % (age, len(sources)))


# ---------- C8 快照策略 ----------
def c8():
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % SNAP_DB, uri=True)
        row = list(con.execute("select frequency, status from storage_snapshot_plans where storage_path='/vol1' limit 1"))
        keep = list(con.execute("select value from storage_snapshot_remain_strategies where storage_path='/vol1' and status='active' and type='count' limit 1"))
        if not keep:
            keep = list(con.execute("select value from storage_snapshot_remain_strategies where storage_path='/vol1' limit 1"))
        cnt = list(con.execute("select count(*) from storage_snapshots where storage_path='/vol1'"))
        con.close()
        f = row[0][0] if row else "?"
        st = row[0][1] if row else "?"
        k = int(keep[0][0]) if keep else 0
        c = int(cnt[0][0]) if cnt else 0
        lv = "ok" if (f == "daily" and k >= 3 and st == "active") else "warn"
        add("C8", "飞牛快照", lv, "%s / 保留 %d / 状态 %s / 现有 %d" % (f, k, st, c))
    except Exception as e:
        add("C8", "飞牛快照", "warn", "读不到策略：%s" % str(e)[:80])


# ---------- C9 残留（绝不 unlink flock 锁文件！）----------
def c9():
    busy = os.path.join(ROOT, "state", "upload_busy")
    fixed = []
    if os.path.exists(busy):
        try:
            busy_age = time.time() - os.path.getmtime(busy)
        except OSError:
            busy_age = 0
        pid = 0
        try:
            with open(busy, encoding="utf-8") as bf:
                pid = int(bf.read().strip() or 0)
        except Exception:
            pid = 0
        holder_ok = bool(pid) and (
            pid_matches_script(pid, "snapshot_image.py") or pid_matches_script(pid, "sync_direct.py"))
        # 刚创建不到 3 分钟的标记可能是 open/write 尚未写完 PID 的活跃任务，绝不误删
        if not holder_ok and busy_age > 180:
            try:
                os.remove(busy)
                fixed.append("清掉残留 upload_busy（原 pid=%s）" % pid)
            except OSError:
                pass

    # .sync.lock 只做非阻塞 flock 探测（只读打开已有文件），绝不删除！
    lock = os.path.join(ROOT, "state", ".sync.lock")
    sync_running = bool(proc_alive("sync_direct.py"))
    lock_held = False
    if os.path.exists(lock):
        try:
            fd = os.open(lock, os.O_RDWR)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    lock_held = True
            finally:
                os.close(fd)
        except OSError:
            pass
    if lock_held and not sync_running:
        add("C9", "同步锁状态", "warn", ".sync.lock 正被某个进程持有，但未匹配到 sync_direct.py（可能有其它脚本持锁）")

    parts = []
    sd = os.path.join(ROOT, "state", "snapshots")
    busy_now = bool(proc_alive("snapshot_image.py"))
    if os.path.isdir(sd) and not busy_now:
        now = time.time()
        import re as _re
        for f in os.listdir(sd):
            if _re.search(r".(part|tmp)(.d+)?$", f):
                fp = os.path.join(sd, f)
                try:
                    if now - os.path.getmtime(fp) > 3600 and os.path.isfile(fp) and not os.path.islink(fp):
                        os.remove(fp)
                        parts.append(f)
                except OSError:
                    pass
    if parts:
        add("C9", "残留临时文件", "ok", "已清理 %d 个过期 .part/.tmp 文件" % len(parts), "清理过期临时分片")
        emit("C9 自愈", "清理过期临时分片 %d 个" % len(parts), "info", notify=False)
    elif fixed:
        add("C9", "残留标记", "ok", "已清理：" + "、".join(fixed), "、".join(fixed))
        emit("C9 自愈", "已自动清理：" + "、".join(fixed), "info", notify=False)
    else:
        add("C9", "残留标记", "ok", "无残留（.sync.lock 锁文件按设计保留）")


# ---------- C10 磁盘 ----------
def c10():
    try:
        st = os.statvfs(VOL1_ROOT)
        free_gb = st.f_bavail * st.f_frsize / 1024 ** 3
        free_pct = (st.f_bavail / st.f_blocks) if st.f_blocks else 1.0
        lv = "fail" if (free_gb < 20 or free_pct < 0.03) else ("warn" if (free_gb < 80 or free_pct < 0.08) else "ok")
        add("C10", "磁盘余量", lv, "%.0f GB 可用（%.1f%%）" % (free_gb, free_pct * 100.0))
    except Exception as e:
        add("C10", "磁盘余量", "warn", str(e)[:80])


# ---------- C11 日志 ----------
def c11():
    try:
        total, big, bigsz = 0, "", 0
        for f in os.listdir(LOGS):
            p = os.path.join(LOGS, f)
            if os.path.isfile(p):
                s = os.path.getsize(p)
                total += s
                if s > bigsz:
                    bigsz, big = s, f
        lv = "ok" if total < 300 * 1024 ** 2 else "warn"
        add("C11", "日志体积", lv, "共 %.0f MB，最大 %s（%.0f MB）" % (total / 1048576, big, bigsz / 1048576))
    except Exception as e:
        add("C11", "日志体积", "warn", str(e)[:60])


# ---------- C12 暂存 ----------
def c12():
    dirs = []
    try:
        for n in os.listdir(VOL1_ROOT):
            if n.startswith("@restore-") and os.path.isdir(os.path.join(VOL1_ROOT, n)):
                dirs.append(n)
    except Exception:
        pass
    if dirs:
        add("C12", "恢复暂存目录", "warn",
            "有 %d 个恢复暂存目录占着空间（%s），确认不需要后可手动删除以释放容量" % (len(dirs), ", ".join(sorted(dirs)[-2:])))
    else:
        add("C12", "恢复暂存目录", "ok", "无")


# ---------- C13 恢复演练 ----------
def c13():
    d = read_json(os.path.join(ROOT, "state", "drill.json"), {}) or {}
    age = age_hours(d.get("ts") or d.get("ts_epoch"))
    if age is None:
        add("C13", "恢复演练", "warn", "从未演练过，建议跑一次")
    elif d.get("ok") is not True:
        bad_items = [c.get("id") for c in (d.get("checks") or []) if not c.get("ok")]
        add("C13", "恢复演练", "warn", "上次恢复演练未通过（%s，未通过项：%s）" % (d.get("ts") or "时间未知", ", ".join(bad_items) or "未知"))
    elif age > 24 * 30:
        add("C13", "恢复演练", "warn", "已 %.0f 天未演练（建议每月一次）" % (age / 24))
    else:
        add("C13", "恢复演练", "ok", "%.0f 天前（通过）" % (age / 24))


# ---------- C14 云端回读（同时看镜像与系统配置包！）----------
def c14():
    vi = read_json(os.path.join(ROOT, "state", "verify_image.json"), {}) or {}
    vs = read_json(os.path.join(ROOT, "state", "verify_system.json"), {}) or {}
    ai = age_hours(vi.get("ts") or vi.get("ts_epoch"))
    asys = age_hours(vs.get("ts") or vs.get("ts_epoch"))
    if vi.get("ok") is False or vs.get("ok") is False:
        msgs = []
        if vi.get("ok") is False:
            msgs.append("镜像回读失败（%s）" % (vi.get("ts") or "时间未知"))
        if vs.get("ok") is False:
            errs = [str(r.get("err") or r.get("error") or "")[:50] for r in (vs.get("results") or []) if isinstance(r, dict) and not r.get("ok")]
            msgs.append("系统配置包回读失败（%s：%s）" % (vs.get("ts") or "时间未知", errs[0] if errs else str(vs.get("note") or "")[:50]))
        add("C14", "云端回读", "fail", "；".join(msgs))
        return
    ages = [x for x in (ai, asys) if x is not None]
    if len(ages) < 2:
        missing = []
        if ai is None:
            missing.append("镜像")
        if asys is None:
            missing.append("系统配置包")
        add("C14", "云端回读", "warn", "%s 还没有做过回读校验（每周日随系统备份自动跑）" % "/".join(missing))
        return
    mx = max(ages)
    if mx > 24 * 10:
        add("C14", "云端回读", "warn", "已 %.1f 天未完整回读（应每周一次）" % (mx / 24))
    else:
        add("C14", "云端回读", "ok", "镜像与系统配置包均在 %.1f 天内通过头尾回读" % (mx / 24))


def run_all():
    import fcntl
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(os.path.join(os.path.dirname(STATE), ".selfcheck.lock"), "a+") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            old = read_json(STATE, None)
            if isinstance(old, dict) and old.get("checks"):
                return old
            return {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": True, "fail": 0, "warn": 0,
                    "checks": [], "fixes": [], "skipped": "another selfcheck running"}
        return _run_all_locked()


def _run_all_locked():
    checks.clear()
    fixes.clear()
    t0 = time.time()
    prev_list = (read_json(STATE, {}) or {}).get("checks", [])
    prev = {(c.get("id"), c.get("name")): c.get("level") for c in prev_list if isinstance(c, dict)}
    for fn in (c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13, c14):
        try:
            fn()
        except Exception as e:
            add(fn.__name__.upper(), fn.__name__, "fail", "检查异常：%s" % str(e)[:120])
    bad = [c for c in checks if c["level"] == "fail"]
    warn = [c for c in checks if c["level"] == "warn"]
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ts_epoch": time.time(),
            "ok": not bad, "fail": len(bad), "warn": len(warn),
            "seconds": round(time.time() - t0, 1), "checks": checks, "fixes": fixes}
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    atomic_write_json(STATE, data, indent=1)
    try:
        with open(HIST, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": data["ts"], "ts_epoch": data["ts_epoch"], "ok": data["ok"],
                               "fail": data["fail"], "warn": data["warn"], "fixes": len(fixes)}, ensure_ascii=False) + "\n")
        if os.path.getsize(HIST) > 1024 * 1024:
            with open(HIST, "rb") as f:
                f.seek(max(0, os.path.getsize(HIST) - 512 * 1024))
                raw = f.read().decode("utf-8", "replace")
            lines = raw.splitlines()[1:]
            atomic_write_text(HIST, "\n".join(lines) + "\n")
    except Exception:
        pass
    # 只有「刚变坏」的项才推送（按 (id, name) 精确区分同一 C 组下的不同子项）
    for c in checks:
        pk = (c.get("id"), c.get("name"))
        if c["level"] in ("warn", "fail") and prev.get(pk) != c["level"]:
            emit(c.get("id") or "?",
                 "自检发现：%s — %s%s" % (c["name"], c["detail"], "" if c["level"] == "fail" else "（建议留意）"),
                 "err" if c["level"] == "fail" else "warn",
                 notify=True,
                 key="selfcheck|%s|%s" % (c.get("id"), c.get("name")), dedupe_min=360)
    emit("selfcheck", "自检完成：%d 项检查（fail %d、warn %d），自动修复 %d 项" % (
        len(checks), len(bad), len(warn), len(fixes)),
         "info", notify=False)
    return data


def main():
    data = run_all()
    print(json.dumps({"ok": data["ok"], "fail": data["fail"], "warn": data["warn"],
                      "fixes": fixes}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
