#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快照镜像（全量基线 + 增量链）打包上传 115，严格窗口/限速/风控，上传后尺寸+SHA1 复核。

不变量：
1. 打包 tar 与 manifest 使用完全相同的排除规则（snapshot_incr.TAR_EXCLUDES 与 is_skipped 一一对应，均锚定卷根）。
2. 清单比对使用 sqlite 磁盘临时库（diff_manifest_files），内存占用 O(1)，620 万条也不会 OOM。
3. 任何异常/SIGKILL 前都先写 STATE 运行中状态（带 pid 与 started_epoch），失败写 stage=error 等真实终态，绝不把陈旧 done 留成假成功。
4. 只有所有目标文件上传成功且远端尺寸/SHA1 复核一致后才 verified=True 并更新 snap_chain.json；失败绝不污染链。
5. 新全量基线登记为 chain base 时，increments 重置为 []（旧基线的增量不能叠到新基线上）。
6. 本地归档清理只删 WORK 内非软链、已确认上传云端或已过保留期的旧产物，绝不删链上唯一副本。

用法：
  python snapshot_image.py --vol root --incremental    # 增量（无基线自动转全量）
  python snapshot_image.py --vol root                  # 全量基线
  python snapshot_image.py --vol root --pack-only      # 只打包上传（等价全量）
  python snapshot_image.py --vol root --manifest-only  # 只生成并上传当前快照清单
  python snapshot_image.py --vol root --upload-only    # 重传 STATE 里记录的归档
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT_DIR)
import doh  # noqa: E402
doh.install()  # noqa: E402
from p115client import P115Client  # noqa: E402
from sync_direct import Api, Blocked, cfg, target_parts, CK, set_blocked, blocked_left, sha1_file, _err_risk, _resp_risk  # noqa: E402
from governor import Governor  # noqa: E402
import activity as act  # noqa: E402
import manifest  # noqa: E402
import nasutil  # noqa: E402
import snapshot_incr as inc  # noqa: E402

STATE_DIR = os.path.join(ROOT_DIR, "state")
STATE = os.path.join(STATE_DIR, "snapshot_image.json")
WORK = os.environ.get("SNAP_WORK") or os.path.join(STATE_DIR, "snapshots")
SNAP = os.environ.get("SNAP_ROOT", "/vol1/@snapshot")
LOGS = os.path.join(ROOT_DIR, "logs")
SUB = "系统快照"
BUSY = os.path.join(STATE_DIR, "upload_busy")
LOCK_FILE = os.path.join(STATE_DIR, ".snapshot_image.lock")

# 本地电脑备份（仅手动操作，不接 cron）的独立状态/链/清单历史，不碰云端 snap_chain.json
LOCAL_STATE = os.path.join(STATE_DIR, "snapshot_local.json")
LOCAL_CHAIN = os.path.join(STATE_DIR, "snap_chain_local.json")
LOCAL_HIST = os.path.join(STATE_DIR, "snap_manifests_local")
LOCAL_ROOTS = tuple(x.strip() for x in os.environ.get("NAS2115_LOCAL_ROOTS", "/mnt,/media").split(",") if x.strip())
LOCAL_HEAD_TAIL = 1 << 20

_API_CACHE = {}
_STOP_NAME = "stop_snapshot_image"
_CHUNK = 1 << 20


def _act(action, msg="", lv="info", notify=None):
    try:
        if notify is None:
            act.emit("image", action, msg, lv)
        else:
            act.emit("image", action, msg, lv, notify=notify)
    except TypeError:
        try:
            act.emit("image", action, msg, lv)
        except Exception:
            pass
    except Exception:
        pass


def _log(msg, lv="info"):
    now = datetime.datetime.now()
    line = "[%s] [%s] %s" % (now.strftime("%H:%M:%S"), logkit_label(lv), msg)
    print(line, flush=True)
    try:
        os.makedirs(LOGS, exist_ok=True)
        p = os.path.join(LOGS, "image-%s.log" % now.strftime("%Y%m%d"))
        with open(p, "a", encoding="utf-8") as f:
            f.write(now.strftime("%Y-%m-%d ") + line + "\n")
    except Exception:
        pass


def logkit_label(lv):
    return {"debug": "调试", "info": "信息", "notice": "提醒", "warn": "警告", "error": "错误", "critical": "严重"}.get(lv, "信息")


def _load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save(st):
    try:
        st["updated_epoch"] = time.time()
        nasutil.atomic_write_json(STATE, st)
    except Exception as e:
        _log("写状态文件失败：%s" % e, "warn")


def _patch_state(**kw):
    st = _load_state()
    st.update(kw)
    save(st)
    return st


def _load_json_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _load_local_state():
    return _load_json_file(LOCAL_STATE)


def _save_local_state(st):
    try:
        st["updated_epoch"] = time.time()
        nasutil.atomic_write_json(LOCAL_STATE, st)
    except Exception as e:
        _log("写本地备份状态失败：%s" % e, "warn")


def _patch_local_state(**kw):
    st = _load_local_state()
    st.update(kw)
    _save_local_state(st)
    return st


def _load_local_chain():
    return _load_json_file(LOCAL_CHAIN)


def _save_local_chain(chain):
    nasutil.atomic_write_json(LOCAL_CHAIN, chain)


def _local_hist_path(vol):
    return os.path.join(LOCAL_HIST, vol + ".manifest.jsonl.zst")


def _local_prev_manifest(vol):
    p = _local_hist_path(vol)
    return p if os.path.isfile(p) else ""


def _local_save_manifest_copy(vol, man):
    os.makedirs(LOCAL_HIST, exist_ok=True)
    dst = _local_hist_path(vol)
    tmp = dst + ".part.%d" % os.getpid()
    try:
        shutil.copyfile(man, tmp)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _in_root(real, root):
    r = os.path.realpath(root)
    return real == r or real.startswith(r.rstrip("/") + "/")


def _local_allowed(real):
    if re.match(r"^/vol[0-9]+(/|$)", real):
        return True
    for root in LOCAL_ROOTS:
        if _in_root(real, root):
            return True
    return False


def _local_forbidden(real):
    roots = [ROOT_DIR, STATE_DIR, SNAP, WORK, "/vol1/@appcenter", "/vol1/@appdata",
             "/vol1/@appshare", "/vol1/@apphome", "/vol1/@appmeta", "/vol1/@snapshot",
             "/vol1/@restore-test"]
    for p in roots:
        if p and _in_root(real, p):
            return True
    if real.startswith("/vol1/@restore-") or real == "/vol1/@restore":
        return True
    return False


def _validate_local_dir(path, create=False):
    p = str(path or "").strip()
    if not p:
        raise ValueError("未选择本地备份目录")
    if "\x00" in p:
        raise ValueError("本地备份目录包含非法字符")
    if not os.path.isabs(p):
        raise ValueError("本地备份目录必须是绝对路径")
    real = os.path.realpath(p)
    if real == "/" or not _local_allowed(real):
        raise ValueError("本地备份目录只能位于 /volN、/mnt 或 /media 下（不能是根目录）：%s" % real)
    if _local_forbidden(real):
        raise ValueError("本地备份目录不能选在程序/状态/快照等系统内部目录：%s" % real)
    if create:
        try:
            os.makedirs(real, exist_ok=True)
            fd, tp = tempfile.mkstemp(prefix=".nas2115-local-", dir=real)
            os.close(fd)
            os.unlink(tp)
        except Exception as e:
            raise ValueError("本地备份目录不可写：%s（%s）" % (real, e))
    return real


def _local_dir_warning(real):
    if real == "/vol1" or real.startswith("/vol1/"):
        return "该目录位于系统卷 /vol1 下，下次飞牛快照可能把备份自身再次打包（建议选 /vol2 或外部挂载盘）"
    return ""


def _resolve_local_dir(explicit=""):
    p = explicit or os.environ.get("LOCAL_IMAGE_DIR") or cfg().get("LOCAL_IMAGE_DIR") or ""
    return _validate_local_dir(p, create=True)


def _unique_stamp(local_dir, vol):
    while True:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        base = "snap-%s-%s" % (vol, stamp)
        if not any(os.path.exists(os.path.join(local_dir, base + suf)) for suf in
                   (".tar.zst", ".inc.tar.zst", ".manifest.jsonl.zst", ".delta.json.zst")):
            return stamp
        time.sleep(1)


