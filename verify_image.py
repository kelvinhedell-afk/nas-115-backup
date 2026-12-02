#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端回读校验：把 115 上最新快照镜像的头/尾各 1MB 下载回来，与本地文件比对。

证明「云端那份字节没坏」。不下载整包。
"""
import hashlib, json, os, subprocess, sys, tempfile, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
from sync_direct import Api, CK

OUT = os.path.join(ROOT, "state", "verify_image.json")
CHAIN = os.path.join(ROOT, "state", "snap_chain.json")
WORK = os.path.join(ROOT, "state", "snapshots")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SLICE = 1 << 20


def log(m):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    try:
        import activity
        activity.emit("verify", m[:160])
    except Exception:
        pass


def head_tail(path):
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(SLICE)
        tail = b""
        if size > SLICE:
            f.seek(max(0, size - SLICE))
            tail = f.read(SLICE)
    return hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest(), size


def remote_range(url, off, length, out_path):
    """curl 取一段（115 直链要求 UA 与签发时一致）"""
    rng = "%d-%d" % (off, off + length - 1) if length else "%d-" % off
    cmd = ("curl -sS -L --fail -A '%s' -r %s -o '%s' '%s'" % (UA, rng, out_path, url))
    return subprocess.call(["/bin/bash", "-c", cmd])


def main():
    chain = {}
    try:
        chain = json.load(open(CHAIN, encoding="utf-8"))
    except Exception:
        pass
    ck = json.load(open(CK, encoding="utf-8"))
    api, client = Api(ck), P115Client(cookies=ck)
    pid = 0
    for seg in ("NAS备份", "系统快照", "root"):
        nxt = None
        for it in api.items(pid):
            if it["n"] == seg and it.get("cid"):
                nxt = int(it["cid"]); break
        if not nxt:
            log("115 上找不到 系统快照/root 目录")
            return 3
        pid = nxt
    remote = [i for i in api.items(pid) if i["n"].endswith(".tar.zst") and not i["n"].endswith(".inc.tar.zst")]
    if not remote:
        log("云端没有基线镜像")
        return 3
    target = sorted(remote, key=lambda x: x["n"])[-1]
    local = os.path.join(WORK, target["n"])
    res = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "file": target["n"], "ok": False}
    if not os.path.exists(local):
        res["err"] = "本地没有同名归档，无法比对（只能核对大小）"
        res["remote_size"] = int(target.get("s") or 0)
        json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        log("本地缺少 %s，无法回读比对" % target["n"])
        return 4
    h, t, size = head_tail(local)
    res.update({"size": size})
    url = ""
    try:
        import restore as _rs
        url = _rs._get_url(client, target["pc"])
    except Exception:
        url = ""
    if not url:
        res["err"] = "取不到下载地址"
        json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        return 4
    tmp = tempfile.mktemp()
    try:
        rc1 = remote_range(url, 0, SLICE, tmp)
        hh = hashlib.sha256(open(tmp, "rb").read()).hexdigest() if rc1 == 0 else ""
        rc2 = remote_range(url, max(0, size - SLICE), SLICE, tmp)
        tt = hashlib.sha256(open(tmp, "rb").read()).hexdigest() if rc2 == 0 else ""
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass
    res.update({"head_ok": hh == h, "tail_ok": tt == t})
    res["ok"] = bool(res["head_ok"] and res["tail_ok"])
    json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log("回读校验 %s：%s" % (target["n"][:44], "通过" if res["ok"] else "未通过"))
    return 0 if res["ok"] else 5


if __name__ == "__main__":
    raise SystemExit(main())
