#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端回读校验：把 115 上指定卷最新快照镜像的头/尾各最多 1MB 下载回来，与本地文件比对。

不下载整包；Range 读取严格核对字节数并限制最大读取字节数；所有分支都写 verify_image.json。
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
WORK = os.environ.get("SNAP_WORK") or os.path.join(ROOT, "state", "snapshots")
LOCK_FILE = os.path.join(ROOT, "state", ".verify_image.lock")
SLICE = 1 << 20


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


def _write_out(res):
    res["ts"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    res["ts_epoch"] = time.time()
    nasutil.atomic_write_json(OUT, res)


def main():
    argv = list(sys.argv[1:])
    vol = None
    for i, x in enumerate(argv):
        if x == "--vol" and i + 1 < len(argv):
            vol = argv[i + 1]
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
        try:
            chain = json.load(open(CHAIN, encoding="utf-8"))
        except Exception:
            chain = {}
        import re as _re
        from p115client import P115Client
        from sync_direct import Api
        from restore import SNAP_RE, _get_url, curl_range_bytes
        ck = json.load(open(CK, encoding="utf-8"))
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
                res = {"vol": vol, "ok": False, "err": "115 上找不到 %s 目录" % "/".join(parts),
                       "seconds": round(time.time() - t0, 1)}
                _write_out(res)
                log(res["err"], "warn")
                return 3
            pid = nxt
        remote = [i for i in api.items(pid) if SNAP_RE.match(i.get("n") or "")]
        if not remote:
            res = {"vol": vol, "ok": False, "err": "云端没有全量基线镜像（系统快照/%s 下无基线）" % vol,
                   "seconds": round(time.time() - t0, 1)}
            _write_out(res)
            log(res["err"], "warn")
            return 3
        target = sorted(remote, key=lambda x: x["n"])[-1]
        local = os.path.join(WORK, target["n"])
        res = {"vol": vol, "file": target["n"], "ok": False}
        if not os.path.isfile(local):
            res["err"] = "本地没有同名基线归档，无法做字节比对（可清理本地后改用 SHA1 全量核对）"
            res["remote_size"] = int(target.get("s") or 0)
            _write_out(res)
            log("本地缺少 %s，无法回读比对" % target["n"], "warn")
            return 4
        h, t, size = head_tail(local)
        res.update({"size": size, "remote_size": int(target.get("s") or -1)})
        if int(target.get("s") or -1) not in (-1, size):
            res["err"] = "云端大小（%s）与本地（%d）不一致" % (target.get("s"), size)
            _write_out(res)
            log(res["err"], "warn")
            return 5
        url = _get_url(client, target.get("pc")) if target.get("pc") else ""
        if not url:
            res["err"] = "取不到下载地址"
            _write_out(res)
            log("取不到 %s 下载地址" % target["n"], "warn")
            return 4
        try:
            head = curl_range_bytes(url, 0, min(SLICE, size) - 1 if size > 0 else SLICE - 1)
            hh = hashlib.sha256(head).hexdigest()
            if size > SLICE:
                tail_b = curl_range_bytes(url, size - SLICE, size - 1)
                tt = hashlib.sha256(tail_b).hexdigest()
            else:
                tt = hh
        except Exception as e:
            res["err"] = "Range 回读失败：%s" % str(e)[:140]
            _write_out(res)
            log(res["err"], "warn")
            return 5
        res.update({"head_ok": hh == h, "tail_ok": tt == t})
        res["ok"] = bool(res["head_ok"] and res["tail_ok"])
        if not res["ok"]:
            res["err"] = "头/尾回读哈希不一致"
        res["seconds"] = round(time.time() - t0, 1)
        _write_out(res)
        log("回读校验 %s：%s" % (target["n"][:50], "通过" if res["ok"] else "未通过"),
            "info" if res["ok"] else "warn")
        return 0 if res["ok"] else 5
    except Blocked as e:
        try: set_blocked(120)
        except Exception: pass
        _write_out({"vol": vol, "ok": False, "blocked": True, "err": "115 风控：%s" % str(e)[:100]})
        log("镜像回读遇到 115 风控：%s" % str(e)[:100], "warn")
        return 2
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