#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快照全量镜像（方案 C'）：tar(排除 fnOS 私有 trim_acl) → zstd → 115，上传后自动校验。

用法：
  python snapshot_image.py --vol root            # 打包+上传（窗口外会等到窗口内再传）
  python snapshot_image.py --vol root --pack-only
"""
import argparse, hashlib, json, os, subprocess, sys, time, datetime

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT_DIR)
import doh
doh.install()
from p115client import P115Client
from sync_direct import Api, Blocked, cfg, target_parts, CK, log
from governor import Governor

def _act(action, msg="", lv="info"):
    try:
        import activity
        activity.emit("image", action, msg, lv)
    except Exception:
        pass


STATE = os.path.join(ROOT_DIR, "state", "snapshot_image.json")
WORK = os.path.join(ROOT_DIR, "state", "snapshots")
SNAP = "/vol1/@snapshot"
SUB = "系统快照"
# 打包时排除：备份程序自己的产物（否则会把自己的归档再打进去，越滚越大）、
# 恢复暂存目录、fnOS 自带的系统备份区（与 @appconf 重复）、纯缓存
EXCLUDES = [
    "./@appshare/fn-deepseek-harness/自动备份网盘/state",
    "./@appshare/fn-deepseek-harness/自动备份网盘/logs",
    "./@restore-*",
    "./_sysbackup",
    "./thumb",
    "./mediasrv.transcode",
    "./.cache",
    "./tmp",
]


def save(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def sha256_file(p, limit=None):
    h = hashlib.sha256()
    n = 0
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
            n += len(b)
            if limit and n >= limit:
                break
    return h.hexdigest()


def pack(vol):
    snaps = sorted(os.listdir(os.path.join(SNAP, vol)))
    src = os.path.join(SNAP, vol, snaps[-1])
    os.makedirs(WORK, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    out = os.path.join(WORK, "snap-%s-%s.tar.zst" % (vol, ts))
    exc = " ".join("--exclude='%s'" % e for e in EXCLUDES)
    cmd = ("tar -C '%s' --xattrs --xattrs-exclude='system.trim_acl' --numeric-owner %s -cf - . "
           "| zstd -3 -T0 -q -o '%s'" % (src, exc, out))
    log("[镜像] 开始打包 %s → %s" % (src, out))
    t0 = time.time()
    p = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True, timeout=6 * 3600)
    if p.returncode != 0:
        raise RuntimeError("打包失败: " + (p.stderr or "")[-300:])
    size = os.path.getsize(out)
    log("[镜像] 打包完成 %.1f GB，用时 %.1f 分钟" % (size / 1024 ** 3, (time.time() - t0) / 60))
    _act("镜像打包完成", "%.1f GB" % (size / 1024 ** 3))
    import manifest
    man = out.replace(".tar.zst", ".manifest.jsonl.zst")
    n = manifest.build(man, [(src, "")])
    log("[镜像] 清单 %d 条 → %s（%.1f MB）" % (n, os.path.basename(man), os.path.getsize(man) / 1048576))
    return src, out, size, snaps[-1], man


def upload(path, name, vol, cfgd):
    api = Api(json.load(open(CK, encoding="utf-8")))
    client = P115Client(cookies=json.load(open(CK, encoding="utf-8")))
    base = target_parts(cfgd["TARGET_ROOT"]) + [SUB, vol]
    pid = 0
    for seg in base:
        found = None
        for it in api.items(pid):
            if it["n"] == seg and it.get("cid"):
                found = int(it["cid"]); break
        pid = found if found else api.mkdir(pid, seg)
    # 必须分片；partsize=0 会走单请求，大文件必被服务端中断（实测 64MB 分片最快）
    kw = {"partsize": 64 * 1024 * 1024}
    if hasattr(path, "read"):
        kw.update({"filename": name, "filesize": os.fstat(path.f.fileno()).st_size})
    r = client.upload_file(path, pid=pid, filename=name, **kw)
    return api, pid, (r or {}).get("state", False)


def run_incremental(vol, c, gov, pack_only=False):
    """相对上一次上传的状态，只打包变化文件 + 删除清单"""
    import manifest
    import snapshot_incr as inc
    snaps = sorted(os.listdir(os.path.join(SNAP, vol)))
    src = os.path.join(SNAP, vol, snaps[-1])
    chain = inc.load_chain()
    cur_chain = chain.get(vol) or {}
    prev = inc.prev_manifest(vol)
    if not prev:
        log("[增量] 没有上一轮清单，先做一次全量基线")
        return 3

    os.makedirs(WORK, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    man = os.path.join(WORK, "snap-%s-%s.manifest.jsonl.zst" % (vol, ts))
    t0 = time.time()
    n = manifest.build(man, [(src, "")])
    log("[增量] 当前清单 %d 条（%.1f 分钟）" % (n, (time.time() - t0) / 60))

    t1 = time.time()
    cur = inc.read_manifest(man)
    old = inc.read_manifest(prev)
    changed, deleted = inc.diff(old, cur)
    log("[增量] 变化 %d 个、删除 %d 个（比对 %.1f 分钟）" % (
        len(changed), len(deleted), (time.time() - t1) / 60))
    if not changed and not deleted:
        log("[增量] 与上次完全一致，无需上传")
        st = {"vol": vol, "stage": "done", "incremental": True, "changed": 0, "deleted": 0,
              "finished": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        save(st)
        return 0

    out = os.path.join(WORK, "snap-%s-%s.inc.tar.zst" % (vol, ts))
    size, secs = inc.pack_incremental(src, changed, out)
    log("[增量] 打包完成 %.1f MB（%d 个文件，%.1f 秒）" % (size / 1048576, len(changed), secs))

    meta = {"vol": vol, "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "base": cur_chain.get("base"), "snapshot": snaps[-1],
            "changed": len(changed), "deleted": len(deleted),
            "deleted_paths": deleted[:20000], "archive": os.path.basename(out)}
    meta_path = out.replace(".tar.zst", ".delta.json.zst")
    with open(meta_path + ".raw", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    subprocess.run(["/bin/bash", "-c", "zstd -3 -q -f '%s.raw' -o '%s'" % (meta_path, meta_path)], check=True)
    os.remove(meta_path + ".raw")

    if pack_only:
        log("[增量] 仅打包模式：%s（%.1f MB）" % (os.path.basename(out), size / 1048576))
        save({"vol": vol, "stage": "packed", "incremental": True, "archive": os.path.basename(out),
              "size": size, "changed": len(changed), "deleted": len(deleted)})
        return 0

    # 等窗口再传（与全量同一套节流）
    if not gov.in_window():
        start_hm = os.environ.get("IMG_START", "03:00")
        log("[增量] 不在上传窗口，等待 %s" % start_hm)
        t_end = time.time() + 25 * 3600
        while time.time() < t_end:
            if gov.in_window() and datetime.datetime.now().strftime("%H:%M") >= start_hm:
                break
            time.sleep(60)

    st = {"vol": vol, "stage": "uploading", "incremental": True, "archive": os.path.basename(out),
          "size": size, "changed": len(changed), "deleted": len(deleted),
          "upload_started": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    save(st)
    busy = os.path.join(ROOT_DIR, "state", "upload_busy")
    try:
        with open(busy, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    try:
        ok_a = upload(out, os.path.basename(out), vol, c)[2]
        ok_m = upload(man, os.path.basename(man), vol, c)[2]
        ok_d = upload(meta_path, os.path.basename(meta_path), vol, c)[2]
    finally:
        try:
            os.remove(busy)
        except Exception:
            pass

    ok = ok_a and ok_m and ok_d
    rec = {"name": os.path.basename(out), "manifest": os.path.basename(man),
           "delta": os.path.basename(meta_path),
           "ts": meta["ts"], "changed": len(changed), "deleted": len(deleted), "size": size}
    cur_chain.setdefault("increments", []).append(rec)
    cur_chain["last_manifest"] = os.path.basename(man)
    cur_chain["updated"] = meta["ts"]
    chain[vol] = cur_chain
    inc.save_chain(chain)
    inc.save_manifest_copy(vol, man)
    st.update({"stage": "done" if ok else "error", "verified": ok,
               "finished": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    save(st)
    log("[增量] 上传%s：%s（%.1f MB，%d 改 %d 删）" % (
        "完成" if ok else "失败", os.path.basename(out), size / 1048576, len(changed), len(deleted)))
    return 0 if ok else 5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--vol", default="root")
    ap.add_argument("--pack-only", action="store_true")
    ap.add_argument("--manifest-only", action="store_true", help="只补生成并上传清单")
    ap.add_argument("--upload-only", action="store_true", help="复用上次打包结果，只上传")
    ap.add_argument("--incremental", action="store_true", help="只打包并上传与上次的差异")
    a = ap.parse_args()
    c = cfg()
    gov = Governor(c, os.path.join(ROOT_DIR, "state", "governor.json"))
    if a.incremental:
        return run_incremental(a.vol, c, gov, pack_only=a.pack_only)

    if a.manifest_only:
        snaps = sorted(os.listdir(os.path.join(SNAP, a.vol)))
        src = os.path.join(SNAP, a.vol, snaps[-1])
        os.makedirs(WORK, exist_ok=True)
        man = os.path.join(WORK, "snap-%s-%s.manifest.jsonl.zst" % (a.vol, datetime.datetime.now().strftime("%Y%m%d-%H%M")))
        log("[清单] 为 %s 生成清单…" % src)
        import manifest
        n = manifest.build(man, [(src, "")])
        log("[清单] %d 条，%.1f MB" % (n, os.path.getsize(man) / 1048576))
        try:
            api, pid, ok = upload(man, os.path.basename(man), a.vol, c)
            log("[清单] 上传%s" % ("成功" if ok else "失败"))
        except Blocked as e:
            log("[清单] 115 风控，未能上传：%s" % str(e)[:80])
            return 2
        cur = {"vol": a.vol, "stage": "manifest_done", "manifest": man, "entries": n,
               "manifest_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        save(cur)
        return 0 if ok else 5

    prev = {}
    st = {"vol": a.vol, "stage": "packing", "started": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if a.upload_only:
        st = json.load(open(STATE, encoding="utf-8"))
        prev = st
    save(st)
    if a.upload_only:
        prev = json.load(open(STATE, encoding="utf-8"))
        out = prev.get("file")
        size = prev.get("size") or (os.path.getsize(out) if out and os.path.exists(out) else 0)
        snapname = prev.get("snapshot") or ""
        src = prev.get("source") or ""
        man = prev.get("manifest")
        if not out or not os.path.exists(out) or not size:
            log("[镜像] 上次打包结果不存在，无法续传")
            return 4
        log("[镜像] 复用上次打包：%s（%.1f GB）" % (os.path.basename(out), size / 1024 ** 3))
    else:
        src, out, size, snapname, man = pack(a.vol)
    sha = prev.get("sha256") if a.upload_only else None
    if not sha:
        log("[镜像] 计算 sha256（%.1f GB，约几分钟）…" % (size / 1024 ** 3))
        sha = sha256_file(out)
        log("[镜像] sha256=%s" % sha[:16])
    st.update({"stage": "packed", "source": src, "snapshot": snapname, "file": out, "size": size, "manifest": man,
               "sha256": sha, "packed_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    save(st)
    if a.pack_only:
        log("[镜像] 仅打包模式结束"); return 0

    # 等上传窗口
    if not gov.in_window():
        now = datetime.datetime.now()
        h, m = [int(x) for x in (gov.window or "01:00-06:00").split("-")[0].split(":")]
        nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if nxt <= now:
            nxt = nxt + datetime.timedelta(days=1)
        wait = (nxt - now).total_seconds()
        log("[镜像] 当前不在上传窗口，等待 %.1f 小时后开始上传" % (wait / 3600))
        st.update({"stage": "waiting_window", "upload_at": nxt.strftime("%Y-%m-%d %H:%M")})
        save(st)
        start_hm = os.environ.get("IMG_START", "03:00")   # 避开 01:10 的主同步，避免两条上行叠加
        t_end = time.time() + 25 * 3600
        last_log = 0.0
        while time.time() < t_end:
            if gov.in_window() and datetime.datetime.now().strftime("%H:%M") >= start_hm:
                log("[镜像] 已到上传窗口（%s），开始上传" % datetime.datetime.now().strftime("%H:%M"))
                break
            now = time.time()
            if now - last_log > 600:
                last_log = now
                st.update({"stage": "waiting_window", "waiting_for": start_hm,
                           "now_in_window": gov.in_window()})
                save(st)
                log("[镜像] 等待中：窗口内=%s，计划 %s 开始" % (gov.in_window(), start_hm))
            time.sleep(60)
        if not gov.in_window():
            log("[镜像] 等待超时，未进入上传窗口")
            st.update({"stage": "wait_timeout"}); save(st); return 4

    if not gov.wait_online(900, log):
        st.update({"stage": "offline"}); save(st); return 3
    # 时间窗看门狗：窗口结束后最多再给 15 分钟
    import threading
    we = gov.window_end()
    while we and we < time.time():      # 若已过今日窗口末，顺延到下一个
        we += 86400
    if we:
        deadline = we + 15 * 60
        def _watch():
            while time.time() < deadline:
                time.sleep(20)
            log("[镜像] 已超出上传时间窗（%s），中止本次上传，明天续传" % (gov.window or ""))
            cur = json.load(open(STATE, encoding="utf-8"))
            cur.update({"stage": "window_over", "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            save(cur)
            os._exit(9)
        threading.Thread(target=_watch, daemon=True).start()

    st.update({"stage": "uploading", "upload_started": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    save(st)
    busy = os.path.join(ROOT_DIR, "state", "upload_busy")
    try:
        with open(busy, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    name = os.path.basename(out)
    ok = False
    total = size or 1
    last = [0.0]

    class _Counted:
        """按 read 字节数计进度；upload_file 支持 SupportsRead"""
        def __init__(self, path):
            self.f = open(path, "rb")
            self.n = 0

        def read(self, size=-1):
            b = self.f.read(size)
            self.n += len(b)
            now = time.time()
            if now - last[0] >= 2:
                last[0] = now
                try:
                    cur = json.load(open(STATE, encoding="utf-8"))
                    cur.update({"uploaded": min(self.n, total),
                                "pct": round(self.n * 100.0 / total, 2), "uploading": True})
                    save(cur)
                except Exception:
                    pass
            return b

        def seek(self, *a):
            return self.f.seek(*a)

        def tell(self):
            return self.f.tell()

        def close(self):
            try:
                self.f.close()
            except Exception:
                pass

    src_fh = None
    try:
        src_fh = _Counted(out)
        api, pid, ok = upload(src_fh, name, a.vol, c)
        mname = os.path.basename(st.get("manifest") or "")
        if mname and os.path.exists(st.get("manifest")):
            upload(st["manifest"], mname, a.vol, c)
    except Blocked as e:
        st.update({"stage": "blocked", "err": str(e)[:120]}); save(st); return 2
    v = None
    for it in api.items(pid):
        if it["n"] == name:
            v = it; break
    verified = bool(ok and v and int(v.get("s") or -1) == size)
    if v and v.get("sha"):
        local_sha1 = subprocess.run(["sha1sum", out], capture_output=True, text=True).stdout.split()[0].upper()
        verified = verified and local_sha1 == v["sha"].upper()
    if verified:
        try:
            import snapshot_incr as _inc
            ch = _inc.load_chain()
            c0 = ch.get(a.vol) or {}
            c0.update({"base": name, "base_manifest": os.path.basename(st.get("manifest") or ""),
                       "increments": c0.get("increments") or [],
                       "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            ch[a.vol] = c0
            _inc.save_chain(ch)
            if st.get("manifest") and os.path.exists(st["manifest"]):
                _inc.save_manifest_copy(a.vol, st["manifest"])
            log("[镜像] 已登记为 %s 卷的增量基线" % a.vol)
        except Exception as e:
            log("[镜像] 登记基线失败：%s" % str(e)[:120])

    st.update({"stage": "done" if verified else "verify_failed", "upload_ok": ok,
               "remote_size": int(v.get("s")) if v else None, "verified": verified,
               "finished": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    save(st)
    try:
        os.remove(busy)
    except Exception:
        pass
    log("[镜像] 上传%s：%s（%.1f GB）" % ("并校验通过" if verified else "完成但校验未通过", name, size / 1024 ** 3))
    _act("镜像上传" + ("完成并校验通过" if verified else "完成但校验未通过"),
         "%s %.1f GB" % (name, size / 1024 ** 3), "info" if verified else "warn")

    # 让路结束：若仍在上传窗口内，把主同步接着跑完
    if os.environ.get("RESUME_SYNC", "1") == "1" and gov.in_window():
        running = False
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open("/proc/" + d + "/cmdline", "rb") as f:
                    argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
            except Exception:
                continue
            if argv and "python" in os.path.basename(argv[0]) and \
                    any(os.path.basename(x) == "sync_direct.py" for x in argv[1:]):
                running = True
                break
        if not running:
            try:
                out = open(os.path.join(ROOT_DIR, "logs", "runner.out"), "ab")
                subprocess.Popen([sys.executable, os.path.join(ROOT_DIR, "sync_direct.py")],
                                 stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                 start_new_session=True, cwd=ROOT_DIR)
                log("[镜像] 上传窗口内，已自动续跑主同步")
            except Exception as e:
                log("[镜像] 续跑主同步失败：%s" % str(e)[:100])
    return 0 if verified else 5


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as e:
        import traceback; traceback.print_exc()
        try:
            cur = json.load(open(STATE, encoding="utf-8"))
        except Exception:
            cur = {}
        cur.update({"stage": "error", "err": str(e)[:200]})
        save(cur)
        raise SystemExit(1)
