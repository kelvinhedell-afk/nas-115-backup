#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快照镜像的增量打包与链式恢复。

基线镜像（全量 tar.zst）+ 每日增量（只含新增/修改的文件）+ 删除清单。
链状态存 state/snap_chain.json。清单损坏必须报错，绝不静默当空清单导致全量误判为删除。

内存安全：大清单差异用 sqlite3 临时库（磁盘 + 有上限的页缓存）流式比对，
几百万行清单不会同时把两份 dict 读进内存把机器 OOM 掉。
"""
import json, os, posixpath, shutil, sqlite3, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import nasutil  # noqa: E402

CHAIN = os.path.join(ROOT, "state", "snap_chain.json")
HIST = os.path.join(ROOT, "state", "snap_manifests")


def load_chain():
    try:
        with open(CHAIN, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_chain(c):
    os.makedirs(os.path.dirname(CHAIN), exist_ok=True)
    nasutil.atomic_write_json(CHAIN, c)


def _iter_manifest_lines(path):
    """流式产出清单中的合法 JSON dict；zstd 非零退出或任一行损坏立即抛 ValueError。"""
    real = os.path.realpath(path)
    cat = None
    if os.path.isfile(real):
        cmd = ["zstd", "-dc", "--", real]
    else:
        sc = path + ".parts.json"
        meta = None
        try:
            with open(sc, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            meta = None
        pmeta = []
        if isinstance(meta, dict) and isinstance(meta.get("parts"), list):
            pmeta = sorted([x for x in meta["parts"] if isinstance(x, dict)],
                           key=lambda x: int(x.get("index", 0)))
        paths = [os.path.join(os.path.dirname(real), os.path.basename(str(x.get("name") or "")))
                 for x in pmeta]
        if not paths or any(not os.path.isfile(q) for q in paths):
            raise ValueError("清单文件不存在：%s" % path)
        cat = subprocess.Popen(["cat"] + paths, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        cmd = ["zstd", "-dc", "-"]
    err_f = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdin=(cat.stdout if cat is not None else None),
                         stdout=subprocess.PIPE, stderr=err_f)
    if cat is not None:
        cat.stdout.close()
    buf = b""
    line_no = 0
    try:
        while True:
            chunk = p.stdout.read(4 << 20)
            if not chunk:
                break
            buf += chunk
            parts = buf.split(b"\n")
            buf = parts.pop()
            ready = []
            for raw in parts:
                if not raw.strip():
                    continue
                line_no += 1
                try:
                    r = json.loads(raw.decode("utf-8"))
                except Exception:
                    raise ValueError("清单第 %d 行 JSON 损坏（文件 %s）" % (line_no, path))
                if not isinstance(r, dict) or not isinstance(r.get("p"), str) or not r.get("p"):
                    raise ValueError("清单第 %d 行缺少有效 p 字段（文件 %s）" % (line_no, path))
                ready.append(r)
            # 先确认 zstd 退出码再交付本块数据（避免把损坏流的前半截当合法清单用）
            if p.poll() is not None and p.returncode != 0:
                break
            for r in ready:
                yield r
        rc = p.wait()
        if rc != 0:
            err_f.seek(0)
            err = err_f.read().decode("utf-8", "replace")[-300:]
            raise ValueError("清单解压失败(zstd rc=%s): %s" % (rc, err))
        if cat is not None:
            crc = cat.wait()
            if crc != 0:
                raise ValueError("清单分片读取失败(cat rc=%s): %s" % (crc, path))
        if buf.strip():
            line_no += 1
            try:
                r = json.loads(buf.decode("utf-8"))
            except Exception:
                raise ValueError("清单末尾第 %d 行 JSON 损坏（文件 %s）" % (line_no, path))
            if not isinstance(r, dict) or not isinstance(r.get("p"), str) or not r.get("p"):
                raise ValueError("清单末尾第 %d 行缺少有效 p 字段（文件 %s）" % (line_no, path))
            yield r
    finally:
        try:
            p.stdout.close()
        except Exception:
            pass
        if p.poll() is None:
            p.kill()
        p.wait()
        if cat is not None:
            try:
                if cat.poll() is None:
                    cat.kill()
                cat.wait()
            except Exception:
                pass
        err_f.close()


def read_manifest(path):
    """返回 {相对路径: (类型, 模式, 大小, mtime, uid, gid, 软链接目标)}；任何损坏或 zstd 失败都抛 ValueError。"""
    out = {}
    for r in _iter_manifest_lines(path):
        out[r["p"]] = (r.get("t"), r.get("m"), r.get("z"), r.get("mt"),
                        r.get("u"), r.get("g"), str(r.get("ln") or ""))
    return out


SKIP_PREFIX = tuple(x for x in os.environ.get(
    "SNAP_INC_SKIP",
    "thumb,mediasrv.transcode,.cache,tmp,@appmeta,"
    "@appshare/fn-deepseek-harness/自动备份网盘/state,"
    "@appshare/fn-deepseek-harness/自动备份网盘/logs,"
    "@appdata/nas2-115/data/state,@appdata/nas2-115/data/logs,"
    "@restore-,_sysbackup").split(",") if x.strip())

_PLAIN_PREFIXES = tuple(s for s in SKIP_PREFIX if not s.strip().endswith("-"))


def _clean_rel(rel):
    r = str(rel or "").replace("\\", "/").strip()
    while r.startswith("./"):
        r = r[2:]
    r = r.strip("/")
    return posixpath.normpath(r) if r else ""


def is_skipped(rel):
    """rel 为相对卷根的路径（不带 ./）。排除目录本身及其子项，目录名匹配 "." 不会被误当子路径。"""
    rn = _clean_rel(rel)
    if not rn:
        return False
    for raw in SKIP_PREFIX:
        s = raw.strip().strip("/")
        if not s:
            continue
        if s.endswith("-"):
            top = rn.split("/", 1)[0]
            if top.startswith(s):
                return True
        elif rn == s or rn.startswith(s + "/"):
            return True
    return False


def tar_excludes():
    """与 is_skipped 完全一致的全量 tar 排除参数（--anchored 锚定卷根，和 is_skipped 的顶层规则一致）。"""
    out = ["--anchored"]
    for raw in SKIP_PREFIX:
        s = raw.strip().strip("/")
        if not s:
            continue
        if s.endswith("-"):
            out.append("--wildcards")
            out.append("--exclude=./" + s + "*")
            out.append("--no-wildcards")
        else:
            out.append("--no-wildcards")
            out.append("--exclude=./" + s)
    return out


TAR_EXCLUDES = tar_excludes()


def diff(prev, cur):
    changed, deleted = [], []
    for p, v in cur.items():
        if is_skipped(p):
            continue
        old = prev.get(p)
        if old == v:
            continue
        changed.append(p)
    for p in prev:
        if is_skipped(p):
            continue
        if p not in cur:
            deleted.append(p)
    return sorted(changed), sorted(deleted)


def _load_table(con, table, path):
    sql = "INSERT OR REPLACE INTO %s (p,t,m,z,mt,u,g,ln) VALUES (?,?,?,?,?,?,?,?)" % table
    batch = []
    n = 0
    for r in _iter_manifest_lines(path):
        p = r["p"]
        if is_skipped(p):
            continue
        batch.append((p, r.get("t"), r.get("m"), r.get("z"), r.get("mt"),
                      r.get("u"), r.get("g"), str(r.get("ln") or "")))
        if len(batch) >= 20000:
            con.executemany(sql, batch)
            n += len(batch)
            batch = []
    if batch:
        con.executemany(sql, batch)
        n += len(batch)
    con.commit()
    return n


def diff_manifest_files(prev_path, cur_path, work_dir=None):
    """用磁盘上的 sqlite 临时库流式比对两份 zst 清单，返回 (changed, deleted)。

    峰值内存只与「变化的条目数 + 32MB 页缓存」有关，与清单总条数无关，避免 OOM。
    两份清单都会在算出 deleted 之前完整流式校验；任何损坏直接抛异常，绝不误删。
    """
    base_dir = None
    cands = [work_dir] if work_dir else [os.path.join(os.path.dirname(os.path.abspath(__file__)), "state")]
    for wd in cands:
        if not wd:
            continue
        try:
            os.makedirs(wd, exist_ok=True)
            if os.access(wd, os.W_OK):
                base_dir = wd
                break
        except Exception:
            continue
    tmpdir = tempfile.mkdtemp(prefix=".diffdb-", dir=base_dir)
    con = None
    try:
        con = sqlite3.connect(os.path.join(tmpdir, "diff.sqlite"))
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA temp_store=FILE")
        con.execute("PRAGMA cache_size=-32768")  # 页缓存上限 32MB
        con.execute("CREATE TABLE prev (p TEXT PRIMARY KEY, t TEXT, m INT, z INT, mt INT, u INT, g INT, ln TEXT) WITHOUT ROWID")
        con.execute("CREATE TABLE cur (p TEXT PRIMARY KEY, t TEXT, m INT, z INT, mt INT, u INT, g INT, ln TEXT) WITHOUT ROWID")
        _load_table(con, "prev", prev_path)
        _load_table(con, "cur", cur_path)
        changed = [
            row[0] for row in con.execute(
                "SELECT c.p FROM cur c LEFT JOIN prev p ON c.p = p.p "
                "WHERE p.p IS NULL OR c.t IS NOT p.t OR c.m IS NOT p.m "
                "OR c.z IS NOT p.z OR c.mt IS NOT p.mt "
                "OR c.u IS NOT p.u OR c.g IS NOT p.g OR c.ln IS NOT p.ln ORDER BY c.p")
        ]
        deleted = [
            row[0] for row in con.execute(
                "SELECT p.p FROM prev p LEFT JOIN cur c ON c.p = p.p "
                "WHERE c.p IS NULL ORDER BY p.p")
        ]
        return changed, deleted
    finally:
        if con is not None:
            con.close()
        shutil.rmtree(tmpdir, ignore_errors=True)


def pack_incremental(src, changed, out):
    """只把变化的相对路径打进 tar（双进程管道无 shell，统一 ./ 前缀，检查 tar 与 zstd 退出码）。"""
    src = os.path.abspath(src)
    out = os.path.abspath(out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fd, lst = tempfile.mkstemp(prefix=".snap-list-", dir=os.path.dirname(out))
    tmp_out = "%s.part.%d" % (out, os.getpid())
    t0 = time.time()
    try:
        # O(1) 内存流式写 NUL 清单（排序后相邻去重），不加 TAR_EXCLUDES 二次排除以确保包与清单严格一一对应
        written = 0
        last = None
        with os.fdopen(fd, "wb") as f:
            for p in sorted(changed):
                pn = _clean_rel(p)
                if not pn or pn.startswith("..") or pn == last or is_skipped(pn):
                    continue
                last = pn
                f.write(os.fsencode("./" + pn) + bytes([0]))
                written += 1
            f.flush()
            os.fsync(f.fileno())
        if written == 0:
            raise RuntimeError("增量清单为空，拒绝生成空增量包")
        with tempfile.TemporaryFile() as terr, tempfile.TemporaryFile() as zerr:
            tcmd = (["tar", "-C", src, "--xattrs", "--xattrs-exclude=system.trim_acl",
                    "--numeric-owner", "--no-recursion", "--null", "--verbatim-files-from",
                    "-cf", "-", "-T", lst])
            tp = subprocess.Popen(tcmd, stdout=subprocess.PIPE, stderr=terr)
            zp = subprocess.Popen(["zstd", "-3", "-T0", "-q", "-f", "-o", tmp_out],
                                  stdin=tp.stdout, stderr=zerr)
            tp.stdout.close()
            zrc = zp.wait()
            trc = tp.wait()
            terr.seek(0)
            zerr.seek(0)
            tmsg = terr.read().decode("utf-8", "replace")[-400:]
            zmsg = zerr.read().decode("utf-8", "replace")[-300:]
        # GNU tar 遇到读取过程中变化的文件返回 1（警告），不算归档损坏；2 才是真错误
        if trc not in (0, 1) or zrc != 0:
            raise RuntimeError("增量打包失败 (tar rc=%s, zstd rc=%s): %s %s" % (trc, zrc, tmsg, zmsg))
        os.replace(tmp_out, out)
        return os.path.getsize(out), round(time.time() - t0, 1), tmsg if trc == 1 else ""
    finally:
        for p in (lst, tmp_out):
            try:
                if os.path.exists(p):
                    os.unlink(p)
            except OSError:
                pass


def save_manifest_copy(vol, man):
    os.makedirs(HIST, exist_ok=True)
    dst = os.path.join(HIST, "%s.manifest.jsonl.zst" % vol)
    tmp = "%s.tmp.%d.%d" % (dst, os.getpid(), int(time.time() * 1000) % 100000)
    with open(os.path.realpath(man), "rb") as f, open(tmp, "wb") as g:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            g.write(b)
        g.flush()
        os.fsync(g.fileno())
    os.replace(tmp, dst)
    return dst


def prev_manifest(vol):
    p = os.path.join(HIST, "%s.manifest.jsonl.zst" % vol)
    return p if os.path.exists(p) else None
