#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""L3 回读校验：对系统备份产物做 Range 回读（头/尾各最多 1 MB），重算 sha256 比对。

修复要点：
  - 直链签发与请求统一使用同一浏览器 UA（115 直链绑定 UA，否则 403）
  - 尾部区间必须是合法的 size-n .. size-1（旧代码生成 bytes=-1048576- 必败）
  - 文件 <= 1MB 时尾部即头部（tail_ok = head_ok），绝不拿空串 sha 充数或真空判真
  - 每次校验无论成功、失败、风控、状态损坏都原子写入 verify_system.json
"""
import fcntl, hashlib, json, os, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import nasutil
import doh
doh.install()
from sync_direct import Blocked, set_blocked, CK

STATE = os.path.join(ROOT, "state", "system_backup.json")
OUT = os.path.join(ROOT, "state", "verify_system.json")
LOCK_FILE = os.path.join(ROOT, "state", ".verify_system.lock")


def log(msg, lv="info"):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        with open(os.path.join(ROOT, "logs", "system-%s.log" % datetime.date.today().strftime("%Y%m%d")), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        import activity
        activity.emit("verify", "系统备份回读", msg, lv, notify=(lv in ("warn", "error", "err")),
                      key="verify_system|%s" % datetime.date.today().strftime("%Y-%m-%d"), dedupe_min=360)
    except Exception:
        pass


def url_of(client, pickcode):
    import restore as _rs
    return _rs._get_url(client, pickcode, tries=3)


def fetch_range(url, start, end):
    import restore as _rs
    return _rs.curl_range_bytes(url, start, end, timeout=120)


def _write_out(d):
    d.setdefault("ts", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    d["ts_epoch"] = time.time()
    nasutil.atomic_write_json(OUT, d)


def run_check(client, artifacts):
    results = []
    blocked = False
    for a in artifacts:
        name = a.get("name") or "?"
        size = int(a.get("size") or 0)
        rec = {"name": name, "size": size, "ok": False}
        if size <= 0:
            rec["err"] = "产物尺寸为 0 或未知，拒绝做空切片校验"
            results.append(rec)
            continue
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
            n = int(a.get("slice") or (1 << 20))
            hn = min(n, size) if size > 0 else n
            head = fetch_range(url, 0, hn - 1)
            rec["head_ok"] = hashlib.sha256(head).hexdigest() == a.get("head_sha256")
            if size > n:
                tail = fetch_range(url, size - n, size - 1)
                rec["tail_ok"] = hashlib.sha256(tail).hexdigest() == a.get("tail_sha256")
            else:
                # 文件不超过一个切片：尾部与头部是同一段数据，直接复用头部哈希比对
                rec["tail_ok"] = bool(rec["head_ok"])
                rec["tail_note"] = "文件不超过切片大小，尾段与头段相同"
            rec["ok"] = bool(rec["head_ok"] and rec["tail_ok"])
            if not rec["ok"] and not rec.get("err"):
                rec["err"] = "回读哈希不一致（head_ok=%s tail_ok=%s）" % (rec["head_ok"], rec["tail_ok"])
        except Blocked as e:
            rec["err"] = "115 风控：%s" % str(e)[:80]
            results.append(rec)
            blocked = True
            break
        except Exception as e:
            rec["err"] = str(e)[:140]
        results.append(rec)
    return results, blocked


def main():
    t0 = time.time()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    lfd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lfd)
        log("回读校验已在运行，本次退出")
        return 4
    try:
        try:
            st = json.load(open(STATE, encoding="utf-8"))
        except Exception as e:
            _write_out({"ok": False, "err": "读取系统备份状态失败：%s" % str(e)[:120],
                        "results": [], "total": 0, "passed": 0, "seconds": round(time.time() - t0, 1)})
            log("读取系统备份状态失败：%s" % str(e)[:100], "warn")
            return 3
        artifacts = st.get("artifacts") or []
        if not artifacts:
            _write_out({"ok": False, "err": "system_backup.json 中没有产物记录",
                        "source_ts": st.get("ts"), "results": [], "total": 0, "passed": 0,
                        "seconds": round(time.time() - t0, 1)})
            log("没有可回读的产物记录", "warn")
            return 7
        try:
            ck = json.load(open(CK, encoding="utf-8"))
        except Exception as e:
            _write_out({"ok": False, "err": "115 Cookie 读取失败：%s" % str(e)[:100],
                        "results": [], "total": len(artifacts), "passed": 0,
                        "seconds": round(time.time() - t0, 1)})
            log("115 Cookie 读取失败", "warn")
            return 3
        from p115client import P115Client
        client = P115Client(cookies=ck)
        results, blocked = run_check(client, artifacts)
        ok = bool(results) and all(r["ok"] for r in results) and not blocked
        passed = sum(1 for r in results if r["ok"])
        data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ok": ok, "blocked": blocked, "results": results,
                "total": len(results), "passed": passed, "source_ts": st.get("ts"),
                "seconds": round(time.time() - t0, 1)}
        if not ok:
            bad_names = [r["name"] for r in results if not r["ok"]][:3]
            data["err"] = ("115 风控拦截（已写入冷却）" if blocked else
                           "%d/%d 个产物回读未通过：%s" % (len(results) - passed, len(results), "、".join(bad_names)))
        _write_out(data)
        if blocked:
            try: set_blocked(120)
            except Exception: pass
        for r in results:
            log("  %-44s %s" % (r["name"][:44], "OK" if r["ok"] else ("FAIL " + r.get("err", ""))[:70]))
        log("回读校验%s：%d/%d 个产物一致" % ("通过" if ok else "未通过", passed, len(results)), "info" if ok else "warn")
        return 0 if ok else (2 if blocked else 7)
    finally:
        try:
            fcntl.flock(lfd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(lfd)


if __name__ == "__main__":
    raise SystemExit(main())