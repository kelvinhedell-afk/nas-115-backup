#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对本地源目录与 115 备份目录（115 官方接口，按目录批量并发比对）

相比旧版：
- 每个远程目录只请求一次（旧版为了解析子目录 cid 会把父目录再列一遍）
- 按层级并发（默认 2 线程，受 115 接口 0.35s 间隔限制），网络等待重叠
- 失败自动重试 + 退避

实时进度：把「现在到哪一步 / 哪个文件 / 还剩多久」写进
state/compare_progress.json（界面 2 秒拉一次），并在 state/activity.jsonl
留下开始 / 阶段切换 / 心跳 / 完成 / 中止等活动记录。
"""
import fnmatch, json, os, sys, time, datetime
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
import activity
from sync_direct import Api, Blocked, blocked_left, set_blocked, cfg, target_parts, CK

OUT = os.path.join(ROOT, "state", "compare.json")
PRG = os.path.join(ROOT, "state", "compare_progress.json")
WORKERS = int(os.environ.get("CMP_WORKERS", "2"))
SRC = "compare"

PHASE_LABEL = {
    "start": "准备核对",
    "walk": "扫描本地文件",
    "resolve": "读取 115 目录结构",
    "compare": "逐个文件比对",
    "done": "核对完成",
    "blocked": "115 风控中止",
    "aborted": "已中止",
}


def hms(sec):
    try:
        sec = int(sec)
    except Exception:
        return "—"
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分 %d 秒" % (sec // 60, sec % 60)
    return "%d 时 %d 分" % (sec // 3600, (sec % 3600) // 60)


class Progress:
    """把核对进度写成机器可读的 JSON，供 WebUI 实时刷新。"""

    def __init__(self, src_n=1):
        self.started = time.time()
        self.last_write = 0.0
        self.last_beat = 0.0
        self.d = {
            "ts": "", "running": True, "phase": "start", "phase_label": PHASE_LABEL["start"],
            "src": "", "src_i": 0, "src_n": max(1, int(src_n or 1)), "current": "",
            "walk_dirs": 0, "walk_files": 0,
            "dirs_total": 0, "dirs_done": 0,
            "list_total": 0, "list_done": 0,
            "files_total": 0, "files_done": 0,
            "counts": {"match": 0, "missing": 0, "differ": 0},
            "elapsed": 0.0, "eta": None, "pct": 0.0, "msg": "",
            "phase_started": time.time(),
        }
        self.write(force=True)

    def set_pct(self, inner):
        n = max(1, int(self.d.get("src_n") or 1))
        i = max(1, int(self.d.get("src_i") or 1))
        inner = max(0.0, min(1.0, float(inner or 0)))
        self.d["pct"] = round(min(1.0, ((i - 1) + inner) / n), 4)

    def frac(self, done, total):
        try:
            total = float(total or 0)
            done = float(done or 0)
        except Exception:
            return 0.0
        if total <= 0:
            return 0.0
        return done / total

    def calc_eta(self, done, total):
        ps = self.d.get("phase_started") or self.started
        el = time.time() - ps
        try:
            done = float(done); total = float(total)
        except Exception:
            return None
        if done < 3 or total <= done or el < 2:
            return None
        rate = done / el
        if rate <= 0:
            return None
        return int((total - done) / rate)

    def phase(self, ph, **kw):
        self.d.update(kw)
        self.d["phase"] = ph
        self.d["phase_label"] = PHASE_LABEL.get(ph, ph)
        self.d["phase_started"] = time.time()
        self.write(force=True)

    def update(self, force=False, **kw):
        self.d.update(kw)
        self.d["elapsed"] = round(time.time() - self.started, 1)
        self.write(force=force)

    def beat(self, every=120):
        """长任务心跳：每 2 分钟往活动流写一条，活动流里能看出它在动。"""
        t = time.time()
        if t - self.last_beat < every:
            return
        self.last_beat = t
        d = self.d
        msg = "进度 %d%% · %s" % (int((d.get("pct") or 0) * 100), d.get("phase_label") or "")
        if d.get("phase") == "compare" and d.get("files_total"):
            msg += " · 已比对 %d/%d 个文件" % (d.get("files_done") or 0, d.get("files_total") or 0)
        elif d.get("phase") == "resolve" and (d.get("list_total") or d.get("dirs_total")):
            msg += " · 已读 %d/%d 个目录" % (d.get("list_done") or d.get("dirs_done") or 0,
                                            d.get("list_total") or d.get("dirs_total") or 0)
        if d.get("eta"):
            msg += " · 预计还需 " + hms(d["eta"])
        if d.get("current"):
            msg += " · " + str(d["current"])[-90:]
        activity.emit(SRC, "核对进行中", msg, "info")

    def write(self, force=False):
        t = time.time()
        if not force and t - self.last_write < 0.5:
            return
        self.last_write = t
        self.d["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self.d["elapsed"] = round(t - self.started, 1)
        try:
            os.makedirs(os.path.dirname(PRG), exist_ok=True)
            tmp = PRG + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False)
            os.replace(tmp, PRG)
        except Exception:
            pass

    def finish(self, phase="done", msg="", **kw):
        self.d.update(kw)
        self.d["running"] = False
        self.d["phase"] = phase
        self.d["phase_label"] = PHASE_LABEL.get(phase, phase)
        self.d["eta"] = 0
        if msg:
            self.d["msg"] = str(msg)[:300]
        self.write(force=True)


def save(results, done=True, total=0, extra=None):
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "done": done, "done_count": len(results), "total": total, "sources": results}
    if extra:
        data.update(extra)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)


class Index:
    """目录索引缓存：cid -> {name: (child_cid, size)}"""
    def __init__(self, api, workers=WORKERS):
        self.api = api
        self.workers = workers
        self.cache = {}
        self.lock = {}
        self.fetched = 0
        self.on_get = None   # 每列完一个 115 目录回调一次，用于实时进度

    def get(self, cid):
        if cid in self.cache:
            return self.cache[cid]
        items = self.api.items(cid)
        m = {}
        for it in items:
            child = int(it.get("cid") or 0)
            size = -1 if it.get("s") is None else int(it.get("s") or 0)
            m[it["n"]] = (child, size)
        self.cache[cid] = m
        self.fetched += 1
        if self.on_get:
            try:
                self.on_get(self.fetched)
            except Exception:
                pass
        # 每列 100 个目录打一行，慢的时候（115 限速 0.35s/次）也能在日志里看到在动
        if self.fetched % 100 == 0:
            print("[%s] 已列 115 目录 %d 个（接口间隔 %.2fs）" % (
                time.strftime("%H:%M:%S"), self.fetched, self.api.gap), flush=True)
        return m

    def prefetch(self, cids):
        todo = [c for c in cids if c not in self.cache]
        if not todo:
            return
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            list(ex.map(self.get, todo))


def local_dirs(src_root, skip, cb=None):
    """返回 {相对路径元组: [文件名...]}；cb(目录数, 文件数, 当前路径) 用于实时进度"""
    out = {}
    nd = nf = 0
    for bd, dirs, names in os.walk(src_root):
        dirs[:] = [d for d in dirs if not skip(d)]
        rel = os.path.relpath(bd, src_root)
        sub = () if rel == "." else tuple(p for p in rel.split(os.sep) if p)
        out[sub] = names
        nd += 1
        nf += len(names)
        if cb:
            try:
                cb(nd, nf, bd)
            except Exception:
                pass
    return out


def main():
    t_all = time.time()
    left = blocked_left()
    if left > 0:
        msg = "115 风控冷却中，还剩 %d 分钟，稍后再核对" % (left // 60)
        try:
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "done": False,
                           "skipped": True, "blocked": True, "msg": msg, "sources": []},
                          f, ensure_ascii=False)
        except Exception:
            pass
        try:
            p0 = Progress(1)
            p0.finish("blocked", msg)
        except Exception:
            pass
        activity.emit(SRC, "核对跳过", msg, "warn")
        print(msg)
        return
    c = cfg()
    api = Api(json.load(open(CK, encoding="utf-8")))
    idx = Index(api)
    base = target_parts(c["TARGET_ROOT"])
    pats = [x for x in c["EXCLUDES"].split() if x]
    sources = [x.strip() for x in c["SOURCE_DIRS"].splitlines() if x.strip()]

    def skip(n):
        return any(fnmatch.fnmatch(n, p) for p in pats)

    prg = Progress(len(sources) or 1)
    activity.emit(SRC, "开始核对",
                  "共 %d 个源目录：%s" % (len(sources), "、".join(
                      os.path.basename(s.rstrip("/")) or s for s in sources)), "info")

    # 复用同步刚写下的远程索引（默认 15 分钟内有效），避免重复列 115
    snap = None
    snap_ts = 0
    try:
        with open(os.path.join(ROOT, "state", "remote_index.json"), encoding="utf-8") as f:
            d = json.load(f)
        if time.time() - float(d.get("ts") or 0) < int(os.environ.get("CMP_SNAPSHOT_TTL", "900")):
            snap = d.get("index") or {}
            snap_ts = float(d.get("ts") or 0)
    except Exception:
        snap = None

    SNAP_ACC = []
    results = []
    try:
        for si, src in enumerate(sources, 1):
            t0 = time.time()
            sname = os.path.basename(src.rstrip("/")) or src
            item = {"src": src, "dst": "/" + "/".join(base + [sname])}
            prg.update(force=True, src=src, src_i=si, current="", walk_dirs=0, walk_files=0,
                       dirs_total=0, dirs_done=0, list_total=0, list_done=0,
                       files_total=0, files_done=0,
                       counts={"match": 0, "missing": 0, "differ": 0}, eta=None, msg="")
            prg.set_pct(0)
            if not os.path.isdir(src):
                item["error"] = "源目录不存在或无权限"
                results.append(item)
                save(results, False, len(sources))
                activity.emit(SRC, "目录跳过", "%s：源目录不存在或无权限" % src, "warn")
                continue
            lf = lb = match = differ = 0
            missing = []
            differ_files = []
            err = ""
            try:
                root_parts = base + [sname]
                prg.phase("walk", current=src, msg="正在扫描本地目录")
                load = local_dirs(src, skip, cb=lambda nd, nf, cur: prg.update(
                    walk_dirs=nd, walk_files=nf, current=cur))
                prg.update(force=True, walk_dirs=len(load), current="")
                # 1) 解析根目录 cid（只走父级，通常 1~2 层）
                parent = 0
                root_cid = None
                for i in range(len(root_parts)):
                    name = root_parts[i]
                    m = idx.get(parent)
                    if name not in m:
                        parent = None
                        break
                    parent = m[name][0]
                    if i == len(root_parts) - 1:
                        root_cid = parent
                if not root_cid:
                    prg.phase("compare", current="", msg="115 上没有对应目录，全部计为待上传")
                    for sub in sorted(load.keys()):
                        for n in load[sub]:
                            if skip(n):
                                continue
                            try:
                                sz = os.path.getsize(os.path.join(src, *sub, n)) if sub else os.path.getsize(os.path.join(src, n))
                            except Exception:
                                continue
                            lf += 1; lb += sz
                            if len(missing) < 500:
                                missing.append({"path": "/".join(sub + (n,)), "size": sz})
                    item.update({"local_files": lf, "local_bytes": lb,
                                 "counts": {"match": 0, "missing": len(missing), "differ": 0},
                                 "new_files": missing[:500], "note": "115 上没有对应目录",
                                 "seconds": round(time.time() - t0, 1), "error": err})
                    results.append(item)
                    save(results, False, len(sources))
                    prg.set_pct(1.0)
                    prg.update(force=True, counts={"match": 0, "missing": len(missing), "differ": 0},
                               files_done=lf, files_total=lf)
                    activity.emit(SRC, "目录核对完成", "%s：115 上没有这个目录，%d 个文件待上传（%.1f 秒）"
                                  % (sname, len(missing), time.time() - t0), "warn")
                    continue
                # 2) 按层级解析所有子目录 cid，并并发预取索引
                cid_of = {(): root_cid}
                by_depth = {}
                for sub in load:
                    by_depth.setdefault(len(sub), []).append(sub)
                n_subs = sum(len(v) for k, v in by_depth.items() if k > 0)
                prg.phase("resolve", dirs_total=n_subs, dirs_done=0,
                          list_total=n_subs, list_done=0, current="",
                          msg=("复用 %d 秒前的同步索引" % int(time.time() - snap_ts)) if snap is not None
                              else "逐层读取 115 目录（每个目录约 0.35 秒）")
                idx.on_get = lambda n: (prg.update(list_done=min(n, n_subs),
                                                   eta=prg.calc_eta(min(n, n_subs), n_subs),
                                                   pct=prg.frac(min(n, n_subs), n_subs) * 0.25)
                                        if n_subs else None)
                resolved = 0
                for depth in sorted(by_depth):
                    if depth == 0:
                        continue
                    parents = sorted({s[:-1] for s in by_depth[depth]})
                    idx.prefetch([cid_of[p] for p in parents if p in cid_of])
                    todo = []
                    for sub in by_depth[depth]:
                        pid = cid_of.get(sub[:-1])
                        if pid is None:
                            cid_of[sub] = None
                            resolved += 1
                            continue
                        ent = idx.get(pid).get(sub[-1])
                        cid_of[sub] = ent[0] if ent else None
                        if ent:
                            todo.append(cid_of[sub])
                        resolved += 1
                    idx.prefetch(todo)
                    prg.update(dirs_done=min(resolved, n_subs), current="/".join(
                        ("",) + (by_depth[depth][-1] if by_depth[depth] else ())),
                        eta=prg.calc_eta(resolved, n_subs))
                    prg.set_pct(prg.frac(resolved, n_subs) * 0.25)
                    prg.beat()
                # 3) 比对
                files_total = sum(len([n for n in names if not skip(n)]) for names in load.values())
                prg.phase("compare", files_total=files_total, files_done=0, current="",
                          msg="逐个文件比对大小", pct=round((si - 1) / max(1, len(sources)) + 0.25 / max(1, len(sources)), 4))
                done_n = 0
                for sub, names in load.items():
                    cid = cid_of.get(sub)
                    key = "/".join(base + [sname] + list(sub))
                    if snap is not None and key in snap:
                        rmap = {k: (0, v) for k, v in snap[key].items()}
                    else:
                        rmap = idx.get(cid) if cid else {}
                    for n in names:
                        if skip(n):
                            continue
                        rel = "/".join(sub + (n,))
                        path = os.path.join(src, *sub, n) if sub else os.path.join(src, n)
                        try:
                            sz = os.path.getsize(path)
                        except Exception:
                            continue
                        lf += 1; lb += sz
                        done_n += 1
                        ent = rmap.get(n)
                        if ent is None:
                            missing.append({"path": rel, "size": sz})
                        elif ent[1] == sz:
                            match += 1
                        else:
                            differ += 1
                            if len(differ_files) < 500:
                                differ_files.append({"path": rel,
                                                     "local": sz, "remote": ent[1]})
                        prg.update(files_done=done_n, current=rel,
                                   counts={"match": match, "missing": len(missing), "differ": differ},
                                   eta=prg.calc_eta(done_n, files_total))
                        prg.set_pct(0.25 + prg.frac(done_n, files_total) * 0.75)
                        prg.beat()
            except Blocked as e:
                set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
                err = "115 风控：" + str(e)[:60] + "（已进入冷却，稍后自动重试）"
                item.update({"local_files": lf, "local_bytes": lb,
                             "counts": {"match": match, "missing": len(missing), "differ": differ},
                             "new_files": missing[:500], "differ_files": differ_files[:500], "errors": [],
                             "seconds": round(time.time() - t0, 1), "error": err})
                results.append(item)
                save(results, False, len(sources), {"blocked": True, "partial": True})
                prg.finish("blocked", err)
                activity.emit(SRC, "核对中止", err, "err")
                print(json.dumps({"blocked": True, "msg": err}, ensure_ascii=False))
                return
            except Exception as e:
                err = str(e)[:200]
            item.update({"local_files": lf, "local_bytes": lb,
                         "counts": {"match": match, "missing": len(missing), "differ": differ},
                         "new_files": missing[:500], "differ_files": differ_files[:500], "errors": [],
                         "seconds": round(time.time() - t0, 1), "error": err})
            try:
                SNAP_ACC.append((src, cid_of, base, load))
            except Exception:
                pass
            results.append(item)
            save(results, False, len(sources))
            prg.set_pct(1.0)
            prg.update(force=True, files_done=lf, current="")
            activity.emit(SRC, "目录核对完成",
                          "%s：匹配 %d / 待上传 %d / 大小不一致 %d（%.1f 秒）%s"
                          % (sname, match, len(missing), differ, time.time() - t0,
                             ("，" + err) if err else ""),
                          "warn" if (err or missing or differ) else "info")
        # 本次若走了真实接口，就把索引写成快照，下一轮核对可直接复用
        if snap is None:
            try:
                out_idx = {}
                for src, cid_of, base_, load_ in SNAP_ACC:
                    for sub in load_.keys():
                        cid = cid_of.get(sub)
                        if not cid:
                            continue
                        key = "/".join(base_ + [os.path.basename(src.rstrip("/"))] + list(sub))
                        m = idx.cache.get(cid) or {}
                        out_idx[key] = {k: v[1] for k, v in m.items()}
                if out_idx:
                    tmp = os.path.join(ROOT, "state", "remote_index.json") + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump({"ts": time.time(), "index": out_idx}, f, ensure_ascii=False)
                    os.replace(tmp, os.path.join(ROOT, "state", "remote_index.json"))
            except Exception:
                pass
        secs = round(time.time() - t_all, 1)
        save(results, True, len(sources), {"seconds": secs})
        tot = {"match": 0, "missing": 0, "differ": 0, "err": 0}
        for it in results:
            cc = it.get("counts") or {}
            tot["match"] += cc.get("match", 0)
            tot["missing"] += cc.get("missing", 0)
            tot["differ"] += cc.get("differ", 0)
            if it.get("error"):
                tot["err"] += 1
        summary = "匹配 %d / 待上传 %d / 大小不一致 %d / 读取失败 %d，用时 %s" % (
            tot["match"], tot["missing"], tot["differ"], tot["err"], hms(secs))
        prg.finish("done", summary, pct=1.0,
                   counts={"match": tot["match"], "missing": tot["missing"], "differ": tot["differ"]})
        activity.emit(SRC, "核对完成", summary,
                      "warn" if (tot["missing"] or tot["differ"] or tot["err"]) else "info")
    finally:
        try:
            if prg.d.get("running"):
                prg.finish("aborted", "核对进程异常退出（未完成）")
        except Exception:
            pass


if __name__ == "__main__":
    main()
