#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恢复演练（只读为主）：证明快照「读得出、对得上、拷得走、发得动」。

检查项：
  R1 快照可读：目录可遍历，文件数 > 0
  R2 元数据一致：DB 记录 status=success、failed_paths 为空
  R3 恢复演练：从快照 cp 出 @appconf 到临时目录，逐文件 sha256 比对一致
  R4 可发送性：btrfs send --no-data 能产出命令流（评估方案 C 的首份流规模/耗时）
"""
import hashlib, json, os, shutil, subprocess, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
SNAP = "/vol1/@snapshot"
DB = "/var/apps/trim.snapshots/var/db/snapshots.db"
OUT = os.path.join(ROOT, "state", "drill.json")
WORK = "/tmp/drill"


def run(cmd, timeout=300, shell=False):
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, shell=shell)
        return {"rc": p.returncode, "out": p.stdout, "err": p.stderr[:300], "secs": round(time.time() - t0, 1)}
    except subprocess.TimeoutExpired:
        return {"rc": -9, "out": "", "err": "timeout %ss" % timeout, "secs": timeout}


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def latest(group):
    try:
        snaps = sorted(os.listdir(os.path.join(SNAP, group)))
        return os.path.join(SNAP, group, snaps[-1]) if snaps else None
    except Exception:
        return None


def main():
    checks = []
    t0 = time.time()
    root_snap = latest("root")
    user_snap = latest("1000")

    # R1 可读
    try:
        n = int(subprocess.run(["find", root_snap, "-xdev", "-type", "f"],
                               capture_output=True, text=True, timeout=600).stdout.count("\n"))
        ok = n > 100
        checks.append({"id": "R1", "name": "快照可读", "ok": ok,
                       "detail": "root 快照文件数 %d" % n})
    except Exception as e:
        checks.append({"id": "R1", "name": "快照可读", "ok": False, "detail": str(e)[:120]})

    # R2 元数据
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        rows = list(con.execute("select name, status, failed_paths, success_root_dir_num, success_user_dir_num "
                                "from storage_snapshots where storage_path='/vol1' order by generated_at desc limit 2"))
        ok = all(r[1] == "success" and not (r[2] or "").strip() for r in rows)
        checks.append({"id": "R2", "name": "元数据一致", "ok": ok,
                       "detail": "; ".join("%s=%s failed=%s" % (r[0][-16:], r[1], (r[2] or "-")[:20]) for r in rows)})
        con.close()
    except Exception as e:
        checks.append({"id": "R2", "name": "元数据一致", "ok": False, "detail": str(e)[:120]})

    # R3 恢复演练：拷贝 @appconf 并逐文件比对
    try:
        src = os.path.join(root_snap, "@appconf")
        dst = os.path.join(WORK, datetime.datetime.now().strftime("%Y%m%d-%H%M%S"), "appconf")
        shutil.rmtree(WORK, ignore_errors=True)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        cp = run(["cp", "-a", src, dst], 600)
        files, bad, total = 0, 0, 0
        for dirpath, _dirs, names in os.walk(src):
            for nm in names:
                sp = os.path.join(dirpath, nm)
                dp = os.path.join(dst, os.path.relpath(sp, src))
                if not os.path.isfile(sp):
                    continue
                files += 1
                total += os.path.getsize(sp)
                if not os.path.exists(dp) or sha256_file(sp) != sha256_file(dp):
                    bad += 1
        checks.append({"id": "R3", "name": "恢复演练（拷贝并比对）", "ok": (cp["rc"] == 0 and bad == 0 and files > 0),
                       "detail": "拷贝 %d 个文件、%.1f MB，哈希不一致 %d 个，用时 %.1fs" % (
                           files, total / 1048576.0, bad, cp["secs"])})
    except Exception as e:
        checks.append({"id": "R3", "name": "恢复演练（拷贝并比对）", "ok": False, "detail": str(e)[:120]})

    # R4 可发送性：--no-data 只走元数据
    try:
        cmd = "btrfs send --no-data '%s' 2>/dev/null | wc -c" % user_snap
        r = run(["/bin/bash", "-c", cmd], 300)
        size = int((r["out"] or "0").strip() or 0)
        ok = r["rc"] == 0 and size > 1024
        checks.append({"id": "R4", "name": "btrfs send 可行性", "ok": ok,
                       "detail": "元数据流 %.1f MB，耗时 %.1fs（不含数据块）" % (size / 1048576.0, r["secs"])})
    except Exception as e:
        checks.append({"id": "R4", "name": "btrfs send 可行性", "ok": False, "detail": str(e)[:120]})

    ok = all(c["ok"] for c in checks)
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": ok,
            "seconds": round(time.time() - t0, 1), "checks": checks,
            "snapshots": {"root": root_snap, "user": user_snap}}
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    for c in checks:
        print("[%s] %s %s  %s" % ("PASS" if c["ok"] else "FAIL", c["id"], c["name"], c["detail"]))
    shutil.rmtree(WORK, ignore_errors=True)
    return 0 if ok else 8


if __name__ == "__main__":
    raise SystemExit(main())
