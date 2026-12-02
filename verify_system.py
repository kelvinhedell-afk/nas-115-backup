#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L3 回读校验：对系统备份产物做 Range 回读（头/尾各 1 MB），重算 sha256 比对。

不下载整文件；只证明「远端字节没被悄悄改坏」。
"""
import hashlib, json, os, sys, time, urllib.request, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
from sync_direct import Api, Blocked, cfg, target_parts, CK

STATE = os.path.join(ROOT, "state", "system_backup.json")
OUT = os.path.join(ROOT, "state", "verify_system.json")


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(os.path.join(ROOT, "logs", "system-%s.log" % datetime.date.today().strftime("%Y%m%d")), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def url_of(client, pickcode):
    u = client.download_url(pickcode)
    if isinstance(u, dict):
        d = u.get("data") or {}
        return d.get("url") or (d.get("info") or {}).get("url") or ""
    return u if isinstance(u, str) else ""


def fetch_range(url, start, end=None):
    hdr = {"Range": "bytes=%d-%s" % (start, "" if end is None else str(end)), "User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def main():
    st = json.load(open(STATE, encoding="utf-8"))
    ck = json.load(open(CK, encoding="utf-8"))
    client = P115Client(cookies=ck)
    results = []
    for a in st.get("artifacts", []):
        name = a["name"]
        rec = {"name": name, "size": a.get("size"), "ok": False}
        pc = a.get("pickcode")
        if not pc:
            rec["err"] = "缺少 pickcode（重新跑一次系统备份即可补全）"
            results.append(rec)
            continue
        try:
            url = url_of(client, pc)
            if not url:
                rec["err"] = "取不到下载地址"
                results.append(rec)
                continue
            n = a.get("slice") or (1 << 20)
            head = fetch_range(url, 0, n - 1)
            tail = fetch_range(url, -n) if (a.get("size") or 0) > n else b""
            rec["head_ok"] = hashlib.sha256(head).hexdigest() == a.get("head_sha256")
            rec["tail_ok"] = (not tail) or hashlib.sha256(tail).hexdigest() == a.get("tail_sha256")
            rec["ok"] = bool(rec["head_ok"] and rec["tail_ok"])
        except Blocked as e:
            rec["err"] = "115 风控：%s" % str(e)[:60]
            results.append(rec)
            break
        except Exception as e:
            rec["err"] = str(e)[:120]
        results.append(rec)

    ok = all(r["ok"] for r in results) and bool(results)
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "ok": ok, "results": results, "seconds": 0}
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)
    for r in results:
        log("  %-40s %s" % (r["name"][:40], "OK" if r["ok"] else ("FAIL " + r.get("err", ""))[:60]))
    log("回读校验%s：%d 个产物" % ("通过" if ok else "未通过", len(results)))
    return 0 if ok else 7


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Blocked as e:
        log("115 风控拦截：%s" % str(e)[:100])
        raise SystemExit(2)
