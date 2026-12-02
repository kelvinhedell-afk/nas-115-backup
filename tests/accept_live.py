#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备份是否真的成功——只读验收脚本。

不做任何写操作、不打 115 接口，只查本机证据（cron / 日志 / state / 端口 / 应用中心）。
输出人类可读表格 + JSON，退出码 0=通过（可能有 WARN），1=有 FAIL。

用法： ./.venv/bin/python tests/accept_live.py [--json]
判定原则：没有证据 = FAIL，不拿"没有报错"当成功。
"""
import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(ROOT, "state")
LOGS = os.path.join(ROOT, "logs")
CRON = "/etc/cron.d/nas2-115"
APP_DIR = "/var/apps/nas2-115"
PORT = 8899

results = []


def add(level, name, detail, evidence=""):
    results.append({"level": level, "check": name, "detail": detail, "evidence": evidence})


def read_json(p):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def pids_of(pat):
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % d, "rb") as f:
                if pat.encode() in f.read():
                    out.append(int(d))
        except Exception:
            continue
    return out


# ---------- 1. 定时任务 ----------
def check_cron():
    try:
        with open(CRON, encoding="utf-8") as f:
            line = [l for l in f.read().splitlines() if l.strip() and not l.startswith("#")][0]
    except Exception as e:
        add("FAIL", "定时任务存在", "读不到 %s：%s" % (CRON, e))
        return None
    m = re.match(r"^(\S+)\s+(\S+)\s+\*\s+\*\s+\*\s+(\S+)\s+(.*)$", line)
    if not m:
        add("FAIL", "定时任务格式", "无法解析", line)
        return None
    minute, hour, user, cmd = m.groups()
    hourly = hour == "*"
    cadence = "每小时第 %s 分" % minute if hourly else "每天 %s:%s" % (hour, minute.zfill(2))
    add("PASS", "定时任务存在", cadence, line)
    if not hourly:
        add("FAIL", "定时节奏与承诺一致", "声称每小时增量，实际是「%s」" % cadence, line)
    if "||" not in cmd and "alert" not in cmd and "notify" not in cmd:
        add("WARN", "失败可被发现", "cron 直接执行同步，退出码/失败没有任何外送通道", cmd)
    return {"cadence": cadence, "hourly": hourly, "cmd": cmd}


# ---------- 2. 最近几轮的结果 ----------
def parse_runs():
    runs = []
    files = sorted([x for x in os.listdir(LOGS) if re.match(r"^sync-\d{8}\.log$", x)])[-3:]
    for name in files:
        path = os.path.join(LOGS, name)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        cur = None
        for ln in lines:
            m = re.match(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] (.*)$", ln)
            if not m:
                continue
            ts, msg = m.groups()
            if msg.startswith("总计划"):
                cur = {"file": name, "start": ts, "dirs": 0, "files": 0,
                       "dir_fail": 0, "file_err": 0, "blocked": 0}
                mm = re.search(r"(\d+) 个文件", msg)
                if mm:
                    cur["files"] = int(mm.group(1))
                runs.append(cur)
            elif cur is not None:
                if "目录失败" in msg:
                    cur["dir_fail"] += 1
                elif msg.startswith("异常") or msg.startswith("失败 "):
                    cur["file_err"] += 1
                elif "风控" in msg:
                    cur["blocked"] += 1
                elif msg.startswith("本轮结束"):
                    cur["end"] = ts
                    mm = re.search(r"跳过已存在 (\d+)，失败 (\d+)", msg)
                    if mm:
                        cur["skipped"] = int(mm.group(1))
                        cur["reported_err"] = int(mm.group(2))
                    cur["raw"] = msg
    return runs


def check_runs():
    runs = parse_runs()
    if not runs:
        add("FAIL", "同步运行记录", "logs/ 里找不到任何一轮 sync-*.log")
        return
    r = runs[-1]
    add("PASS", "最近一轮", "%s 开始，%s" % (r["start"], r.get("end", "未结束")),
        r.get("raw", ""))
    if "end" not in r:
        add("FAIL", "最近一轮有结束标记", "日志没有「本轮结束」——上一轮可能被杀或还在跑",
            r["file"])
    counted = r["dir_fail"] + r["file_err"]
    reported = r.get("reported_err")
    if reported is not None and reported != counted:
        add("FAIL", "失败计数自洽", "日志里可数出 %d 条失败，汇总行报 %s" % (counted, reported),
            r.get("raw", ""))
    elif counted:
        add("FAIL", "最近一轮无失败", "有 %d 条失败（目录失败 %d / 文件失败 %d）"
            % (counted, r["dir_fail"], r["file_err"]), r["file"])
    else:
        add("PASS", "最近一轮无失败", "日志里没有失败行", r["file"])


# ---------- 3. 核对证据 ----------
def check_compare():
    p = os.path.join(STATE, "compare.json")
    d = read_json(p)
    if not d:
        add("FAIL", "核对证据存在", "没有 state/compare.json（从未核对成功）")
        return
    try:
        ts = datetime.datetime.strptime(d.get("ts", ""), "%Y-%m-%d %H:%M:%S")
        age_h = (datetime.datetime.now() - ts).total_seconds() / 3600
    except Exception:
        age_h = 9999
    if d.get("blocked"):
        add("FAIL", "核对结果可用", "最近一次核对因风控没跑：%s" % d.get("msg", ""),
            "%s（%.0f 小时前）" % (d.get("ts"), age_h))
        return
    srcs = d.get("sources") or []
    if not srcs:
        add("FAIL", "核对结果可用", "sources 为空，等于什么都没核", d.get("ts", ""))
        return
    missing = sum((s.get("counts") or {}).get("missing", 0) for s in srcs)
    differ = sum((s.get("counts") or {}).get("differ", 0) for s in srcs)
    errs = [s for s in srcs if s.get("error")]
    if age_h > 2:
        add("FAIL", "核对新鲜度", "最近一次核对是 %.1f 小时前（>2h）" % age_h, d.get("ts"))
    if errs:
        add("FAIL", "核对覆盖完整", "%d/%d 个源目录读取失败" % (len(errs), len(srcs)),
            errs[0].get("error", "")[:80])
    if missing or differ:
        add("FAIL", "备份完整性", "待上传 %d 个 / 大小不一致 %d 个" % (missing, differ), d.get("ts", ""))
    else:
        add("PASS", "备份完整性", "核对无缺件、无大小不一致（%d 个源目录）" % len(srcs), d.get("ts", ""))


# ---------- 4. 冷却状态 ----------
def check_cooldown():
    try:
        until = float(open(os.path.join(STATE, "blocked_until"), encoding="utf-8").read().strip() or 0)
    except Exception:
        add("PASS", "风控冷却", "没有冷却文件（未在冷却中）")
        return
    left = int(until - time.time())
    if left > 0:
        add("WARN", "风控冷却", "冷却中，剩 %d 分钟（到 %s）" % (
            left // 60, time.strftime("%H:%M", time.localtime(until))))
    else:
        add("WARN", "风控冷却", "冷却文件过期未清（%s），说明上轮是被风控打断的" %
            time.strftime("%H:%M", time.localtime(until)))


# ---------- 5. 进程 / 应用中心 / 端口 ----------
def check_process():
    try:
        with open(os.path.join(APP_DIR, "var", "app.pid"), encoding="utf-8") as f:
            app_pid = int(f.read().strip() or 0)
    except Exception:
        app_pid = 0
    alive = False
    if app_pid:
        try:
            os.kill(app_pid, 0)
            alive = True
        except PermissionError:
            alive = True          # 进程是 root 的，非 root 只能得到 EPERM，仍说明它活着
        except Exception:
            alive = False
        try:
            with open("/proc/%d/cmdline" % app_pid, "rb") as f:
                alive = alive and b"app.py" in f.read()
        except Exception:
            alive = False
    try:
        s = socket.create_connection(("127.0.0.1", PORT), timeout=3)
        s.close()
        port_ok = True
    except Exception:
        port_ok = False
    if port_ok and alive:
        add("PASS", "WebUI 可达", "8899 在监听，应用中心 pid=%d 存活" % app_pid)
    elif port_ok:
        add("WARN", "WebUI 可达", "8899 在监听，但应用中心记录的 pid=%d 不存活（可能是野进程）" % app_pid)
    else:
        add("FAIL", "WebUI 可达", "8899 连不上（app 未运行）")
    try:
        st = subprocess.run(["systemctl", "is-active", "nas2-115-web"],
                            capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        st = "unknown"
    if st == "active":
        add("WARN", "启停归属唯一", "systemd 的 nas2-115-web 也在跑，和 8899 抢端口", st)
    else:
        add("PASS", "启停归属唯一", "只由应用中心管理（systemd=%s）" % st, st)


# ---------- 6. 状态自洽 ----------
def check_state():
    p = read_json(os.path.join(STATE, "progress115.json")) or {}
    procs = pids_of("sync_direct.py")
    running_flag = bool(p.get("running"))
    if running_flag and not procs:
        add("FAIL", "进度文件可信", "progress115.json 写着 running=true，但没有同步进程（脏状态）")
    elif procs and not running_flag:
        add("WARN", "进度文件可信", "有同步进程在跑，但进度文件说没跑（%s）" % procs)
    elif procs:
        add("PASS", "进度文件可信", "同步进行中，PID %s" % procs)
    else:
        add("PASS", "进度文件可信", "当前无同步进程，状态一致")
    blocked = pids_of("blocked")  # 占位，避免未使用告警
    return p, procs


# ---------- 7. Cookie ----------
def check_cookie():
    d = read_json(os.path.join(STATE, "cookie_status.json")) or {}
    if not d:
        add("WARN", "Cookie 健康", "没有 cookie_status.json（后台 5 分钟自检没生效）")
        return
    age = (time.time() - float(d.get("ts") or 0)) / 60
    if not d.get("ok"):
        add("FAIL", "Cookie 健康", "上次自检失败：%s" % str(d.get("msg"))[:80])
    elif age > 15:
        add("WARN", "Cookie 健康", "自检结果已 %.0f 分钟未更新" % age, d.get("msg", "")[:60])
    else:
        add("PASS", "Cookie 健康", "可用（%.0f 分钟前自检）" % age)


# ---------- 8. 日志与磁盘 ----------
def check_logs():
    total = 0
    files = []
    for n in os.listdir(LOGS):
        p = os.path.join(LOGS, n)
        if os.path.isfile(p):
            total += os.path.getsize(p)
            files.append((os.path.getsize(p), n))
    files.sort(reverse=True)
    mb = total / 1048576
    add("WARN" if mb > 50 else "PASS", "日志体量", "logs/ 共 %.1f MB，最大 %s（%.1f MB）；无轮转策略" % (
        mb, files[0][1] if files else "-", files[0][0] / 1048576 if files else 0))
    du = shutil.disk_usage(ROOT)
    pct = du.free * 100.0 / du.total
    add("WARN" if pct < 10 else "PASS", "磁盘余量", "项目所在卷剩余 %.1f%%" % pct)


def main():
    as_json = "--json" in sys.argv
    check_cron()
    check_runs()
    check_compare()
    check_cooldown()
    check_process()
    check_state()
    check_cookie()
    check_logs()

    fails = [r for r in results if r["level"] == "FAIL"]
    warns = [r for r in results if r["level"] == "WARN"]
    if as_json:
        print(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                          "verdict": "FAIL" if fails else ("WARN" if warns else "PASS"),
                          "results": results}, ensure_ascii=False, indent=1))
    else:
        print("\n=== 备份验收（只读，%s）===" % time.strftime("%Y-%m-%d %H:%M:%S"))
        for r in results:
            print("[%-4s] %-14s %s" % (r["level"], r["check"], r["detail"]))
            if r["evidence"]:
                print("          证据：%s" % str(r["evidence"])[:160])
        print("\n结论：%s（FAIL %d / WARN %d / PASS %d）" % (
            "FAIL" if fails else ("WARN" if warns else "PASS"),
            len(fails), len(warns), len(results) - len(fails) - len(warns)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())