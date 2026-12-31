#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统状态备份：把 fnOS 应用配置 + 系统设置导出包打成归档，直传 115 并自动校验。

可靠性约束：
- 单实例 flock（state/.backup_system.lock，绝不删锁文件）；
- 任何失败（含异常/风控冷却）都会如实写入 STATE（ok=False），并保留上一次成功的产物引用供 L3 回读；
- 内容寻址幂等跳过时复用上次真实核验过的 pickcode/sha，绝不伪造 verified=True 或清空 pickcode；
- 小文件（<=1MB）tail 即 head（tail_sha256=head_sha256），绝不用空串 sha 充数；
- manifest 在删除 stage 前生成，与 tar 用同一套排除规则（skip_fn）和同一批根路径；
 - 系统设置导出包优先读取飞牛每日自动导出的 /vol1/_sysbackup/sys/restore.bin + meta.json；
   找不到时回退旧版 .cache.trim-sysrestore/export。超 30 天未更新（或未找到）如实标 stale=True 并告警。
"""
import fcntl, hashlib, json, os, shutil, subprocess, sys, time, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import doh
doh.install()
import nasutil
from p115client import P115Client  # noqa: F401
from sync_direct import Api, Blocked, blocked_left, set_blocked, cfg, target_parts, CK


def _act(action, msg='', lv='info'):
    try:
        import activity
        activity.emit('sysbackup', action, msg, lv)
    except Exception:
        pass


STATE = os.path.join(ROOT, "state", "system_backup.json")
LIVE = os.path.join(ROOT, "state", "system_backup_progress.json")
WORK = os.path.join(ROOT, "state", "sysbak")
SUB = "系统备份"
SNAP_ROOT = "/vol1/@snapshot/root"
_LIVE_ROOT = "/"
_VOL_ROOT = "/vol1"
SYSBACKUP_DIR = os.path.join(_VOL_ROOT, "_sysbackup", "sys")
SYSBACKUP_FILES = ("restore.bin", "meta.json")

INCLUDE_LIVE = ["etc"]
INCLUDE_SNAP = ["@appconf", ".cache.trim-sysrestore"]
EXCLUDES = ["--exclude=shadow", "--exclude=shadow-", "--exclude=gshadow", "--exclude=*.sock",
            "--exclude=*.pid", "--exclude=proc", "--exclude=sys", "--exclude=dev"]
_EXCL_NAMES = {"shadow", "shadow-", "gshadow", "proc", "sys", "dev"}


def _manifest_skip(rel):
    for part in str(rel or "").replace("\\", "/").split("/"):
        if part in _EXCL_NAMES or part.endswith('.sock') or part.endswith('.pid'):
            return True
    return False


def _log_file():
    return os.path.join(ROOT, "logs", "system-%s.log" % datetime.date.today().strftime("%Y%m%d"))


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(_log_file()), exist_ok=True)
        with open(_log_file(), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _fmt_eta(sec):
    try:
        sec = int(sec)
    except Exception:
        return ""
    if sec <= 0:
        return ""
    return "%02d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)


def _live_write(d):
    d["ts"] = time.time()
    try:
        os.makedirs(os.path.dirname(LIVE), exist_ok=True)
        nasutil.atomic_write_json(LIVE, d, indent=1)
    except Exception:
        pass


def _upload_with_progress(client, path, pid, name, cb):
    """优先用 p115oss.upload_file（支持逐字节 reporthook），不可用时退回 P115Client。"""
    try:
        from p115oss import upload_file as _up
        uid = getattr(client, "user_id", 0) or 0
        ukey = getattr(client, "user_key", "") or ""
        if callable(ukey):
            ukey = ukey() or ""
        if uid and ukey:
            return _up(path, pid=pid, filename=name, user_id=uid, user_key=ukey,
                       reporthook=cb)
    except Exception:
        pass
    return client.upload_file(path, pid=pid, filename=name)


SLICE = 1 << 20


def head_tail_sha(p, n=SLICE):
    size = os.path.getsize(p)
    with open(p, "rb") as f:
        head = f.read(n)
        if size <= n:
            tail = head
        else:
            f.seek(size - n)
            tail = f.read(n)
    return (hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest(), size)


def sha256_file(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sha1_file(p, chunk=1 << 20):
    h = hashlib.sha1()
    with open(p, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest().upper()


def maybe_encrypt(path):
    pf = os.environ.get("SYSENC_PASS_FILE", os.path.join(ROOT, "state", "sysbackup.pass"))
    if not os.path.exists(pf):
        return path, False
    out = path + ".enc"
    p = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-salt",
                        "-in", path, "-out", out, "-pass", "file:" + pf],
                       capture_output=True, text=True, timeout=600)
    if p.returncode != 0 or not os.path.exists(out):
        raise RuntimeError("加密失败: " + (p.stderr or "")[-150:])
    os.remove(path)
    return out, True


def latest_snapshot():
    try:
        snaps = [d for d in os.listdir(SNAP_ROOT)
                 if not d.startswith(".") and os.path.isdir(os.path.join(SNAP_ROOT, d))]
        snaps.sort()
        return os.path.join(SNAP_ROOT, snaps[-1]) if snaps else None
    except Exception:
        return None


def _fallback_live_dir(name):
    for base in (_VOL_ROOT, _LIVE_ROOT):
        cand = os.path.join(base, name)
        if os.path.isdir(cand):
            return cand
    return None


def build_archive(snap):
    """生成 (archive_path, sha256_digest, manifest_path, encrypted)。"""
    os.makedirs(WORK, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    raw = os.path.join(WORK, "sysconfig-%s-%d.tar.zst" % (ts, os.getpid()))
    stage = os.path.join(WORK, "stage")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    man = os.path.join(WORK, os.path.basename(raw).replace('.tar.zst', '.manifest.jsonl.zst'))
    try:
        staged = []
        for name in INCLUDE_SNAP:
            snap_src = os.path.join(snap, name) if snap else None
            src = snap_src if (snap_src and os.path.isdir(snap_src)) else _fallback_live_dir(name)
            if not src:
                log('警告：快照与线上都找不到配置目录 %s，本轮归档不含该项' % name)
                continue
            dst = os.path.join(stage, name)
            p = subprocess.run(["cp", "-a", src, dst], capture_output=True, text=True, timeout=600)
            if p.returncode != 0:
                raise RuntimeError("复制配置失败 %s: %s" % (src, (p.stderr or "")[-150:]))
            staged.append(name)
        cmd = ["tar", "--use-compress-program=zstd -3 -T0", "-cf", raw] + list(EXCLUDES)
        cmd += ["-C", stage] + staged
        live_present = [n for n in INCLUDE_LIVE if os.path.isdir(os.path.join(_LIVE_ROOT, n))]
        if live_present:
            cmd += ["-C", _LIVE_ROOT] + live_present
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if p.returncode != 0 or not os.path.exists(raw) or os.path.getsize(raw) == 0:
            raise RuntimeError("tar 打包失败(rc=%s): %s" % (p.returncode, (p.stderr or "")[-200:]))
        import manifest
        mroots = [(stage, '')] + [(os.path.join(_LIVE_ROOT, n), n + '/') for n in live_present]
        cnt = manifest.build(man, mroots, skip_fn=_manifest_skip)
        log('清单 %d 条（与 tar 同源排除规则）' % cnt)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    digest = sha256_file(raw)
    final = os.path.join(WORK, "sysconfig-%s-%s.tar.zst" % (ts, digest[:12]))
    os.replace(raw, final)
    man_final = os.path.join(WORK, os.path.basename(final).replace('.tar.zst', '.manifest.jsonl.zst'))
    os.replace(man, man_final)
    # 清理本地历史归档/清单，各保留最近 3 个（L3 回读从 115 拉取）
    for suf in ('.tar.zst', '.manifest.jsonl.zst'):
        try:
            olds = sorted([f for f in os.listdir(WORK) if f.startswith("sysconfig-") and f.endswith(suf)])
            for f in olds[:-3]:
                try:
                    os.unlink(os.path.join(WORK, f))
                except OSError:
                    pass
        except Exception:
            pass
    final, encrypted = maybe_encrypt(final)
    return final, digest, man_final, encrypted


def collect_settings(snap, max_items=5):
    """系统设置导出包，去重后只取最新 max_items 个。

    飞牛每天 00:00 由 sysrestore.service 自动导出到 /vol1/_sysbackup/sys：
    restore.bin 是当前系统设置包，meta.json 是导出元数据。只有这两者都不存在时
    才回退旧版 .cache.trim-sysrestore/export（其中是过期的手工导出包）。
    """
    found = {}

    def _add(base, names):
        for n in names:
            fp = os.path.join(base, n)
            try:
                if not os.path.isfile(fp):
                    continue
                mt = os.path.getmtime(fp)
            except OSError:
                continue
            old = found.get(n)
            if old is None or mt > old[0]:
                found[n] = (mt, fp)

    _add(SYSBACKUP_DIR, SYSBACKUP_FILES)
    if not found:
        bases = [os.path.join(snap, ".cache.trim-sysrestore", "export")] if snap else []
        bases.append(os.path.join(_VOL_ROOT, ".cache.trim-sysrestore", "export"))
        for base in bases:
            try:
                names = [n for n in os.listdir(base) if n.endswith('.bin') or n.endswith('.tar.gz')]
            except Exception:
                continue
            _add(base, names)
    top = sorted(found.items(), key=lambda kv: (-kv[1][0], kv[0]))[:max_items]
    return sorted([(n, fp) for n, (_mt, fp) in top], key=lambda x: x[0])


def ensure_dir(api, parts):
    pid = 0
    for name in parts:
        found = None
        for it in api.items(pid):
            if it.get("n") == name and it.get("cid") and it.get("s") is None:
                found = int(it["cid"])
                break
        pid = found if found else api.mkdir(pid, name)
        if not pid:
            raise RuntimeError("无法确保 115 目录存在：%s" % name)
    return pid


def upload_and_verify(api, client, path, name, pid, on_bytes=None):
    r = _upload_with_progress(client, path, pid, name, on_bytes)
    ok = bool((r or {}).get("state"))
    size = os.path.getsize(path)
    local_sha1 = sha1_file(path)
    remote = None
    for it in api.items(pid):
        if it.get("n") == name and it.get("s") is not None:
            if remote is None or int(it.get('s') or -2) == size:
                remote = it
            if int(it.get("s") or -1) == size:
                break
    got_size = int(remote.get("s") or 0) if remote else -1
    got_sha = str((remote.get("sha") or "")).upper() if remote else ""
    head_sha, tail_sha, _ = head_tail_sha(path)
    pc = (remote or {}).get("pc") or ""
    verified = bool(ok and remote is not None and got_size == size and pc and
                    (not got_sha or got_sha == local_sha1))
    rec = {'name': name, 'size': size, 'sha1': local_sha1, 'remote_size': got_size,
           'remote_sha1': got_sha, 'upload_ok': ok, 'verified': verified,
           'head_sha256': head_sha, 'tail_sha256': tail_sha, 'slice': SLICE, 'pickcode': pc}
    if not verified:
        why = []
        if not ok: why.append('接口返回失败')
        if remote is None: why.append('远端找不到同名文件')
        elif got_size != size: why.append('远端大小不符(%d!=%d)' % (got_size, size))
        if got_sha and got_sha != local_sha1: why.append('远端sha1不一致')
        if not pc: why.append('缺少pickcode')
        rec['err'] = '；'.join(why) or '未通过核验'
    return rec


def _load_prev():
    try:
        with open(STATE, encoding='utf-8') as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(d):
    d['ts_epoch'] = time.time()
    d.setdefault('ts', datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    nasutil.atomic_write_json(STATE, d, indent=1)


def _reuse_unchanged(prev, name, size, api, pid):
    """幂等跳过时复用上次已核验的 pickcode 等字段，并实时确认远端同名同尺寸文件仍在。"""
    cand = None
    for a in prev.get('artifacts') or []:
        if isinstance(a, dict) and a.get('name') == name:
            cand = a
            break
    if not cand or not cand.get('pickcode') or not cand.get('verified'):
        return None
    try:
        items = api.items(pid)
    except Exception:
        return None
    remote = next((it for it in items if it.get('n') == name and int(it.get('s') or -1) == size), None)
    if not remote:
        return None
    rec = dict(cand)
    rec.update({'skipped': True, 'reason': '本地内容未变且远端已存在，沿用上次核验结果',
                'size': size, 'remote_size': int(remote.get('s') or 0)})
    return rec


def _work():
    t0 = time.time()
    left = blocked_left()
    if left > 0:
        msg = "115 风控冷却中（剩 %d 分钟），本轮跳过" % (left // 60)
        log(msg)
        prev = _load_prev()
        prev.update({'ok': False, 'skipped': True, 'reason': msg, 'last_error': msg,
                     'ts': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
        _save_state(prev)
        _act('系统配置备份跳过', msg, 'warn')
        return 2
    c = cfg()
    base = target_parts(c["TARGET_ROOT"]) + [SUB]
    target_show = "/" + "/".join(base)
    api = Api(CK)
    client = api.c
    snap = latest_snapshot()
    log("最新快照: %s" % snap)

    _live_write({"stage": "building", "msg": "正在打包系统配置归档…", "current_file": "",
                 "target": target_show, "uploaded": 0, "total": 0, "pct": 0,
                 "speed_bps": 0, "eta": "", "eta_seconds": 0,
                 "file_index": 0, "file_count": 0})

    pid = ensure_dir(api, base)
    artifacts = []
    prev = _load_prev()
    archive, digest, man, encrypted = build_archive(snap)
    if encrypted:
        log('已加密归档（openssl aes-256-cbc）')
    log('归档完成: %s (%.1f MB) sha256=%s' % (os.path.basename(archive), os.path.getsize(archive) / 1048576.0, digest[:12]))

    archive_name = os.path.basename(archive)
    settings = collect_settings(snap)
    plan = [(archive, archive_name), (man, os.path.basename(man))]
    for name, fp in settings:
        plan.append((fp, '%s-%s' % (sha256_file(fp)[:12], name)))
    total = sum(os.path.getsize(fp) for fp, _n in plan)
    done = [0]
    nfiles = len(plan)
    idx = [0]

    def _up_one(fp, name):
        idx[0] += 1
        fsize = os.path.getsize(fp)
        t0 = time.time()
        last = [0.0]
        base_done = done[0]

        def cb(n):
            now = time.time()
            if now - last[0] < 0.4 and n < fsize:
                return
            last[0] = now
            el = max(0.001, now - t0)
            sp = n / el if n else 0.0
            up = base_done + n
            rem = max(0, total - up)
            eta = int(rem / sp) if sp > 1024 and rem > 0 else 0
            _live_write({"stage": "uploading", "msg": "正在上传 %s" % name,
                         "current_file": name, "target": target_show + "/" + name,
                         "uploaded": up, "total": total,
                         "pct": round(up * 100.0 / total, 2) if total else 0,
                         "current_bytes": n, "current_size": fsize,
                         "speed_bps": sp, "eta": _fmt_eta(eta), "eta_seconds": eta,
                         "file_index": idx[0], "file_count": nfiles})

        _live_write({"stage": "uploading", "msg": "正在上传 %s" % name,
                     "current_file": name, "target": target_show + "/" + name,
                     "uploaded": base_done, "total": total,
                     "pct": round(base_done * 100.0 / total, 2) if total else 0,
                     "current_bytes": 0, "current_size": fsize,
                     "speed_bps": 0, "eta": "", "eta_seconds": 0,
                     "file_index": idx[0], "file_count": nfiles})
        rec = upload_and_verify(api, client, fp, name, pid, on_bytes=cb)
        done[0] = base_done + fsize
        return rec

    def _skip_one(fp, name, rec):
        idx[0] += 1
        fsize = os.path.getsize(fp)
        done[0] += fsize
        _live_write({"stage": "uploading", "msg": "内容未变化，复用远端已核验文件 %s" % name,
                     "current_file": name, "target": target_show + "/" + name,
                     "uploaded": done[0], "total": total,
                     "pct": round(done[0] * 100.0 / total, 2) if total else 0,
                     "speed_bps": 0, "eta": "", "eta_seconds": 0,
                     "file_index": idx[0], "file_count": nfiles})

    reused = _reuse_unchanged(prev, archive_name, os.path.getsize(archive), api, pid)
    if reused is not None:
        log('归档内容与上次一致且远端核验记录有效，复用 pickcode（%s）' % reused.get('pickcode'))
        _skip_one(archive, archive_name, reused)
        artifacts.append(reused)
    else:
        # 若因上次内容相同跳过加密等导致文件名带 .enc，按实际文件名匹配
        artifacts.append(_up_one(archive, archive_name))

    artifacts.append(_up_one(man, os.path.basename(man)))
    for (fp, target_name) in plan[2:]:
        rec = _reuse_unchanged(prev, target_name, os.path.getsize(fp), api, pid)
        if rec is not None:
            _skip_one(fp, target_name, rec)
            artifacts.append(rec)
        else:
            artifacts.append(_up_one(fp, target_name))

    newest = 0.0
    for _n, fp in settings:
        try:
            newest = max(newest, os.path.getmtime(fp))
        except OSError:
            pass
    age_days = round((time.time() - newest) / 86400.0, 1) if newest else None
    stale = bool(age_days is None or age_days > 30)

    bad = [a for a in artifacts if not a.get('verified')]
    warnings = []
    if stale:
        warnings.append('飞牛系统配置备份（_sysbackup/sys）%s（飞牛每天 00:00 自动导出，请检查系统备份服务）' %
                        ('未找到' if age_days is None else '已 %.1f 天未更新' % age_days))
    data = {'ts': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'snapshot': snap, 'target': '/' + '/'.join(base),
            'artifacts': artifacts, 'ok': not bad, 'failed': len(bad), 'archive_sha256': digest,
            'sysrestore_age_days': age_days, 'stale': stale, 'encrypted': encrypted,
            'warnings': warnings, 'seconds': round(time.time() - t0, 1)}
    _save_state(data)
    _live_write({"stage": "done", "msg": "系统配置备份完成（%d 个产物，失败 %d）" % (len(artifacts), len(bad)),
                 "current_file": "", "target": target_show, "uploaded": total, "total": total,
                 "pct": 100 if total else 0, "speed_bps": 0, "eta": "", "eta_seconds": 0,
                 "file_index": nfiles, "file_count": nfiles, "ok": not bad,
                 "finished": datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
    log('完成：%d 个产物，失败 %d，设置包年龄 %s 天%s，用时 %.1fs' % (
        len(artifacts), len(bad), age_days, '（已过期）' if stale else '', time.time() - t0))

    # 每周日自动做一次 L3 回读校验（退出码非 0 如实发 warn 告警并写回 STATE.weekly_verify_ok）
    weekly_ok = None
    if datetime.datetime.now().weekday() == 6 and os.environ.get('VERIFY_WEEKLY', '1') == '1':
        log('周日例行回读校验…')
        for script, to in (('verify_system.py', 900), ('verify_image.py', 1800)):
            try:
                v = subprocess.run([sys.executable, os.path.join(ROOT, script)],
                                   capture_output=True, text=True, timeout=to)
                log('%s 结束（退出码 %d）' % (script, v.returncode))
                if script == 'verify_system.py':
                    weekly_ok = (v.returncode == 0)
                    if v.returncode != 0:
                        warnings.append('周日系统配置回读校验失败（退出码 %d）' % v.returncode)
            except Exception as e:
                log('%s 异常：%s' % (script, str(e)[:120]))
                if script == 'verify_system.py':
                    weekly_ok = False
                    warnings.append('周日系统配置回读异常：%s' % str(e)[:80])
        data['weekly_verify_ok'] = weekly_ok
        data['warnings'] = warnings
        _save_state(data)

    if bad or warnings:
        _act('系统配置备份需关注', '产物失败 %d 个；%s' % (len(bad), '；'.join(warnings) or '无'), 'warn')
    else:
        _act('系统配置备份完成', '%d 个产物全部通过大小/sha 核验' % len(artifacts), 'info')
    return 0 if not bad else 6


def main():
    lock_path = os.path.join(os.path.dirname(os.path.abspath(STATE)), '.backup_system.lock')
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log('已有另一个系统备份进程在运行（持有锁），本次退出（不改动状态文件）')
            return 0
        try:
            return _work()
        except Blocked as e:
            set_blocked(int(os.environ.get('COOLDOWN_MIN', '120')))
            log('115 风控拦截：%s（已进入冷却）' % str(e)[:100])
            _live_write({'stage': 'error', 'msg': '115 风控拦截：%s' % str(e)[:120],
                         'current_file': '', 'ok': False,
                         'finished': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
            prev = _load_prev()
            prev.update({'ok': False, 'last_error': '115 风控拦截：%s' % str(e)[:120],
                         'ts': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
            try:
                _save_state(prev)
            except Exception:
                pass
            _act('系统配置备份被风控拦截', str(e)[:100], 'error')
            return 2
        except Exception as e:
            import traceback
            log('系统备份失败: %s' % str(e)[:200])
            _live_write({'stage': 'error', 'msg': '系统备份失败：%s' % str(e)[:160],
                         'current_file': '', 'ok': False,
                         'finished': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
            traceback.print_exc()
            prev = _load_prev()
            prev.update({'ok': False, 'last_error': str(e)[:200],
                         'ts': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})
            try:
                _save_state(prev)
            except Exception:
                pass
            _act('系统配置备份失败', str(e)[:100], 'error')
            return 1
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
