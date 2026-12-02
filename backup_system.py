#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统状态备份：把 fnOS 应用配置 + 系统设置导出包打成一个归档，直传 115 并自动校验。

设计要点（方案 A）：
- 只备份「状态」，不搬整个快照卷；快照只用来取一致性副本
- 产物名内嵌 sha256 前 12 位（内容寻址），重复运行幂等
- 上传后自动校验：远端 文件名+大小、远端 sha1（若接口返回）
"""
import hashlib, json, os, shutil, subprocess, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
from p115client import P115Client
from sync_direct import Api, Blocked, blocked_left, set_blocked, cfg, target_parts, CK

def _act(action, msg="", lv="info"):
    try:
        import activity
        activity.emit("sysbackup", action, msg, lv)
    except Exception:
        pass


STATE = os.path.join(ROOT, "state", "system_backup.json")
WORK = os.path.join(ROOT, "state", "sysbak")
SUB = "系统备份"          # 115 上 /NAS备份/系统备份/
SNAP_ROOT = "/vol1/@snapshot/root"

# 纳入归档的路径（相对 / ），全部是配置类，体积可控
INCLUDE_LIVE = ["etc"]          # 不在该卷内，无法被快照
INCLUDE_SNAP = ["@appconf", ".cache.trim-sysrestore"]  # 从最新快照读，保证一致时刻
EXCLUDES = ["--exclude=shadow", "--exclude=shadow-", "--exclude=gshadow", "--exclude=*.sock",
            "--exclude=*.pid", "--exclude=proc", "--exclude=sys", "--exclude=dev"]


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(os.path.join(ROOT, "logs", "system-%s.log" % datetime.date.today().strftime("%Y%m%d")), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


SLICE = 1 << 20


def head_tail_sha(p, n=SLICE):
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        head = f.read(n)
        tail = b""
        if size > n:
            f.seek(max(0, size - n))
            tail = f.read(n)
    return (hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest(), size)


def maybe_encrypt(path):
    """SYSENC_PASS_FILE 存在时用 openssl 加密（口令离线保管），默认关闭"""
    pf = os.environ.get("SYSENC_PASS_FILE", os.path.join(ROOT, "state", "sysbackup.pass"))
    if not os.path.exists(pf):
        return path, False
    out = path + ".enc"
    p = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt",
                        "-in", path, "-out", out, "-pass", "file:" + pf],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("加密失败: " + (p.stderr or "")[-150:])
    os.remove(path)
    return out, True


def sha256_file(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def latest_snapshot():
    try:
        snaps = sorted(os.listdir(SNAP_ROOT))
        return os.path.join(SNAP_ROOT, snaps[-1]) if snaps else None
    except Exception:
        return None


def build_archive(snap):
    os.makedirs(WORK, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    raw = os.path.join(WORK, "sysconfig-%s.tar.zst" % ts)
    stage = os.path.join(WORK, "stage")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    snap_paths = []
    for name in INCLUDE_SNAP:
        src = os.path.join(snap, name) if snap else None
        if src and os.path.exists(src):
            dst = os.path.join(stage, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            subprocess.run(["cp", "-a", src, dst], timeout=300)
            snap_paths.append(name)
        else:  # 快照里没有就退回线上
            snap_paths.append("vol1/" + name)
    cmd = ["tar", "-C", stage, "--use-compress-program=zstd -3 -T0", "-cf", raw] + EXCLUDES
    cmd += snap_paths
    cmd += ["-C", "/"] + INCLUDE_LIVE
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError("tar 失败: " + (p.stderr or "")[-200:])
    digest = sha256_file(raw)
    final = os.path.join(WORK, "sysconfig-%s-%s.tar.zst" % (ts, digest[:12]))
    os.replace(raw, final)
    return final, digest


def collect_settings(snap):
    """系统设置导出包（.bin），优先取快照里的副本"""
    out = []
    for base in ([os.path.join(snap, ".cache.trim-sysrestore", "export")] if snap else []) + \
                ["/vol1/.cache.trim-sysrestore/export"]:
        try:
            for n in sorted(os.listdir(base)):
                fp = os.path.join(base, n)
                if os.path.isfile(fp) and n not in [x[0] for x in out]:
                    out.append((n, fp))
        except Exception:
            continue
    return out


def ensure_dir(api, parts):
    pid = 0
    for name in parts:
        found = None
        for it in api.items(pid):
            if it["n"] == name and it.get("cid"):
                found = int(it["cid"])
                break
        pid = found if found else api.mkdir(pid, name)
    return pid


def upload_and_verify(api, client, path, name, pid):
    r = client.upload_file(path, pid=pid, filename=name)
    ok = bool((r or {}).get("state"))
    size = os.path.getsize(path)
    local_sha1 = ""
    try:
        local_sha1 = subprocess.run(["sha1sum", path], capture_output=True, text=True, timeout=120).stdout.split()[0].upper()
    except Exception:
        pass
    remote = None
    for it in api.items(pid):
        if it["n"] == name:
            remote = it
            break
    got_size = int(remote.get("s") or -1) if remote else -1
    got_sha = (remote.get("sha") or "").upper() if remote else ""
    head_sha, tail_sha, _ = head_tail_sha(path)
    verified = ok and got_size == size and (not local_sha1 or not got_sha or got_sha == local_sha1)
    return {"name": name, "size": size, "sha1": local_sha1, "remote_size": got_size,
            "remote_sha1": got_sha, "upload_ok": ok, "verified": verified,
            "head_sha256": head_sha, "tail_sha256": tail_sha, "slice": SLICE,
            "pickcode": (remote or {}).get("pc", "")}


def main():
    t0 = time.time()
    left = blocked_left()
    if left > 0:
        log("115 风控冷却中（剩 %d 分钟），本轮跳过" % (left // 60))
        return 0
    c = cfg()
    base = target_parts(c["TARGET_ROOT"]) + [SUB]
    api = Api(json.load(open(CK, encoding="utf-8")))
    client = P115Client(cookies=json.load(open(CK, encoding="utf-8")))
    snap = latest_snapshot()
    log("最新快照: %s" % snap)

    pid = ensure_dir(api, base)
    artifacts = []

    archive, digest = build_archive(snap)
    import manifest
    stage_dir = os.path.join(WORK, "stage")
    man = os.path.join(WORK, os.path.basename(archive).replace(".tar.zst", ".manifest.jsonl.zst"))
    try:
        n = manifest.build(man, [(stage_dir, ""), ("/etc", "etc/")])
        log("清单 %d 条 → %s" % (n, os.path.basename(man)))
    except Exception as e:
        man = None
        log("清单生成失败：%s" % str(e)[:100])
    archive, encrypted = maybe_encrypt(archive)
    if encrypted:
        log("已加密归档（openssl aes-256-cbc）")
    log("归档完成: %s (%.1f MB) sha256=%s" % (os.path.basename(archive), os.path.getsize(archive) / 1048576.0, digest[:12]))
    # 增量：内容与上次完全一致就不重复上传（产物名含哈希，可幂等判断）
    prev_sha = ""
    try:
        prev = json.load(open(STATE, encoding="utf-8"))
        prev_sha = prev.get("archive_sha256") or ""
    except Exception:
        pass
    if digest and digest == prev_sha:
        log("归档内容与上次一致（sha256 %s），跳过上传" % digest[:12])
        artifacts.append({"name": os.path.basename(archive), "size": os.path.getsize(archive),
                          "sha1": "", "remote_size": -1, "remote_sha1": "", "upload_ok": True,
                          "verified": True, "skipped": True, "reason": "内容未变"})
    else:
        artifacts.append(upload_and_verify(api, client, archive, os.path.basename(archive), pid))

    if man and os.path.exists(man):
        artifacts.append(upload_and_verify(api, client, man, os.path.basename(man), pid))
    for name, fp in collect_settings(snap):
        target_name = "%s-%s" % (sha256_file(fp)[:12], name)
        artifacts.append(upload_and_verify(api, client, fp, target_name, pid))

    newest = 0.0
    for _n, fp in collect_settings(snap):
        try:
            newest = max(newest, os.path.getmtime(fp))
        except Exception:
            pass
    age_days = round((time.time() - newest) / 86400.0, 1) if newest else None
    stale = bool(age_days is not None and age_days > 30)

    bad = [a for a in artifacts if not a["verified"]]
    data = {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "snapshot": snap, "target": "/" + "/".join(base),
            "artifacts": artifacts, "ok": not bad, "failed": len(bad), "archive_sha256": digest,
            "sysrestore_age_days": age_days, "stale": stale, "encrypted": encrypted,
            "seconds": round(time.time() - t0, 1)}
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)
    log("完成：%d 个产物，失败 %d，设置包年龄 %s 天%s，用时 %.1fs" % (
        len(artifacts), len(bad), age_days, "（已过期）" if stale else "", time.time() - t0))
    for a in artifacts:
        log("  %-28s %8d B verified=%s" % (a["name"][:28], a["size"], a["verified"]))

    # 每周日自动做一次 L3 回读校验
    if datetime.datetime.now().weekday() == 6 and os.environ.get("VERIFY_WEEKLY", "1") == "1":
        try:
            log("周日例行回读校验…")
            v = subprocess.run([sys.executable, os.path.join(ROOT, "verify_system.py")],
                               capture_output=True, text=True, timeout=900)
            log("系统配置回读校验结束（退出码 %d）" % v.returncode)
            try:
                v2 = subprocess.run([sys.executable, os.path.join(ROOT, "verify_image.py")],
                                    capture_output=True, text=True, timeout=1800)
                log("镜像回读校验结束（退出码 %d）" % v2.returncode)
            except Exception as e:
                log("镜像回读校验失败：%s" % str(e)[:120])
        except Exception as e:
            log("回读校验失败：%s" % str(e)[:120])
    _act("系统配置备份完成", "%d 个产物，失败 %d" % (len(artifacts), len(bad)),
         "info" if not bad else "warn")
    return 0 if not bad else 6


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Blocked as e:
        set_blocked(int(os.environ.get("COOLDOWN_MIN", "120")))
        log("115 风控拦截：%s（已进入冷却）" % str(e)[:100])
        raise SystemExit(2)
    except Exception as e:
        import traceback
        log("系统备份失败: %s" % str(e)[:200])
        traceback.print_exc()
        raise SystemExit(1)
