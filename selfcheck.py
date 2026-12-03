#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自检 + 自愈：定期检查每个子系统的健康度，能修的自动修，修不了标记出来。

检查项：
  C1  应用进程与端口
  C2  定时任务（主同步 / 增量 / 自检）是否按期望配置，可自愈
  C3  115 登录态与风控冷却
  C4  主同步新鲜度（超过 30 小时未成功 → 告警）
  C5  镜像/增量新鲜度与链完整性
  C6  系统配置备份新鲜度
  C7  核对结果新鲜度
  C8  快照策略漂移（频率/保留/最近成功）
  C9  残留锁与占位标记（upload_busy / .sync.lock / *.part）
  C10 磁盘余量与临时文件占用
  C11 日志体积
  C12 恢复暂存目录数量与占用
"""
import json, os, re, subprocess, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
STATE = os.path.join(ROOT, "state", "selfcheck.json")
HIST = os.path.join(ROOT, "state", "selfcheck_hist.jsonl")
LOGS = os.path.join(ROOT, "logs")
CRON = "/etc/cron.d/nas2-115"
INC_CRON = "/etc/cron.d/nas2-115-inc"
SELF_CRON = "/etc/cron.d/nas2-115-self"
VENV = os.path.join(ROOT, ".venv/bin/python")

checks, fixes = [], []


def add(cid, name, level, detail, fix=None):
    checks.append({"id": cid, "name": name, "level": level, "detail": str(detail)[:300]})
    if fix:
        fixes.append({"id": cid, "action": str(fix)[:200]})


def emit(act, msg, lv="info", notify=True, key=None, dedupe_min=None):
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


def age_hours(ts):
    if not ts:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return (time.time() - datetime.datetime.strptime(ts, fmt).timestamp()) / 3600
        except Exception:
            pass
    return None


def proc_alive(needle):
    """按 argv 里的脚本文件名精确匹配，返回 pid（0=没在跑）。

    不能用「命令行包含 needle」判断：grep/vim/编辑器命令行里出现同名就会误判。
    """
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/" + d + "/cmdline", "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except Exception:
            continue
        if argv and any(os.path.basename(a) == needle for a in argv[1:]):
            return int(d)
    return 0


def port_open(port=8899):
    import socket
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=3)
        s.close()
        return True
    except Exception:
        return False


# ---------- C1 应用 ----------
def c1():
    pid = proc_alive("app.py")
    ok = port_open(8899)
    if pid and ok:
        add("C1", "应用进程", "ok", "pid %d，端口 8899 正常" % pid)
    elif pid and not ok:
        add("C1", "应用进程", "warn", "进程在但端口不通", "尝试重启应用")
        try:
            subprocess.Popen([VENV, os.path.join(ROOT, "app.py")], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            emit("C1", "已尝试重启 WebUI", "warn")
        except Exception as e:
            add("C1", "应用进程", "fail", "重启失败：%s" % str(e)[:80])
    else:
        add("C1", "应用进程", "fail", "没有运行", "尝试拉起")
        try:
            subprocess.Popen([VENV, os.path.join(ROOT, "app.py")], cwd=ROOT,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            emit("C1", "应用未运行，已拉起", "warn")
        except Exception as e:
            add("C1", "应用进程", "fail", "拉起失败：%s" % str(e)[:80])


# ---------- C2 定时 ----------
def c2():
    want_sync = None
    d = read_json(os.path.join(ROOT, "state", "cron_desired.json"), {})
    if d.get("enabled"):
        mi, h = int(d.get("minute", 0)), int(d.get("hour", 1))
        want_sync = "%d %d * * * root %s %s" % (mi, h, VENV, os.path.join(ROOT, "sync_direct.py"))
    cur = ""
    try:
        cur = open(CRON, encoding="utf-8").read().strip()
    except Exception:
        pass
    if not want_sync:
        add("C2", "主同步定时", "warn", "未启用")
    elif cur != want_sync:
        add("C2", "主同步定时", "warn", "与期望不一致", "按记录重写")
        try:
            open(CRON, "w", encoding="utf-8").write(want_sync + "\n")
            os.chmod(CRON, 0o644)
            emit("C2", "定时已按记录纠正", "warn")
        except Exception as e:
            add("C2", "主同步定时", "fail", "纠正失败：%s" % str(e)[:80])
    else:
        add("C2", "主同步定时", "ok", cur.split(" root ")[0])

    for path, label, want in (
        (INC_CRON, "增量定时", "30 3 * * * root %s %s --vol root --incremental" % (VENV, os.path.join(ROOT, "snapshot_image.py"))),
        (SELF_CRON, "自检定时", "*/15 * * * * root %s %s" % (VENV, os.path.join(ROOT, "selfcheck.py"))),
    ):
        try:
            have = open(path, encoding="utf-8").read().strip()
        except Exception:
            have = ""
        if want.split(" root ", 1)[1][:20] in have:
            add("C2", label, "ok", have.split(" root ")[0])
        else:
            try:
                open(path, "w", encoding="utf-8").write(want + "\n")
                os.chmod(path, 0o644)
                add("C2", label, "ok", "%s（已自动补齐）" % want.split(" root ")[0])
                emit("C2", "%s 缺失，已自动重建" % label, "warn")
            except Exception as e:
                add("C2", label, "fail", "重建失败：%s" % str(e)[:80])


# ---------- C3 115 ----------
def c3():
    ck = read_json(os.path.join(ROOT, "state", "115_cookies.json"), None)
    if not ck:
        add("C3", "115 登录", "fail", "没有 Cookie")
    else:
        add("C3", "115 登录", "ok", "Cookie 已保存")
    try:
        raw = open(os.path.join(ROOT, "state", "blocked_until"), encoding="utf-8").read().strip()
        left = int(float(raw) - time.time())
    except Exception:
        left = 0
    if left > 0:
        add("C3", "风控冷却", "warn", "剩余 %d 分钟" % (left // 60))
        if left < -60:
            try:
                os.remove(os.path.join(ROOT, "state", "blocked_until"))
            except Exception:
                pass
    else:
        add("C3", "风控冷却", "ok", "无冷却")
        if os.path.exists(os.path.join(ROOT, "state", "blocked_until")):
            try:
                os.remove(os.path.join(ROOT, "state", "blocked_until"))
                emit("C3", "清理过期的风控冷却文件", "warn")
            except Exception:
                pass


# ---------- C4 同步 ----------
def c4():
    p = read_json(os.path.join(ROOT, "state", "progress115.json"), {})
    running = bool(proc_alive("sync_direct.py"))
    rs = read_json(os.path.join(ROOT, "state", "run_status.json"), {})
    age = age_hours(rs.get("ts"))
    if running:
        add("C4", "主同步", "ok", "运行中 %.1f%%" % (p.get("pct") or 0))
    elif age is None:
        add("C4", "主同步", "warn", "还没有运行记录")
    elif age > 30:
        add("C4", "主同步", "warn", "%.1f 小时没有成功轮次" % age)
    else:
        add("C4", "主同步", "ok", "上次 %.1f 小时前（%s）" % (age, rs.get("reason")))


# ---------- C5 镜像/增量 ----------
def c5():
    si = read_json(os.path.join(ROOT, "state", "snapshot_image.json"), {})
    st = si.get("stage")
    if st == "error":
        add("C5", "快照镜像", "fail", "上次失败：%s" % str(si.get("err"))[:100])
    elif st == "done":
        age = age_hours(si.get("finished"))
        lv = "ok" if (age is None or age < 24 * 8) else "warn"
        add("C5", "快照镜像", lv, "完成于 %s（%.0f 小时前）" % (si.get("finished"), age or 0))
    elif st:
        add("C5", "快照镜像", "warn", st)
    else:
        add("C5", "快照镜像", "warn", "没有记录")
    ch = read_json(os.path.join(ROOT, "state", "snap_chain.json"), {})
    root = ch.get("root") or {}
    incs = root.get("increments") or []
    if root.get("base"):
        add("C5", "增量链", "ok", "基线 %s，增量 %d 个" % (root["base"][:40], len(incs)))
    else:
        add("C5", "增量链", "warn", "未登记基线")


# ---------- C6 系统配置备份 ----------
def c6():
    sy = read_json(os.path.join(ROOT, "state", "system_backup.json"), {})
    age = age_hours(sy.get("ts"))
    if age is None:
        add("C6", "系统配置备份", "warn", "没有记录")
    elif age > 48:
        add("C6", "系统配置备份", "warn", "%.1f 小时未更新" % age)
    else:
        add("C6", "系统配置备份", "ok" if sy.get("ok") else "warn",
            "%.1f 小时前，%s" % (age, "全部通过" if sy.get("ok") else "有未通过项"))


# ---------- C7 核对 ----------
def c7():
    d = read_json(os.path.join(ROOT, "state", "compare.json"), {})
    age = age_hours(d.get("ts"))
    if age is None:
        add("C7", "文件核对", "warn", "没有记录")
    elif d.get("skipped") or (d.get("blocked") and not (d.get("sources") or [])):
        add("C7", "文件核对", "warn", "上次因风控跳过")
    elif age > 30:
        add("C7", "文件核对", "warn", "%.1f 小时未核对" % age)
    else:
        bad = len([s for s in (d.get("sources") or []) if s.get("error")])
        add("C7", "文件核对", "ok" if not bad else "warn",
            "%.1f 小时前，%d 个目录读取失败" % (age, bad))


# ---------- C8 快照策略 ----------
def c8():
    try:
        import sqlite3
        con = sqlite3.connect("file:/var/apps/trim.snapshots/var/db/snapshots.db?mode=ro", uri=True)
        row = list(con.execute("select frequency, status from storage_snapshot_plans where storage_path='/vol1' limit 1"))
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


# ---------- C9 残留 ----------
def c9():
    busy = os.path.join(ROOT, "state", "upload_busy")
    fixed = []
    if os.path.exists(busy):
        try:
            pid = int(open(busy, encoding="utf-8").read().strip() or 0)
        except Exception:
            pid = 0
        if not pid or not os.path.exists("/proc/%d" % pid):
            try:
                os.remove(busy)
                fixed.append("清掉残留 upload_busy")
            except Exception:
                pass
    lock = os.path.join(ROOT, "state", ".sync.lock")
    if os.path.exists(lock) and not proc_alive("sync_direct.py"):
        try:
            os.remove(lock)
            fixed.append("清掉残留 .sync.lock")
        except Exception:
            pass
    parts = []
    sd = os.path.join(ROOT, "state", "snapshots")
    busy_now = proc_alive("snapshot_image.py")
    if os.path.isdir(sd) and not busy_now:
        for f in os.listdir(sd):
            if f.endswith(".list") or f.endswith(".part"):
                try:
                    os.remove(os.path.join(sd, f))
                    parts.append(f)
                except Exception:
                    pass
    if parts:
        add("C9", "残留临时文件", "ok", "已清理 %d 个（%s）" % (len(parts), ", ".join(parts[:3])))
        emit("C9", "已清理临时文件 %d 个" % len(parts), "warn")
    if fixed:
        add("C9", "残留标记", "warn", "已清理：%s" % "、".join(fixed))
        emit("C9", "已自动清理：" + "、".join(fixed), "warn")
    elif not parts:
        add("C9", "残留标记", "ok", "无残留")


# ---------- C10 磁盘 ----------
def c10():
    try:
        st = os.statvfs("/vol1")
        free_gb = st.f_bavail * st.f_frsize / 1024 ** 3
        lv = "ok" if free_gb > 300 else ("warn" if free_gb > 100 else "fail")
        add("C10", "磁盘余量", lv, "%.0f GB 可用" % free_gb)
    except Exception as e:
        add("C10", "磁盘余量", "warn", str(e)[:80])


# ---------- C11 日志 ----------
def c11():
    try:
        total = 0
        big = ""
        bigsz = 0
        for f in os.listdir(LOGS):
            p = os.path.join(LOGS, f)
            if os.path.isfile(p):
                s = os.path.getsize(p)
                total += s
                if s > bigsz:
                    bigsz, big = s, f
        lv = "ok" if total < 300 * 1024 ** 2 else "warn"
        add("C11", "日志体积", lv, "共 %.0f MB，最大 %s（%.0f MB）" % (
            total / 1048576, big, bigsz / 1048576))
    except Exception as e:
        add("C11", "日志体积", "warn", str(e)[:60])


# ---------- C12 暂存 ----------
def c12():
    dirs = []
    try:
        for n in os.listdir("/vol1"):
            if n.startswith("@restore-"):
                dirs.append(n)
    except Exception:
        pass
    if dirs:
        add("C12", "恢复暂存目录", "ok", "%d 个（%s）" % (len(dirs), ", ".join(sorted(dirs)[-2:])))
    else:
        add("C12", "恢复暂存目录", "ok", "无")


# ---------- C13 恢复演练提醒 ----------
def c13():
    d = read_json(os.path.join(ROOT, "state", "drill.json"), {})
    age = age_hours(d.get("ts"))
    if age is None:
        add("C13", "恢复演练", "warn", "从未演练过，建议跑一次")
    elif age > 24 * 30:
        add("C13", "恢复演练", "warn", "已 %.0f 天未演练（建议每月一次）" % (age / 24))
    else:
        add("C13", "恢复演练", "ok", "%.0f 天前（%s）" % (age / 24, "通过" if d.get("ok") else "未通过"))


# ---------- C14 云端回读 ----------
def c14():
    d = read_json(os.path.join(ROOT, "state", "verify_image.json"), {})
    age = age_hours(d.get("ts"))
    if age is None:
        add("C14", "云端回读", "warn", "还没做过回读校验（每周日自动）")
    elif age > 24 * 10:
        add("C14", "云端回读", "warn", "已 %.0f 天未回读" % age)
    else:
        add("C14", "云端回读", "ok" if d.get("ok") else "fail",
            "%.0f 天前，%s" % (age / 24, "头尾一致" if d.get("ok") else "不一致"))


def main():
    t0 = time.time()
    # 上一轮各检查项的等级：只有「刚变坏」的那一项才推送，避免同一个提醒每 15 分钟刷手机
    try:
        prev = {c.get("id"): c.get("level") for c in (read_json(STATE, {}) or {}).get("checks", [])}
    except Exception:
        prev = {}
    for fn in (c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13, c14):
        try:
            fn()
        except Exception as e:
            add(fn.__name__.upper(), fn.__name__, "fail", "检查异常：%s" % str(e)[:120])
    bad = [c for c in checks if c["level"] == "fail"]
    warn = [c for c in checks if c["level"] == "warn"]
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ok": not bad, "fail": len(bad), "warn": len(warn),
            "seconds": round(time.time() - t0, 1),
            "checks": checks, "fixes": fixes}
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)
    try:
        with open(HIST, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": data["ts"], "ok": data["ok"], "fail": data["fail"],
                                "warn": data["warn"], "fixes": len(fixes)}, ensure_ascii=False) + "\n")
        if os.path.getsize(HIST) > 1024 * 1024:
            lines = open(HIST, encoding="utf-8").readlines()[-2000:]
            open(HIST, "w", encoding="utf-8").writelines(lines)
    except Exception:
        pass
    # 新出现的异常/提醒单独推送（同项 6 小时内只推一次）；总览只进活动流不打扰
    for c in checks:
        if c["level"] in ("warn", "fail") and prev.get(c.get("id")) != c["level"]:
            emit(c.get("id") or "?",
                 "自检发现：%s — %s%s" % (c["name"], c["detail"],
                                          "" if c["level"] == "fail" else "（建议留意）"),
                 "err" if c["level"] == "fail" else "warn",
                 key="selfcheck|" + str(c.get("id")), dedupe_min=360)
    emit("selfcheck", "自检完成：%d 项，异常 %d、提醒 %d、自愈 %d" % (
        len(checks), len(bad), len(warn), len(fixes)),
         "warn" if (bad or warn) else "info", notify=False)
    print(json.dumps({"ok": data["ok"], "fail": data["fail"], "warn": data["warn"],
                      "fixes": fixes}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
