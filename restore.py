#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动恢复 + 自动验收。

原则：
  1 清点：识别目录里的归档（快照基线 / 增量 / 系统配置 / 设置包）
  2 完整性：zstd -t 测试压缩完整性（不碰 shell 字符串拼接），校验内嵌 sha256
  3 解包：zstd 与 tar 双进程管道分别查退出码（绝不让 zstd 失败被 tar rc=0 掩盖）
  4 链式还原：只叠同一卷、属于当前基线链的增量，执行删除清单并清理目录类型冲突
  5 自动验收：最终清单逐项核对（存在/权限/大小）+ 无未删除残留文件 + tar 内容比对
  6 清理：无论成功或失败都清理 staging（除非 --keep），不遗留几十个 GB 的 @restore-*

用法：
  python restore.py --bundle /path/to/bundle --target /vol1
  python restore.py --from-115 --vol root --bundle /path/to/inbox
  python restore.py --bundle /path --apply-live --confirm-apply   # 正式落位需显式确认
"""
import argparse, fcntl, hashlib, json, os, re, shutil, sqlite3, stat, subprocess, sys, time, datetime, tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import nasutil

STATE_DIR = os.path.join(ROOT, "state")
OUT = os.path.join(STATE_DIR, "restore.json")
PROG = os.path.join(STATE_DIR, "restore_progress.json")
LOCK_FILE = os.path.join(STATE_DIR, ".restore.lock")

VOL_PAT = r"[A-Za-z0-9_-]+"
STAMP_PAT = r"(\d{8}-\d{4,6})"
SNAP_RE = re.compile(r"^snap-(" + VOL_PAT + r")-" + STAMP_PAT + r"\.tar\.zst$")
INC_RE = re.compile(r"^snap-(" + VOL_PAT + r")-" + STAMP_PAT + r"\.inc\.tar\.zst$")
DELTA_RE = re.compile(r"^snap-(" + VOL_PAT + r")-" + STAMP_PAT + r"\.delta\.json\.zst$")
CFG_RE = re.compile(r"^sysconfig-.*\.tar\.zst$")
BIN_RE = re.compile(r"^[0-9a-f]{12}-.*\.bin$")
SIDECAR_SUFFIX = ".parts.json"
PART_RE = re.compile(r"^.+\.part\d{3}$")

# 115 直链带 f=1 时要求请求头 user-agent 与签发直链时完全一致
DL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def prog(stage, detail="", extra=None):
    d = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
         "ts_epoch": time.time(), "stage": stage, "detail": str(detail)[:200],
         "pid": os.getpid(), "done": stage in ("done", "failed"),
         "ok": (True if stage == "done" else (False if stage == "failed" else None))}
    if extra:
        d.update(extra)
    try:
        nasutil.atomic_write_json(PROG, d)
    except Exception:
        pass


def log(m):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), m), flush=True)


def run(cmd, timeout=6 * 3600):
    if isinstance(cmd, (list, tuple)):
        p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    else:
        p = subprocess.run(["/bin/bash", "-o", "pipefail", "-c", cmd],
                           capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or ""), (p.stderr or "")


def sha256_file(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


def sha1_file(p, chunk=1 << 20):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


def _load_sidecar_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or not isinstance(d.get("parts"), list) or not d.get("parts"):
            return None
        return d
    except Exception:
        return None


def _split_parts_paths(bundle, name, meta=None):
    """逻辑文件名 -> 分片路径列表；sidecar 或任一分片缺失返回 None。"""
    sc = os.path.join(bundle, name + SIDECAR_SUFFIX)
    if not os.path.isfile(sc):
        return None
    meta = meta or _load_sidecar_file(sc)
    if not meta:
        return None
    try:
        parts = sorted([p for p in meta.get("parts") if isinstance(p, dict)],
                       key=lambda x: int(x.get("index", 0)))
    except Exception:
        return None
    if not parts:
        return None
    paths = []
    for p in parts:
        pn = os.path.basename(str(p.get("name") or ""))
        if not pn:
            return None
        pp = os.path.join(bundle, pn)
        if not os.path.isfile(pp):
            return None
        paths.append(pp)
    return paths


def _sidecar_for(path):
    sc = path + SIDECAR_SUFFIX
    return _load_sidecar_file(sc) if os.path.isfile(sc) else None


def _logical_exists(p):
    """逻辑归档是否存在：完整文件或 sidecar+全部分片。"""
    if os.path.isfile(p):
        return True
    return bool(_split_parts_paths(os.path.dirname(p), os.path.basename(p)))


def _all_increments(bundle):
    """目录内所有增量归档逻辑名（完整文件 + 分片 sidecar）。"""
    out = set()
    for n in os.listdir(bundle):
        if INC_RE.match(n) and os.path.isfile(os.path.join(bundle, n)):
            out.add(n)
        elif n.endswith(SIDECAR_SUFFIX):
            base = n[:-len(SIDECAR_SUFFIX)]
            if INC_RE.match(base) and _split_parts_paths(bundle, base):
                out.add(base)
    return out


def inventory(bundle):
    items = {"snapshots": [], "increments": [], "deltas": [], "configs": [], "settings": [], "others": []}
    names = sorted(os.listdir(bundle))
    split_meta = {}
    for n in names:
        if n.endswith(SIDECAR_SUFFIX):
            base = n[:-len(SIDECAR_SUFFIX)]
            if not base:
                continue
            meta = _load_sidecar_file(os.path.join(bundle, n))
            if meta:
                split_meta[base] = meta

    def classify(n, p):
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

    seen = set()
    for n in names:
        p = os.path.join(bundle, n)
        if n.endswith(SIDECAR_SUFFIX) or PART_RE.match(n):
            continue
        if not os.path.isfile(p) or os.path.islink(p):
            continue
        seen.add(n)
        classify(n, p)
    for base in sorted(split_meta):
        if base in seen:
            continue
        if not _split_parts_paths(bundle, base, split_meta[base]):
            continue
        classify(base, os.path.join(bundle, base))
    return items


def _zstd_test_parts(paths):
    with tempfile.TemporaryFile() as zerr:
        cat = subprocess.Popen(["cat"] + list(paths), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        z = subprocess.Popen(["zstd", "-t", "-q", "-"], stdin=cat.stdout, stderr=zerr)
        cat.stdout.close()
        try:
            zrc = z.wait(timeout=3600)
        except subprocess.TimeoutExpired:
            z.kill(); zrc = z.wait()
        try:
            crc = cat.wait(timeout=60)
        except subprocess.TimeoutExpired:
            cat.kill(); crc = cat.wait()
        zerr.seek(0)
        msg = (zerr.read() or b"").decode("utf-8", "replace").strip()[-200:]
    return (zrc == 0 and crc == 0), (msg or ("cat rc=%d" % crc if crc else ""))


def check_archive(p):
    """压缩完整性 + 已知内容寻址文件名的 sha256 前缀一致性；支持分片归档。"""
    t0 = time.time()
    real = os.path.realpath(p)
    name = os.path.basename(p)
    if not os.path.isfile(real):
        meta = _sidecar_for(p)
        paths = _split_parts_paths(os.path.dirname(p), name, meta) if meta else None
        if not paths:
            return {"file": name, "zstd_ok": False, "parts_ok": False, "name_hash_ok": None,
                    "ok": False, "secs": round(time.time() - t0, 1), "err": "分片归档缺失或不完整"}
        bad = []
        for pm, pp in zip(sorted(meta.get("parts") or [], key=lambda x: int(x.get("index", 0))), paths):
            try:
                if int(pm.get("size", -1)) >= 0 and os.path.getsize(pp) != int(pm["size"]):
                    bad.append("%s 大小不符" % os.path.basename(pp))
                elif pm.get("sha1") and sha1_file(pp).upper() != str(pm["sha1"]).upper():
                    bad.append("%s SHA1 不符" % os.path.basename(pp))
            except Exception as e:
                bad.append("%s 校验异常：%s" % (os.path.basename(pp), str(e)[:80]))
        ok, err = _zstd_test_parts(paths)
        return {"file": name, "zstd_ok": ok, "parts_ok": not bad, "name_hash_ok": None,
                "ok": bool(ok and not bad), "parts": len(paths),
                "secs": round(time.time() - t0, 1),
                "err": ("；".join(bad)[:200] if bad else err)}
    is_zst = name.endswith(".zst")
    if is_zst:
        try:
            pr = subprocess.run(["zstd", "-t", "-q", "--", real],
                                capture_output=True, text=True, timeout=3600)
            ok = (pr.returncode == 0)
            err = (pr.stderr or "")[-200:] if not ok else ""
        except Exception as e:
            ok, err = False, str(e)[:200]
    else:
        ok = os.path.isfile(real) and os.path.getsize(real) > 0
        err = "" if ok else "文件为空或不存在"
    named = re.search(r"-([0-9a-f]{12})\.(?:tar\.zst|bin)$", name) if (CFG_RE.match(name) or BIN_RE.match(name)) else None
    hash_ok = None
    if ok and named:
        full = sha256_file(real)
        hash_ok = full.startswith(named.group(1))
    return {"file": name, "zstd_ok": ok, "name_hash_ok": hash_ok,
            "ok": bool(ok and hash_ok is not False),
            "secs": round(time.time() - t0, 1), "err": err}


def extract(p, staging):
    """zstd 解压 -> tar 解包；所有进程退出码都必须为 0；支持分片归档（cat 串接后解压）。"""
    os.makedirs(staging, exist_ok=True)
    real = os.path.realpath(p)
    t0 = time.time()
    tcmd = ["tar", "-C", staging, "-xpf", "-", "--numeric-owner", "--overwrite",
            "--xattrs", "--xattrs-exclude=system.trim_acl", "--xattrs-exclude=system.posix_acl_access"]
    if os.geteuid() == 0:
        tcmd.append("--same-owner")
    meta = None
    paths = None
    if not os.path.isfile(real):
        meta = _sidecar_for(p)
        paths = _split_parts_paths(os.path.dirname(p), os.path.basename(p), meta) if meta else None
        if not paths:
            return 1, 0.0, "分片归档缺失或不完整"
    with tempfile.TemporaryFile() as zerr, tempfile.TemporaryFile() as terr, tempfile.TemporaryFile() as cerr:
        cat = None
        if paths:
            cat = subprocess.Popen(["cat"] + list(paths), stdout=subprocess.PIPE, stderr=cerr)
            z = subprocess.Popen(["zstd", "-dc", "-"], stdin=cat.stdout, stdout=subprocess.PIPE, stderr=zerr)
            cat.stdout.close()
        else:
            z = subprocess.Popen(["zstd", "-dc", "--", real], stdout=subprocess.PIPE, stderr=zerr)
        t = subprocess.Popen(tcmd, stdin=z.stdout, stdout=subprocess.DEVNULL, stderr=terr)
        z.stdout.close()
        try:
            trc = t.wait(timeout=6 * 3600)
        except subprocess.TimeoutExpired:
            t.kill()
            trc = t.wait()
        try:
            zrc = z.wait(timeout=60)
        except subprocess.TimeoutExpired:
            z.kill()
            zrc = z.wait()
        crc = 0
        if cat is not None:
            try:
                crc = cat.wait(timeout=60)
            except subprocess.TimeoutExpired:
                cat.kill(); crc = cat.wait()
        zerr.seek(0); terr.seek(0); cerr.seek(0)
        msg = ((terr.read() or b"") + b"\n" + (zerr.read() or b"") + b"\n" + (cerr.read() or b"")).decode("utf-8", "replace").strip()[-300:]
    rc = 0 if (zrc == 0 and trc == 0 and crc == 0) else (trc or zrc or crc or 1)
    if zrc != 0 and trc == 0:
        msg = ("zstd 解压异常退出（rc=%d，压缩包可能截断或损坏）：" % zrc) + msg
    if crc != 0 and rc == 0:
        msg = ("cat 读取分片异常（rc=%d）：" % crc) + msg
    return rc, round(time.time() - t0, 1), msg


def manifest_name_for(archive):
    bn = os.path.basename(archive)
    if bn.endswith(".inc.tar.zst"):
        return bn.removesuffix(".inc.tar.zst") + ".manifest.jsonl.zst"
    if bn.endswith(".tar.zst"):
        return bn.removesuffix(".tar.zst") + ".manifest.jsonl.zst"
    return bn + ".manifest.jsonl.zst"


def delta_name_for(inc_archive):
    bn = os.path.basename(inc_archive)
    if bn.endswith(".inc.tar.zst"):
        return bn.removesuffix(".inc.tar.zst") + ".delta.json.zst"
    return bn + ".delta.json.zst"


def find_manifest(bundle, archive):
    """只认与归档严格同名的清单——绝不拿别的时间点清单张冠李戴"""
    p = os.path.join(os.path.realpath(bundle), manifest_name_for(archive))
    if os.path.isfile(p):
        return p
    if _split_parts_paths(os.path.realpath(bundle), os.path.basename(p)):
        return p
    return None


def _logical_mtime(p):
    for q in (p, p + SIDECAR_SUFFIX):
        try:
            return os.path.getmtime(q)
        except OSError:
            pass
    return 0.0


def _safe_target(staging, rel):
    """把清单/删除清单里的相对路径安全解析到 staging 内；防 .. 与软链接父目录越界"""
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        raise ValueError("非法路径")
    clean = rel
    while clean.startswith("./"):
        clean = clean[2:]
    if clean.startswith("/") or any(seg == ".." for seg in clean.split("/")):
        raise ValueError("路径越界: %s" % rel[:80])
    base = os.path.realpath(staging)
    full = os.path.join(base, clean)
    parent_real = os.path.realpath(os.path.dirname(full))
    if parent_real != base and not parent_real.startswith(base + os.sep):
        raise ValueError("父目录软链接越界: %s" % rel[:80])
    return full


def _read_delta_json(dpath):
    real = os.path.realpath(dpath)
    if os.path.isfile(real):
        p = subprocess.run(["zstd", "-dc", "--", real], capture_output=True, timeout=600)
        rc = p.returncode
        raw = p.stdout
    else:
        paths = _split_parts_paths(os.path.dirname(dpath), os.path.basename(dpath))
        if not paths:
            raise RuntimeError("删除清单不存在或不完整：%s" % os.path.basename(dpath))
        cat = subprocess.Popen(["cat"] + list(paths), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        z = subprocess.Popen(["zstd", "-dc", "-"], stdin=cat.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        cat.stdout.close()
        raw = z.communicate(timeout=600)[0]
        zrc = z.returncode
        crc = cat.wait(timeout=60)
        rc = zrc if zrc != 0 else crc
    if rc != 0:
        raise RuntimeError("删除清单解压失败（zstd/cat rc=%d）" % rc)
    d = json.loads(raw.decode("utf-8"))
    if not isinstance(d, dict):
        raise RuntimeError("删除清单格式不是对象")
    return d


def apply_manifest(man, staging):
    import snapshot_incr as inc
    fixed_m = fixed_o = n = bad = bad_path = 0
    is_root = (os.geteuid() == 0)
    for r in inc._iter_manifest_lines(man):
        p = None
        try:
            p = _safe_target(staging, r["p"])
        except Exception:
            bad_path += 1
            continue
        try:
            st = os.lstat(p)
        except OSError:
            bad += 1
            continue
        n += 1
        m = r.get("m")
        if isinstance(m, int) and not stat.S_ISLNK(st.st_mode) and (st.st_mode & 0o7777) != (m & 0o7777):
            try:
                os.chmod(p, m & 0o7777); fixed_m += 1
            except OSError:
                pass
        u, g = r.get("u"), r.get("g")
        if is_root and isinstance(u, int) and isinstance(g, int) and (st.st_uid, st.st_gid) != (u, g):
            try:
                os.chown(p, u, g, follow_symlinks=False); fixed_o += 1
            except OSError:
                pass
    return {"entries": n, "mode_fixed": fixed_m, "owner_fixed": fixed_o,
            "missing": bad, "bad_paths": bad_path}


def verify_manifest(man, staging):
    import snapshot_incr as inc
    mm = sz = miss = bad_path = tm = 0
    for r in inc._iter_manifest_lines(man):
        try:
            p = _safe_target(staging, r["p"])
        except Exception:
            bad_path += 1
            continue
        try:
            st = os.lstat(p)
        except OSError:
            miss += 1
            continue
        t = r.get("t")
        mode = st.st_mode
        if t == "f" and not stat.S_ISREG(mode):
            tm += 1
            continue
        if t == "d" and not stat.S_ISDIR(mode):
            tm += 1
            continue
        if t == "l":
            if not stat.S_ISLNK(mode):
                tm += 1
                continue
            try:
                if os.readlink(p) != str(r.get("ln") or ""):
                    tm += 1
                    continue
            except OSError:
                tm += 1
                continue
        m = r.get("m")
        if isinstance(m, int) and not stat.S_ISLNK(mode) and (mode & 0o7777) != (m & 0o7777):
            mm += 1
        if t == "f" and isinstance(r.get("z"), int) and st.st_size != r["z"]:
            sz += 1
    return {"mode_mismatch": mm, "size_mismatch": sz, "missing": miss, "bad_paths": bad_path, "type_mismatch": tm}


def _extra_paths(man_path, staging, limit=200):
    """用磁盘 sqlite 求 staging 中不在最终清单里的非目录残留项（O(1) 内存）"""
    import snapshot_incr as inc
    tmpdir = tempfile.mkdtemp(prefix=".restore-diff-")
    con = None
    try:
        con = sqlite3.connect(os.path.join(tmpdir, "d.db"))
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA cache_size=-32768")
        con.execute("CREATE TABLE m(p TEXT PRIMARY KEY) WITHOUT ROWID")
        con.execute("CREATE TABLE d(p TEXT PRIMARY KEY) WITHOUT ROWID")
        batch = []
        for r in inc._iter_manifest_lines(man_path):
            rp = r.get("p")
            if isinstance(rp, str) and rp:
                batch.append((rp,))
                if len(batch) >= 20000:
                    con.executemany("INSERT OR IGNORE INTO m VALUES(?)", batch)
                    batch.clear()
        if batch:
            con.executemany("INSERT OR IGNORE INTO m VALUES(?)", batch)
            batch.clear()
        con.commit()
        for root, dirs, files in os.walk(staging, followlinks=False):
            names = list(files) + [d for d in dirs if os.path.islink(os.path.join(root, d))]
            for nm in names:
                rel = os.path.relpath(os.path.join(root, nm), staging).replace(os.sep, "/")
                batch.append((rel,))
                if len(batch) >= 10000:
                    con.executemany("INSERT OR IGNORE INTO d VALUES(?)", batch)
                    batch.clear()
        if batch:
            con.executemany("INSERT OR IGNORE INTO d VALUES(?)", batch)
        con.commit()
        q = "FROM d LEFT JOIN m ON d.p = m.p WHERE m.p IS NULL"
        cnt = con.execute("SELECT COUNT(*) " + q).fetchone()[0]
        sample = [row[0] for row in con.execute("SELECT d.p " + q + " ORDER BY d.p LIMIT ?", (int(limit),)).fetchall()]
        con.close()
        con = None
        return cnt, sample
    finally:
        if con is not None:
            try: con.close()
            except Exception: pass
        shutil.rmtree(tmpdir, ignore_errors=True)


def compare(p, staging):
    """tar --compare（zstd 与 tar 退出码都检查，不经 head 截断 rc）"""
    real = os.path.realpath(p)
    t0 = time.time()
    tcmd = ["tar", "-C", staging, "-df", "-", "--numeric-owner",
            "--xattrs", "--xattrs-exclude=system.trim_acl", "--xattrs-exclude=system.posix_acl_access"]
    paths = None if os.path.isfile(real) else _split_parts_paths(os.path.dirname(p), os.path.basename(p))
    with tempfile.TemporaryFile() as zerr, tempfile.TemporaryFile() as terr, tempfile.TemporaryFile() as cerr:
        cat = None
        if paths:
            cat = subprocess.Popen(["cat"] + list(paths), stdout=subprocess.PIPE, stderr=cerr)
            z = subprocess.Popen(["zstd", "-dc", "-"], stdin=cat.stdout, stdout=subprocess.PIPE, stderr=zerr)
            cat.stdout.close()
        else:
            z = subprocess.Popen(["zstd", "-dc", "--", real], stdout=subprocess.PIPE, stderr=zerr)
        t = subprocess.Popen(tcmd, stdin=z.stdout, stdout=subprocess.PIPE, stderr=terr)
        z.stdout.close()
        out_lines = []
        out_bytes = 0
        for raw in t.stdout:
            out_bytes += len(raw)
            if len(out_lines) < 500 and out_bytes < (8 << 20):
                out_lines.append(raw.decode("utf-8", "replace").rstrip("\n"))
        t.stdout.close()
        trc = t.wait(timeout=3600)
        try:
            zrc = z.wait(timeout=60)
        except subprocess.TimeoutExpired:
            z.kill(); zrc = z.wait()
        crc = 0
        if cat is not None:
            try:
                crc = cat.wait(timeout=60)
            except subprocess.TimeoutExpired:
                cat.kill(); crc = cat.wait()
        terr.seek(0)
        terr_txt = (terr.read() or b"").decode("utf-8", "replace").strip()
    diffs = [l for l in out_lines if l.strip()]
    rc = 0 if (zrc == 0 and trc == 0 and crc == 0) else (trc or zrc or crc or 1)
    return {"rc": rc, "zrc": zrc, "diffs": diffs[:20], "diff_count_sample": len(diffs),
            "truncated": len(diffs) >= 500 or out_bytes >= (8 << 20),
            "err": terr_txt[-200:], "secs": round(time.time() - t0, 1)}


def count_files(path):
    p = subprocess.Popen(["find", os.path.realpath(path), "-xdev", "-type", "f"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    n = 0
    for _ in p.stdout:
        n += 1
    p.stdout.close()
    p.wait()
    return n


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
                    if not u and isinstance(d.get("info"), dict):
                        u = d["info"].get("url") or ""
                    if u:
                        return u
                elif isinstance(r, str) and r.startswith("http"):
                    return r
            except Exception:
                pass
        time.sleep(2 + 2 * i)
    return ""


def curl_range_bytes(url, start, end, timeout=120):
    """下载指定闭区间 [start, end] 的字节；内存与带宽严格封顶为区间长度"""
    if start < 0 or end < start:
        raise ValueError("非法 Range: %s-%s" % (start, end))
    expected = end - start + 1
    with tempfile.TemporaryFile() as ef:
        p = subprocess.Popen(["curl", "-sS", "-L", "--fail", "--connect-timeout", "20",
                              "--max-time", str(int(timeout)), "-A", DL_UA,
                              "-r", "%d-%d" % (start, end), url],
                             stdout=subprocess.PIPE, stderr=ef)
        buf = bytearray()
        try:
            while len(buf) <= expected:
                chunk = p.stdout.read(min(65536, expected + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) > expected:
                p.kill()
        finally:
            try: p.stdout.close()
            except Exception: pass
            rc = p.wait()
        ef.seek(0)
        emsg = (ef.read() or b"").decode("utf-8", "replace").strip()[-200:]
    if len(buf) != expected:
        raise RuntimeError("Range 回读异常：期望 %d 字节实收 %d（curl rc=%s %s）" % (
            expected, len(buf), rc, emsg))
    return bytes(buf)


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
            if it.get("n") == seg and it.get("cid") and it.get("s") is None:
                found = int(it["cid"])
                break
        if not found:
            return None, seg
        pid = found
    return pid, None


def _dl_item(client, item, dest, rate, label, expect_size=None, expect_sha1=None):
    """下载单个 115 文件（支持 .part 断点续传与大小/SHA1 校验）。返回 {skipped,size}。"""
    name = item.get("n") or os.path.basename(dest)
    size = int(item.get("s") or -1)
    if expect_size is not None and expect_size >= 0:
        size = int(expect_size)
    pc = item.get("pc")
    rsha = str(item.get("sha") or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F]{40}", rsha):
        rsha = ""
    if expect_sha1:
        rsha = str(expect_sha1).strip().upper()
    final = dest
    part = final + ".part"

    def local_ok():
        if not os.path.isfile(final):
            return False
        if size >= 0 and os.path.getsize(final) != size:
            return False
        if rsha and sha1_file(final).upper() != rsha:
            return False
        return True

    if local_ok():
        log("已存在且校验一致，跳过下载：%s" % name)
        return {"name": name, "size": size, "skipped": True}
    last_err = ""
    for attempt in range(10):
        url = _get_url(client, pc) if pc else ""
        if not url:
            last_err = "获取下载地址失败"
            log("获取下载地址失败（第 %d 次）：%s" % (attempt + 1, name))
            time.sleep(5 * (attempt + 1))
            continue
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if size > 0 and have >= size:
            os.remove(part)
            have = 0
        args = ["curl", "-sS", "-L", "--fail", "--connect-timeout", "30", "-A", DL_UA]
        if have > 0:
            args += ["-C", "-"]
        if rate:
            args += ["--limit-rate", "%dk" % max(64, rate // 1024)]
        args += ["-o", part, url]
        t0 = time.time()
        with tempfile.TemporaryFile() as ef:
            cp = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=ef, timeout=6 * 3600)
        got = os.path.getsize(part) if os.path.exists(part) else 0
        dt = max(1.0, time.time() - t0)
        log("下载 %s 第%d次：本次 %.0f MB（%.1f MB/s，rc=%d）" % (
            name, attempt + 1, max(0, got - have) / 1048576, max(0, got - have) / dt / 1048576, cp.returncode))
        # 断点续传被服务端拒绝（416/exit 33 等）且本地无进展：清掉 .part 下轮重下
        if cp.returncode != 0 and got == have and have > 0 and os.path.exists(part):
            os.remove(part)
        if size > 0 and got > size:
            os.remove(part)
        done_now = (size > 0 and os.path.exists(part) and os.path.getsize(part) == size) if os.path.exists(part) else (size < 0 and cp.returncode == 0)
        if done_now and cp.returncode == 0:
            os.replace(part, final)
            break
        last_err = "curl rc=%d" % cp.returncode
        time.sleep(3)
    if not local_ok():
        raise RuntimeError("下载或 SHA1 校验未通过：%s（%s）" % (name, last_err or "重试耗尽"))
    log("下载完成并核对通过：%s" % name)
    return {"name": name, "size": size, "skipped": False}


def download_from_115(vol, dest, base_name=None):
    """从 115 下载指定/最新全量基线 + 精确清单 + 该链有序增量（含 delta 与清单），并核对大小/SHA1。
    支持分片归档：先取 .parts.json，再逐片下载并用每片 SHA1 校验；恢复阶段按分片串接解压，不额外拼接整包。"""
    sys.path.insert(0, ROOT)
    import doh
    doh.install()
    from p115client import P115Client
    from sync_direct import Api, CK, cfg, target_parts, set_blocked, Blocked
    import snapshot_incr as inc

    ck = json.load(open(CK, encoding="utf-8"))
    api = Api(ck)
    client = api.c
    parts = target_parts(cfg()["TARGET_ROOT"]) + ["系统快照", vol]
    pid, missing = _remote_cid(api, parts)
    if pid is None:
        raise RuntimeError("115 上找不到目录：%s（缺 %s）" % ("/".join(parts), missing))
    files = [i for i in api.items(pid) if i.get("n")]
    by_name = {}
    for it in files:
        by_name.setdefault(it["n"], it)
    os.makedirs(dest, exist_ok=True)
    rate = _rate_bps()

    # 1. 先下载并解析所有分片清单（sidecar 很小）
    split_meta = {}
    for it in files:
        n = it["n"]
        if not n.endswith(SIDECAR_SUFFIX):
            continue
        base = n[:-len(SIDECAR_SUFFIX)]
        if not base:
            continue
        sc_local = os.path.join(dest, n)
        try:
            _dl_item(client, it, sc_local, rate, n)
        except Exception as e:
            raise RuntimeError("下载分片清单失败：%s（%s）" % (n, str(e)[:140]))
        meta = _load_sidecar_file(sc_local)
        if not meta:
            raise RuntimeError("分片清单无法解析：%s" % n)
        if meta.get("archive") and meta["archive"] != base:
            raise RuntimeError("分片清单 archive 与文件名不一致：%s" % n)
        split_meta[base] = meta

    # 2. 发现逻辑归档（完整单文件 + 分片归档）
    full_snaps = [n for n in by_name if SNAP_RE.match(n)]
    split_snaps = [b for b in split_meta if SNAP_RE.match(b)]
    snaps = sorted(set(full_snaps + split_snaps))
    if not snaps:
        raise RuntimeError("该目录下没有全量基线归档（排除 .inc.tar.zst 后为空）")
    if base_name:
        if base_name not in snaps:
            raise RuntimeError("115 上找不到指定基线：%s" % base_name)
        newest_name = base_name
    else:
        newest_name = snaps[-1]

    base = newest_name.removesuffix(".tar.zst")
    chain_all = {}
    try:
        chain_all = inc.load_chain() or {}
    except Exception:
        chain_all = {}
    c = chain_all.get(vol) if isinstance(chain_all.get(vol), dict) else None
    inc_names = []
    if c and c.get("base") == newest_name:
        inc_names = [r["name"] for r in (c.get("increments") or []) if isinstance(r, dict) and r.get("name")]
        os.makedirs(dest, exist_ok=True)
        nasutil.atomic_write_json(os.path.join(dest, "snap_chain.json"), {vol: c})
    else:
        bts = SNAP_RE.match(newest_name).group(2)
        full_incs = [n for n in by_name if INC_RE.match(n)]
        split_incs = [b for b in split_meta if INC_RE.match(b)]
        incs = sorted([n for n in set(full_incs + split_incs)
                       if INC_RE.match(n).group(1) == vol and INC_RE.match(n).group(2) > bts])
        inc_names = incs

    def desc_for(nm):
        if nm in by_name:
            return {"kind": "full", "item": by_name[nm]}
        if nm in split_meta:
            return {"kind": "split", "meta": split_meta[nm]}
        return None

    targets_map = {}
    def add_t(nm, required=True):
        d = desc_for(nm)
        if not d:
            if required:
                raise RuntimeError("恢复所需文件在 115 上缺失：%s" % nm)
            return
        targets_map[nm] = d

    add_t(newest_name, True)
    add_t(manifest_name_for(newest_name), False)
    for nm in inc_names:
        add_t(nm, True)
        add_t(delta_name_for(nm), False)
        add_t(manifest_name_for(nm), False)

    targets = list(targets_map.items())
    results = []
    for idx, (name, desc) in enumerate(targets):
        prog("downloading", "%s (文件 %d/%d)" % (name, idx + 1, len(targets)))
        if desc["kind"] == "full":
            r = _dl_item(client, desc["item"], os.path.join(dest, name), rate, name)
            results.append({"name": name, "size": r["size"], "skipped": r["skipped"], "sha1_ok": True})
            continue
        meta = desc["meta"]
        pmeta = sorted([p for p in (meta.get("parts") or []) if isinstance(p, dict)],
                       key=lambda x: int(x.get("index", 0)))
        if not pmeta:
            raise RuntimeError("分片清单为空：%s" % name)
        total = int(meta.get("size") or 0)
        if total and sum(int(p.get("size") or 0) for p in pmeta) != total:
            raise RuntimeError("分片清单大小合计不一致：%s" % name)
        all_skip = True
        for j, pm in enumerate(pmeta):
            pname = os.path.basename(str(pm.get("name") or (name + ".part%03d" % int(pm.get("index", j + 1)))))
            it = by_name.get(pname)
            if not it:
                raise RuntimeError("分片在 115 上缺失：%s" % pname)
            psz = int(pm.get("size") or -1)
            psha = str(pm.get("sha1") or "").strip().upper()
            rsize = int(it.get("s") or -1)
            if psz >= 0 and rsize >= 0 and rsize != psz:
                raise RuntimeError("分片大小与清单不一致：%s（远端 %d，清单 %d）" % (pname, rsize, psz))
            rsha = str(it.get("sha") or "").strip().upper()
            if rsha and psha and rsha != psha:
                raise RuntimeError("分片 SHA1 与清单不一致：%s" % pname)
            exp_sha = psha if re.fullmatch(r"[0-9A-F]{40}", psha) else (rsha if re.fullmatch(r"[0-9A-F]{40}", rsha) else "")
            prog("downloading", "%s (分片 %d/%d，文件 %d/%d)" % (pname, j + 1, len(pmeta), idx + 1, len(targets)))
            r = _dl_item(client, it, os.path.join(dest, pname), rate, pname,
                         expect_size=(psz if psz >= 0 else None), expect_sha1=exp_sha)
            if not r["skipped"]:
                all_skip = False
            results.append({"name": pname, "size": r["size"], "skipped": r["skipped"], "sha1_ok": True})
        results.append({"name": name, "size": total, "parts": len(pmeta), "skipped": all_skip, "sha1_ok": True})
    return results


def _apply_delta_deletions(staging, gone, changed_paths, cur_types=None):
    """前置清理：删除 deleted 项，并处理「目录 -> 非目录」类型冲突。

    铁律：目录 mtime 一变也会进 changed_paths，绝不能把仍是目录的 changed 项 rmtree，
    否则会连带删掉目录内未变化的兄弟文件（增量 tar 用 --no-recursion 只含变更项，删了就永远丢了）。
    cur_types: {变更路径: 当前类型字符 t}；为 None 时绝不删除目录，仅清理符号链接。
    返回 (removed, bad_paths) 两个整数。
    """
    removed = 0
    bad_paths = 0
    for rel in sorted(set(gone or []), key=lambda x: (-str(x).count("/"), str(x))):
        try:
            fp = _safe_target(staging, rel)
        except Exception:
            bad_paths += 1
            continue
        try:
            if os.path.isdir(fp) and not os.path.islink(fp):
                shutil.rmtree(fp)
                removed += 1
            elif os.path.lexists(fp):
                os.remove(fp)
                removed += 1
        except OSError:
            bad_paths += 1
    for rel in sorted(set(changed_paths or [])):
        try:
            fp = _safe_target(staging, rel)
        except Exception:
            bad_paths += 1
            continue
        try:
            if os.path.islink(fp):
                os.remove(fp)
                removed += 1
            elif os.path.isdir(fp):
                want = (cur_types or {}).get(rel)
                if want is not None and want != "d":
                    shutil.rmtree(fp)
                    removed += 1
        except OSError:
            bad_paths += 1
    return removed, bad_paths


def _changed_type_map(man_path, changed_paths):
    """流式扫描增量清单，仅收集 changed_paths 里的类型映射（内存 O(changed)）。"""
    import snapshot_incr as inc
    chg = set(changed_paths or [])
    out = {}
    if not chg:
        return out
    for row in inc._iter_manifest_lines(man_path):
        p = row.get("p")
        if p in chg:
            out[p] = row.get("t")
    return out


def apply_chain(bundle, base_archive, staging, chain_rec=None, inc_names=None):
    """基线解包后按序应用增量：删旧路径 -> 清理变更目录 -> 叠新包 -> 删一次已变更目录残留"""
    import snapshot_incr as inc
    base_name = os.path.basename(base_archive)
    m = SNAP_RE.match(base_name)
    bvol = m.group(1) if m else None
    bts = m.group(2) if m else ""

    if chain_rec is None and bvol:
        c = inc.load_chain().get(bvol)
        if isinstance(c, dict) and c.get("base") == base_name:
            chain_rec = c
        elif os.path.isfile(os.path.join(bundle, "snap_chain.json")):
            try:
                cj = json.load(open(os.path.join(bundle, "snap_chain.json"), encoding="utf-8"))
                cc = cj.get(bvol)
                if isinstance(cc, dict) and cc.get("base") == base_name:
                    chain_rec = cc
            except Exception:
                pass

    if inc_names is not None:
        ordered = list(inc_names)
    elif chain_rec and chain_rec.get("increments") is not None:
        ordered = [r["name"] for r in chain_rec.get("increments") or []
                   if isinstance(r, dict) and r.get("name")]
    else:
        ordered = sorted([f for f in _all_increments(bundle)
                          if INC_RE.match(f).group(1) == bvol
                          and INC_RE.match(f).group(2) > bts])

    applied = []
    for name in ordered:
        p = os.path.join(bundle, name)
        if not _logical_exists(p):
            raise RuntimeError("增量链缺少增量归档（未下载或已删除）：%s" % name)
        dname = delta_name_for(name)
        dpath = os.path.join(bundle, dname)
        # 先执行上一版增量包的删除与类型清理（必须在本包解包前完成），再叠新包
        dinfo = None
        removed = 0
        if _logical_exists(dpath):
            dinfo = _read_delta_json(dpath)
            gone = dinfo.get("deleted_paths") or []
            if not isinstance(gone, list):
                raise RuntimeError("删除清单 deleted_paths 格式错误：%s" % dname)
            chg = dinfo.get("changed_paths") or []
            cur_types = None
            if chg:
                inc_man_path = os.path.join(bundle, manifest_name_for(name))
                if _logical_exists(inc_man_path):
                    cur_types = _changed_type_map(inc_man_path, chg)
                else:
                    raise RuntimeError("缺少增量清单 %s，无法安全判断目录类型变更（拒绝盲目删除目录）" % manifest_name_for(name))
            removed, _bp = _apply_delta_deletions(staging, gone, chg, cur_types)
            if _bp:
                raise RuntimeError("前置清理有 %d 条非法路径或删除失败，已中止（保护数据）" % _bp)
        log("应用增量：%s（前置清理删除 %d 条）" % (name, removed))
        rc, secs, err = extract(p, staging)
        if rc != 0:
            raise RuntimeError("增量解包失败：%s %s" % (name, err[:150]))
        applied.append({"name": name, "secs": secs, "delta": bool(dinfo), "pre_removed": removed})
    return applied


def _load_chain_rec_for(base_path, bundle):
    import snapshot_incr as inc
    base_name = os.path.basename(base_path)
    m = SNAP_RE.match(base_name)
    if not m:
        return None
    bvol = m.group(1)
    cands = []
    try:
        cc = inc.load_chain().get(bvol)
        if isinstance(cc, dict):
            cands.append(cc)
    except Exception:
        pass
    cj_path = os.path.join(bundle, "snap_chain.json")
    if os.path.isfile(cj_path):
        try:
            cc = (json.load(open(cj_path, encoding="utf-8")) or {}).get(bvol)
            if isinstance(cc, dict):
                cands.append(cc)
        except Exception:
            pass
    for c in cands:
        if c.get("base") == base_name:
            return c
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle")
    ap.add_argument("--from-115", action="store_true", help="先从 115 下载基线与链上增量再恢复")
    ap.add_argument("--base", default=os.environ.get("RESTORE_BASE") or "", help="指定恢复的基线归档名（默认最新）")
    ap.add_argument("--vol", default="root", help="要恢复的卷（默认 root）")
    ap.add_argument("--target", default="/vol1")
    ap.add_argument("--apply-live", action="store_true", help="验收通过后写入正式路径（需同时加 --confirm-apply）")
    ap.add_argument("--confirm-apply", action="store_true", help="确认正式落位")
    ap.add_argument("--keep", action="store_true", help="保留 staging 便于人工查看")
    ap.add_argument("--check-only", action="store_true", help="只校验归档完整性，不解包")
    ap.add_argument("--chain", action="store_true", help="基线 + 增量链式还原（存在增量时默认开启）")
    ap.add_argument("--no-chain", action="store_true", help="只还原基线，不叠加增量")
    a = ap.parse_args()
    if not a.bundle and not a.from_115:
        ap.error("需要 --bundle 或 --from-115")
    if a.from_115 and not a.bundle:
        a.bundle = os.environ.get("RESTORE_INBOX", "/vol1/恢复包")

    os.makedirs(STATE_DIR, exist_ok=True)
    lfd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lfd)
        log("已有恢复任务正在运行，本次退出")
        return 4

    if a.apply_live and not (a.confirm_apply or os.environ.get("RESTORE_CONFIRM_APPLY") == "YES"):
        rep = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "ok": False,
               "why": "正式落位（--apply-live）需要 --confirm-apply 显式确认，未执行任何写入",
               "steps": []}
        nasutil.atomic_write_json(OUT, rep)
        prog("failed", rep["why"])
        log(rep["why"])
        os.close(lfd)
        return 2

    t_all = time.time()
    rep = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "ts_epoch": t_all, "bundle": a.bundle, "target": a.target,
           "apply_live": bool(a.apply_live), "steps": [], "ok": False}
    work = None

    def finish(code, why="", stage=None):
        if why:
            rep["why"] = why
        rep["ok"] = (code == 0)
        rep["seconds"] = round(time.time() - t_all, 1)
        stg = stage or ("done" if code == 0 else "failed")
        if stg not in ("done", "failed") and a.check_only and code == 0:
            stg = "done"
        rep["stage"] = stg
        nasutil.atomic_write_json(OUT, rep)
        prog(stg, why or ("全部通过" if code == 0 else "未通过"))
        try:
            import activity
            msg = ("恢复验收通过（%s）" % ("正式落位" if a.apply_live else ("仅检查" if a.check_only else "演练"))) if code == 0 else ("恢复未通过：%s" % (why or str(code)))
            activity.emit("restore", "恢复任务", msg, "info" if code == 0 else "warn", notify=(code != 0 and a.apply_live))
        except Exception:
            pass
        log(("全部通过" if code == 0 else ("未通过：" + (why or str(code)))) + "，用时 %.1f 分钟" % (rep["seconds"] / 60))
        return code

    try:
        if a.from_115:
            prog("downloading", "从 115 下载基线与链上增量")
            try:
                dl = download_from_115(a.vol, a.bundle, base_name=(a.base or None))
                rep["steps"].append({"name": "下载", "ok": True, "detail": dl})
            except Exception as e:
                return finish(3, "从 115 下载失败：%s" % str(e)[:200])

        if not os.path.isdir(a.bundle):
            return finish(3, "恢复目录不存在：" + str(a.bundle))

        inv = inventory(a.bundle)
        log("清点：基线镜像 %d、增量 %d、系统配置 %d、设置包 %d" % (
            len(inv["snapshots"]), len(inv["increments"]), len(inv["configs"]), len(inv["settings"])))
        rep["inventory"] = {k: [os.path.basename(x) for x in v] for k, v in inv.items() if v}

        # 先选目标基线/可恢复项（修复 extractables 在赋值前被使用导致 NameError）
        snaps = list(inv["snapshots"])
        chosen_snap = None
        if a.base:
            bname = os.path.basename(a.base)
            matched = [p for p in snaps if os.path.basename(p) == bname]
            if not matched:
                return finish(3, "指定的基线归档不在目录快照列表中：%s" % bname)
            chosen_snap = matched[0]
        elif snaps:
            same_vol = [p for p in snaps if SNAP_RE.match(os.path.basename(p)).group(1) == a.vol]
            pool = same_vol or snaps
            chosen_snap = max(pool, key=lambda p: SNAP_RE.match(os.path.basename(p)).group(2))
        extractables = []
        if chosen_snap:
            extractables.append((chosen_snap, "snap", SNAP_RE.match(os.path.basename(chosen_snap)).group(1)))
        if inv["configs"]:
            extractables.append((max(inv["configs"], key=_logical_mtime), "cfg", None))
        if not extractables:
            return finish(3, "恢复目录里没有可恢复的基线归档（snap-*.tar.zst 或 sysconfig-*.tar.zst）")

        if inv["increments"] and not inv["snapshots"] and not a.no_chain:
            return finish(3, "目录里有增量包但缺少对应的全量基线归档，无法单独还原增量")

        prog("checking", "校验归档完整性")
        # 只校验本次真正要用的归档（选中基线 + 同卷晚于基线的增量 + 最新配置包），不受目录里其它无关/旧归档损坏影响
        check_targets = [p for p, _k, _v in extractables]
        if not a.no_chain:
            for p, k, vol in extractables:
                if k == "snap":
                    mm = SNAP_RE.match(os.path.basename(p))
                    if mm:
                        bts = mm.group(2)
                        check_targets += [x for x in inv["increments"] if INC_RE.match(os.path.basename(x)).group(1) == vol and INC_RE.match(os.path.basename(x)).group(2) > bts]
        checks = [check_archive(p) for p in check_targets]
        bad = [c for c in checks if not c.get("ok")]
        rep["steps"].append({"name": "归档完整性", "ok": bool(checks) and not bad,
                             "detail": checks[:12] if not bad else bad[:12]})
        if a.check_only:
            if not checks:
                return finish(3, "目录内没有可检查的归档文件（.tar.zst 或 .bin）")
            return finish(0 if not bad else 3, "" if not bad else "归档损坏或哈希名不匹配")
        if bad:
            return finish(3, "归档损坏或哈希名不匹配")

        prog("extracting", "解包到暂存目录")
        work = os.path.join(a.target, "@restore-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
        os.makedirs(work, exist_ok=True)
        verify_jobs = []  # (archive_path, sub_dir, kind, vol)
        for idx, (p, kind, vol) in enumerate(extractables):
            sub = os.path.join(work, "%02d-%s" % (idx, os.path.basename(p)[:48]))
            prog("extracting", "解包 %s" % os.path.basename(p))
            rc, secs, err = extract(p, sub)
            log("解包 %s → %s（%.1fs，rc=%d）" % (os.path.basename(p), sub, secs, rc))
            rep["steps"].append({"name": "解包", "file": os.path.basename(p), "ok": rc == 0,
                                 "secs": secs, "err": err})
            if rc != 0:
                return finish(4, "解包失败：%s" % os.path.basename(p))
            verify_jobs.append((p, sub, kind, vol))

        # 链式还原：只把属于同一基线链的增量叠到对应基线上
        use_chain = not a.no_chain
        applied_by_job = {}
        for p, sub, kind, vol in verify_jobs:
            if kind != "snap" or not use_chain:
                applied_by_job[p] = []
                continue
            chain_rec = _load_chain_rec_for(p, a.bundle)
            # 严格筛选属于该卷/该基线的增量
            inc_names = None
            if chain_rec is None:
                bts = SNAP_RE.match(os.path.basename(p)).group(2)
                inc_names = sorted([f for f in _all_increments(a.bundle)
                                    if INC_RE.match(f).group(1) == vol
                                    and INC_RE.match(f).group(2) > bts])
            if inc_names == [] or (inc_names is None and chain_rec and not chain_rec.get("increments")):
                applied_by_job[p] = []
                continue
            prog("applying", "叠加增量到 %s" % os.path.basename(p))
            try:
                applied = apply_chain(a.bundle, p, sub, chain_rec=chain_rec, inc_names=inc_names)
                applied_by_job[p] = applied
                rep["steps"].append({"name": "应用增量", "file": os.path.basename(p),
                                     "ok": True, "detail": applied})
                log("已为 %s 应用 %d 个增量" % (os.path.basename(p), len(applied)))
            except Exception as e:
                rep["steps"].append({"name": "应用增量", "file": os.path.basename(p),
                                     "ok": False, "detail": str(e)[:200]})
                return finish(5, "增量应用失败：%s" % str(e)[:150])

        # 自动验收
        prog("verified", "逐文件验收中…")
        verify = []
        for p, sub, kind, vol in verify_jobs:
            applied = applied_by_job.get(p) or []
            man = None
            man_info = None
            man_err = ""
            if kind == "snap" and applied:
                # 链式还原后用最后一个增量对应的最终清单验收
                last_inc = applied[-1]["name"]
                cand_man = os.path.join(a.bundle, manifest_name_for(last_inc))
                if not _logical_exists(cand_man):
                    cr = _load_chain_rec_for(p, a.bundle)
                    lm_name = ((cr.get("last_manifest") or cr.get("base_manifest")) if cr else None)
                    if lm_name and _logical_exists(os.path.join(a.bundle, lm_name)):
                        cand_man = os.path.join(a.bundle, lm_name)
                man = cand_man if _logical_exists(cand_man) else None
            else:
                man = find_manifest(a.bundle, p)

            cmp_res = None
            extra_cnt, extra_sample = 0, []
            try:
                if man:
                    man_info = apply_manifest(man, sub)
                    man_info.update(verify_manifest(man, sub))
                if kind == "snap":
                    if not man:
                        man_err = "找不到与归档同名的清单文件，无法做最终清单验收"
                    if applied:
                        # 增量包内容抽检（tar --compare 最后一个增量归档）
                        cmp_res = compare(os.path.join(a.bundle, applied[-1]["name"]), sub)
                    else:
                        cmp_res = compare(p, sub)
                    if not applied or cmp_res is not None:
                        # 对比对输出的 Mode differs 做兜底过滤已在 apply_manifest 后消除；目录/文件类型不符直接由 manifest 检查把关
                        pass
                    if applied and man:
                        extra_cnt, extra_sample = _extra_paths(man, sub)
                else:
                    cmp_res = compare(p, sub)
            except Exception as e:
                man_err = (man_err + " " + str(e)[:150]).strip()

            n = count_files(sub)
            if kind == "snap":
                ok = bool(man and not man_err and man_info and
                          man_info.get("entries", 0) > 0 and
                          man_info.get("mode_mismatch", 1) == 0 and
                          man_info.get("size_mismatch", 1) == 0 and
                          man_info.get("type_mismatch", 1) == 0 and
                          man_info.get("missing", 1) == 0 and
                          man_info.get("bad_paths", 1) == 0 and
                          extra_cnt == 0 and
                          (cmp_res is None or (cmp_res["rc"] == 0 and not cmp_res["diffs"])))
                if not applied and man_info is None:
                    # 基线单独还原且无清单（老包）：退化为 tar --compare
                    ok = bool(cmp_res and cmp_res["rc"] == 0 and not cmp_res["diffs"] and n > 0)
            else:
                ok = bool(cmp_res and cmp_res["rc"] == 0 and not cmp_res["diffs"] and n > 0 and not man_err)

            log("验收 %s：%s（%d 个文件，清单差异 miss=%s sz=%s mm=%s 残留=%d，增量 %d 个）" % (
                os.path.basename(p), "通过" if ok else "不通过", n,
                (man_info or {}).get("missing"), (man_info or {}).get("size_mismatch"),
                (man_info or {}).get("mode_mismatch"), extra_cnt, len(applied)))
            verify.append({"file": os.path.basename(p), "ok": ok, "files": n,
                           "applied_increments": len(applied),
                           "extra_files": extra_cnt, "extra_sample": extra_sample[:20],
                           "diffs": (cmp_res or {}).get("diffs", [])[:10] + extra_sample[:10],
                           "manifest": man_info, "err": man_err,
                           "secs": (cmp_res or {}).get("secs", 0)})
        v_ok = bool(verify) and all(v["ok"] for v in verify)
        rep["steps"].append({"name": "自动验收", "ok": v_ok, "detail": verify})
        if not v_ok:
            return finish(5, "验收不通过（存在内容、大小、权限差异或未删除的残留文件）")

        if a.apply_live:
            moves = []
            for p, sub, kind, vol in verify_jobs:
                if kind == "snap":
                    moves.append((sub, a.target))
                else:
                    for seg, d in (("etc", "/etc"), ("@appconf", os.path.join(a.target, "@appconf")),
                                   (".cache.trim-sysrestore", os.path.join(a.target, ".cache.trim-sysrestore"))):
                        s = os.path.join(sub, seg)
                        if os.path.isdir(s):
                            moves.append((s, d))
            okm = True
            for s, d in moves:
                rr = subprocess.run(["rsync", "-aHAX", "--numeric-ids", "--filter=-x system.trim_acl",
                                     s.rstrip("/") + "/", d.rstrip("/") + "/"],
                                    capture_output=True, text=True, timeout=24 * 3600)
                log("落位 %s → %s：%s" % (s, d, "ok" if rr.returncode == 0 else (rr.stderr or "")[-120:]))
                okm = okm and rr.returncode == 0
            rep["steps"].append({"name": "落位", "ok": okm, "moves": [[s, d] for s, d in moves],
                                 "note": "覆盖写入已验收内容，不删除目标上额外文件"})
            if not okm:
                return finish(6, "落位失败")
        return finish(0)
    except Exception as e:
        return finish(9, "恢复流程异常：%s" % str(e)[:200])
    finally:
        if work and not a.keep:
            try:
                wreal = os.path.realpath(work)
                tparent = os.path.realpath(a.target)
                if os.path.dirname(wreal) == tparent and os.path.basename(wreal).startswith("@restore-") and os.path.isdir(wreal):
                    shutil.rmtree(wreal, ignore_errors=True)
            except Exception:
                pass
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
            os.close(lfd)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
