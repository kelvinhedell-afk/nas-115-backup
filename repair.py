#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重传「大小不一致」的文件：删远端 → 重新上传 → 复验。

只处理核对结果里 differ_files 列出的文件，不碰其它内容。
"""
import json, os, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
from sync_direct import Api, Blocked, set_blocked, cfg, target_parts, CK

CMP = os.path.join(ROOT, "state", "compare.json")
OUT = os.path.join(ROOT, "state", "repair.json")


def log(m, lv="info"):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    try:
        import activity
        activity.emit("repair", m[:160], "", lv)
    except Exception:
        pass


def save(d):
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)


def find_dir(api, pid, names):
    """按路径逐级找目录，不存在就建"""
    cur = pid
    for n in names:
        nxt = None
        for it in api.items(cur):
            if it["n"] == n and it.get("cid"):
                nxt = int(it["cid"])
                break
        cur = nxt if nxt else api.mkdir(cur, n)
    return cur


def main():
    c = cfg()
    cmp_data = json.load(open(CMP, encoding="utf-8"))
    srcs = [s for s in (cmp_data.get("sources") or []) if s.get("differ_files")]
    targets = []
    for s in srcs:
        for f in s["differ_files"]:
            targets.append({"src": s["src"], "path": f["path"], "local": f.get("local"),
                            "remote": f.get("remote")})
    if not targets:
        log("没有需要重传的文件")
        save({"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "total": 0, "done": 0,
              "ok": True, "items": []})
        return 0

    log("开始重传 %d 个大小不一致的文件" % len(targets))
    ck = json.load(open(CK, encoding="utf-8"))
    api, client = Api(ck), P115Client(cookies=ck)
    base = target_parts(c["TARGET_ROOT"])
    items, ok_n, fail_n = [], 0, 0
    for i, t in enumerate(targets, 1):
        rec = {"path": t["path"], "ok": False}
        try:
            src_root = t["src"].rstrip("/")
            lp = os.path.join(src_root, t["path"])
            if not os.path.isfile(lp):
                rec["err"] = "本地不存在"
                items.append(rec); fail_n += 1
                continue
            size = os.path.getsize(lp)
            parts = t["path"].split("/")
            dirs, fname = parts[:-1], parts[-1]
            root_pid = find_dir(api, 0, base + [os.path.basename(src_root)])
            pid = find_dir(api, root_pid, dirs) if dirs else root_pid
            # 删掉远端同名文件（115 删除只认 [fid] 或 fid，不能传 dict）
            removed = 0
            for it in api.items(pid):
                if it["n"] == fname and it.get("fid"):
                    try:
                        r = client.fs_delete([int(it["fid"])])
                        if isinstance(r, dict) and r.get("state"):
                            removed += 1
                    except Exception as e:
                        rec.setdefault("del_err", str(e)[:80])
            rec["removed"] = removed
            kw = {"partsize": 64 * 1024 * 1024} if size > 64 * 1024 * 1024 else {}
            r = client.upload_file(lp, pid=pid, filename=fname, **kw)
            ok = isinstance(r, dict) and bool(r.get("state"))
            rec.update({"ok": ok, "size": size})
            if ok:
                ok_n += 1
            else:
                fail_n += 1
                rec["err"] = str(r)[:120]
        except Blocked as e:
            set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
            log("115 风控中止重传：%s" % str(e)[:80], "error")
            rec["err"] = "风控"
            items.append(rec)
            save({"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "total": len(targets), "done": i, "ok": ok_n, "failed": fail_n,
                  "ok_all": False, "items": items})
            return 2
        except Exception as e:
            fail_n += 1
            rec["err"] = str(e)[:150]
        items.append(rec)
        if i % 10 == 0 or i == len(targets):
            log("进度 %d/%d（成功 %d，失败 %d）" % (i, len(targets), ok_n, fail_n))
            save({"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "total": len(targets), "done": i, "ok": ok_n, "failed": fail_n,
                  "ok_all": False, "items": items})

    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(targets), "done": len(targets), "ok": ok_n, "failed": fail_n,
            "ok_all": fail_n == 0, "items": items}
    save(data)
    log("重传完成：成功 %d，失败 %d" % (ok_n, fail_n), "info" if fail_n == 0 else "warn")
    return 0 if fail_n == 0 else 5


if __name__ == "__main__":
    raise SystemExit(main())
