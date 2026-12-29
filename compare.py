#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对 NAS 本地目录与 115 云端文件列表（数量 + 大小 + 远端 sha 可用时比 sha）。

可信度铁律：
1. 永远以本轮实时读取的 115 目录列表为准，绝不直接采信 sync 自述的 remote_index.json 快照
   （否则「本地删了/云端没传上，但 sync 自述有」会被误判为一致）。
2. 只统计普通非软链接文件（与 sync_direct.py 完全一致），软链接/FIFO/socket 不计入也不误报缺失。
3. counts.missing / counts.differ 永远是真实完整计数；明细列表最多 500 条，截断时 truncated=True，
   调用方用 counts 拿总数、用 truncated 判断明细是否不全。
4. 机器可判结论：item.ok / item.failed / item.verdict 与顶层 ok；done 表示核对流程是否跑完
   （远端没有目录但本地文件数已查清 = done=True, ok=False；被风控打断 = done=False, blocked=True）。
5. main() 返回 None；进程退出码由 __main__ 读 OUT 决定：0 一致 / 3 有差异 / 2 风控 / 1 异常或未跑完。
6. 所有派生状态文件（compare_progress.json / .compare.lock）跟随 OUT 所在目录，保证测试隔离。
"""
import fcntl
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sync_direct import (  # noqa: E402
    Api, Blocked, cfg, target_parts, CK, blocked_left, set_blocked, log, sha1_file,
)
import nasutil  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "state", "compare.json")
PRG = os.path.join(ROOT, "state", "compare_progress.json")
CK = CK
WORKERS = max(1, min(4, int(os.environ.get("CMP_WORKERS", "2") or 2)))
CMP_SNAPSHOT_TTL = int(os.environ.get("CMP_SNAPSHOT_TTL", "0") or 0)  # 保留兼容参数；不再用快照替代实时核对
DETAIL_LIMIT = 500
LAST_EXIT = None

PHASE_LABEL = {
    "start": "准备中", "walk": "扫描本地目录", "resolve": "读取云端目录",
    "compare": "逐文件比对", "done": "已完成", "aborted": "已中止",
    "blocked": "风控中止", "error": "核对异常",
}


def _state_dir():
    return os.path.dirname(os.path.abspath(OUT)) or os.path.join(ROOT, "state")


def _prg_path():
    return os.path.join(_state_dir(), "compare_progress.json")


def cfg_excludes(c):
    import re
    return [x.strip() for x in re.split(r"[,\s]+", c.get("EXCLUDES", "") or "") if x.strip()]


class Excluder:
    def __init__(self, patterns):
        import fnmatch as _fn
        self.fn = _fn
        self.pats = [p.rstrip("/") for p in patterns if p]
        self.self_roots = {os.path.realpath(os.path.dirname(os.path.abspath(__file__)))}
        if os.path.isdir("/vol1/@appdata/nas2-115"):
            self.self_roots.add(os.path.realpath("/vol1/@appdata/nas2-115"))

    def skip_name(self, rel):
        b = str(rel or "").replace("\\", "/").strip("/")
        if not b or b == ".":
            return False
        segs = b.split("/")
        for p in self.pats:
            p = p.strip()
            if p.startswith("./"):
                p = p[2:]
            if "/" in p:
                if b == p or b.startswith(p + "/"):
                    return True
            else:
                for seg in segs:
                    if seg == p:
                        return True
                    if ("*" in p or "?" in p) and self.fn.fnmatch(seg, p):
                        return True
        return False

    def is_self(self, full):
        try:
            rp = os.path.realpath(full)
        except Exception:
            return False
        return any(rp == sr or rp.startswith(sr + os.sep) for sr in self.self_roots)


def is_skip(name):
    """兼容外部调用（默认排除规则）。"""
    return Excluder(cfg_excludes(cfg())).skip_name(name)


class Progress:
    def __init__(self, files_total=0):
        self.lock = threading.Lock()
        self.d = {
            "running": True, "ts": time.time(), "start_ts": time.time(),
            "phase": "start", "phase_label": PHASE_LABEL["start"], "msg": "",
            "pct": 0.0, "elapsed": 0, "eta": 0,
            "walk_dirs": 0, "walk_files": 0,
            "list_done": 0, "list_total": 0, "dirs_total": 0,
            "files_done": 0, "files_total": int(files_total or 0),
            "counts": {"match": 0, "missing": 0, "differ": 0},
            "current": "", "src": "", "src_i": 0, "src_n": 0,
        }
        self._last_write = 0.0

    def update(self, min_interval=0.4, **kw):
        with self.lock:
            self.d.update(kw)
            self.d["ts"] = time.time()
            self.d["elapsed"] = int(time.time() - self.d["start_ts"])
            now = time.time()
            if now - self._last_write < min_interval and self.d.get("running"):
                return
            self._last_write = now
            self._write_unlocked()

    def finish(self, phase, msg="", pct=None):
        with self.lock:
            self.d.update({
                "running": False, "phase": phase, "phase_label": PHASE_LABEL.get(phase, phase),
                "msg": msg, "eta": 0, "ts": time.time(),
                "elapsed": int(time.time() - self.d["start_ts"]),
            })
            if pct is not None:
                self.d["pct"] = pct
            self._last_write = time.time()
            self._write_unlocked()

    def _write_unlocked(self):
        try:
            nasutil.atomic_write_json(_prg_path(), self.d)
        except Exception:
            pass


class Index:
    """按 cid 缓存 115 目录索引（本轮核对内有效，线程安全）。
    items 返回目录项含 s=None 与文件项 s=int；index(cid) 兼容 FakeApi 的 {name: (cid, size)}。
    """
    def __init__(self, api):
        self.api = api
        self.cache = {}
        self.multi = {}
        self.locks = {}
        self.glock = threading.Lock()
        self.fetched = 0

    def _lock_for(self, cid):
        with self.glock:
            if cid not in self.locks:
                self.locks[cid] = threading.Lock()
            return self.locks[cid]

    def get(self, cid):
        cid = int(cid)
        if cid in self.cache:
            return self.cache[cid]
        lk = self._lock_for(cid)
        with lk:
            if cid in self.cache:
                return self.cache[cid]
            raw = self.api.items(cid)
            m = {}
            multi = {}
            for it in raw or []:
                n = it.get("n") or it.get("name")
                if not n:
                    continue
                c = int(it.get("cid") or it.get("id") or 0)
                s = it.get("s")
                if s is None and ("size" in it) and it.get("size") is not None and "s" not in it:
                    s = it.get("size")
                sz = -1 if s is None else int(s)
                sha = str(it.get('sha') or it.get('sha1') or '').strip().lower()
                if not (len(sha) == 40 and all(ch in '0123456789abcdef' for ch in sha)):
                    sha = ''
                m[n] = (c, sz, sha)
                multi.setdefault(n, []).append((c, sz, sha))
            self.cache[cid] = m
            self.multi[cid] = multi
            with self.glock:
                self.fetched += 1
            return m


def local_files(src, excl, prg=None):
    """扫描本地普通非软链接文件，返回 ({rel_path_posix: (size, full_path)}, 目录数, 错误列表)。"""
    out = {}
    ndirs = 0
    errs = []
    def _onerr(e):
        errs.append(str(e))
    for bd, dirs, files in os.walk(src, onerror=_onerr):
        rel_d = os.path.relpath(bd, src)
        keep = []
        for d in sorted(dirs):
            r = d if rel_d == "." else rel_d.replace(os.sep, "/") + "/" + d
            full_d = os.path.join(bd, d)
            if excl.skip_name(r) or os.path.islink(full_d) or excl.is_self(full_d):
                continue
            keep.append(d)
        dirs[:] = keep
        ndirs += 1
        for fn in files:
            r = fn if rel_d == "." else rel_d.replace(os.sep, "/") + "/" + fn
            full = os.path.join(bd, fn)
            if excl.skip_name(r) or not nasutil.is_regular_nonlink(full):
                continue
            try:
                sz = os.lstat(full).st_size
            except OSError:
                continue
            out[r] = (sz, full)
        if prg is not None and (ndirs % 50 == 0):
            prg.update(phase="walk", walk_dirs=ndirs, walk_files=len(out), current=bd)
    return out, ndirs, errs


def _sha_cache_path():
    return os.path.join(_state_dir(), 'compare_sha_cache.json')


def _load_sha_cache():
    out = {}
    # 复用 sync_direct 的 local_hashes.json，避免首次核对把几百 GB 重复哈希一遍
    for p in (os.path.join(_state_dir(), 'local_hashes.json'), _sha_cache_path()):
        try:
            with open(p, encoding='utf-8') as f:
                d = json.load(f)
            if isinstance(d, dict):
                out.update(d)
        except Exception:
            pass
    return out


def local_sha1(full, size, cache, used):
    try:
        st = os.lstat(full)
    except OSError:
        return ''
    rec = cache.get(full)
    if isinstance(rec, dict) and rec.get('size') == size and rec.get('mtime_ns') == st.st_mtime_ns and rec.get('sha1'):
        used[full] = rec
        return rec['sha1']
    try:
        h = sha1_file(full)
    except Exception:
        return ''
    rec = {'size': int(size), 'mtime_ns': int(st.st_mtime_ns), 'sha1': h}
    cache[full] = rec
    used[full] = rec
    return h


def save_out(data):
    nasutil.atomic_write_json(OUT, data)


def _save_sha_caches(sha_used):
    """把已算出的 SHA1 缓存定期落盘，进程中断也不丢进度（下一轮不用重读几百 GB）。"""
    try:
        nasutil.atomic_write_json(_sha_cache_path(), sha_used)
        # 与 sync_direct 共享哈希缓存，下一轮同步/核对都不必重新读盘
        nasutil.atomic_write_json(os.path.join(_state_dir(), 'local_hashes.json'), sha_used)
    except Exception:
        pass


def main():
    global LAST_EXIT
    os.makedirs(_state_dir(), exist_ok=True)
    lf = open(os.path.join(_state_dir(), ".compare.lock"), "w")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lf.close()
        log("已有另一个核对进程在运行，本次退出")
        LAST_EXIT = 0
        return None

    c = cfg()
    excl = Excluder(cfg_excludes(c))
    t0 = time.time()
    sources = [x.strip() for x in (c.get("SOURCE_DIRS") or "").replace(",", "\n").splitlines() if x.strip()]
    prg = Progress(0)
    prg.update(phase="start", phase_label=PHASE_LABEL["start"], msg="开始核对")

    left = blocked_left()
    if left > 0:
        data = {
            "ts": time.strftime("%F %T"), "ts_epoch": time.time(), "done": False,
            "blocked": True, "ok": False, "partial": False, "sources": [],
            "note": "115 风控冷却中（剩余约 %d 分钟），本次未核对" % ((left + 59) // 60),
            "running": False,
        }
        try:
            save_out(data)
        except Exception:
            pass
        prg.finish("blocked", data["note"], pct=0.0)
        log(data["note"])
        lf.close()
        LAST_EXIT = 2
        return None

    results = []
    done_flag = True
    blocked_flag = False
    fatal_msg = ""
    sha_cache = _load_sha_cache()
    sha_used = {}
    last_cache_save = [time.time()]

    try:
        api = Api(CK)
        idx = Index(api)
        root_parts = target_parts(c) or ["NAS备份"]

        # 解析源根目录在远端的 cid（要求每一步都是目录 s==-1，不能把同名文件当目录）
        root_cid = None
        root_err = None
        try:
            pc = 0
            for p in root_parts:
                ent = idx.get(pc).get(p)
                if not ent or ent[1] != -1 or not ent[0]:
                    root_cid = None
                    break
                pc = int(ent[0])
            root_cid = pc if root_parts else None
        except Blocked:
            raise
        except Exception as e:
            root_err = str(e)[:120]

        # 先扫描全部本地目录以便给出真实 files_total / 目录总数
        local_scans = []
        for i, src in enumerate(sources):
            if not os.path.isdir(src):
                local_scans.append((src, None, 0))
                continue
            lfmap, ndirs, lerrs = local_files(src, excl, prg=prg)
            local_scans.append((src, lfmap, ndirs, lerrs))
        total_local_files = sum(len(m or {}) for _s, m, _n, _e in local_scans)
        total_local_dirs = sum(n for _s, _m, n, _e in local_scans)
        prg.update(phase="resolve", walk_dirs=total_local_dirs, walk_files=total_local_files,
                   files_total=total_local_files, list_total=max(1, len(sources)), list_done=0,
                   dirs_total=total_local_dirs)

        for si, (src, lfmap, ndirs, lerrs) in enumerate(local_scans):
            src_bn = os.path.basename(src.rstrip("/")) or "root"
            base_parts = root_parts + [src_bn]
            base_label = "/".join(base_parts)
            item = {
                "src": src, "target": "115open/" + base_label, "cid": 0,
                "local_files": len(lfmap or {}) if lfmap is not None else 0,
                "local_bytes": sum(v[0] for v in (lfmap or {}).values()),
                "counts": {"match": 0, "missing": 0, "differ": 0},
                "new_files": [], "differ_files": [],
                "truncated": False, "done": False, "ok": False, "failed": 0, "verdict": "error",
                "error": "", "note": "", "seconds": 0,
            }
            results.append(item)
            st_src = time.time()
            prg.update(src=src, src_i=si + 1, src_n=len(sources))

            if lfmap is None:
                item["error"] = "本地源目录不存在或不可读"
                item["note"] = item["error"]
                item["seconds"] = round(time.time() - st_src, 2)
                done_flag = False
                prg.update(list_done=si + 1)
                continue

            if lerrs:
                item["local_errors"] = len(lerrs)
                item["error"] = "%d 个本地目录读取失败，无法给出可信结论: %s" % (len(lerrs), lerrs[0][:120])
                item["note"] = item["error"]
                item["done"] = False
                item["ok"] = False
                item["verdict"] = "error"
                item["seconds"] = round(time.time() - st_src, 2)
                done_flag = False
                prg.update(list_done=si + 1)
                continue

            if root_cid is None:
                # 远端连备份根目录都没有：本地全部文件都是待上传（真实全量计数）
                for r, (sz, _f) in sorted(lfmap.items()):
                    item["counts"]["missing"] += 1
                    if len(item["new_files"]) < DETAIL_LIMIT:
                        item["new_files"].append({"path": r, "size": sz})
                    item["failed"] += 1
                item["truncated"] = item["counts"]["missing"] > len(item["new_files"])
                item["note"] = "云端备份根目录不存在（尚未同步到该位置），全部 %d 个本地文件待上传" % len(lfmap)
                if root_err:
                    item["note"] += "；读取根目录出错：" + root_err
                    item["error"] = root_err
                item["done"] = not bool(root_err)
                item["ok"] = False
                item["verdict"] = "error" if item["error"] else "diff"
                item["seconds"] = round(time.time() - st_src, 2)
                if root_err:
                    done_flag = False
                prg.update(list_done=si + 1, files_done=prg.d.get("files_done", 0) + len(lfmap),
                           counts=dict(item["counts"]))
                save_out({
                    "ts": time.strftime("%F %T"), "ts_epoch": time.time(),
                    "done": False, "partial": True, "blocked": False, "ok": False,
                    "sources": results, "running": True,
                })
                continue

            # 收集远端文件映射（相对于源目录的 rel -> size）；只把 s==-1 当目录
            remote_files = {}
            remote_all = {}
            try:
                # 解析该源根目录远端 cid（不存在则 remote_files 为空）
                pc = root_cid
                src_remote_cid = None
                src_missing = False
                for p in base_parts[len(root_parts):]:
                    ent = idx.get(pc).get(p)
                    if not ent or ent[1] != -1 or not ent[0]:
                        src_missing = True
                        break
                    pc = int(ent[0])
                if not src_missing:
                    src_remote_cid = pc
                    item["cid"] = src_remote_cid

                queue = [(src_remote_cid, "")] if src_remote_cid else []
                dirs_seen = 0
                while queue:
                    cid_q, rel_q = queue.pop(0)
                    dirs_seen += 1
                    m = idx.get(cid_q)
                    prg.update(current=(rel_q or src_bn),
                               msg="已读取云端目录 %d 个" % dirs_seen)
                    for n, ent in m.items():
                        r = (rel_q + "/" + n) if rel_q else n
                        if excl.skip_name(r):
                            continue
                        if ent[1] == -1 and ent[0]:
                            queue.append((int(ent[0]), r))
                        elif ent[1] != -1:
                            remote_files[r] = (int(ent[1]), ent[2] if len(ent) > 2 else "")
                            ents = (idx.multi.get(cid_q) or {}).get(n) or [ent]
                            files = [(int(e[1]), e[2] if len(e) > 2 else "") for e in ents if int(e[1]) != -1]
                            if files:
                                remote_all[r] = files
            except Blocked:
                raise
            except Exception as e:
                item["error"] = "读取云端目录失败: %s" % str(e)[:120]
                item["note"] = item["error"]
                item["done"] = False
                item["ok"] = False
                item["seconds"] = round(time.time() - st_src, 2)
                done_flag = False
                prg.update(list_done=si + 1)
                continue

            # 逐文件比对
            match = missing = differ = 0
            done_n = 0
            for r, (lsz, _f) in sorted(lfmap.items()):
                if r in remote_all:
                    entries = remote_all[r]
                    same = False
                    lsha = None
                    for rsz0, rsha0 in entries:
                        if rsz0 != lsz:
                            continue
                        if rsha0:
                            if lsha is None:
                                lsha = local_sha1(_f, lsz, sha_cache, sha_used)
                            if lsha and lsha == rsha0:
                                same = True
                                break
                        else:
                            same = True
                            break
                    rsz = next((x[0] for x in entries if x[0] == lsz), entries[0][0])
                    if same:
                        match += 1
                    else:
                        differ += 1
                        if len(item["differ_files"]) < DETAIL_LIMIT:
                            item["differ_files"].append({"path": r, "local": lsz, "remote": rsz})
                else:
                    missing += 1
                    if len(item["new_files"]) < DETAIL_LIMIT:
                        item["new_files"].append({"path": r, "size": lsz})
                done_n += 1
                if done_n % 50 == 0 or done_n == len(lfmap):
                    prev_checked = sum(x["counts"]["match"] + x["counts"]["missing"] + x["counts"]["differ"]
                                       for x in results[:-1])
                    checked_now = prev_checked + done_n
                    eta = 0
                    if total_local_files and checked_now >= 20 and checked_now < total_local_files:
                        rate_f = checked_now / max(0.001, time.time() - t0)
                        eta = int((total_local_files - checked_now) / rate_f) if rate_f > 0 else 0
                    prg.update(
                        phase="compare", phase_label=PHASE_LABEL["compare"],
                        src=src, src_i=si + 1, src_n=len(local_scans),
                        msg="正在比对 %s" % src_bn,
                        files_done=checked_now, files_total=total_local_files,
                        pct=(min(1.0, float(checked_now) / total_local_files) if total_local_files else 1.0),
                        current=(src_bn + "/" + r),
                        counts={"match": sum(x["counts"]["match"] for x in results[:-1]) + match,
                                "missing": sum(x["counts"]["missing"] for x in results[:-1]) + missing,
                                "differ": sum(x["counts"]["differ"] for x in results[:-1]) + differ},
                        eta=eta,
                    )
                    if time.time() - last_cache_save[0] >= 60:
                        _save_sha_caches(sha_used)
                        last_cache_save[0] = time.time()

            item["counts"] = {"match": match, "missing": missing, "differ": differ}
            item["failed"] = missing + differ
            item["truncated"] = (missing > len(item["new_files"])) or (differ > len(item["differ_files"]))
            item["done"] = True
            item["ok"] = (item["failed"] == 0)
            item["verdict"] = "pass" if item["ok"] else "diff"
            item["seconds"] = round(time.time() - st_src, 2)
            if missing and root_parts and not remote_files and not item.get("cid"):
                item["note"] = "云端尚无该源目录，全部 %d 个本地文件待上传" % missing
            elif missing or differ:
                item["note"] = "一致 %d，待上传 %d，不一致 %d" % (match, missing, differ)
            else:
                item["note"] = "全部一致（%d 个文件）" % match
            prg.update(files_done=min(total_local_files, sum(x["counts"]["match"] + x["counts"]["missing"] + x["counts"]["differ"] for x in results)),
                       list_done=si + 1,
                       pct=(min(1.0, float(sum(x["local_files"] for x in results)) / total_local_files) if total_local_files else 1.0),
                       counts={"match": sum(x["counts"]["match"] for x in results),
                               "missing": sum(x["counts"]["missing"] for x in results),
                               "differ": sum(x["counts"]["differ"] for x in results)})
            # 每完成一个源目录落一次中间结果，进程被杀/中断也能看到已完成部分
            save_out({
                "ts": time.strftime("%F %T"), "ts_epoch": time.time(),
                "done": False, "partial": True, "blocked": False,
                "ok": False, "sources": results, "running": True,
                "note": "核对进行中（已完成 %d/%d 个源目录）" % (si + 1, len(sources)),
            })

    except Blocked as e:
        blocked_flag = True
        done_flag = False
        fatal_msg = "115 风控中止核对：%s（已写入冷却）" % str(e)[:120]
        try:
            set_blocked(120)
        except Exception:
            pass
        for it in results:
            if not it.get("done") and not it.get("error"):
                it["done"] = False
                it["ok"] = False
                it["error"] = "风控中断，未核对完"
                it["verdict"] = "error"
        log(fatal_msg)
    except Exception as e:
        import traceback
        done_flag = False
        fatal_msg = "核对异常中止：%s" % str(e)[:150]
        log(fatal_msg + "\n" + traceback.format_exc()[-800:])
    finally:
        try:
            lf.close()
        except Exception:
            pass

    all_ok = bool(results) and done_flag and not blocked_flag and all(x.get("ok") for x in results)
    bad_dirs = sum(1 for x in results if x.get("error"))
    note = fatal_msg
    if not note:
        tot_m = sum(x["counts"]["missing"] for x in results)
        tot_d = sum(x["counts"]["differ"] for x in results)
        tot_ok = sum(x["counts"]["match"] for x in results)
        note = ("核对完成：匹配 %d，待上传 %d，不一致 %d" % (tot_ok, tot_m, tot_d)) if done_flag else "核对未完成"
        if bad_dirs:
            note += "；%d 个目录读取失败" % bad_dirs

    data = {
        "ts": time.strftime("%F %T"), "ts_epoch": time.time(),
        "done": bool(done_flag and not blocked_flag), "partial": (bad_dirs > 0 or (done_flag is False and bool(results))),
        "blocked": bool(blocked_flag), "skipped": bool(blocked_flag and not results),
        "ok": bool(all_ok), "sources": results, "note": note,
        "elapsed": int(time.time() - t0), "running": False,
    }
    try:
        save_out(data)
    except Exception as se:
        log("写 compare.json 失败: %s" % se)
    LAST_EXIT = exit_code_for(data)
    _save_sha_caches(sha_used)

    end_phase = "blocked" if blocked_flag else ("done" if data["done"] else "error")
    prg.finish(end_phase, note, pct=(1.0 if data["done"] else prg.d.get("pct", 0.0)))
    log(note)
    return None


def exit_code_for(data):
    if not isinstance(data, dict):
        return 1
    if data.get("blocked"):
        return 2
    if not data.get("done"):
        return 1
    return 0 if data.get("ok") else 3


if __name__ == "__main__":
    main()
    if LAST_EXIT is not None:
        raise SystemExit(LAST_EXIT)
    try:
        with open(OUT, encoding="utf-8") as _f:
            raise SystemExit(exit_code_for(json.load(_f)))
    except SystemExit:
        raise
    except Exception:
        raise SystemExit(1)
