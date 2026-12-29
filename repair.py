#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全重传核对中「大小不一致」的文件（只处理 compare.json 的 differ_files）。

安全顺序（铁律：任何失败都不能弄丢远端已有文件）：
  1. 确认本地文件存在且是普通文件；
  2. 先把本地文件上传到同目录（不先删远端！），并回读确认新文件已存在且大小正确；
  3. 新文件验证通过后，才把旧文件移入 **115 回收站**（/rb/delete，可在 115 回收站恢复），
     如文件名被 115 自动加了后缀则改回原名；
  4. 上传或验证失败 → 旧文件原封不动，记失败。

并发：flock(state/.repair.lock)（绝不 unlink 锁文件）；与 sync_direct.py 同时运行不互斥目录写，
      但为避免请求叠加触发风控，sync 正在跑时直接拒绝并提示先等同步结束。
"""
import datetime, fcntl, json, os, sys, time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from nasutil import atomic_write_json, is_regular_nonlink, procs_by_script, safe_join
from sync_direct import Api, Blocked, set_blocked, cfg, target_parts, CK, _err_risk, _resp_risk

CMP = os.path.join(ROOT, "state", "compare.json")
OUT = os.path.join(ROOT, "state", "repair.json")
LOCKF = os.path.join(ROOT, "state", ".repair.lock")
PACE_SEC = float(os.environ.get("REPAIR_PACE_SEC", "0.35"))
_last_req = [0.0]


def log(m, lv="info", notify=False, key=None):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), m)
    print(line, flush=True)
    try:
        import activity
        activity.emit("repair", m[:160], "", lv, notify=notify, key=key)
    except Exception:
        pass


def save(d):
    d.setdefault("ts", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    d["ts_epoch"] = time.time()
    atomic_write_json(OUT, d, indent=1)


def _pace():
    dt = time.time() - _last_req[0]
    if dt < PACE_SEC:
        time.sleep(max(0.0, PACE_SEC - dt))
    _last_req[0] = time.time()


def _state_ok(r):
    if not isinstance(r, dict) or not r.get("state"):
        return False
    d = r.get("data")
    if isinstance(d, dict) and d.get("state") is False:
        return False
    return True


def _err_msg(r):
    if not isinstance(r, dict):
        return str(r)[:120]
    return str(r.get("error") or r.get("message") or r.get("msg") or r)[:120]


def _is_dir(it):
    return bool(it.get("cid")) and it.get("s") is None


def find_dir(api, pid, names, create=True):
    """按路径逐级找目录；create=False 时找不到返回 None（绝不 mkdir(0, ...) 落到根目录）。"""
    cur = int(pid)
    for n in names:
        if not n or n in (".", ".."):
            raise ValueError("非法目录段：%r" % n)
        _pace()
        nxt = None
        for it in api.items(cur):
            if it.get("n") == n and _is_dir(it):
                nxt = int(it["cid"])
                break
        if not nxt:
            if not create:
                return None
            _pace()
            nxt = int(api.mkdir(cur, n))
            if nxt <= 0:
                raise RuntimeError("创建云端目录失败：%s（父 %s）" % (n, cur))
        cur = nxt
    return cur


def _remote_files(api, pid, fname):
    out = []
    _pace()
    for it in api.items(pid):
        if it.get("n") == fname and it.get("fid") and not _is_dir(it):
            out.append((int(it["fid"]), int(it.get("s") or 0)))
    return out


def replace_remote_file(api, client, src_root, rel, dry_verify=False):
    """先传后删（入回收站）替换一个文件，返回 (True, info) 或 (False, err_str)。"""
    rel_clean = (rel or "").replace("\\", "/").lstrip("/")
    if not rel_clean or ".." in rel_clean.split("/"):
        return False, "非法相对路径"
    parts = rel_clean.split("/")
    dirs, fname = parts[:-1], parts[-1]
    if fname in ("", ".", ".."):
        return False, "非法文件名"
    lp = os.path.normpath(os.path.join(src_root, *parts))
    try:
        lp = safe_join(src_root, rel_clean)
    except ValueError:
        return False, "路径越出源目录"
    if not is_regular_nonlink(lp) and not (os.path.isfile(lp) and not os.path.islink(lp)):
        return False, "本地文件不存在或不是普通文件"
    size = os.path.getsize(lp)

    base = target_parts(cfg().get("TARGET_ROOT", "")) or []
    root_pid = find_dir(api, 0, list(base) + [os.path.basename(src_root.rstrip("/"))], create=True)
    pid = find_dir(api, root_pid, dirs, create=True) if dirs else root_pid

    old_files = _remote_files(api, pid, fname)
    old_fids = {f for f, _ in old_files}
    kw = {"partsize": 64 * 1024 * 1024} if size > 64 * 1024 * 1024 else {}
    _pace()
    r = client.upload_file(lp, pid=pid, filename=fname, **kw)
    if not _state_ok(r):
        # 上传未成功：立刻清理可能已传上的半截同名新文件？115 失败分片不会入库，旧文件完全没动
        if isinstance(r, dict) and _resp_risk(r):
            raise Blocked("上传触发 115 风控：%s" % _err_msg(r))
        if _err_risk(str(r)):
            raise Blocked("上传触发 115 风控：%s" % _err_msg(r))
        return False, "上传失败（远端旧文件未动）：" + _err_msg(r)

    # 回读验证新文件确实入库且大小一致
    after = _remote_files(api, pid, fname)
    new_cands = [(f, s) for f, s in after if f not in old_fids and s == size]
    if not new_cands and not old_files:
        # 目录里本来就没有旧文件：同名同大小的已存在文件即视为上传结果（如 115 秒传）
        new_cands = [(f, s) for f, s in after if s == size]
    if not new_cands:
        return False, "上传返回成功但云端未查到大小匹配的新文件（远端旧文件未动）"

    # 多上传了多余副本时挑一个保留，其它清理；先把不在保留名单里的新副本删掉（入回收站）
    keep_fid = new_cands[0][0]
    extra_new = [f for f, _ in new_cands[1:]]
    if extra_new:
        try:
            _pace()
            client.fs_delete(extra_new)
        except Exception:
            pass

    # 若新文件名不是原名（115 重名改名），先把旧文件移入回收站再改回原名
    cur_name = fname
    try:
        _pace()
        for it in api.items(pid):
            if int(it.get("fid") or 0) == keep_fid:
                cur_name = it.get("n") or fname
                break
    except Exception:
        pass

    if old_files:
        _pace()
        dr = client.fs_delete([f for f, _ in old_files])
        if not _state_ok(dr):
            # 旧文件还在，新文件也在（可能同名共存）——数据未丢，但需如实报告未清理旧文件
            return False, "新文件已上传成功，但旧文件移入回收站失败（存在同名两个文件，请手动清理）：" + _err_msg(dr)
        # 回读确认保留的新文件没有在删旧时被误删
        try:
            _pace()
            still = {int(it.get("fid") or 0) for it in api.items(pid) if it.get("fid")}
        except Exception as e:
            return False, "旧文件已移入回收站，但回读目录确认新文件失败（fid=%s）：%s" % (keep_fid, str(e)[:80])
        if keep_fid not in still:
            return False, "旧文件已移入回收站，但新文件（fid=%s）未在目录中查到，请立即到 115 核对" % keep_fid
    if cur_name != fname:
        _pace()
        rr = client.fs_rename([(keep_fid, fname)])
        if not _state_ok(rr):
            return False, "旧文件已入回收站，但新文件改名失败（当前名 %s）" % cur_name
    else:
        # 确保文件名与原名一致（若旧文件删完后只剩新文件且名字本来就对则无需 rename）
        pass
    return True, {"size": size, "fid": keep_fid, "old_to_recycle": len(old_files), "verify": "ok"}


def main():
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    os.makedirs(os.path.dirname(LOCKF), exist_ok=True)
    lf = open(LOCKF, "a+")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("已有重传任务在运行，本次不重复启动", "warn")
        return 3

    try:
        if procs_by_script('sync_direct.py'):
            msg = "主同步正在运行，为避免请求叠加触发 115 风控，请等同步结束后再重传"
            log(msg, "warn")
            return 4
        try:
            with open(CMP, encoding="utf-8") as f:
                cmp_data = json.load(f)
        except Exception as e:
            log("找不到有效的核对结果（compare.json 不可读：%s），请先点「立即核对」" % str(e)[:80], "warn")
            save({"ok": False, "ok_all": False, "total": 0, "done": 0, "failed": 0, "items": [],
                  "msg": "没有可读的核对结果，请先运行核对"})
            return 6

        targets, truncated = [], False
        for s in (cmp_data.get("sources") or []):
            if s.get("truncated"):
                truncated = True
            for d in (s.get("differ_files") or []):
                p = d.get("path")
                if p:
                    targets.append({"src": s.get("src") or "", "path": p})
        if not targets:
            log("核对结果里没有需要重传的大小不一致文件")
            save({"ok": True, "ok_all": True, "total": 0, "done": 0, "failed": 0, "items": [],
                  "msg": "没有需要重传的不一致文件"})
            return 0

        log("开始安全重传 %d 个大小不一致的文件（先传后验证，旧文件仅入 115 回收站）%s" % (
            len(targets), "（注：核对明细有截断，只处理已列出的）" if truncated else ""))
        client = None
        api = Api(CK)
        client = api.c
        items, ok_n, fail_n = [], 0, 0
        for i, t in enumerate(targets, 1):
            rec = {"path": t["path"], "src": t["src"], "ok": False}
            try:
                ok, info = replace_remote_file(api, client, t["src"], t["path"])
                if ok:
                    rec.update(info)
                    rec["ok"] = True
                    ok_n += 1
                else:
                    rec["err"] = str(info)[:160]
                    fail_n += 1
            except Blocked as e:
                set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
                rec["err"] = "115 风控中止：%s" % str(e)[:100]
                items.append(rec)
                fail_n += 1
                save({"ok": False, "ok_all": False, "total": len(targets), "done": i,
                      "failed": fail_n, "ok_count": ok_n, "blocked": True, "items": items})
                log("115 风控中止重传（已完成 %d/%d，未处理项保持原状）：%s" % (i - 1, len(targets), str(e)[:80]), "error")
                return 2
            except Exception as e:
                if _err_risk(e):
                    set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
                    rec["err"] = "115 风控中止：%s" % str(e)[:100]
                    items.append(rec)
                    fail_n += 1
                    save({"ok": False, "ok_all": False, "total": len(targets), "done": i,
                          "failed": fail_n, "ok_count": ok_n, "blocked": True, "items": items,
                          "msg": "115 风控中止重传（已完成 %d/%d）" % (i - 1, len(targets))})
                    log("115 风控中止重传（已完成 %d/%d，未处理项保持原状）：%s" % (i - 1, len(targets), str(e)[:80]),
                        "error", notify=True, key="repair|summary")
                    return 2
                fail_n += 1
                rec["err"] = str(e)[:150]
            items.append(rec)
            if i % 5 == 0 or i == len(targets):
                save({"ok": True, "running": i < len(targets), "ok_all": False,
                      "total": len(targets), "done": i, "failed": fail_n, "ok_count": ok_n, "items": items})
            log("进度 %d/%d：%s（%s）" % (i, len(targets), t["path"][-60:], "成功" if rec["ok"] else "失败：" + rec.get("err", "")[:60]),
                "info" if rec["ok"] else "warn")

        all_ok = (fail_n == 0)
        save({"ok": all_ok, "ok_all": all_ok, "running": False, "blocked": False,
              "total": len(targets), "done": len(targets), "failed": fail_n, "ok_count": ok_n,
              "truncated": truncated, "items": items,
              "msg": "重传完成：成功 %d，失败 %d（旧文件已移入 115 回收站）%s" % (
                  ok_n, fail_n, "；核对明细有截断，建议再点一次「立即核对」确认" if truncated else "。建议再点一次「立即核对」确认")})
        log("重传完成：成功 %d，失败 %d" % (ok_n, fail_n), "info" if all_ok else "warn",
            notify=(not all_ok), key="repair|summary")
        return 0 if all_ok else 5
    finally:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            lf.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
