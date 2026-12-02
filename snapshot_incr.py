#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快照镜像的增量打包与链式恢复。

思路：
  基线镜像（全量 tar.zst）+ 每日增量（只含新增/修改的文件）+ 删除清单
  每次增量相对「上一次上传后的状态」，按顺序叠加即等于当前快照。

链状态存 state/snap_chain.json，恢复端据此按序还原。
"""
import json, os, subprocess, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
CHAIN = os.path.join(ROOT, "state", "snap_chain.json")
HIST = os.path.join(ROOT, "state", "snap_manifests")     # 每轮清单留存，供下次比对


def load_chain():
    try:
        with open(CHAIN, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_chain(c):
    os.makedirs(os.path.dirname(CHAIN), exist_ok=True)
    tmp = CHAIN + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CHAIN)


def read_manifest(path):
    """返回 {相对路径: (类型, 模式, 大小, mtime)}"""
    out = {}
    p = subprocess.Popen(["zstd", "-dc", os.path.realpath(path)], stdout=subprocess.PIPE, text=True)
    for line in p.stdout:
        try:
            r = json.loads(line)
        except Exception:
            continue
        out[r["p"]] = (r.get("t"), r.get("m"), r.get("z"), r.get("mt"))
    p.wait()
    return out


# 纯缓存/缩略图，备份价值低且每日全量变化（可用 SNAP_INC_SKIP 覆盖）
SKIP_PREFIX = tuple(x for x in os.environ.get(
    "SNAP_INC_SKIP",
    "thumb/,mediasrv.transcode/,.cache/,tmp/,@appmeta/,"
    "@appshare/fn-deepseek-harness/自动备份网盘/state/,"
    "@appshare/fn-deepseek-harness/自动备份网盘/logs/,"
    "@restore-,_sysbackup/").split(",") if x)

TAR_EXCLUDES = [
    "--exclude=./@appshare/fn-deepseek-harness/自动备份网盘/state",
    "--exclude=./@appshare/fn-deepseek-harness/自动备份网盘/logs",
    "--exclude=./@restore-*",
    "--exclude=./_sysbackup",
    "--exclude=./thumb",
    "--exclude=./mediasrv.transcode",
    "--exclude=./.cache",
    "--exclude=./tmp",
]

BIG = 4 * 1024 * 1024        # ≥4MB 的文件：大小不变即视为未变化


def diff(prev, cur):
    """prev/cur: read_manifest 的结果；返回 (新增或修改, 删除)

    判定规则（有意偏保守）：
      - 目录、链接、小文件：类型/权限/大小/mtime 任一变化即视为变化
      - ≥4MB 的普通文件：只比大小，大小不变就不重打
        （大文件常见"被追加日志/被 touch"导致 mtime 变化，若按 mtime 判定
         会让每日增量膨胀到几十 GB，得不偿失）
    """
    changed, deleted = [], []
    for p, v in cur.items():
        if any(p.startswith(x) for x in SKIP_PREFIX):
            continue
        old = prev.get(p)
        if old == v:
            continue
        t, m, z, mt = v
        if old and t == "f" and old[0] == "f" and old[2] == z and z >= BIG:
            continue
        changed.append(p)
    for p in prev:
        if any(p.startswith(x) for x in SKIP_PREFIX):
            continue
        if p not in cur:
            deleted.append(p)
    return changed, deleted


def pack_incremental(src, changed, out):
    """只把变化的相对路径打进 tar"""
    os.makedirs(os.path.dirname(out), exist_ok=True)
    lst = out + ".list"
    with open(lst, "w", encoding="utf-8") as f:
        for p in changed:
            f.write(p + "\n")
    # 列表是「换行分隔」的完整相对路径：不能加 --null，否则 tar 会把整个列表当成一个文件名
    cmd = ("tar -C '%s' --xattrs --xattrs-exclude='system.trim_acl' --numeric-owner "
           "--no-recursion --verbatim-files-from %s -cf - -T '%s' | zstd -3 -T0 -q -o '%s'"
           % (src, " ".join(TAR_EXCLUDES), lst, out))
    t0 = time.time()
    p = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True, timeout=6 * 3600)
    try:
        os.remove(lst)
    except Exception:
        pass
    if p.returncode != 0:
        raise RuntimeError("增量打包失败: " + (p.stderr or "")[-300:])
    return os.path.getsize(out), round(time.time() - t0, 1)


def save_manifest_copy(vol, man):
    os.makedirs(HIST, exist_ok=True)
    dst = os.path.join(HIST, "%s.manifest.jsonl.zst" % vol)
    tmp = dst + ".tmp"
    with open(os.path.realpath(man), "rb") as f, open(tmp, "wb") as g:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            g.write(b)
    os.replace(tmp, dst)
    return dst


def prev_manifest(vol):
    p = os.path.join(HIST, "%s.manifest.jsonl.zst" % vol)
    return p if os.path.exists(p) else None
