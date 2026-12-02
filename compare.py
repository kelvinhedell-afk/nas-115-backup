#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核对本地源目录与 115 备份目录（115 官方接口，按目录批量并发比对）

相比旧版：
- 每个远程目录只请求一次（旧版为了解析子目录 cid 会把父目录再列一遍）
- 按层级并发（默认 8 线程），网络等待重叠
- 失败自动重试 + 退避
"""
import fnmatch, json, os, sys, time, datetime
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from sync_direct import Api, Blocked, blocked_left, set_blocked, cfg, target_parts, CK

OUT = os.path.join(ROOT, "state", "compare.json")
WORKERS = int(os.environ.get("CMP_WORKERS", "2"))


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


def local_dirs(src_root, skip):
    """返回 {相对路径元组: (绝对路径, [文件名...])}"""
    out = {}
    for bd, dirs, names in os.walk(src_root):
        dirs[:] = [d for d in dirs if not skip(d)]
        rel = os.path.relpath(bd, src_root)
        sub = () if rel == "." else tuple(p for p in rel.split(os.sep) if p)
        out[sub] = names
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
    for src in sources:
        t0 = time.time()
        item = {"src": src, "dst": "/" + "/".join(base + [os.path.basename(src.rstrip("/"))])}
        if not os.path.isdir(src):
            item["error"] = "源目录不存在或无权限"
            results.append(item)
            save(results, False, len(sources))
            continue
        lf = lb = match = differ = 0
        missing = []
        differ_files = []
        err = ""
        try:
            root_parts = base + [os.path.basename(src.rstrip("/"))]
            load = local_dirs(src, skip)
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
                continue
            # 2) 按层级解析所有子目录 cid，并并发预取索引
            cid_of = {(): root_cid}
            by_depth = {}
            for sub in load:
                by_depth.setdefault(len(sub), []).append(sub)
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
                        continue
                    ent = idx.get(pid).get(sub[-1])
                    cid_of[sub] = ent[0] if ent else None
                    if ent:
                        todo.append(cid_of[sub])
                idx.prefetch(todo)
            # 3) 比对
            for sub, names in load.items():
                cid = cid_of.get(sub)
                key = "/".join(base + [os.path.basename(src.rstrip("/"))] + list(sub))
                if snap is not None and key in snap:
                    rmap = {k: (0, v) for k, v in snap[key].items()}
                else:
                    rmap = idx.get(cid) if cid else {}
                for n in names:
                    if skip(n):
                        continue
                    path = os.path.join(src, *sub, n) if sub else os.path.join(src, n)
                    try:
                        sz = os.path.getsize(path)
                    except Exception:
                        continue
                    lf += 1; lb += sz
                    ent = rmap.get(n)
                    if ent is None:
                        missing.append({"path": "/".join(sub + (n,)), "size": sz})
                    elif ent[1] == sz:
                        match += 1
                    else:
                        differ += 1
                        if len(differ_files) < 500:
                            differ_files.append({"path": "/".join(sub + (n,)),
                                                 "local": sz, "remote": ent[1]})
        except Blocked as e:
            set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
            err = "115 风控：" + str(e)[:60] + "（已进入冷却，稍后自动重试）"
            item.update({"local_files": lf, "local_bytes": lb,
                         "counts": {"match": match, "missing": len(missing), "differ": differ},
                         "new_files": missing[:500], "differ_files": differ_files[:500], "errors": [],
                         "seconds": round(time.time() - t0, 1), "error": err})
            results.append(item)
            save(results, False, len(sources), {"blocked": True, "partial": True})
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
    save(results, True, len(sources), {"seconds": round(time.time() - t_all, 1)})


if __name__ == "__main__":
    main()
