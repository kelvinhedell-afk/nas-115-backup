#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""恢复演练（只读快照 + 独立临时目录）：证明快照「读得出、对得上、拷得走、发得动」。

修复要点：
  - 绝不 rmtree('/tmp/drill')：改用 tempfile.mkdtemp 独立目录，finally 只清理自己建的目录；
  - R3 有界抽样（默认最多 300 个普通文件或 256MB，可用 DRILL_MAX_FILES/DRILL_MAX_MB 调），
    不再把几个 GB 的 @appconf 整目录拷到根分区 /tmp；cp 失败立即判失败；
  - R2 空表 all([]) 不再真空为 True；R4 不用 shell 管道（无 pipefail 假通过），stdout 落临时文件查 rc 与字节数。
"""
import datetime, hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
from nasutil import atomic_write_json

SNAP = os.environ.get("DRILL_SNAP_ROOT", "/vol1/@snapshot")
DB = os.environ.get("DRILL_DB", "/var/apps/trim.snapshots/var/db/snapshots.db")
OUT = os.path.join(ROOT, "state", "drill.json")
MAX_FILES = int(os.environ.get("DRILL_MAX_FILES", "300"))
MAX_BYTES = int(os.environ.get("DRILL_MAX_MB", "256")) * 1024 * 1024


def sha256_file(p, limit=None):
    h = hashlib.sha256()
    left = limit
    with open(p, "rb") as f:
        while True:
            b = f.read(1 << 20 if left is None else min(1 << 20, left))
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
                if left <= 0:
                    break
    return h.hexdigest()


def latest(group):
    try:
        d = os.path.join(SNAP, group)
        names = sorted(n for n in os.listdir(d)
                       if not n.startswith('.') and os.path.isdir(os.path.join(d, n)))
        return os.path.join(d, names[-1]) if names else None
    except Exception:
        return None


def main():
    checks = []
    t0 = time.time()
    root_snap = latest("root")
    user_snap = latest("1000")

    # R1 可读（有界扫描，最多统计到 20000 个文件或 30 秒）
    try:
        n = 0
        deadline = time.time() + 30
        if root_snap:
            for dp, _dn, fn in os.walk(root_snap):
                n += len(fn)
                if n >= 20000 or time.time() > deadline:
                    break
        ok = bool(root_snap) and n > 0
        checks.append({"id": "R1", "name": "快照可读", "ok": ok,
                       "detail": ("root 快照抽样可见文件数 %d" % n) if ok else "root 快照目录不存在或为空"})
    except Exception as e:
        checks.append({"id": "R1", "name": "快照可读", "ok": False, "detail": str(e)[:120]})

    # R2 元数据一致
    try:
        con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
        rows = list(con.execute("select name, status, failed_paths from storage_snapshots "
                                "where storage_path='/vol1' order by generated_at desc limit 2"))
        con.close()
        ok = bool(rows) and all(r[1] == "success" and not (r[2] or "").strip() for r in rows)
        checks.append({"id": "R2", "name": "元数据一致", "ok": ok,
                       "detail": ("; ".join("%s=%s failed=%s" % (str(r[0])[-16:], r[1], (r[2] or "-")[:20]) for r in rows)) if rows else "数据库无 /vol1 快照记录"})
    except Exception as e:
        checks.append({"id": "R2", "name": "元数据一致", "ok": False, "detail": str(e)[:120]})

    # R3 有界抽样拷贝 + 逐文件 sha256 比对（独立临时目录放 ROOT/state 同卷，绝不碰公共 /tmp/drill）
    own_tmp = None
    work_base = os.path.join(ROOT, "state")
    try:
        src = os.path.join(root_snap, "@appconf") if root_snap else None
        if not src or not os.path.isdir(src):
            raise RuntimeError("快照内没有 @appconf 目录")
        os.makedirs(work_base, exist_ok=True)
        # 空间预检：临时目录所在分区可用空间须 > MAX_BYTES + 256MB
        du = shutil.disk_usage(work_base)
        if du.free < MAX_BYTES + 256 * 1024 * 1024:
            raise RuntimeError("%s 可用空间不足（%.1f GB），取消拷贝演练" % (work_base, du.free / 1024 ** 3))
        own_tmp = tempfile.mkdtemp(prefix="nas2115-drill-", dir=work_base)
        dst_root = os.path.join(own_tmp, "appconf")
        picked, total_sz = [], 0
        for dp, _dn, fn in os.walk(src):
            for nm in sorted(fn):
                sp = os.path.join(dp, nm)
                try:
                    if os.path.islink(sp) or not os.path.isfile(sp):
                        continue
                    sz = os.path.getsize(sp)
                except OSError:
                    continue
                if len(picked) >= MAX_FILES or (total_sz + sz > MAX_BYTES and picked):
                    break
                picked.append((sp, os.path.relpath(sp, src), sz))
                total_sz += sz
            if len(picked) >= MAX_FILES or total_sz >= MAX_BYTES:
                break
        bad = 0
        copied = 0
        for sp, rel, _sz in picked:
            dp = os.path.join(dst_root, rel)
            os.makedirs(os.path.dirname(dp), exist_ok=True)
            t_cp = time.time()
            p = subprocess.run(["cp", "-a", "--", sp, dp], capture_output=True, text=True, timeout=120)
            if p.returncode != 0:
                bad += 1
                continue
            copied += 1
            if sha256_file(sp) != sha256_file(dp):
                bad += 1
        ok = bool(picked) and copied == len(picked) and bad == 0
        checks.append({"id": "R3", "name": "恢复演练（抽样拷贝并比对）", "ok": ok,
                       "detail": "抽样拷贝 %d/%d 个文件、%.1f MB，失败/哈希不一致 %d 个" % (
                           copied, len(picked), total_sz / 1048576.0, bad)})
    except Exception as e:
        checks.append({"id": "R3", "name": "恢复演练（抽样拷贝并比对）", "ok": False, "detail": str(e)[:120]})
    finally:
        if (own_tmp and os.path.isdir(own_tmp) and not os.path.islink(own_tmp)
                and os.path.dirname(os.path.abspath(own_tmp)) == os.path.abspath(work_base)
                and os.path.basename(own_tmp).startswith("nas2115-drill-")):
            shutil.rmtree(own_tmp, ignore_errors=True)

    # R4 可发送性：逐个尝试真实快照子卷候选（DB stored_path + 最新 root/1000 快照），直接 Popen 不用 shell 管道
    own_send = None
    used_snap = None
    tried = []
    try:
        cands = []
        try:
            con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
            for (sp,) in con.execute("select stored_path from storage_snapshots where storage_path='/vol1' "
                                     "and status='success' and stored_path is not null and stored_path != '' "
                                     "order by generated_at desc limit 5"):
                if sp:
                    cands.append(sp)
            con.close()
        except Exception:
            pass
        for c in (root_snap, user_snap):
            if c:
                cands.append(c)
        seen = set()
        cands = [c for c in cands if not (c in seen or seen.add(c))]
        if not cands:
            raise RuntimeError("找不到可用的快照目录（root/1000 与数据库 stored_path 均为空）")
        fd, own_send = tempfile.mkstemp(prefix="nas2115-send-", suffix=".stream", dir=work_base)
        t1 = time.time()
        rc, err, last_size = -1, "", 0
        for cand in cands:
            if not os.path.isdir(cand):
                tried.append("%s:不存在" % os.path.basename(cand.rstrip('/')))
                continue
            try:
                with os.fdopen(os.dup(fd), "wb") as out_f:
                    try:
                        p = subprocess.run(["btrfs", "send", "--no-data", cand],
                                           stdout=out_f, stderr=subprocess.PIPE, timeout=180)
                        rc = p.returncode
                        err = (p.stderr or b"").decode("utf-8", "replace")[:160]
                    except subprocess.TimeoutExpired:
                        rc, err = -9, "timeout 180s"
                last_size = os.path.getsize(own_send)
            except Exception as e:
                rc, err, last_size = -1, str(e)[:160], 0
            if rc == 0 and last_size > 0:
                used_snap = cand
                break
            tried.append("%s:rc=%d" % (os.path.basename(cand.rstrip('/'))[-24:], rc))
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, 0)
            except OSError:
                pass
        os.close(fd)
        size = os.path.getsize(own_send)
        ok = bool(used_snap) and rc == 0 and size > 0
        if ok:
            detail = "元数据流 %.1f MB，耗时 %.1fs（%s，rc=0）" % (
                size / 1048576.0, time.time() - t1, os.path.basename(used_snap.rstrip('/')))
        else:
            detail = "btrfs send 全部候选失败：%s（%s）" % ("; ".join(tried[:5]), err)
        checks.append({"id": "R4", "name": "btrfs send 可行性", "ok": ok, "detail": detail})
    except Exception as e:
        checks.append({"id": "R4", "name": "btrfs send 可行性", "ok": False, "detail": str(e)[:120]})
    finally:
        if own_send and os.path.isfile(own_send):
            try:
                os.remove(own_send)
            except OSError:
                pass

    ok = all(c["ok"] for c in checks)
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ts_epoch": time.time(),
            "ok": ok, "seconds": round(time.time() - t0, 1), "checks": checks,
            "snapshots": {"root": root_snap, "user": user_snap}}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    atomic_write_json(OUT, data, indent=1)
    try:
        import activity
        activity.emit("drill", "恢复演练：%s（%d/%d 项通过）" % (
            "全部通过" if ok else "有未通过项", sum(1 for c in checks if c["ok"]), len(checks)),
            "；".join("%s:%s" % (c["id"], c["detail"][:60]) for c in checks if not c["ok"]),
            "info" if ok else "warn", notify=not ok)
    except Exception:
        pass
    for c in checks:
        print("[%s] %s %s  %s" % ("PASS" if c["ok"] else "FAIL", c["id"], c["name"], c["detail"]))
    return 0 if ok else 8


if __name__ == "__main__":
    raise SystemExit(main())
