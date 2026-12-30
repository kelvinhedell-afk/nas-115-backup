#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""完整性回读：云端镜像头/尾 1MB 与本地文件比对；同时校验本地电脑备份链（若已配置）。

不下载整包；Range 读取严格核对字节数并限制最大读取字节数；所有分支都写 verify_image.json。
顶层保留旧字段（cloud 结果）以兼容旧界面，并新增 cloud/local 明细；顶层 ok = cloud_ok and local_ok。
"""
import fcntl, hashlib, json, os, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import nasutil
import doh
doh.install()
from sync_direct import CK, cfg, target_parts, Blocked, set_blocked

OUT = os.path.join(ROOT, "state", "verify_image.json")
CHAIN = os.path.join(ROOT, "state", "snap_chain.json")
LOCAL_CHAIN = os.path.join(ROOT, "state", "snap_chain_local.json")
WORK = os.environ.get("SNAP_WORK") or os.path.join(ROOT, "state", "snapshots")
LOCK_FILE = os.path.join(ROOT, "state", ".verify_image.lock")
SLICE = 1 << 20
SIDECAR_SUFFIX = ".parts.json"


def log(m, lv="info"):
    line = "[%s] [%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"),
                             "警告" if lv in ("warn", "error") else "信息", m)
    print(line, flush=True)
    try:
        import activity
        activity.emit("verify", "镜像回读", m[:200], lv, notify=(lv in ("warn", "error", "err")),
                      key="verify_image|%s" % datetime.date.today().strftime("%Y-%m-%d"), dedupe_min=360)
    except Exception:
        pass


def head_tail(path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(SLICE)
        if size > SLICE:
            f.seek(max(0, size - SLICE))
            tail = f.read(SLICE)
        else:
            tail = head
    return hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest(), size


def remote_range(url, off, length, out_path=None):
    """curl 取一段（UA 与签发直链一致，字节数严格核对）"""
    import restore as _rs
    data = _rs.curl_range_bytes(url, off, off + length - 1, timeout=180)
    if out_path:
        with open(out_path, "wb") as f:
            f.write(data)
    return 0


def _slice_sha256(path, off, length):
    with open(path, "rb") as f:
        f.seek(int(off))
        b = f.read(int(length))
    return hashlib.sha256(b).hexdigest()


def _fetch_sidecar(client, item, get_url, range_bytes, max_size=16 << 20):
    """读取云端分片清单（很小）；校验 archive 与 sidecar 文件名一致。"""
    name = item.get("n") or ""
    size = int(item.get("s") or 0)
    if size <= 0 or size > max_size:
        raise RuntimeError("分片清单大小异常：%s（%s 字节）" % (name, size))
    url = get_url(client, item.get("pc")) if item.get("pc") else ""
    if not url:
        raise RuntimeError("分片清单取不到下载地址：%s" % name)
    raw = range_bytes(url, 0, size - 1)
    meta = json.loads(raw.decode("utf-8"))
    if not isinstance(meta, dict) or not isinstance(meta.get("parts"), list) or not meta.get("parts"):
        raise RuntimeError("分片清单无法解析：%s" % name)
    base = name[:-len(SIDECAR_SUFFIX)] if name.endswith(SIDECAR_SUFFIX) else name
    if meta.get("archive") and meta["archive"] != base:
        raise RuntimeError("分片清单 archive 与文件名不一致：%s" % name)
    return meta


def _write_out(res):
    res["ts"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    res["ts_epoch"] = time.time()
    nasutil.atomic_write_json(OUT, res)


def verify_cloud(vol, extra_dirs=()):
    """云端最新基线头/尾 1MB 与本地同名归档比对；本地归档优先 WORK，其次本地电脑备份目录。
    基线若因 115 单文件上限被切成 .partNNN + .parts.json，则逐片核对远端大小/SHA1，
    并对每个分片做头/尾 1MB 回读（>32 片时抽样首尾+6 个等距分片）。"""
    t0 = time.time()
    try:
        from sync_direct import Api
        from restore import SNAP_RE, _get_url, curl_range_bytes
        with open(CK, encoding="utf-8") as _f:
            ck = json.load(_f)
        api = Api(ck)
        client = api.c
        parts = target_parts(cfg()["TARGET_ROOT"]) + ["系统快照", vol]
        pid = 0
        for seg in parts:
            nxt = None
            for it in api.items(pid):
                if it.get("n") == seg and it.get("cid") and it.get("s") is None:
                    nxt = int(it["cid"]); break
            if not nxt:
                return {"vol": vol, "ok": False, "err": "115 上找不到 %s 目录" % "/".join(parts),
                        "seconds": round(time.time() - t0, 1)}
            pid = nxt
        files = api.items(pid)
        full_names = [i["n"] for i in files if SNAP_RE.match(i.get("n") or "")]
        side_bases = []
        for i in files:
            n = i.get("n") or ""
            if n.endswith(SIDECAR_SUFFIX):
                base = n[:-len(SIDECAR_SUFFIX)]
                if SNAP_RE.match(base):
                    side_bases.append(base)
        candidates = sorted(set(full_names + side_bases))
        if not candidates:
            return {"vol": vol, "ok": False, "err": "云端没有全量基线镜像（系统快照/%s 下无基线）" % vol,
                    "seconds": round(time.time() - t0, 1)}
        target_name = candidates[-1]
        by_name = {i.get("n"): i for i in files if i.get("n")}
        if target_name in set(full_names):
            return _verify_cloud_full(vol, target_name, by_name[target_name], extra_dirs, client,
                                      _get_url, curl_range_bytes, t0)
        side_item = by_name.get(target_name + SIDECAR_SUFFIX)
        if not side_item:
            return {"vol": vol, "ok": False, "err": "云端分片基线缺少清单：%s" % target_name,
                    "seconds": round(time.time() - t0, 1)}
        try:
            meta = _fetch_sidecar(client, side_item, _get_url, curl_range_bytes)
        except Exception as e:
            return {"vol": vol, "file": target_name, "split": True, "ok": False,
                    "err": "读取分片清单失败：%s" % str(e)[:140],
                    "seconds": round(time.time() - t0, 1)}
        return _verify_cloud_split(vol, target_name, meta, by_name, extra_dirs, client,
                                   _get_url, curl_range_bytes, t0)
    except Blocked as e:
        try:
            set_blocked(120)
        except Exception:
            pass
        return {"vol": vol, "ok": False, "blocked": True, "err": "115 风控：%s" % str(e)[:100],
                "seconds": round(time.time() - t0, 1)}
    except Exception as e:
        return {"vol": vol, "ok": False, "err": "回读异常：%s" % str(e)[:140],
                "seconds": round(time.time() - t0, 1)}


def _verify_cloud_full(vol, target_name, target, extra_dirs, client, get_url, range_bytes, t0):
    local = os.path.join(WORK, target_name)
    res = {"vol": vol, "file": target_name, "ok": False}
    if not os.path.isfile(local):
        for d in extra_dirs:
            cand = os.path.join(d, target_name) if d else ""
            if cand and os.path.isfile(cand):
                local = cand
                break
    if not os.path.isfile(local):
        res["err"] = "本地没有同名基线归档，无法做字节比对（已查工作目录与本地备份目录）"
        res["remote_size"] = int(target.get("s") or 0)
        res["seconds"] = round(time.time() - t0, 1)
        return res
    res["local_file"] = local
    h, t, size = head_tail(local)
    res.update({"size": size, "remote_size": int(target.get("s") or -1)})
    if int(target.get("s") or -1) not in (-1, size):
        res["err"] = "云端大小（%s）与本地（%d）不一致" % (target.get("s"), size)
        res["seconds"] = round(time.time() - t0, 1)
        return res
    url = get_url(client, target.get("pc")) if target.get("pc") else ""
    if not url:
        res["err"] = "取不到下载地址"
        res["seconds"] = round(time.time() - t0, 1)
        return res
    try:
        head = range_bytes(url, 0, min(SLICE, size) - 1 if size > 0 else SLICE - 1)
        hh = hashlib.sha256(head).hexdigest()
        if size > SLICE:
            tail_b = range_bytes(url, size - SLICE, size - 1)
            tt = hashlib.sha256(tail_b).hexdigest()
        else:
            tt = hh
    except Exception as e:
        res["err"] = "Range 回读失败：%s" % str(e)[:140]
        res["seconds"] = round(time.time() - t0, 1)
        return res
    res.update({"head_ok": hh == h, "tail_ok": tt == t})
    res["ok"] = bool(res["head_ok"] and res["tail_ok"])
    if not res["ok"]:
        res["err"] = "头/尾回读哈希不一致"
    res["seconds"] = round(time.time() - t0, 1)
    return res


def _verify_cloud_split(vol, target_name, meta, by_name, extra_dirs, client, get_url, range_bytes, t0):
    res = {"vol": vol, "file": target_name, "split": True, "ok": False}
    try:
        pmeta = sorted([p for p in (meta.get("parts") or []) if isinstance(p, dict)],
                       key=lambda x: int(x.get("index", 0)))
    except Exception:
        pmeta = []
    res["parts"] = len(pmeta)
    if not pmeta:
        res["err"] = "分片清单为空"
        res["seconds"] = round(time.time() - t0, 1)
        return res
    local = os.path.join(WORK, target_name)
    if not os.path.isfile(local):
        for d in extra_dirs:
            cand = os.path.join(d, target_name) if d else ""
            if cand and os.path.isfile(cand):
                local = cand
                break
    if not os.path.isfile(local):
        res["err"] = "本地没有同名基线归档，无法做分片字节比对（已查工作目录与本地备份目录）"
        res["remote_size"] = int(meta.get("size") or 0)
        res["seconds"] = round(time.time() - t0, 1)
        return res
    res["local_file"] = local
    size = os.path.getsize(local)
    meta_size = int(meta.get("size") or -1)
    res.update({"size": size, "remote_size": meta_size})
    if meta_size != size:
        res["err"] = "分片清单总大小（%s）与本地（%d）不一致" % (meta.get("size"), size)
        res["seconds"] = round(time.time() - t0, 1)
        return res
    if sum(int(p.get("size") or 0) for p in pmeta) != size:
        res["err"] = "分片清单各片大小合计与总大小不一致"
        res["seconds"] = round(time.time() - t0, 1)
        return res
    part_items = []
    bad = []
    for p in pmeta:
        pn = os.path.basename(str(p.get("name") or ""))
        it = by_name.get(pn)
        if not pn or not it:
            bad.append("分片缺失：%s" % (pn or "?"))
            continue
        psz = int(p.get("size") or -1)
        if psz < 0 or int(it.get("s") or -1) != psz:
            bad.append("分片大小不符：%s" % pn)
            continue
        psha = str(p.get("sha1") or "").strip().upper()
        rsha = str(it.get("sha") or "").strip().upper()
        if not psha or not rsha or psha != rsha:
            bad.append("分片 SHA1 不符：%s" % pn)
            continue
        part_items.append((p, it))
    if bad:
        res["err"] = "；".join(bad[:3])
        res["seconds"] = round(time.time() - t0, 1)
        return res
    n = len(part_items)
    if n <= 32:
        check_idxs = list(range(n))
    else:
        check_idxs = sorted(set([0, n - 1] + [int(i * (n - 1) / 7.0) for i in range(1, 7)]))
    first_head = True
    last_tail = True
    for idx in check_idxs:
        p, it = part_items[idx]
        psz = int(p["size"])
        off = int(p["offset"])
        pn = os.path.basename(str(p.get("name") or ""))
        url = get_url(client, it.get("pc")) if it.get("pc") else ""
        if not url:
            bad.append("取不到下载地址：%s" % pn)
            continue
        try:
            nbytes = min(SLICE, psz)
            head = range_bytes(url, 0, nbytes - 1)
            h_ok = hashlib.sha256(head).hexdigest() == _slice_sha256(local, off, nbytes)
            if psz > SLICE:
                tail_b = range_bytes(url, psz - SLICE, psz - 1)
                t_ok = hashlib.sha256(tail_b).hexdigest() == _slice_sha256(local, off + psz - SLICE, SLICE)
            else:
                t_ok = h_ok
            if idx == 0:
                first_head = h_ok
            if idx == n - 1:
                last_tail = t_ok
            if not h_ok or not t_ok:
                bad.append("分片头/尾回读不一致：%s" % pn)
        except Exception as e:
            bad.append("分片回读失败：%s（%s）" % (pn, str(e)[:100]))
    res["parts_checked"] = len(check_idxs)
    res["head_ok"] = bool(first_head)
    res["tail_ok"] = bool(last_tail)
    res["sha1_ok"] = True
    res["parts_ok"] = not bad
    res["ok"] = bool(not bad and first_head and last_tail)
    if bad:
        res["err"] = "；".join(bad[:3])
    elif not res["ok"]:
        res["err"] = "分片头/尾回读哈希不一致"
    res["seconds"] = round(time.time() - t0, 1)
    return res


def _verify_local_vol(vol, c):
    """校验单个卷的本地电脑备份链：文件存在、大小、头尾哈希，以及 snap_chain.json 一致性。"""
    res = {"vol": vol, "ok": True, "configured": True, "files_checked": 0, "files_ok": 0,
           "mismatches": []}
    res["configured"] = True
    res["dir"] = c.get("dir") or ""
    res["base"] = c.get("base")
    d = res["dir"]
    if not d or not os.path.isdir(d):
        res["ok"] = False
        res["err"] = "本地备份目录不存在或未挂载：%s" % (d or "未记录")
        res["detail"] = res["err"]
        return res
    expected = []
    fm = c.get("files") or {}
    for name in (c.get("base"), c.get("base_manifest")):
        if name:
            expected.append((name, fm.get(name)))
    for inc in c.get("increments") or []:
        if not isinstance(inc, dict):
            continue
        im = inc.get("files") or {}
        for name in (inc.get("name"), inc.get("manifest"), inc.get("delta")):
            if name:
                expected.append((name, im.get(name)))
    seen = set()
    for name, meta in expected:
        if name in seen:
            continue
        seen.add(name)
        p = os.path.join(d, name)
        res["files_checked"] += 1
        if not os.path.isfile(p):
            res["mismatches"].append("缺失文件：%s" % name)
            continue
        try:
            sz = os.path.getsize(p)
            if meta:
                if int(meta.get("size", -1)) != sz:
                    res["mismatches"].append("大小不符：%s（%d != %s）" % (name, sz, meta.get("size")))
                    continue
                with open(p, "rb") as f:
                    head = f.read(SLICE)
                    if sz > SLICE:
                        f.seek(sz - SLICE)
                        tail = f.read(SLICE)
                    else:
                        tail = head
                if meta.get("head_sha256") and hashlib.sha256(head).hexdigest() != meta["head_sha256"]:
                    res["mismatches"].append("头部哈希不符：%s" % name)
                    continue
                if meta.get("tail_sha256") and hashlib.sha256(tail).hexdigest() != meta["tail_sha256"]:
                    res["mismatches"].append("尾部哈希不符：%s" % name)
                    continue
            elif sz <= 0:
                res["mismatches"].append("文件为空：%s" % name)
                continue
        except Exception as e:
            res["mismatches"].append("读取失败：%s（%s）" % (name, str(e)[:80]))
            continue
        res["files_ok"] += 1
    cf = os.path.join(d, "snap_chain.json")
    try:
        with open(cf, encoding="utf-8") as f:
            lc = json.load(f)
        rec = lc.get(vol) if isinstance(lc, dict) else None
        res["chain_file_ok"] = bool(isinstance(rec, dict) and rec.get("base") == c.get("base"))
    except Exception:
        res["chain_file_ok"] = False
    if res["mismatches"]:
        res["ok"] = False
        res["err"] = res["mismatches"][0]
        res["detail"] = "本地备份回读失败：%s" % res["err"]
    elif not res.get("chain_file_ok"):
        res["detail"] = "本地备份文件头尾哈希一致，但 snap_chain.json 缺失或与本地链不一致（恢复页可能仍可扫描增量，建议重跑一次备份）"
    else:
        res["detail"] = "本地备份 %d 个文件头尾哈希一致" % res["files_ok"]
    return res


def verify_local():
    """校验本地链里所有已配置的卷（不依赖 --vol，保证任何卷的本地备份都被回读）。"""
    try:
        chain = json.load(open(LOCAL_CHAIN, encoding="utf-8"))
    except Exception:
        chain = {}
    if not isinstance(chain, dict):
        chain = {}
    vols = {}
    for v, c in chain.items():
        if str(v).startswith("_") or not isinstance(c, dict) or not c.get("base"):
            continue
        vols[v] = _verify_local_vol(v, c)
    if not vols:
        return {"ok": True, "configured": False, "detail": "未配置本地备份",
                "files_checked": 0, "files_ok": 0, "mismatches": [], "vols": {}}
    mism = []
    dirs = []
    for v, r in vols.items():
        if r.get("dir") and r["dir"] not in dirs:
            dirs.append(r["dir"])
        for m in r.get("mismatches") or []:
            mism.append("%s: %s" % (v, m))
    checked = sum(r.get("files_checked", 0) for r in vols.values())
    okc = sum(r.get("files_ok", 0) for r in vols.values())
    bad = [r for r in vols.values() if not r.get("ok")]
    out = {"ok": not bad, "configured": True, "files_checked": checked, "files_ok": okc,
           "mismatches": mism, "vols": vols, "dirs": dirs, "dir": dirs[0] if dirs else ""}
    if bad:
        out["err"] = bad[0].get("err") or (mism[0] if mism else "本地备份回读失败")
        out["detail"] = "本地备份回读失败：%s" % out["err"]
    else:
        warn = [r for r in vols.values() if r.get("chain_file_ok") is False]
        if warn:
            out["detail"] = "本地备份 %d 个文件头尾哈希一致，但 snap_chain.json 缺失或与本地链不一致（恢复页可能仍可扫描增量，建议重跑一次备份）" % okc
        else:
            out["detail"] = "本地备份 %d 个文件头尾哈希一致（%s）" % (okc, "、".join(vols.keys()))
    return out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--vol", default="")
    a = ap.parse_args(argv)
    vol = a.vol or "root"

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    lfd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lfd)
        log("镜像回读校验已在运行，本次退出")
        return 4
    t0 = time.time()
    try:
        local_res = verify_local()
        extra = list(local_res.get("dirs") or [])
        cloud_res = verify_cloud(vol, extra)
        res = dict(cloud_res)
        res["cloud"] = cloud_res
        res["local"] = local_res
        res["cloud_ok"] = bool(cloud_res.get("ok"))
        res["local_ok"] = bool(local_res.get("ok", True))
        res["ok"] = bool(res["cloud_ok"] and res["local_ok"])
        if res["ok"]:
            res.pop("err", None)
        elif not res["cloud_ok"]:
            res["err"] = cloud_res.get("err") or "云端回读失败"
        else:
            res["err"] = "本地备份回读失败：%s" % (local_res.get("err") or local_res.get("detail") or "未知")
        res["seconds"] = round(time.time() - t0, 1)
        _write_out(res)
        if local_res.get("configured"):
            log("本地备份回读：%s" % local_res.get("detail"), "info" if local_res.get("ok") else "warn")
        log("云端镜像回读 %s：%s" % (cloud_res.get("file") or vol,
            "通过" if cloud_res.get("ok") else (cloud_res.get("err") or "未通过")),
            "info" if cloud_res.get("ok") else "warn")
        if res["ok"]:
            return 0
        if cloud_res.get("blocked"):
            return 2
        return 5
    except Exception as e:
        _write_out({"vol": vol, "ok": False, "err": "回读异常：%s" % str(e)[:140],
                    "seconds": round(time.time() - t0, 1)})
        log("回读异常：%s" % str(e)[:120], "warn")
        return 5
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(lfd)


if __name__ == "__main__":
    raise SystemExit(main())
