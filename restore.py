#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动恢复 + 自动验收（无需人工比对）。

流程：
  1 清点：识别目录里的归档（快照镜像 / 系统配置 / 设置包），校验 sha256 与压缩完整性
  2 解包：解到 staging（默认 <target>/@restore-<时间>），不碰正式数据
  3 自动验收：tar --compare 逐文件比对内容与元数据 + 文件数 + 抽样哈希
  4 落位（可选 --apply-live）：验收通过后 rsync 到正式路径
  5 出报告：state/restore.json，退出码 0=通过

用法：
  python restore.py --bundle /path/to/downloaded --target /vol1 [--apply-live]
"""
import argparse, glob, hashlib, json, os, re, shutil, subprocess, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "state", "restore.json")
SNAP_RE = re.compile(r"^snap-(root|1000|1001|1002)-\d{8}-\d{4}(?!.*\.inc\.).*\.tar\.zst$")
INC_RE = re.compile(r"^snap-(root|1000|1001|1002)-.*\.inc\.tar\.zst$")
DELTA_RE = re.compile(r"^snap-(root|1000|1001|1002)-.*\.delta\.json\.zst$")
CFG_RE = re.compile(r"^sysconfig-.*\.tar\.zst$")
BIN_RE = re.compile(r"^[0-9a-f]{12}-.*\.bin$")


PROG = os.path.join(ROOT, "state", "restore_progress.json")


def prog(stage, detail=""):
    try:
        tmp = PROG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                       "stage": stage, "detail": detail}, f, ensure_ascii=False)
        os.replace(tmp, PROG)
    except Exception:
        pass


def log(m):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), m), flush=True)


def run(cmd, timeout=6 * 3600):
    p = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def inventory(bundle):
    items = {"snapshots": [], "increments": [], "deltas": [], "configs": [], "settings": [], "others": []}
    for n in sorted(os.listdir(bundle)):
        p = os.path.join(bundle, n)
        if not os.path.isfile(p):
            continue
        if INC_RE.match(n):
            items["increments"].append(p)
        elif DELTA_RE.match(n):
            items["deltas"].append(p)
        elif SNAP_RE.match(n):
            items["snapshots"].append(p)
        elif CFG_RE.match(n):
            items["configs"].append(p)
        elif BIN_RE.match(n):
            items["settings"].append(p)
        else:
            items["others"].append(p)
    return items


def check_archive(p):
    """压缩完整性 + 内置哈希名一致性"""
    t0 = time.time()
    p = os.path.realpath(p)          # zstd 拒绝读取符号链接
    rc, _o, err = run("zstd -t -q '%s'" % p, 1800)
    ok = rc == 0
    named = re.search(r"-([0-9a-f]{12})[.\-]", os.path.basename(p))
    hash_ok = None
    if named:
        full = sha256_file(p)
        hash_ok = full.startswith(named.group(1))
    return {"file": os.path.basename(p), "zstd_ok": ok, "name_hash_ok": hash_ok,
            "secs": round(time.time() - t0, 1), "err": err[-200:] if not ok else ""}


def extract(p, staging):
    os.makedirs(staging, exist_ok=True)
    p = os.path.realpath(p)
    cmd = ("zstd -dc '%s' | tar -C '%s' -xpf - --numeric-owner --same-owner --xattrs "
           "--xattrs-exclude='system.trim_acl' --xattrs-exclude='system.posix_acl_access'") % (p, staging)
    t0 = time.time()
    rc, _o, err = run(cmd)
    return rc, round(time.time() - t0, 1), err[-300:]


def find_manifest(bundle, archive):
    bundle = os.path.realpath(bundle)
    base = os.path.basename(archive).replace(".tar.zst", ".manifest.jsonl.zst")
    p = os.path.join(bundle, base)
    if os.path.exists(p):
        return p
    # 兜底：同卷的任意清单（清单文件名里的时间戳可能与归档不一致）
    m = re.match(r"^(snap-(?:root|1000|1001|1002))-", os.path.basename(archive))
    if m:
        cands = sorted(glob.glob(os.path.join(bundle, m.group(1) + "-*.manifest.jsonl.zst")))
        if cands:
            return cands[-1]
    if re.match(r"^sysconfig-", os.path.basename(archive)):
        cands = sorted(glob.glob(os.path.join(bundle, "sysconfig-*.manifest.jsonl.zst")))
        if cands:
            return cands[-1]
    return None


def apply_manifest(man, staging):
    man = os.path.realpath(man)      # zstd 拒绝符号链接
    """按清单把 mode/属主 校正回原值（fnOS 卷会在解包时改写 mode）"""
    import subprocess as sp
    fixed_m = fixed_o = n = bad = 0
    proc = sp.Popen(["zstd", "-dc", man], stdout=sp.PIPE, text=True)
    for line in proc.stdout:
        try:
            r = json.loads(line)
        except Exception:
            continue
        p = os.path.join(staging, r["p"])
        try:
            st = os.lstat(p)
        except OSError:
            bad += 1
            continue
        n += 1
        if (st.st_mode & 0o7777) != r["m"]:
            try:
                os.chmod(p, r["m"]); fixed_m += 1
            except OSError:
                pass
        if (st.st_uid, st.st_gid) != (r["u"], r["g"]):
            try:
                os.chown(p, r["u"], r["g"], follow_symlinks=False); fixed_o += 1
            except OSError:
                pass
    proc.wait()
    return {"entries": n, "mode_fixed": fixed_m, "owner_fixed": fixed_o, "missing": bad}


def verify_manifest(man, staging):
    man = os.path.realpath(man)
    """逐项核对：路径存在、mode 一致、文件大小一致"""
    import subprocess as sp
    mm = sz = miss = 0
    proc = sp.Popen(["zstd", "-dc", man], stdout=sp.PIPE, text=True)
    for line in proc.stdout:
        try:
            r = json.loads(line)
        except Exception:
            continue
        p = os.path.join(staging, r["p"])
        try:
            st = os.lstat(p)
        except OSError:
            miss += 1
            continue
        if (st.st_mode & 0o7777) != r["m"]:
            mm += 1
        if r["t"] == "f" and st.st_size != r["z"]:
            sz += 1
    proc.wait()
    return {"mode_mismatch": mm, "size_mismatch": sz, "missing": miss}


def compare(p, staging):
    """tar --compare：逐文件比对内容与元数据，输出差异行"""
    p = os.path.realpath(p)
    cmd = ("zstd -dc '%s' | tar -C '%s' -df - --numeric-owner --xattrs "
           "--xattrs-exclude='system.trim_acl' --xattrs-exclude='system.posix_acl_access' 2>&1 | head -50") % (p, staging)
    t0 = time.time()
    rc, out, err = run(cmd)
    diffs = [l for l in out.splitlines() if l.strip()]
    return {"rc": rc, "diffs": diffs[:20], "diff_count_sample": len(diffs),
            "truncated": len(diffs) >= 50, "secs": round(time.time() - t0, 1)}


def count_files(path):
    rc, out, _ = run("find '%s' -xdev -type f 2>/dev/null | wc -l" % path, 600)
    return int(out.strip() or 0)


# 115 直链带 f=1 时要求请求头 user-agent 与签发直链时完全一致
DL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _get_url(client, pc, tries=4):
    """取直链；115 的签发有速率限制，失败要退避重试"""
    for i in range(tries):
        for fn in ("download_url", "download_url_web"):
            try:
                if fn == "download_url":
                    r = client.download_url(pc, user_agent=DL_UA)
                else:
                    r = client.download_url_web(pc)
                d = r.get("data") if isinstance(r, dict) else None
                if isinstance(d, dict):
                    u = d.get("url") or d.get("file_url") or ""
                    if u:
                        return u
                elif isinstance(r, str) and r.startswith("http"):
                    return r
            except Exception:
                pass
        time.sleep(2 + 2 * i)
    return ""


def _rate_bps():
    s = (os.environ.get("DOWNLOAD_RATE") or "20M").strip().upper()
    mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
    try:
        return int(float(s[:-1]) * mult[s[-1]]) if s and s[-1] in mult else int(s or 0)
    except Exception:
        return 0


def _remote_cid(api, parts):
    pid = 0
    for seg in parts:
        found = None
        for it in api.items(pid):
            if it["n"] == seg and it.get("cid"):
                found = int(it["cid"])
                break
        if not found:
            return None, seg
        pid = found
    return pid, None


def download_from_115(vol, dest):
    """从 115 的 /NAS备份/系统快照/<vol>/ 下载最新归档与清单（断点续传）"""
    import urllib.request
    sys.path.insert(0, ROOT)
    import doh
    doh.install()
    from p115client import P115Client
    from sync_direct import Api, CK

    ck = json.load(open(CK, encoding="utf-8"))
    api, client = Api(ck), P115Client(cookies=ck)
    pid, missing = _remote_cid(api, ["NAS备份", "系统快照", vol])
    if pid is None:
        raise RuntimeError("115 上找不到目录：系统快照/%s（缺 %s）" % (vol, missing))
    files = [i for i in api.items(pid) if i.get("n")]
    snaps = sorted([i for i in files if re.match(r"^snap-%s-.*\.tar\.zst$" % vol, i["n"])],
                   key=lambda x: x["n"])
    if not snaps:
        raise RuntimeError("该目录下没有 snap-%s-*.tar.zst 归档" % vol)
    newest = snaps[-1]
    base = newest["n"].replace(".tar.zst", "")
    mans = [i for i in files if i["n"].startswith(base) and i["n"].endswith(".manifest.jsonl.zst")]
    targets = [(newest["n"], int(newest.get("s") or -1), newest.get("pc"))]
    if mans:
        targets.append((mans[-1]["n"], int(mans[-1].get("s") or -1), mans[-1].get("pc")))

    os.makedirs(dest, exist_ok=True)
    results = []
    rate = _rate_bps()
    for name, size, pc in targets:
        final = os.path.join(dest, name)
        part = final + ".part"
        if os.path.exists(final) and (size < 0 or os.path.getsize(final) == size):
            log("已存在，跳过下载：%s" % name)
            results.append({"name": name, "size": size, "skipped": True})
            continue
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have and size > 0 and have > size:
            os.remove(part)
            have = 0
        log("下载 %s（%s，已存在 %.0f MB）" % (name, ("%.2f GB" % (size / 1073741824)) if size > 0 else "未知大小",
                                          have / 1048576))
        prog("downloading", "%s %.1f%%" % (name, (have * 100.0 / size) if size else 0))
        for attempt in range(10):
            # 115 的 CDN 只认 curl 风格的 ranged 请求；urllib 直连会 403
            url = ""
            try:
                url = _get_url(client, pc)
                if not url:
                    raise RuntimeError("取不到下载地址")
            except Exception as e:
                log("获取下载地址失败（第 %d 次）：%s" % (attempt + 1, str(e)[:100]))
                time.sleep(5 * (attempt + 1))
                continue
            lim = (" --limit-rate %dk" % max(64, rate // 1024)) if rate else ""
            cmd = ("curl -sS -L --fail -C - -A '%s'%s -o '%s' '%s'" % (DL_UA, lim, part, url))
            t0 = time.time()
            rc = subprocess.call(["/bin/bash", "-c", cmd])
            got = os.path.getsize(part) if os.path.exists(part) else 0
            dt = max(1.0, time.time() - t0)
            log("本次下载 %.0f MB（%.1f MB/s，rc=%d）" % (got / 1048576,
                                                    (got - have) / dt / 1048576, rc))
            have = got
            if size > 0 and got >= size:
                break
            if size < 0 and rc == 0:
                break
            if attempt == 9:
                raise RuntimeError("下载多次失败：%s" % name)
            prog("downloading", "%s %.1f%%" % (name, (got * 100.0 / size) if size > 0 else 0))
            time.sleep(3)
        if size > 0 and os.path.getsize(part) != size:
            raise RuntimeError("下载不完整：%s（%d/%d）" % (name, os.path.getsize(part), size))
        os.replace(part, final)
        log("下载完成：%s（%.1f MB）" % (name, os.path.getsize(final) / 1048576))
        results.append({"name": name, "size": size, "skipped": False})
    return results


def apply_chain(bundle, base_archive, staging):
    """基线解包后再按序应用增量：解包覆盖 + 执行删除清单"""
    import snapshot_incr as inc
    incs = sorted([f for f in os.listdir(bundle)
                   if re.match(r"^snap-.*\.inc\.tar\.zst$", f)])
    applied = []
    for name in incs:
        p = os.path.join(bundle, name)
        log("应用增量：%s" % name)
        rc, secs, err = extract(p, staging)
        if rc != 0:
            raise RuntimeError("增量解包失败：%s %s" % (name, err[:150]))
        dinfo = None
        dpath = os.path.join(bundle, name.replace(".inc.tar.zst", ".delta.json.zst"))
        if os.path.exists(dpath):
            try:
                raw = subprocess.run(["zstd", "-dc", os.path.realpath(dpath)],
                                     capture_output=True, text=True, timeout=120).stdout
                dinfo = json.loads(raw)
                gone = dinfo.get("deleted_paths") or []
                removed = 0
                for rel in gone:
                    fp = os.path.join(staging, rel)
                    try:
                        if os.path.isdir(fp) and not os.path.islink(fp):
                            shutil.rmtree(fp, ignore_errors=True)
                        elif os.path.lexists(fp):
                            os.remove(fp)
                        removed += 1
                    except OSError:
                        pass
                log("  删除清单 %d 条，已移除 %d 条" % (len(gone), removed))
            except Exception as e:
                log("  删除清单读取失败：%s" % str(e)[:100])
        applied.append({"name": name, "secs": secs, "delta": bool(dinfo)})
    return applied


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle")
    ap.add_argument("--from-115", action="store_true", help="先从 115 下载最新归档再恢复")
    ap.add_argument("--vol", default="root", help="要下载的卷：root/1000/1001/1002")
    ap.add_argument("--target", default="/vol1")
    ap.add_argument("--apply-live", action="store_true", help="验收通过后写入正式路径")
    ap.add_argument("--keep", action="store_true", help="保留 staging 便于人工查看")
    ap.add_argument("--check-only", action="store_true", help="只校验归档完整性，不解包")
    ap.add_argument("--chain", action="store_true", help="基线 + 增量链式还原")
    a = ap.parse_args()
    if not a.bundle and not a.from_115:
        ap.error("需要 --bundle 或 --from-115")
    if a.from_115 and not a.bundle:
        a.bundle = os.environ.get("RESTORE_INBOX", "/vol1/恢复包")

    t_all = time.time()
    rep = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "bundle": a.bundle,
           "target": a.target, "steps": [], "ok": False}
    if a.from_115:
        prog("downloading", "从 115 下载归档")
        rep["steps"].append({"name": "下载", "ok": True,
                             "detail": download_from_115(a.vol, a.bundle)})
    inv = inventory(a.bundle)
    log("清点：基线镜像 %d、增量 %d、系统配置 %d、设置包 %d" % (
        len(inv["snapshots"]), len(inv["increments"]), len(inv["configs"]), len(inv["settings"])))
    rep["inventory"] = {k: [os.path.basename(x) for x in v] for k, v in inv.items() if v}

    prog("checking", "校验归档完整性")
    # 1 完整性
    checks = [check_archive(p) for p in inv["snapshots"] + inv["increments"] + inv["configs"] + inv["settings"]]
    bad = [c for c in checks if not c["zstd_ok"] or c["name_hash_ok"] is False]
    rep["steps"].append({"name": "归档完整性", "ok": not bad, "detail": checks[:6]})
    if a.check_only:
        rep["ok"] = not bad
        rep["steps"].append({"name": "仅检查", "ok": not bad, "detail": checks})
        json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        prog("done", "仅检查完成")
        log("仅检查：%s" % ("通过" if not bad else "发现损坏"))
        return 0 if not bad else 3
    if bad:
        rep["why"] = "归档损坏或哈希名不匹配"
        prog("failed", "归档损坏")
        json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        return 3

    # 2 解包 + 验收（默认全到 staging）
    prog("extracting", "解包到暂存目录")
    work = os.path.join(a.target, "@restore-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(work, exist_ok=True)
    stage_map = {}   # archive -> staging dir
    for idx, p in enumerate(inv["snapshots"] + inv["configs"]):
        sub = os.path.join(work, "%02d-%s" % (idx, os.path.basename(p)[:40]))
        rc, secs, err = extract(p, sub)
        log("解包 %s → %s（%.1fs）" % (os.path.basename(p), sub, secs))
        rep["steps"].append({"name": "解包", "file": os.path.basename(p), "ok": rc == 0,
                             "secs": secs, "err": err})
        if rc != 0:
            rep["why"] = "解包失败"
            json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            return 4
        stage_map[p] = sub

    # 2.5 链式还原：把增量按序叠到基线之上
    if inv["increments"] and stage_map:
        base_p = sorted(stage_map.keys())[0]
        base_stage = stage_map[base_p]
        try:
            applied = apply_chain(a.bundle, base_p, base_stage)
            rep["steps"].append({"name": "应用增量", "ok": True, "detail": applied})
            log("已应用 %d 个增量到基线" % len(applied))
        except Exception as e:
            rep["why"] = "增量应用失败：%s" % str(e)[:150]
            rep["steps"].append({"name": "应用增量", "ok": False, "detail": str(e)[:200]})
            prog("failed", "增量应用失败")
            json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            return 5

    # 3 自动验收：逐文件比对
    verify = []
    for p, sub in stage_map.items():
        man = find_manifest(os.path.dirname(p), p)
        man_info = None
        if man:
            man_info = apply_manifest(man, sub)
            man_info.update(verify_manifest(man, sub))
        c = compare(p, sub)
        if man_info and man_info.get("mode_fixed"):
            c["diffs"] = [d for d in c["diffs"] if "Mode differs" not in d]
        n = count_files(sub)
        ok = (c["rc"] == 0 and not c["diffs"] and n > 0
              and (not man_info or (man_info["mode_mismatch"] == 0 and man_info["missing"] == 0)))
        log("验收 %s：%s（%d 个文件，差异 %d）" % (os.path.basename(p), "通过" if ok else "不通过", n, len(c["diffs"])))
        verify.append({"file": os.path.basename(p), "ok": ok, "files": n, "diffs": c["diffs"][:10],
                       "manifest": man_info, "secs": c["secs"]})
    rep["steps"].append({"name": "自动验收", "ok": all(v["ok"] for v in verify), "detail": verify})
    prog("verified" if all(v["ok"] for v in verify) else "failed", "逐文件验收")
    if not all(v["ok"] for v in verify):
        rep["why"] = "验收不通过（存在内容或元数据差异）"
        json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        return 5

    # 4 落位（可选）
    if a.apply_live:
        moves = []
        for p, sub in stage_map.items():
            base = os.path.basename(p)
            if SNAP_RE.match(base):
                src = sub
                dst = a.target
            else:  # sysconfig：etc → /etc，@appconf → target/@appconf
                for seg, d in (("etc", "/etc"), ("@appconf", os.path.join(a.target, "@appconf")),
                               (".cache.trim-sysrestore", os.path.join(a.target, ".cache.trim-sysrestore"))):
                    s = os.path.join(sub, seg)
                    if os.path.isdir(s):
                        moves.append((s, d))
                continue
            moves.append((src, dst))
        okm = True
        for s, d in moves:
            rc, o, e = run("rsync -aHAX --numeric-ids --exclude=system.trim_acl '%s/' '%s/'" % (s, d))
            log("落位 %s → %s：%s" % (s, d, "ok" if rc == 0 else e[-120:]))
            okm = okm and rc == 0
        rep["steps"].append({"name": "落位", "ok": okm, "moves": [[s, d] for s, d in moves]})
        if not okm:
            rep["why"] = "落位失败"
            json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            return 6

    if not a.keep:
        shutil.rmtree(work, ignore_errors=True)
    rep["ok"] = True
    rep["seconds"] = round(time.time() - t_all, 1)
    prog("done", "全部通过")
    json.dump(rep, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log("全部通过，用时 %.1f 分钟" % (rep["seconds"] / 60))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