def _digest_file(path, progress_cb=None, base_done=0, total=0):
    size = os.path.getsize(path)
    h = hashlib.sha256()
    first = bytearray()
    done = 0
    last = 0.0
    with open(path, "rb") as f:
        while True:
            b = f.read(4 << 20)
            if not b:
                break
            if len(first) < LOCAL_HEAD_TAIL:
                first.extend(b[:LOCAL_HEAD_TAIL - len(first)])
            h.update(b)
            done += len(b)
            if progress_cb:
                now = time.time()
                if now - last >= 2.0:
                    last = now
                    progress_cb(base_done + done, total)
    with open(path, "rb") as f:
        if size > LOCAL_HEAD_TAIL:
            f.seek(size - LOCAL_HEAD_TAIL)
        tail = f.read(LOCAL_HEAD_TAIL)
    return {"size": size, "sha256": h.hexdigest(),
            "head_sha256": hashlib.sha256(bytes(first)).hexdigest(),
            "tail_sha256": hashlib.sha256(tail).hexdigest()}


def _verify_local_artifacts(paths, on_progress=None):
    """本地产物回读：全文件 SHA256 + 头尾 1MB 哈希；清单/删除清单做 zstd 完整性与可解析检查。"""
    res = {"ok": False, "ts": _fmt_ts(), "files": {}, "err": "", "seconds": 0.0}
    t0 = time.time()
    try:
        for p in paths:
            if not os.path.isfile(p):
                raise RuntimeError("产物不存在：%s" % p)
            if os.path.getsize(p) <= 0:
                raise RuntimeError("产物为空：%s" % p)
        total = sum(os.path.getsize(p) for p in paths)
        done = 0
        for p in paths:
            def cb(d, t, base=done):
                if on_progress:
                    on_progress(base + d, t)
            d = _digest_file(p, cb, done, total)
            res["files"][os.path.basename(p)] = d
            done += d["size"]
        for p in paths:
            if p.endswith(".manifest.jsonl.zst"):
                r = subprocess.run(["zstd", "-t", "-q", "--", p], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
                if r.returncode != 0:
                    raise RuntimeError("清单压缩包损坏：%s" % (r.stderr.decode("utf-8", "replace")[-200:] or os.path.basename(p)))
                gen = inc._iter_manifest_lines(p)
                first = next(gen, None)
                try:
                    gen.close()
                except Exception:
                    pass
                if first is None:
                    raise RuntimeError("清单为空：%s" % os.path.basename(p))
            elif p.endswith(".delta.json.zst"):
                r = subprocess.run(["zstd", "-t", "-q", "--", p], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
                if r.returncode != 0:
                    raise RuntimeError("删除清单压缩包损坏：%s" % (r.stderr.decode("utf-8", "replace")[-200:] or os.path.basename(p)))
                r2 = subprocess.run(["zstd", "-dc", "--", p], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
                if r2.returncode != 0:
                    raise RuntimeError("删除清单解压失败：%s" % (r2.stderr.decode("utf-8", "replace")[-200:] or os.path.basename(p)))
                json.loads(r2.stdout.decode("utf-8"))
        res["ok"] = True
    except Exception as e:
        res["err"] = str(e)[:240]
    res["seconds"] = round(time.time() - t0, 1)
    return res


def _quick_check_local_file(path, meta):
    if not os.path.isfile(path):
        raise RuntimeError("本地基线/清单文件缺失：%s" % path)
    if not isinstance(meta, dict) or not meta.get("size"):
        return
    size = os.path.getsize(path)
    if int(meta["size"]) != size:
        raise RuntimeError("本地基线/清单文件大小与链记录不符：%s（%d != %d）" % (os.path.basename(path), size, int(meta["size"])))
    with open(path, "rb") as f:
        head = f.read(LOCAL_HEAD_TAIL)
        if size > LOCAL_HEAD_TAIL:
            f.seek(size - LOCAL_HEAD_TAIL)
        else:
            f.seek(0)
        tail = f.read(LOCAL_HEAD_TAIL)
    if meta.get("head_sha256") and hashlib.sha256(head).hexdigest() != meta["head_sha256"]:
        raise RuntimeError("本地基线/清单文件头部校验失败：%s" % os.path.basename(path))
    if meta.get("tail_sha256") and hashlib.sha256(tail).hexdigest() != meta["tail_sha256"]:
        raise RuntimeError("本地基线/清单文件尾部校验失败：%s" % os.path.basename(path))


def _write_local_chain_file(local_dir, chain, vol=None):
    p = os.path.join(local_dir, "snap_chain.json")
    merged = {}
    try:
        with open(p, encoding="utf-8") as f:
            old = json.load(f)
        if isinstance(old, dict):
            merged.update(old)
    except Exception:
        pass
    for k, v in chain.items():
        if k.startswith("_") or not isinstance(v, dict):
            continue
        if v.get("dir") == local_dir or (vol and k == vol):
            merged[k] = v
    nasutil.atomic_write_json(p, merged)


def _local_cloud_link(vol, man_path):
    """本地备份完成后核对云端最新清单（联动云端完整性回读），失败只记录不阻断本地备份。"""
    out = {"checked": _fmt_ts(), "linked": False, "same_manifest": False, "detail": ""}
    try:
        local_sha1 = sha1_file(man_path).upper()
    except Exception as e:
        out["detail"] = "计算本地清单 SHA1 失败：%s" % str(e)[:120]
        return out
    out["local_sha1"] = local_sha1
    if not os.path.isfile(CK):
        out["detail"] = "未登录 115，跳过云端清单联动"
        return out
    try:
        chain = inc.load_chain()
        cur = chain.get(vol) or {}
        target_name = cur.get("last_manifest") or cur.get("base_manifest") or ""
        api, _client = _get_api_client()
        pid = _remote_pid(api, vol, create=False)
        if not pid:
            out["detail"] = "云端尚无该卷快照目录，跳过清单联动"
            return out
        items = api.items(pid)
        cands = [it for it in items if (it.get("n") or it.get("name")) == target_name and it.get("s") is not None]
        if not cands:
            cands = sorted([it for it in items if (it.get("n") or "").endswith(".manifest.jsonl.zst") and it.get("s") is not None],
                           key=lambda it: it.get("n") or "")
        if not cands:
            out["detail"] = "云端尚无清单文件，跳过清单联动"
            return out
        target = cands[0] if target_name else cands[-1]
        rsha = str(target.get("sha") or target.get("sha1") or "").upper()
        out["linked"] = True
        out["cloud_manifest"] = target.get("n") or target.get("name")
        out["cloud_sha1"] = rsha
        out["same_manifest"] = bool(rsha and rsha == local_sha1)
        out["detail"] = ("本地清单与云端最新清单 SHA1 一致" if out["same_manifest"]
                         else "本地清单与云端最新清单不同（云端尚未包含本次快照变化，或云端尚无基线）")
    except Blocked as e:
        try:
            set_blocked(int(os.environ.get("COOLDOWN_MIN", "120") or 120))
        except Exception:
            pass
        out["detail"] = "115 风控，跳过云端清单联动：%s" % str(e)[:100]
    except Exception as e:
        out["detail"] = "云端清单联动失败：%s" % str(e)[:120]
    return out


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _fmt_ts(ts=None):
    return datetime.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H:%M:%S")


def _latest_snap_dir(vol):
    d = os.path.join(SNAP, vol)
    if not os.path.isdir(d):
        raise RuntimeError("快照目录不存在：%s（飞牛快照未生成或卷名不对）" % d)
    names = []
    for x in os.listdir(d):
        if x.startswith("."):
            continue
        full = os.path.join(d, x)
        if os.path.isdir(full):
            names.append((x, full))
    if not names:
        raise RuntimeError("%s 下没有任何可用快照目录" % d)
    names.sort(key=lambda t: t[0])
    return names[-1]


def _check_free_space(path, min_bytes):
    real = os.path.realpath(path)
    os.makedirs(real, exist_ok=True)
    free = shutil.disk_usage(real).free
    if free < min_bytes:
        raise RuntimeError("本地工作盘剩余空间不足：%.1f GB（至少需要 %.1f GB），目录 %s" % (
            free / 1073741824.0, min_bytes / 1073741824.0, real))


def _pack_full(src, out_tar, out_man):
    """tar(排除) | zstd 打包 + 同规则 manifest 清单。无 shell 拼接。"""
    _check_free_space(os.path.dirname(out_tar), 2 * 1024 ** 3)
    tmp_out = out_tar + ".part.%d" % os.getpid()
    t0 = time.time()
    t_err = tempfile.TemporaryFile()
    z_err = tempfile.TemporaryFile()
    p1 = p2 = None
    try:
        tcmd = ["tar", "-C", src] + inc.TAR_EXCLUDES + [
            "--xattrs", "--xattrs-exclude=system.trim_acl",
            "--xattrs-exclude=system.posix_acl_access", "--numeric-owner",
            "--ignore-failed-read" if os.environ.get("SNAP_IGNORE_FAILED_READ") == "1" else "--warning=no-file-changed",
            "-cf", "-", ".",
        ]
        p1 = subprocess.Popen(tcmd, stdout=subprocess.PIPE, stderr=t_err)
        p2 = subprocess.Popen(["zstd", "-3", "-T0", "-q", "-f", "-o", tmp_out],
                              stdin=p1.stdout, stderr=z_err)
        p1.stdout.close()
        zrc = p2.wait()
        trc = p1.wait()
        if trc not in (0,) and trc != 1:
            t_err.seek(0)
            raise RuntimeError("tar 打包失败(rc=%s)：%s" % (trc, t_err.read().decode("utf-8", "replace")[-300:]))
        if zrc != 0:
            z_err.seek(0)
            raise RuntimeError("zstd 压缩失败(rc=%s)：%s" % (zrc, z_err.read().decode("utf-8", "replace")[-300:]))
        os.replace(tmp_out, out_tar)
    except Exception:
        if p2 and p2.poll() is None:
            p2.kill()
        if p1 and p1.poll() is None:
            p1.kill()
        raise
    finally:
        t_err.close()
        z_err.close()
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
    size = os.path.getsize(out_tar)
    _log("全量归档完成：%s（%.2f GB，用时 %.0f 秒）" % (os.path.basename(out_tar), size / 1073741824.0, time.time() - t0))
    t1 = time.time()
    n = manifest.build(out_man, [(src, "")], skip_fn=inc.is_skipped)
    _log("全量清单完成：%s 条（用时 %.0f 秒）" % (n, time.time() - t1))
    return size, n


class _AbortUpload(Exception):
    """窗口到期 / 重启时段 / 用户停止 —— 主动中止上传。"""


def _is_abort_exc(exc):
    cur = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, _AbortUpload):
            return cur
        seen.add(id(cur))
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return None


class _Reader(object):
    """带限速、窗口截止看门狗与配额记账的文件读包装器（支持 p115client SupportsRead / read_range）。"""

    def __init__(self, path, size, gov, on_bytes=None, deadline=None, manual=False):
        self.f = open(path, "rb")
        self.name = path
        self.size = size
        self.gov = gov
        self.rate = int(getattr(gov, "rate", 0) or 0)
        self.manual = bool(manual)
        self.deadline = deadline
        self.start_t = time.monotonic()
        self.sent = 0
        self.counted = 0
        self.last_ck = 0.0
        self.on_bytes = on_bytes

    def _guard(self):
        now = time.time()
        if not self.manual:
            if self.deadline and now > self.deadline:
                raise _AbortUpload("已到上传时间窗结束时间，本轮安全停止")
            if getattr(self.gov, "window", "") and not self.gov.in_window():
                raise _AbortUpload("已离开上传时间窗（%s），本轮停止" % self.gov.window)
        if os.path.exists(os.path.join(STATE_DIR, _STOP_NAME)):
            try:
                os.remove(os.path.join(STATE_DIR, _STOP_NAME))
            except OSError:
                pass
            raise _AbortUpload("收到用户停止指令，本轮安全停止")

    def read(self, n=-1):
        self._guard()
        b = self.f.read(n)
        if b:
            self.sent += len(b)
            self._account()
        return b

    def _account(self):
        if self.gov is not None and self.sent - self.counted >= (8 << 20):
            delta = self.sent - self.counted
            try:
                self.gov.add(delta)
            except Exception:
                pass
            self.counted = self.sent
        now = time.monotonic()
        if self.rate > 0:
            expected = self.sent / float(self.rate)
            elapsed = now - self.start_t
            if expected > elapsed:
                time.sleep(min(expected - elapsed, 120.0))
        if self.on_bytes and now - self.last_ck >= 3.0:
            self.last_ck = now
            try:
                self.on_bytes(min(self.size, self.f.tell()), self.size)
            except Exception:
                pass

    def seek(self, off, whence=0):
        r = self.f.seek(off, whence)
        if whence == 0 and off == 0 and self.sent > 0:
            # 重读（如 multipart 定位）不应重复计算速率起点，按文件绝对位置记账上限即可
            self.start_t = time.monotonic()
        return r

    def tell(self):
        return self.f.tell()

    def fileno(self):
        return self.f.fileno()

    def close(self):
        try:
            if self.gov is not None and self.sent > self.counted:
                self.gov.add(self.sent - self.counted)
                self.counted = self.sent
        except Exception:
            pass
        try:
            self.f.close()
        except Exception:
            pass


def _write_busy():
    try:
        nasutil.atomic_write_text(BUSY, str(os.getpid()), mode=0o644)
    except Exception:
        pass


def _clear_busy():
    try:
        if os.path.exists(BUSY):
            with open(BUSY, encoding="utf-8") as f:
                txt = f.read().strip()
            if txt == str(os.getpid()):
                os.remove(BUSY)
    except Exception:
        pass


def _remote_pid(api, vol, create=True):
    parts = target_parts(cfg()["TARGET_ROOT"]) + [SUB, vol]
    pid = 0
    for seg in parts:
        found = 0
        for it in api.items(pid):
            if (it.get("n") or it.get("name")) == seg and it.get("s") is None and int(it.get("cid") or 0) > 0:
                found = int(it["cid"])
                break
        if not found:
            if not create:
                return None
            pid = api.mkdir(pid, seg)
        else:
            pid = found
    return pid


def _get_api_client():
    if "api" not in _API_CACHE:
        api = Api(CK)
        _API_CACHE["api"] = api
        _API_CACHE["client"] = api.c
    return _API_CACHE["api"], _API_CACHE["client"]


def _verify_remote_item(items, name, size, sha1_upper=""):
    cands = [it for it in items if (it.get("n") or it.get("name")) == name and it.get("s") is not None]
    if not cands:
        return None, "远端找不到文件 %s" % name
    best = None
    for it in cands:
        try:
            rsz = int(it.get("s") or -1)
        except Exception:
            rsz = -1
        if rsz != size:
            continue
        rsha = str(it.get("sha") or it.get("sha1") or "").upper()
        if sha1_upper and rsha and rsha != sha1_upper.upper():
            continue
        best = it
        break
    if best is None:
        got = [(it.get("s"), it.get("sha")) for it in cands[:3]]
        return None, "远端同名文件尺寸/SHA1 不匹配（期望 size=%d sha1=%s，实际候选=%s）" % (size, sha1_upper[:12], got)
    return best, ""


def _resume_path():
    return os.path.join(STATE_DIR, "upl_resume.json")


def _load_resume():
    try:
        with open(_resume_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_resume(rec):
    try:
        nasutil.atomic_write_json(_resume_path(), rec)
    except Exception:
        pass


def _clear_resume():
    try:
        if os.path.exists(_resume_path()):
            os.remove(_resume_path())
    except Exception:
        pass


def upload(path, name, vol, cfgd, gov=None, deadline=None, manual=False):
    """上传单个文件（原生分片，支持跨轮/跨晚续传）并回读校验远端尺寸+SHA1。返回 (ok, err, remote_size, sha1)。"""
    path = os.path.realpath(path)
    if not os.path.isfile(path):
        return False, "本地文件不存在：%s" % path, -1, ""
    size = os.path.getsize(path)
    try:
        mtime_ns = int(os.lstat(path).st_mtime_ns)
    except OSError as e:
        return False, "读取本地文件信息失败：%s" % e, -1, ""
    try:
        local_sha1 = sha1_file(path).upper()
    except Exception as e:
        return False, "计算本地 SHA1 失败：%s" % e, -1, ""

    api, client = _get_api_client()
    pid = _remote_pid(api, vol, create=True)
    if not pid:
        return False, "定位远端目录失败", -1, local_sha1

    # 直接使用 p115oss 分片原语：P115MultipartUpload.iter_upload 用关键字 url= 调
    # oss_multipart_upload_part_iter（其 url_or_key 为 positional-only），会抛 TypeError。
    from p115oss import (
        upload_file_init as _oss_upload_init,
        upload_resume as _oss_upload_resume,
        oss_multipart_upload_init as _mp_init,
        oss_multipart_part_iter as _mp_parts,
        oss_multipart_upload_part_iter as _mp_upload_parts,
        oss_multipart_upload_complete as _mp_complete,
    )

    part_mb = int(os.environ.get("IMG_PART_MB", "32") or 32)
    partsize = max(16, min(part_mb, 512)) * 1024 * 1024
    t0 = time.time()

    def _on_bytes(done, tot):
        _patch_state(stage="uploading", uploading=True, current_file=name, uploaded=done,
                     pct=round(done * 100.0 / tot, 2) if tot else 0.0,
                     speed_bps=int(done / max(1.0, time.time() - t0)))

    rec = _load_resume()
    if not (isinstance(rec, dict) and rec.get("name") == name and rec.get("pid") == int(pid)
            and rec.get("size") == size and rec.get("mtime_ns") == mtime_ns
            and rec.get("partsize") == partsize and rec.get("url") and rec.get("upload_id")):
        rec = {}
    else:
        _log("检测到上次未完成的分片上传，尝试续传：%s（upload_id=%s）" % (name, str(rec.get("upload_id"))[:16]))

    tries = 2
    last_err = ""
    uploaded_ok = False
    for attempt in range(tries):
        if not manual and gov is not None and gov.window and not gov.in_window():
            return False, "不在上传窗口内（%s）" % gov.window, -1, local_sha1
        reader = None
        try:
            _patch_state(stage="uploading", uploading=True, current_file=name, uploaded=0, pct=0.0,
                         upload_started=time.time(), upload_started_text=_fmt_ts())
            parts = []
            if rec.get("url") and rec.get("upload_id") and rec.get("callback"):
                key = rec["url"]
                callback = rec.get("callback") or {}
                upload_id = rec["upload_id"]
                try:
                    rr = _oss_upload_resume(callback)
                    if isinstance(rr, dict) and rr.get("state", True) and rr.get("object"):
                        key = rr["object"]
                        callback = rr.get("callback") or callback
                except Exception as e:
                    if isinstance(e, Blocked) or _err_risk(e):
                        raise
                    _log("续传刷新失败，使用已保存的上传任务：%s" % str(e)[:120])
                try:
                    parts = sorted(list(_mp_parts(key, upload_id)),
                                   key=lambda p: int(p.get("PartNumber") or 0))
                except Exception as e:
                    if isinstance(e, Blocked) or _err_risk(e):
                        raise
                    _log("续传分片列表读取失败（%s），重新初始化上传" % str(e)[:120])
                    rec = {}
                    parts = []
                if rec:
                    nums = [int(p.get("PartNumber") or 0) for p in parts]
                    skip_check = sum(int(p.get("Size") or 0) for p in parts)
                    if nums != list(range(1, len(parts) + 1)) or skip_check > size:
                        _log("已保存的续传分片状态异常，重新初始化上传")
                        rec = {}
                        parts = []
                    else:
                        _log("断点续传：已有 %d 个分片，已传 %.2f MB" % (
                            len(parts), skip_check / 1048576.0))
            if not rec.get("url"):
                # 115 网页版接口的 upload_file_init 返回 {object, callback, bucket, pickcode}，
                # 没有 "url" 字段（那是 OpenAPI 的返回格式）。P115MultipartUpload.from_path
                # 只适用于 OpenAPI，直接调用会在 data["url"] 处 KeyError。
                # 这里直接调用 p115oss.upload_file_init，用 object 作为 multipart 的 key。
                r = _oss_upload_init(
                    path, pid=pid, filename=name, filesha1=local_sha1, filesize=size,
                    user_id=getattr(client, "user_id", 0) or 0,
                    user_key=getattr(client, "user_key", "") or "")
                if not isinstance(r, dict) or not r.get("state"):
                    if _resp_risk(r):
                        raise Blocked("上传触发 115 风控: %s" % str(r)[:100])
                    last_err = str((r or {}).get("msg") or (r or {}).get("error") or r)[:160] if isinstance(r, dict) else str(r)[:160]
                    if attempt == tries - 1:
                        return False, "115 拒绝上传：%s" % last_err, -1, local_sha1
                    time.sleep(5)
                    continue
                if r.get("reuse"):
                    uploaded_ok = True
                    break
                data = r.get("data") or {}
                key = data.get("object") or data.get("url")
                callback = data.get("callback") or {}
                if not key:
                    last_err = "115 上传初始化响应缺少 object/url：%s" % str(r)[:160]
                    if attempt == tries - 1:
                        return False, "上传初始化异常：%s" % last_err, -1, local_sha1
                    time.sleep(5)
                    continue
                upload_id = _mp_init(key)
                if not upload_id:
                    raise RuntimeError("115 未返回分片上传任务 id")
                rec = {"name": name, "pid": int(pid), "size": size, "mtime_ns": mtime_ns,
                       "partsize": partsize, "url": key, "callback": callback,
                       "upload_id": upload_id, "ts": _fmt_ts()}
                _save_resume(rec)

            # 分片循环：所有 p115oss 调用均按位置传 key（url_or_key 为 positional-only）。
            skip_size = sum(int(p.get("Size") or 0) for p in parts)
            if skip_size:
                _on_bytes(min(skip_size, size), size)
            reader = _Reader(path, size, gov, on_bytes=_on_bytes, deadline=deadline, manual=manual)
            if skip_size:
                reader.seek(min(skip_size, size), 0)
            sent = [0]

            def _rh(n):
                n = int(n or 0)
                sent[0] += n
                _on_bytes(min(skip_size + sent[0], size), size)

            for _part in _mp_upload_parts(
                    key, upload_id, reader,
                    part_number_start=len(parts) + 1,
                    partsize=partsize,
                    reporthook=_rh):
                parts.append(_part)
            if not parts:
                raise RuntimeError("没有任何分片上传完成")
            res = _mp_complete(key, upload_id, parts, callback)
            if isinstance(res, dict) and res.get("state") is False:
                if _resp_risk(res):
                    raise Blocked("完成分片触发 115 风控: %s" % str(res)[:100])
                last_err = str(res.get("msg") or res.get("error") or res)[:160]
            else:
                last_err = ""
            uploaded_ok = True
            break
        except _AbortUpload:
            raise
        except Exception as e:
            ab = _is_abort_exc(e)
            if ab is not None:
                raise ab
            if isinstance(e, Blocked) or _err_risk(e):
                raise Blocked(str(e)[:160])
            last_err = str(e)[:160]
            if attempt == tries - 1:
                # 保留续传记录：下次（或下一晚）还能从已上传的分片继续，不必从 0 重传
                return False, "上传异常：%s" % last_err, -1, local_sha1
        finally:
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
        time.sleep(5)

    _clear_resume()
    if not uploaded_ok:
        return False, "上传未成功：%s" % (last_err or "未知原因"), -1, local_sha1
    if last_err:
        # 完成分片的响应不是成功状态，但可能远端已落地；继续回读由真实 size+SHA1 判定
        _log("完成分片返回异常状态，转回读复核：%s" % last_err)

    # 回读远端目录复核（115 目录索引偶有数秒延迟，短重试）
    for i in range(5):
        items = api.items(pid)
        best, why = _verify_remote_item(items, name, size, local_sha1)
        if best is not None:
            rsz = int(best.get("s"))
            dt = max(1.0, time.time() - t0)
            _log("复核通过：%s（%.2f GB，耗时 %.0f 秒，均速 %.1f MB/s）" % (
                name, rsz / 1073741824.0, dt, size / dt / 1048576.0))
            _patch_state(uploading=False, uploaded=rsz, pct=100.0, remote_size=rsz)
            return True, "", rsz, local_sha1
        if i < 4:
            time.sleep(3 * (i + 1))
    _patch_state(uploading=False)
    if last_err:
        return False, "完成分片失败：%s；回读：%s" % (last_err, why), -1, local_sha1
    return False, why, -1, local_sha1


def _wait_window_or_quota(gov, manual=False):
    """返回 (ok, deadline_epoch_or_None, reason_str)。窗口内才继续。"""
    start_img = os.environ.get("IMG_START", "").strip()
    while True:
        if os.path.exists(os.path.join(STATE_DIR, _STOP_NAME)):
            try:
                os.remove(os.path.join(STATE_DIR, _STOP_NAME))
            except OSError:
                pass
            return False, None, "收到用户停止指令"
        if manual:
            return True, None, ""
        in_win = gov.in_window()
        if in_win and start_img:
            hm = datetime.datetime.now().strftime("%H:%M")
            if hm < start_img:
                in_win = False
                why = "等待 IMG_START=%s 开始（当前 %s）" % (start_img, hm)
        if in_win:
            if gov.budget_left() <= 0:
                return False, None, "已达每日上传配额"
            we = gov.window_end()
            # 死线设为窗口结束前 20 秒，保证分片在窗口内收尾
            deadline = (we - 20) if we else None
            return True, deadline, ""
        why = ("已到每日上传配额" if gov.budget_left() <= 0 else "不在上传窗口（%s）" % (gov.window or "全天"))
        if not in_win and start_img and datetime.datetime.now().strftime("%H:%M") < start_img:
            why = "等待每日镜像开始时间 %s" % start_img
        nxt = gov.next_window_text() if gov.window else "不限时间窗"
        _patch_state(stage="waiting_window", waiting_for=why + "；" + nxt,
                     msg=why + "；" + nxt, uploading=False)
        _log("等待窗口：%s；%s" % (why, nxt))
        time.sleep(30)


def _local_cleanup(vol, chain, keep_work_dir):
    """安全清理本地 state/snapshots 里的历史增量与已被新基线替代的旧基线（只动普通非链接文件）。"""
    real_work = os.path.realpath(keep_work_dir)
    if not os.path.isdir(real_work):
        return
    keep_names = set()
    for v, c in (chain or {}).items():
        if not isinstance(c, dict):
            continue
        for k in ("base", "base_manifest", "last_manifest"):
            if c.get(k):
                keep_names.add(c[k])
        incs = c.get("increments") or []
        # 最近 20 个增量在本地保留（方便本地演练/秒级重传），更老的本地副本在已上传云端的前提下可清
        for r in incs[-20:]:
            if isinstance(r, dict):
                for k in ("name", "manifest", "delta"):
                    if r.get(k):
                        keep_names.add(r[k])
    now = time.time()
    removed = []
    freed = 0
    for fn in sorted(os.listdir(real_work)):
        if not re.match(r"^snap-[A-Za-z0-9_-]+-.*\.(tar\.zst|delta\.json\.zst|manifest\.jsonl\.zst)$", fn):
            continue
        p = os.path.join(real_work, fn)
        try:
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            age = now - os.path.getmtime(p)
            if fn in keep_names:
                continue
            # 未被链保护的旧增量/旧清单（>5 天）或非当前基线的旧全量包（>7 天）
            is_inc_like = (".inc." in fn) or fn.endswith(".delta.json.zst") or fn.endswith(".manifest.jsonl.zst")
            cur_base = (chain.get(vol) or {}).get("base")
            is_old_base = fn.endswith(".tar.zst") and ".inc." not in fn and fn != cur_base
            should = (is_inc_like and age > 5 * 86400) or (is_old_base and age > 7 * 86400 and fn != cur_base)
            if should:
                sz = os.path.getsize(p)
                os.remove(p)
                freed += sz
                removed.append(fn)
        except OSError:
            continue
    if removed:
        _log("清理本地旧快照产物 %d 个，释放 %.2f GB（云端已验证副本保留）" % (len(removed), freed / 1073741824.0))


def _register_new_base(vol, name, man_name):
    chain = inc.load_chain()
    old = chain.get(vol) or {}
    # 旧链备份到独立 key 供追溯（下划线前缀不会被 restore 当成卷）
    if old.get("base"):
        bak = chain.setdefault("_old_chains_" + vol, [])
        if isinstance(bak, list):
            bak.append({"base": old.get("base"), "increments": len(old.get("increments") or []),
                        "archived_at": _fmt_ts()})
            chain["_old_chains_" + vol] = bak[-5:]
    chain[vol] = {
        "base": name,
        "base_manifest": man_name,
        "increments": [],
        "updated": _fmt_ts(),
        "last_manifest": man_name,
    }
    inc.save_chain(chain)
    return chain


def run_full(a, c, gov):
    vol = a.vol
    os.makedirs(WORK, exist_ok=True)
    snap_name, src = _latest_snap_dir(vol)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    base_name = "snap-%s-%s.tar.zst" % (vol, stamp)
    man_name = "snap-%s-%s.manifest.jsonl.zst" % (vol, stamp)
    out = os.path.join(WORK, base_name)
    man = os.path.join(WORK, man_name)
    now_s = time.time()
    reused = False
    st_prev = _load_state()
    if (st_prev.get("vol") == vol and st_prev.get("incremental") is False
            and st_prev.get("stage") in ("packed", "uploading", "window_over", "verify_failed")):
        ra = os.path.basename(str(st_prev.get("archive") or st_prev.get("file") or ""))
        rm = os.path.basename(str(st_prev.get("manifest") or ""))
        rp = os.path.join(WORK, ra) if ra else ""
        mp = os.path.join(WORK, rm) if rm else ""
        if ra and rm and os.path.isfile(rp) and os.path.isfile(mp) and os.path.getsize(rp) > 0 and os.path.getsize(mp) > 0:
            base_name, man_name = ra, rm
            out, man = rp, mp
            reused = True
            _log("复用上次已打包的基线归档（%s，跳过重新打包）" % base_name)
    if reused:
        size = int(st_prev.get("size") or os.path.getsize(out))
        entries = int(st_prev.get("entries") or 0)
        _patch_state(stage="packed", vol=vol, incremental=False,
                     snapshot=st_prev.get("snapshot") or snap_name,
                     archive=base_name, file=base_name, manifest=man_name,
                     size=size, entries=entries, verified=False, err=None,
                     msg="复用已打包产物，准备上传", waiting_for=None,
                     started=st_prev.get("started") or now_s,
                     started_text=st_prev.get("started_text") or _fmt_ts(now_s),
                     pid=os.getpid(), uploading=False)
    else:
        _patch_state(stage="packing", vol=vol, incremental=False, snapshot=snap_name,
                     archive=base_name, file=base_name, manifest=man_name,
                     verified=False, err=None, msg=None, waiting_for=None,
                     started=now_s, started_text=_fmt_ts(now_s), pid=os.getpid(), uploading=False)
        size, entries = _pack_full(src, out, man)
        _patch_state(stage="packed", size=size, entries=entries, manifest_at=time.time(),
                     manifest_finished=_fmt_ts(), msg="打包完成，准备上传")
    if a.pack_only and os.environ.get("SNAP_PACK_LOCAL_ONLY") == "1":
        _patch_state(stage="packed", msg="仅打包完成（未上传）", finished=_fmt_ts(), finished_epoch=time.time())
        return 0

    manual = bool(gov.manual or a.manual or os.environ.get("NAS2115_MANUAL") == "1")
    ok_w, deadline, why = _wait_window_or_quota(gov, manual=manual)
    if not ok_w:
        _patch_state(stage="window_over", uploading=False, finished=_fmt_ts(), finished_epoch=time.time(),
                     msg=why or "不在上传窗口/配额已用完", err=why)
        _act("镜像上传暂缓", why or "不在上传窗口", "info", notify=False)
        return 4
    _write_busy()
    try:
        _patch_state(stage="uploading", uploading=True, upload_started=time.time(), upload_started_text=_fmt_ts(), msg="正在上传归档")
        ok_a, err_a, rsz_a, _sha_a = upload(out, base_name, vol, c, gov, deadline=deadline, manual=manual)
        if not ok_a:
            stg = "window_over" if "窗口" in err_a else "verify_failed"
            _patch_state(stage=stg, uploading=False, verified=False, err=err_a, msg=err_a,
                         finished=_fmt_ts(), finished_epoch=time.time())
            _act("快照镜像上传失败", "%s：%s" % (base_name, err_a), "warn")
            return 4 if stg == "window_over" else 5
        _patch_state(stage="uploading", msg="正在上传清单")
        ok_m, err_m, _rsz_m, _sha_m = upload(man, man_name, vol, c, gov, deadline=deadline, manual=manual)
        if not ok_m:
            stg = "window_over" if "窗口" in err_m else "verify_failed"
            _patch_state(stage=stg, uploading=False, verified=False, err=err_m, msg=err_m,
                         finished=_fmt_ts(), finished_epoch=time.time())
            _act("快照清单上传失败", "%s：%s" % (man_name, err_m), "warn")
            return 4 if stg == "window_over" else 5

        _register_new_base(vol, base_name, man_name)
        inc.save_manifest_copy(vol, man)
        done_ts = _fmt_ts()
        _patch_state(stage="done", uploading=False, verified=True, err=None,
                     size=size, remote_size=rsz_a, finished=done_ts, finished_epoch=time.time(),
                     msg="基线镜像与清单已上传并复核一致", manifest_at=time.time())
        _act("快照基线镜像完成", "%s：%.2f GB，清单 %d 条，已复核" % (vol, size / 1073741824.0, entries), "info", notify=False)
        return 0
    except Blocked as e:
        set_blocked(int(os.environ.get("COOLDOWN_MIN", "120") or 120))
        _patch_state(stage="blocked", uploading=False, verified=False, err="115 风控：%s" % str(e)[:120],
                     finished=_fmt_ts(), finished_epoch=time.time())
        _act("镜像上传触发 115 风控", str(e)[:140], "warn")
        return 2
    except _AbortUpload as e:
        _patch_state(stage="window_over", uploading=False, verified=False, err=str(e), msg=str(e),
                     finished=_fmt_ts(), finished_epoch=time.time())
        return 4
    except Exception as e:
        import traceback
        _log("全量镜像异常：%s\n%s" % (e, traceback.format_exc()[-1200:]), "error")
        _patch_state(stage="error", uploading=False, verified=False, err=str(e)[:240], msg=str(e)[:240],
                     finished=_fmt_ts(), finished_epoch=time.time())
        _act("快照基线镜像异常", str(e)[:140], "error")
        return 1
    finally:
        _clear_busy()


def run_incremental(a, c, gov):
    vol = a.vol
    os.makedirs(WORK, exist_ok=True)
    chain = inc.load_chain()
    cur_chain = chain.get(vol) or {}
    prev = inc.prev_manifest(vol)
    if not prev or not os.path.isfile(prev) or not cur_chain.get("base"):
        _log("卷 %s 尚无有效基线或上轮清单，本次自动转为全量基线" % vol)
        _act("自动转为全量基线", "卷 %s 无可用基线/上轮清单，本轮生成全新基线" % vol, "info", notify=False)
        return run_full(a, c, gov)

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    inc_base = "snap-%s-%s" % (vol, stamp)
    inc_name = inc_base + ".inc.tar.zst"
    delta_name = inc_base + ".delta.json.zst"
    man_name = inc_base + ".manifest.jsonl.zst"
    out = os.path.join(WORK, inc_name)
    dpath = os.path.join(WORK, delta_name)
    man = os.path.join(WORK, man_name)
    now_s = time.time()
    chain_sig = json.dumps(cur_chain, sort_keys=True, ensure_ascii=False, default=str)
    reused = False
    st_prev = _load_state()
    if (st_prev.get("vol") == vol and st_prev.get("incremental") is True
            and st_prev.get("stage") in ("packed", "uploading", "window_over", "verify_failed")
            and st_prev.get("chain_sig") == chain_sig):
        ra = os.path.basename(str(st_prev.get("archive") or st_prev.get("file") or ""))
        rm = os.path.basename(str(st_prev.get("manifest") or ""))
        rd = os.path.basename(str(st_prev.get("delta") or ""))
        rp, mp, dp = os.path.join(WORK, ra), os.path.join(WORK, rm), os.path.join(WORK, rd)
        if ra and rm and rd and all(os.path.isfile(x) and os.path.getsize(x) > 0 for x in (rp, mp, dp)):
            inc_name, man_name, delta_name = ra, rm, rd
            out, man, dpath = rp, mp, dp
            reused = True
            _log("复用上次已打包的增量产物（%s，跳过重新比对与打包）" % inc_name)
    try:
        if reused:
            isize = int(st_prev.get("size") or os.path.getsize(out))
            changed_n = int(st_prev.get("changed") or 0)
            deleted_n = int(st_prev.get("deleted") or 0)
            entries = int(st_prev.get("entries") or 0)
            _patch_state(stage="packed", vol=vol, incremental=True,
                         snapshot=st_prev.get("snapshot") or "",
                         archive=inc_name, file=inc_name, manifest=man_name, delta=delta_name,
                         size=isize, changed=changed_n, deleted=deleted_n, deleted_total=deleted_n,
                         entries=entries, chain_sig=chain_sig, verified=False, err=None,
                         msg="复用已打包增量产物，准备上传", waiting_for=None,
                         pid=os.getpid(), uploading=False)
        else:
            snap_name, src = _latest_snap_dir(vol)
            _patch_state(stage="packing", vol=vol, incremental=True, snapshot=snap_name,
                         archive=inc_name, file=inc_name, manifest=man_name, delta=delta_name,
                         verified=False, err=None, msg="正在生成增量清单", waiting_for=None,
                         started=now_s, started_text=_fmt_ts(now_s), pid=os.getpid(), uploading=False)
            _check_free_space(WORK, 4 * 1024 ** 3)
            t0 = time.time()
            entries = manifest.build(man, [(src, "")], skip_fn=inc.is_skipped)
            _patch_state(manifest_at=time.time(), manifest_finished=_fmt_ts(), entries=entries,
                         msg="清单已生成，正在比对差异")
            _log("当前清单 %d 条（%.1f 分钟），开始磁盘流式比对" % (entries, (time.time() - t0) / 60.0))
            changed, deleted = inc.diff_manifest_files(prev, man, work_dir=os.path.realpath(WORK))
            _log("差异比对完成：变更/新增 %d 个，删除 %d 个（用时 %.1f 秒）" % (len(changed), len(deleted), time.time() - t0))
            _patch_state(changed=len(changed), deleted=len(deleted), deleted_total=len(deleted))

            if not changed and not deleted:
                inc.save_manifest_copy(vol, man)
                cur_chain["last_manifest"] = man_name
                cur_chain["updated"] = _fmt_ts()
                chain[vol] = cur_chain
                inc.save_chain(chain)
                _patch_state(stage="done", incremental=True, uploading=False, verified=True, err=None,
                             size=0, changed=0, deleted=0, finished=_fmt_ts(), finished_epoch=time.time(),
                             msg="快照无变化，已更新清单基线（云端增量保持最新）")
                _log("无文件变化，本轮跳过打包上传，清单副本已刷新")
                return 0

            t1 = time.time()
            _patch_state(msg="正在打包增量（%d 个文件）" % len(changed))
            isize, secs, warn_msg = inc.pack_incremental(src, changed, out)
            if warn_msg:
                _log("增量打包提示（部分文件在打包期间变动）：%s" % warn_msg[-200:], "warn")
            _log("增量包完成：%.2f GB（用时 %.0f 秒）" % (isize / 1073741824.0, time.time() - t1))
            # delta 记录：deleted_paths 存完整删除路径（restore 依赖它执行删除），另存 deleted_total
            delta_obj = {
                "vol": vol, "ts": _fmt_ts(), "base": cur_chain.get("base"),
                "changed_count": len(changed), "deleted_count": len(deleted),
                "deleted_total": len(deleted), "deleted_paths": deleted,
                "changed_paths": changed,
                "inc_version": 2,
            }
            raw_tmp = dpath + ".raw.%d" % os.getpid()
            with open(raw_tmp, "w", encoding="utf-8") as f:
                json.dump(delta_obj, f, ensure_ascii=False)
            try:
                subprocess.run(["zstd", "-q", "-f", "-o", dpath, raw_tmp], check=True, timeout=600)
            finally:
                if os.path.exists(raw_tmp):
                    os.remove(raw_tmp)
            _patch_state(stage="packed", size=isize, manifest_at=time.time(),
                         msg="增量打包完成，准备上传", chain_sig=chain_sig)
            changed_n, deleted_n = len(changed), len(deleted)

        manual = bool(gov.manual or a.manual or os.environ.get("NAS2115_MANUAL") == "1")
        ok_w, deadline, why = _wait_window_or_quota(gov, manual=manual)
        if not ok_w:
            _patch_state(stage="window_over", uploading=False, finished=_fmt_ts(), finished_epoch=time.time(),
                         msg=why or "不在上传窗口/配额已用完", err=why)
            _act("增量上传暂缓", why or "不在上传窗口", "info", notify=False)
            return 4

        _write_busy()
        try:
            fails = []
            for p, nm, label in ((out, inc_name, "增量包"), (man, man_name, "清单"), (dpath, delta_name, "删除清单")):
                _patch_state(stage="uploading", uploading=True, msg="正在上传%s %s" % (label, nm))
                ok, err, _rsz, _sh = upload(p, nm, vol, c, gov, deadline=deadline, manual=manual)
                if not ok:
                    fails.append("%s失败：%s" % (label, err))
                    break
            if fails:
                msg = "；".join(fails)
                stg = "window_over" if "窗口" in msg else "verify_failed"
                _patch_state(stage=stg, uploading=False, verified=False, err=msg, msg=msg,
                             finished=_fmt_ts(), finished_epoch=time.time())
                _act("增量镜像上传未全部成功", "%s（已中止，未更新链，下轮会从旧基线重新比对）" % msg, "warn")
                return 4 if stg == "window_over" else 5

            # 全部 3 件套上传且复核通过后才更新链！
            rec = {
                "name": inc_name,
                "manifest": man_name,
                "delta": delta_name,
                "ts": _fmt_ts(),
                "changed": changed_n,
                "deleted": deleted_n,
                "size": int(isize),
                "verified": True,
            }
            incs = [r for r in (cur_chain.get("increments") or []) if isinstance(r, dict) and r.get("name") != inc_name]
            incs.append(rec)
            cur_chain["increments"] = incs
            cur_chain["last_manifest"] = man_name
            cur_chain["updated"] = rec["ts"]
            chain[vol] = cur_chain
            inc.save_chain(chain)
            inc.save_manifest_copy(vol, man)
            _patch_state(stage="done", uploading=False, verified=True, err=None,
                         remote_size=isize, finished=rec["ts"], finished_epoch=time.time(),
                         msg="增量 %d 改 / %d 删已上传并复核一致" % (changed_n, deleted_n))
            _act("快照增量完成", "卷 %s：变更 %d、删除 %d，增量包 %.1f MB（已复核）" % (
                vol, changed_n, deleted_n, isize / 1048576.0), "info", notify=False)
            _local_cleanup(vol, chain, WORK)
            return 0
        except Blocked as e:
            set_blocked(int(os.environ.get("COOLDOWN_MIN", "120") or 120))
            _patch_state(stage="blocked", uploading=False, verified=False, err="115 风控：%s" % str(e)[:120],
                         finished=_fmt_ts(), finished_epoch=time.time())
            _act("增量上传触发 115 风控", str(e)[:140], "warn")
            return 2
        except _AbortUpload as e:
            _patch_state(stage="window_over", uploading=False, verified=False, err=str(e), msg=str(e),
                         finished=_fmt_ts(), finished_epoch=time.time())
            return 4
        finally:
            _clear_busy()
    except Blocked as e:
        set_blocked(int(os.environ.get("COOLDOWN_MIN", "120") or 120))
        _patch_state(stage="blocked", uploading=False, verified=False, err="115 风控：%s" % str(e)[:120],
                     finished=_fmt_ts(), finished_epoch=time.time())
        return 2
    except Exception as e:
        import traceback
        _log("增量镜像异常：%s\n%s" % (e, traceback.format_exc()[-1200:]), "error")
        _patch_state(stage="error", uploading=False, verified=False, err=str(e)[:240], msg=str(e)[:240],
                     finished=_fmt_ts(), finished_epoch=time.time())
        _act("快照增量异常中止", str(e)[:140], "error")
        return 1


def run_local_full(a, vol, local_dir):
    """整体备份到本地电脑目录（仅手动）：打包 → 全文件 SHA256 回读 → 写本地链/snap_chain.json → 云端清单联动。"""
    os.makedirs(WORK, exist_ok=True)
    snap_name, src = _latest_snap_dir(vol)
    stamp = _unique_stamp(local_dir, vol)
    base_name = "snap-%s-%s.tar.zst" % (vol, stamp)
    man_name = "snap-%s-%s.manifest.jsonl.zst" % (vol, stamp)
    out = os.path.join(local_dir, base_name)
    man = os.path.join(local_dir, man_name)
    now_s = time.time()
    warn = _local_dir_warning(local_dir)
    _patch_local_state(stage="packing", vol=vol, incremental=False, snapshot=snap_name,
                       dir=local_dir, archive=base_name, file=base_name, manifest=man_name,
                       verified=False, err=None, msg="正在打包整体备份（%s）" % snap_name,
                       started=now_s, started_text=_fmt_ts(now_s), pid=os.getpid(),
                       pct=0, size=0, entries=0, changed=0, deleted=0, verify=None, cloud=None,
                       warning=warn)
    try:
        size, entries = _pack_full(src, out, man)
        _patch_local_state(stage="packed", size=size, entries=entries, manifest_at=time.time(),
                           manifest_finished=_fmt_ts(), msg="整体备份打包完成，正在回读校验")
        total_bytes = size + os.path.getsize(man)

        def cb(done, total):
            pct = int(done * 100 / total) if total else 0
            _patch_local_state(stage="verifying", pct=pct, verify_done=done, verify_total=total,
                               msg="正在回读校验整体备份（%d%%）" % pct)
        _patch_local_state(stage="verifying", pct=0, verify_done=0, verify_total=total_bytes)
        verify = _verify_local_artifacts([out, man], on_progress=cb)
        if not verify["ok"]:
            _patch_local_state(stage="verify_failed", verified=False, err=verify["err"],
                               msg="回读校验失败：%s" % verify["err"], verify=verify,
                               finished=_fmt_ts(), finished_epoch=time.time())
            _act("本地镜像校验失败", "%s：%s" % (base_name, verify["err"]), "warn")
            return 5
        cloud = _local_cloud_link(vol, man)
        chain = _load_local_chain()
        old = chain.get(vol) or {}
        if old.get("base"):
            bak = chain.setdefault("_old_chains_" + vol, [])
            if isinstance(bak, list):
                bak.append({"base": old.get("base"), "increments": len(old.get("increments") or []),
                            "dir": old.get("dir"), "archived_at": _fmt_ts()})
            chain["_old_chains_" + vol] = bak[-5:]
        chain[vol] = {"base": base_name, "base_manifest": man_name, "dir": local_dir,
                      "increments": [], "updated": _fmt_ts(), "last_manifest": man_name,
                      "files": dict(verify["files"]), "entries": entries, "size": size}
        _save_local_chain(chain)
        _local_save_manifest_copy(vol, man)
        _write_local_chain_file(local_dir, chain, vol)
        done_ts = _fmt_ts()
        _patch_local_state(stage="done", verified=True, err=None, pct=100,
                           size=size, entries=entries, finished=done_ts, finished_epoch=time.time(),
                           verify=verify, cloud=cloud, msg="整体备份到本地完成并回读校验通过")
        _act("本地镜像整体备份完成", "%s：%.2f GB，清单 %d 条，已回读校验" % (
            vol, size / 1073741824.0, entries), "info", notify=False)
        return 0
    except Exception as e:
        import traceback
        _log("本地整体备份异常：%s\n%s" % (e, traceback.format_exc()[-1200:]), "error")
        _patch_local_state(stage="error", verified=False, err=str(e)[:240], msg=str(e)[:240],
                           finished=_fmt_ts(), finished_epoch=time.time())
        _act("本地镜像整体备份异常", str(e)[:140], "error")
        return 1


def run_local_incremental(a, vol, local_dir):
    """增量备份到本地电脑目录（仅手动）：基于本地上一份清单比对，只写增量三件套。"""
    os.makedirs(WORK, exist_ok=True)
    chain = _load_local_chain()
    cur = chain.get(vol) or {}
    prev = _local_prev_manifest(vol)
    base_path = os.path.join(local_dir, cur.get("base") or "")
    if not prev or not os.path.isfile(prev) or not cur.get("base") or not os.path.isfile(base_path):
        _log("本地备份尚无有效基线/上轮清单，本次自动转为整体备份")
        _patch_local_state(msg="本地尚无可用基线/上轮清单，已自动转为整体备份")
        _act("本地镜像自动转为整体备份", "卷 %s 本地无可用基线/上轮清单" % vol, "info", notify=False)
        return run_local_full(a, vol, local_dir)
    # 先用头尾哈希快速确认本地基线与清单未被改动/损坏，避免在坏基线上继续叠增量
    try:
        files_meta = cur.get("files") or {}
        _quick_check_local_file(base_path, files_meta.get(cur.get("base")))
        bm = cur.get("base_manifest") or ""
        if bm:
            _quick_check_local_file(os.path.join(local_dir, bm), files_meta.get(bm))
    except Exception as e:
        _log("本地基线快速校验失败：%s" % e, "error")
        _patch_local_state(stage="error", verified=False, err=str(e)[:240], msg="本地基线校验失败，请重新做整体备份：%s" % str(e)[:160],
                           finished=_fmt_ts(), finished_epoch=time.time())
        _act("本地镜像基线校验失败", str(e)[:140], "warn")
        return 5
    snap_name, src = _latest_snap_dir(vol)
    stamp = _unique_stamp(local_dir, vol)
    inc_base = "snap-%s-%s" % (vol, stamp)
    inc_name = inc_base + ".inc.tar.zst"
    delta_name = inc_base + ".delta.json.zst"
    man_name = inc_base + ".manifest.jsonl.zst"
    out = os.path.join(local_dir, inc_name)
    dpath = os.path.join(local_dir, delta_name)
    man = os.path.join(local_dir, man_name)
    now_s = time.time()
    warn = _local_dir_warning(local_dir)
    _patch_local_state(stage="packing", vol=vol, incremental=True, snapshot=snap_name,
                       dir=local_dir, archive=inc_name, file=inc_name, manifest=man_name, delta=delta_name,
                       verified=False, err=None, msg="正在生成当前清单", waiting_for=None,
                       started=now_s, started_text=_fmt_ts(now_s), pid=os.getpid(),
                       pct=0, changed=0, deleted=0, verify=None, cloud=None, warning=warn)
    try:
        _check_free_space(local_dir, 2 * 1024 ** 3)
        _check_free_space(WORK, 4 * 1024 ** 3)
        t0 = time.time()
        entries = manifest.build(man, [(src, "")], skip_fn=inc.is_skipped)
        _patch_local_state(manifest_at=time.time(), manifest_finished=_fmt_ts(), entries=entries,
                           msg="清单已生成，正在比对差异")
        _log("本地当前清单 %d 条（%.1f 分钟），开始磁盘流式比对" % (entries, (time.time() - t0) / 60.0))
        changed, deleted = inc.diff_manifest_files(prev, man, work_dir=os.path.realpath(WORK))
        _log("本地差异比对完成：变更/新增 %d 个，删除 %d 个（用时 %.1f 秒）" % (len(changed), len(deleted), time.time() - t0))
        _patch_local_state(changed=len(changed), deleted=len(deleted), deleted_total=len(deleted))
        if not changed and not deleted:
            try:
                os.remove(man)
            except OSError:
                pass
            cur["updated"] = _fmt_ts()
            chain[vol] = cur
            _save_local_chain(chain)
            _write_local_chain_file(local_dir, chain, vol)
            _patch_local_state(stage="done", incremental=True, verified=True, err=None, pct=100,
                               size=0, changed=0, deleted=0, finished=_fmt_ts(), finished_epoch=time.time(),
                               msg="快照无变化，未生成增量包")
            _act("本地镜像增量", "卷 %s 快照无变化，未生成增量包" % vol, "info", notify=False)
            return 0
        t1 = time.time()
        _patch_local_state(msg="正在打包增量（%d 个文件）" % len(changed))
        isize, secs, warn_msg = inc.pack_incremental(src, changed, out)
        if warn_msg:
            _log("本地增量打包提示（部分文件在打包期间变动）：%s" % warn_msg[-200:], "warn")
        _log("本地增量包完成：%.2f GB（用时 %.0f 秒）" % (isize / 1073741824.0, time.time() - t1))
        delta_obj = {
            "vol": vol, "ts": _fmt_ts(), "base": cur.get("base"),
            "changed_count": len(changed), "deleted_count": len(deleted),
            "deleted_total": len(deleted), "deleted_paths": deleted,
            "changed_paths": changed, "inc_version": 2,
        }
        raw_tmp = dpath + ".raw.%d" % os.getpid()
        with open(raw_tmp, "w", encoding="utf-8") as f:
            json.dump(delta_obj, f, ensure_ascii=False)
        try:
            subprocess.run(["zstd", "-q", "-f", "-o", dpath, raw_tmp], check=True, timeout=600)
        finally:
            if os.path.exists(raw_tmp):
                os.remove(raw_tmp)
        _patch_local_state(stage="packed", size=isize, manifest_at=time.time(), msg="增量打包完成，正在回读校验")
        total_bytes = isize + os.path.getsize(man) + os.path.getsize(dpath)

        def cb(done, total):
            pct = int(done * 100 / total) if total else 0
            _patch_local_state(stage="verifying", pct=pct, verify_done=done, verify_total=total,
                               msg="正在回读校验增量（%d%%）" % pct)
        _patch_local_state(stage="verifying", pct=0, verify_done=0, verify_total=total_bytes)
        verify = _verify_local_artifacts([out, man, dpath], on_progress=cb)
        if not verify["ok"]:
            _patch_local_state(stage="verify_failed", verified=False, err=verify["err"],
                               msg="回读校验失败：%s" % verify["err"], verify=verify,
                               finished=_fmt_ts(), finished_epoch=time.time())
            _act("本地增量校验失败", "%s：%s" % (inc_name, verify["err"]), "warn")
            return 5
        cloud = _local_cloud_link(vol, man)
        rec = {"name": inc_name, "manifest": man_name, "delta": delta_name, "ts": _fmt_ts(),
               "changed": len(changed), "deleted": len(deleted), "size": int(isize),
               "verified": True, "files": dict(verify["files"])}
        incs = [r for r in (cur.get("increments") or []) if isinstance(r, dict) and r.get("name") != inc_name]
        incs.append(rec)
        cur["increments"] = incs
        cur["last_manifest"] = man_name
        cur["updated"] = rec["ts"]
        cur["dir"] = local_dir
        chain[vol] = cur
        _save_local_chain(chain)
        _local_save_manifest_copy(vol, man)
        _write_local_chain_file(local_dir, chain, vol)
        _patch_local_state(stage="done", uploading=False, verified=True, err=None, pct=100,
                           finished=rec["ts"], finished_epoch=time.time(), verify=verify, cloud=cloud,
                           msg="增量 %d 改 / %d 删已保存到本地并回读校验通过" % (len(changed), len(deleted)))
        _act("本地镜像增量完成", "卷 %s：变更 %d、删除 %d，增量包 %.1f MB（已回读校验）" % (
            vol, len(changed), len(deleted), isize / 1048576.0), "info", notify=False)
        return 0
    except Exception as e:
        import traceback
        _log("本地增量备份异常：%s\n%s" % (e, traceback.format_exc()[-1200:]), "error")
        _patch_local_state(stage="error", verified=False, err=str(e)[:240], msg=str(e)[:240],
                           finished=_fmt_ts(), finished_epoch=time.time())
        _act("本地镜像增量异常", str(e)[:140], "error")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--vol", default="root")
    ap.add_argument("--pack-only", action="store_true")
    ap.add_argument("--manifest-only", action="store_true")
    ap.add_argument("--upload-only", action="store_true")
    ap.add_argument("--incremental", action="store_true")
    ap.add_argument("--manual", action="store_true", help="手动模式：忽略时间窗/配额，仅保留限速")
    ap.add_argument("--local", action="store_true", help="备份到本地电脑目录（仅手动操作，不接定时）")
    ap.add_argument("--local-dir", default="", help="本地电脑备份目录（绝对路径，位于 /volN、/mnt 或 /media 下）")
    a = ap.parse_args(argv)
    if not re.match(r"^[A-Za-z0-9_-]+$", a.vol or ""):
        print("非法卷名：%s" % a.vol, file=sys.stderr)
        return 10

    os.makedirs(STATE_DIR, exist_ok=True)
    lf = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("已有 snapshot_image 进程在运行，本次退出", "warn")
        return 4

    try:
        if a.local:
            if not a.manual:
                print("本地电脑备份仅允许手动操作（需要 --manual），不参与定时任务", file=sys.stderr)
                _patch_local_state(stage="error", vol=a.vol, err="本地电脑备份仅允许手动操作",
                                   msg="本地电脑备份仅允许手动操作（需要 --manual）",
                                   finished=_fmt_ts(), finished_epoch=time.time())
                return 10
            if a.upload_only or a.manifest_only:
                print("--local 不支持 --upload-only / --manifest-only", file=sys.stderr)
                return 10
            try:
                local_dir = _resolve_local_dir(a.local_dir)
            except Exception as e:
                _patch_local_state(stage="error", vol=a.vol, err=str(e)[:240], msg=str(e)[:240],
                                   finished=_fmt_ts(), finished_epoch=time.time())
                _log("本地备份目录不可用：%s" % e, "error")
                return 10
            if a.incremental:
                return run_local_incremental(a, a.vol, local_dir)
            return run_local_full(a, a.vol, local_dir)
        if blocked_left() > 0:
            _patch_state(stage="blocked", uploading=False, verified=False,
                         err="115 风控冷却中（剩余 %d 秒）" % blocked_left(), msg="115 风控冷却中")
            _log("115 风控冷却中，本次不执行")
            return 2
        c = cfg()
        if a.manual or a.incremental and os.environ.get("NAS2115_MANUAL") == "1":
            os.environ["NAS2115_MANUAL"] = "1"
        gov = Governor(c, os.path.join(STATE_DIR, "governor.json"))

        if a.upload_only:
            st = _load_state()
            rel = st.get("file") or st.get("archive")
            path = os.path.join(WORK, os.path.basename(rel)) if rel else ""
            if not path or not os.path.isfile(path):
                _patch_state(stage="error", uploading=False, verified=False, err="重传文件不存在：%s" % (rel or "无"), msg="重传文件不存在")
                return 3
            _write_busy()
            try:
                ok, err, _rsz, _sh = upload(path, os.path.basename(path), a.vol, c, gov, manual=True)
                _patch_state(stage="done" if ok else "verify_failed", uploading=False, verified=ok,
                             err=None if ok else err, finished=_fmt_ts(), finished_epoch=time.time())
                return 0 if ok else 5
            finally:
                _clear_busy()

        if a.manifest_only:
            snap_name, src = _latest_snap_dir(a.vol)
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            man_name = "snap-%s-%s.manifest.jsonl.zst" % (a.vol, stamp)
            man = os.path.join(WORK, man_name)
            os.makedirs(WORK, exist_ok=True)
            _patch_state(stage="packing", vol=a.vol, pid=os.getpid(), started=time.time(),
                         msg="正在生成清单", verified=False, err=None)
            try:
                manifest.build(man, [(src, "")], skip_fn=inc.is_skipped)
                ok, err, _rsz, _sh = upload(man, man_name, a.vol, c, gov, manual=True)
                _patch_state(stage="done" if ok else "verify_failed", uploading=False, verified=ok,
                             err=None if ok else err, finished=_fmt_ts(), finished_epoch=time.time())
                return 0 if ok else 5
            except Exception as e:
                _patch_state(stage="error", uploading=False, verified=False, err=str(e)[:200])
                return 1

        if a.incremental:
            return run_incremental(a, c, gov)
        return run_full(a, c, gov)
    except Blocked as e:
        set_blocked(120)
        _patch_state(stage="blocked", uploading=False, err=str(e)[:200])
        return 2
    except Exception as e:
        import traceback
        _log("snapshot_image 未捕获异常：%s\n%s" % (e, traceback.format_exc()[-1200:]), "error")
        _patch_state(stage="error", uploading=False, verified=False, err=str(e)[:200], finished=_fmt_ts())
        return 1
    finally:
        try:
            lf.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
