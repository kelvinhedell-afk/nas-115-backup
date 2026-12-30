#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""镜像自动续传：仅续传「非 root 全量因让路 03:30 root 增量而 window_over」的任务。

由 selfcheck C5 每 15 分钟调用；用户主动停止（user_stopped）或增量任务绝不自动启动。
"""
import argparse, datetime, fcntl, json, os, subprocess, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from nasutil import atomic_write_json, procs_by_script, parse_env_text
from governor import Governor

STATE_DIR = os.path.join(ROOT, "state")
STATE = os.path.join(STATE_DIR, "snapshot_image.json")
PENDING = os.path.join(STATE_DIR, "image_resume_pending.json")
RESUME_STATE = os.path.join(STATE_DIR, "image_resume.json")
LOCK = os.path.join(STATE_DIR, ".image_resume.lock")
LOG = os.path.join(ROOT, "logs", "image-resume.log")


def _fmt_ts(ts=None):
    return datetime.datetime.fromtimestamp(time.time() if ts is None else float(ts)).strftime("%Y-%m-%d %H:%M:%S")


def _log(msg):
    line = "[%s] %s" % (_fmt_ts(), msg)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def _read_json(p, dflt=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return dflt


def _read_cfg():
    try:
        with open(os.path.join(ROOT, "config.env"), encoding="utf-8") as f:
            return parse_env_text(f.read())
    except Exception:
        return {}


def _parse_ts(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v) if float(v) > 0 else None
    s = str(v).strip()
    try:
        f = float(s)
        if f > 1000000000:
            return f
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(s[:19], fmt).timestamp()
        except Exception:
            pass
    return None


def _candidate():
    """取待续传记录：优先独立的 pending 文件（root 增量会覆盖共享 state），
    但若同一卷同一归档的当前 state 已是终态，则 pending 已过时并顺手清理。"""
    state = _read_json(STATE, {}) or {}
    pending = _read_json(PENDING, None)
    if not (isinstance(pending, dict) and pending.get("stage") == "window_over"
            and not pending.get("incremental") and not pending.get("user_stopped")):
        return state, False
    pvol = str(pending.get("vol") or "")
    parch = pending.get("archive") or pending.get("file")
    svol = str(state.get("vol") or "")
    sarch = state.get("archive") or state.get("file")
    if (pvol and svol == pvol and sarch == parch
            and state.get("stage") in ("done", "verify_failed", "error", "blocked")):
        try:
            os.remove(PENDING)
        except Exception:
            pass
        return state, False
    return pending, True


def pending_info():
    """返回仍有效的 pending 记录；无则 None。供 selfcheck C5 展示。"""
    si, from_pending = _candidate()
    return si if from_pending else None


def check_resume(si, now=None, cfg=None, ignore_time=False):
    """返回 (是否可续传, 原因)。纯判定，不启动进程。"""
    now = time.time() if now is None else float(now)
    if not isinstance(si, dict):
        return False, "no_state"
    if si.get("stage") != "window_over":
        return False, "stage=%s" % str(si.get("stage"))
    if si.get("incremental"):
        return False, "incremental"
    if si.get("user_stopped"):
        return False, "user_stopped"
    if not (si.get("yielded_for_root") or si.get("resume_after")):
        return False, "no_resume_marker"
    ra = _parse_ts(si.get("resume_after") or si.get("resume_after_epoch"))
    if ra and not ignore_time and now < ra:
        return False, "waiting_until=%s" % _fmt_ts(ra)
    if cfg is None:
        cfg = _read_cfg()
    try:
        gov = Governor(cfg or {}, os.path.join(STATE_DIR, "governor.json"))
        if not ignore_time and not gov.in_window(now):
            return False, "outside_window"
        if not ignore_time and gov.budget_left() <= 0:
            return False, "quota"
    except Exception as e:
        return False, "governor_error=%s" % str(e)[:80]
    return True, ""


def maybe_resume(force=False):
    """满足条件则拉起一次 snapshot_image.py（全量、非手动，继续等待窗口）。"""
    os.makedirs(STATE_DIR, exist_ok=True)
    try:
        lf = open(LOCK, "w")
    except Exception as e:
        return {"ok": False, "resumed": False, "why": "lock_open_error=%s" % e}
    try:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"ok": False, "resumed": False, "why": "locked"}
        ps = procs_by_script("snapshot_image.py")
        if ps:
            return {"ok": False, "resumed": False, "why": "running", "pids": [int(x[0]) for x in ps]}
        si, from_pending = _candidate()
        ok, why = check_resume(si, ignore_time=bool(force))
        if not ok:
            return {"ok": False, "resumed": False, "why": why, "vol": si.get("vol"),
                    "pending": from_pending}
        work = os.environ.get("SNAP_WORK") or os.path.join(STATE_DIR, "snapshots")
        for key in ("archive", "file", "manifest"):
            nm = si.get(key)
            if nm:
                p = os.path.join(work, os.path.basename(str(nm)))
                if not os.path.isfile(p):
                    return {"ok": False, "resumed": False, "why": "missing_file=%s" % os.path.basename(str(nm)),
                            "vol": si.get("vol"), "pending": from_pending}
        vol = str(si.get("vol") or "root")
        if not vol or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-" for c in vol):
            return {"ok": False, "resumed": False, "why": "bad_vol"}
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        out = open(LOG, "a", encoding="utf-8")
        try:
            p = subprocess.Popen([sys.executable, os.path.join(ROOT, "snapshot_image.py"), "--vol", vol],
                                 cwd=ROOT, stdout=out, stderr=out, start_new_session=True, close_fds=True)
        finally:
            out.close()
        rec = {"ts": _fmt_ts(), "ts_epoch": time.time(), "ok": True, "resumed": True,
               "pid": int(p.pid), "vol": vol, "archive": si.get("archive") or si.get("file"),
               "resume_after": si.get("resume_after"), "forced": bool(force),
               "pending": bool(from_pending)}
        try:
            atomic_write_json(RESUME_STATE, rec)
        except Exception:
            pass
        _log("已自动续传全量镜像：vol=%s pid=%d（原定 resume_after=%s）" % (vol, p.pid, si.get("resume_after")))
        return {"ok": True, "resumed": True, "pid": int(p.pid), "vol": vol, "why": "started",
                "pending": bool(from_pending)}
    finally:
        try:
            lf.close()
        except Exception:
            pass


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只判断是否满足续传条件，不启动")
    ap.add_argument("--force", action="store_true", help="忽略 resume_after/窗口时间（仍不续传用户停止或增量）")
    a = ap.parse_args(argv)
    if a.check:
        si, from_pending = _candidate()
        ok, why = check_resume(si, ignore_time=bool(a.force))
        ps = procs_by_script("snapshot_image.py")
        print(json.dumps({"ok": bool(ok), "why": why, "running": [int(x[0]) for x in ps],
                          "stage": si.get("stage"), "incremental": si.get("incremental"),
                          "yielded_for_root": si.get("yielded_for_root"),
                          "user_stopped": si.get("user_stopped"),
                          "resume_after": si.get("resume_after"),
                          "pending": from_pending}, ensure_ascii=False))
        return 0 if ok else 1
    r = maybe_resume(force=bool(a.force))
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r.get("resumed") else 1


if __name__ == "__main__":
    sys.exit(main())
