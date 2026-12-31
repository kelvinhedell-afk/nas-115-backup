#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS → 115 备份控制台（Python 标准库，无第三方依赖）"""
import base64, hashlib, hmac, json, os, re, shutil, signal, socket, subprocess, sys, tempfile, time, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import notifier
except Exception:          # 缺模块也不能让 WebUI 起不来
    notifier = None

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import nasutil
CONF = os.path.join(ROOT, "config.env")
WEBC = os.path.join(ROOT, "web.conf")
SYNC = os.path.join(ROOT, "sync-to-115.sh")
SYNC_PY = os.path.join(ROOT, "sync_direct.py")
VENV_PY = os.path.join(ROOT, ".venv", "bin", "python")
PROG115 = os.path.join(ROOT, "state", "progress115.json")
COOKIES = os.path.join(ROOT, "state", "115_cookies.json")
QRIMG = os.path.join(ROOT, "state", "115_qr.png")
QRST = os.path.join(ROOT, "state", "qr_status.json")
CKST = os.path.join(ROOT, "state", "cookie_status.json")
QRPY = os.path.join(ROOT, "login_qr_web.py")
BLOCKF = os.path.join(ROOT, "state", "blocked_until")
LOGS = os.path.join(ROOT, "logs")
CRON = "/etc/cron.d/nas2-115"
UI = os.path.join(ROOT, "ui.html")
SEP = "\x1f"
SMB_MOUNT_ROOT = "/mnt/nas2-115-pc"

DEFAULTS = dict(TARGET_ROOT="115open:/NAS备份", CD2_URL="http://127.0.0.1:19798/dav",
                CD2_USER="", CD2_PASS="", DELETE_EXTRA="0", TRANSFERS="2", CHECKERS="4",
                BWLIMIT="20M", SOURCE_DIRS="", EXCLUDES="@eaDir #recycle .DS_Store Thumbs.db *.tmp *.part",
                COMPARE_AFTER="1", UPLOAD_WINDOW="01:00-06:00", UPLOAD_RATE="3M",
                DUTY_ON="45", DUTY_OFF="15", DAILY_MAX_GB="40", REBOOT_WINDOW="", UPLINK_MBPS="150",
                PUSHPLUS_TOKEN="", PUSH_LEVEL="warn", PUSH_DAILY_MAX="30",
                PUSH_DEDUPE_MIN="30", PUSH_ENABLED="1", LOCAL_IMAGE_DIR="")


def _validate_local_image_dir(path, create=False):
    """本地电脑备份目录校验：绝对路径、位于存储卷内、不落在程序/系统目录，create 时验证可写。"""
    p = str(path or "").strip()
    if not p:
        return "", "本地备份目录不能为空"
    if "\x00" in p:
        return "", "本地备份目录包含非法字符"
    if not os.path.isabs(p):
        return "", "本地备份目录必须是绝对路径"
    real = os.path.realpath(p)
    if real == "/":
        return "", "不能使用根目录 /"
    allowed = (real == "/mnt" or real.startswith("/mnt/") or real == "/media" or real.startswith("/media/")
               or bool(re.match(r"^/vol\d+(/|$)", real)))
    if not allowed:
        return "", "本地备份目录只允许在存储卷内（/volN、/mnt、/media）"
    if re.match(r"^/vol1/@(appcenter|appdata|appshare|apphome|appmeta|snapshot|restore-)", real):
        return "", "不能使用飞牛应用/系统目录作为本地备份目录"
    for f in (os.path.realpath(ROOT), os.path.realpath(_sp("")), "/vol1/@snapshot"):
        if real == f or real.startswith(f.rstrip("/") + "/"):
            return "", "不能使用程序目录、状态目录或系统快照目录作为本地备份目录"
    if create:
        try:
            os.makedirs(real, exist_ok=True)
            if not os.path.isdir(real):
                return "", "本地备份路径不是目录"
            fd, tp = tempfile.mkstemp(prefix=".nas2115-write-test-", dir=real)
            os.close(fd)
            os.remove(tp)
        except Exception as e:
            return "", "本地备份目录不可写：%s" % str(e)[:100]
    return real, ""


def _is_root():
    return os.geteuid() == 0


def _smb_parse(data):
    """校验电脑共享参数；返回 (host, share, user, pass, domain, err)。"""
    data = data or {}
    host = str(data.get("host") or "").strip()
    share = str(data.get("share") or "").strip()
    raw = str(data.get("addr") or data.get("path") or "").strip()
    if raw and (not host or not share):
        s = raw
        for pre in ("smb://", "cifs://", "\\\\", "//"):
            if s.lower().startswith(pre.lower()):
                s = s[len(pre):]
                break
        s = s.strip("/\\")
        parts = [x for x in re.split(r"[\\/]+", s) if x]
        if parts and not host:
            host = parts[0]
        if len(parts) > 1 and not share:
            share = parts[1]
    if not host or len(host) > 253 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", host):
        return "", "", "", "", "", "电脑地址不合法（填 IP 或主机名，例如 192.168.31.100）"
    if (not share or len(share) > 128 or share in (".", "..")
            or any(c in share for c in "/\\\x00\r\n")):
        return "", "", "", "", "", "共享名不合法（例如 backup，不要带斜杠）"
    user = str(data.get("user") or "").strip()
    passwd = str(data.get("pass") or "")
    domain = str(data.get("domain") or "").strip()
    for label, v in (("用户名", user), ("密码", passwd), ("域名", domain)):
        if any(c in v for c in "\x00\r\n"):
            return "", "", "", "", "", label + "包含非法字符"
    return host, share, user, passwd, domain, ""


def _smb_mountpoint(host, share):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", "%s_%s" % (host, share)).strip("_")[:60] or "share"
    digest = hashlib.sha1(("%s/%s" % (host, share)).encode("utf-8")).hexdigest()[:8]
    return os.path.join(SMB_MOUNT_ROOT, "%s_%s" % (safe, digest))


def _smb_mounts():
    out = {}
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    out[parts[1].replace("\\040", " ")] = (parts[0], parts[2])
    except Exception:
        pass
    return out


def _smb_mounted(mp):
    if not mp:
        return False
    info = _smb_mounts().get(os.path.realpath(mp))
    return bool(info and info[1] in ("cifs", "smb3"))


def _smb_mount_bin():
    return shutil.which("mount.cifs") or ("/sbin/mount.cifs" if os.path.exists("/sbin/mount.cifs") else "")


def _smb_mount(host, share, user="", passwd="", domain=""):
    """把电脑上的 SMB 共享挂载到 NAS，返回 (mountpoint, err)。仅 root 可挂载。"""
    if not _is_root():
        return "", "连接电脑共享需要 root 权限（请确认应用以 root 运行）"
    mp = _smb_mountpoint(host, share)
    try:
        os.makedirs(SMB_MOUNT_ROOT, exist_ok=True)
        os.makedirs(mp, exist_ok=True)
    except Exception as e:
        return "", "创建挂载点失败：%s" % str(e)[:120]
    if _smb_mounted(mp):
        return mp, ""
    bin_ = _smb_mount_bin()
    if not bin_:
        return "", "系统缺少 mount.cifs（无法挂载电脑共享）"
    cred = None
    try:
        opts = ["vers=3.0", "iocharset=utf8", "file_mode=0644", "dir_mode=0755",
                "noserverino", "uid=0", "gid=0"]
        if user:
            os.makedirs(os.path.dirname(_sp("smb.json")) or ".", exist_ok=True)
            fd, cred = tempfile.mkstemp(prefix=".nas2115-smb-", dir=os.path.dirname(_sp("smb.json")) or ".")
            os.chmod(cred, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("username=%s\n" % user)
                f.write("password=%s\n" % passwd)
                if domain:
                    f.write("domain=%s\n" % domain)
            opts.append("credentials=%s" % cred)
        else:
            opts.append("guest")
        cmd = [bin_, "//%s/%s" % (host, share), mp, "-o", ",".join(opts)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            lines = [x for x in (r.stderr or r.stdout or "").strip().splitlines() if x.strip()]
            detail = lines[-1] if lines else ("mount.cifs 退出码 %s" % r.returncode)
            return "", ("连接电脑共享失败：%s（请检查电脑是否开机、共享是否开启、账号密码/来宾权限）" % detail[:180])
    except subprocess.TimeoutExpired:
        return "", "连接电脑共享超时（检查电脑 IP、网络与防火墙 445 端口）"
    except Exception as e:
        return "", "连接电脑共享失败：%s" % str(e)[:160]
    finally:
        if cred:
            try:
                os.remove(cred)
            except Exception:
                pass
    if not _smb_mounted(mp):
        return "", "挂载命令返回成功但未检测到共享挂载，请检查系统 cifs 模块"
    cfgd = {"host": host, "share": share, "user": user, "pass": passwd,
            "domain": domain, "mountpoint": mp, "ts": time.time()}
    try:
        p = _sp("smb.json")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfgd, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        os.chmod(p, 0o600)
    except Exception:
        pass
    return mp, ""


def _smb_ensure_for_dir(real):
    """目录位于电脑共享挂载点下时，若挂载已丢失则按保存的连接信息自动重挂。"""
    real = os.path.realpath(str(real or ""))
    if not (real == SMB_MOUNT_ROOT or real.startswith(SMB_MOUNT_ROOT + "/")):
        return True, ""
    d = read_json(_sp("smb.json"), None) or {}
    mp = os.path.realpath(str(d.get("mountpoint") or "")) if d.get("mountpoint") else ""
    if not mp:
        return False, "该目录位于电脑共享挂载点，但尚未连接电脑共享，请先点「连接电脑共享」"
    if not (real == mp or real.startswith(mp.rstrip("/") + "/")):
        return False, "当前电脑共享配置与所选目录不匹配，请重新连接电脑共享"
    if _smb_mounted(mp):
        return True, ""
    _mp, err = _smb_mount(str(d.get("host") or ""), str(d.get("share") or ""),
                          str(d.get("user") or ""), str(d.get("pass") or ""),
                          str(d.get("domain") or ""))
    return (True, "") if not err else (False, err)


def _smb_public():
    d = read_json(_sp("smb.json"), None) or {}
    if not d:
        return {"configured": False, "mounted": False}
    mp = str(d.get("mountpoint") or "")
    return {"configured": True, "host": d.get("host"), "share": d.get("share"),
            "user": d.get("user"), "domain": d.get("domain"),
            "mountpoint": mp, "mounted": bool(mp and _smb_mounted(mp))}


def _smb_in_use(mp):
    mp = os.path.realpath(mp)
    for pid, argv in nasutil.procs_by_script("snapshot_image.py"):
        if "--local" not in argv:
            continue
        for a in argv:
            if isinstance(a, str) and a.startswith("/"):
                ra = os.path.realpath(a)
                if ra == mp or ra.startswith(mp.rstrip("/") + "/"):
                    return pid
    return None


def _smb_umount(mp):
    mp = os.path.realpath(mp)
    if not _smb_mounted(mp):
        return True, "电脑共享未挂载"
    pid = _smb_in_use(mp)
    if pid:
        return False, "本地镜像任务（PID %s）正在使用该共享，先停止或等待完成再断开" % pid
    um = shutil.which("umount") or "/bin/umount"
    try:
        r = subprocess.run([um, mp], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()[:160]
            return False, "断开失败：%s" % (detail or ("umount 退出码 %s" % r.returncode))
    except Exception as e:
        return False, "断开失败：%s" % str(e)[:120]
    return True, "已断开电脑共享"


def _sp(name):
    """state 下文件路径：运行时按当前 ROOT 计算（测试 patch ROOT 时自然隔离）。"""
    return os.path.join(ROOT, "state", name)


def _py():
    return VENV_PY if os.path.exists(VENV_PY) else sys.executable


def read_web():
    try:
        with open(WEBC, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            return d
    except Exception:
        pass
    return {"port": 8899, "user": "admin", "pass": ""}


def write_web(d):
    nasutil.atomic_write_json(WEBC, d, mode=0o600)


_WIN_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d$")
_SIZE_RE = re.compile(r"^\d+(?:\.\d+)?[KMGT]?$", re.I)


def _bool01(v, dflt="0"):
    if isinstance(v, bool):
        return "1" if v else "0"
    s = str(v if v is not None else dflt).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return "1"
    if s in ("0", "false", "no", "off", ""):
        return "0"
    raise ValueError("开关值必须是 0 或 1")


def _int_in(v, lo, hi, dflt, label):
    if v is None or str(v).strip() == "":
        return str(dflt)
    try:
        x = float(str(v).strip())
        if x != int(x):
            raise ValueError
        n = int(x)
    except Exception:
        raise ValueError("%s 必须是整数" % label)
    if n < lo or n > hi:
        raise ValueError("%s 必须在 %s~%s 之间" % (label, lo, hi))
    return str(n)


def _float_in(v, lo, hi, dflt, label):
    if v is None or str(v).strip() == "":
        return str(dflt)
    try:
        x = float(str(v).strip())
    except Exception:
        raise ValueError("%s 必须是数字" % label)
    if not (lo <= x <= hi):   # NaN 比较恒 False，一并拦截
        raise ValueError("%s 必须在 %s~%s 之间" % (label, lo, hi))
    return str(int(x)) if x == int(x) else str(x)


def _window(v, label):
    s = str(v or "").strip()
    if not s:
        return ""
    if not _WIN_RE.match(s):
        raise ValueError(label + " 格式应为 HH:MM-HH:MM（如 01:00-06:00），留空表示全天")
    return s


def _size_str(v, label):
    s = str(v or "").strip()
    if not _SIZE_RE.match(s):
        raise ValueError(label + " 格式不正确（示例：10M、3M、0.5G）")
    return s.upper()


def normalize_cfg_updates(data):
    """校验并清洗配置项；非法值抛 ValueError（接口层转成 400 人话提示，绝不 500）。"""
    if not isinstance(data, dict):
        raise ValueError("配置必须是 JSON 对象")
    out = {}
    for k, v in data.items():
        if k not in DEFAULTS:
            continue
        if k in ("DELETE_EXTRA", "COMPARE_AFTER"):
            out[k] = _bool01(v)
        elif k == "PUSH_ENABLED":
            out[k] = _bool01(v, "1")
        elif k == "TRANSFERS":
            out[k] = _int_in(v, 1, 32, 2, "并发上传数")
        elif k == "CHECKERS":
            out[k] = _int_in(v, 1, 128, 4, "并发检查数")
        elif k == "DUTY_ON":
            out[k] = _int_in(v, 0, 120, 45, "占空比上传分钟")
        elif k == "DUTY_OFF":
            out[k] = _int_in(v, 0, 120, 15, "占空比休息分钟")
        elif k == "DAILY_MAX_GB":
            out[k] = _float_in(v, 0, 1000000, 40, "每日配额 GB")
        elif k == "UPLINK_MBPS":
            out[k] = _float_in(v, 1, 100000, 150, "上行带宽 Mbps")
        elif k == "PUSH_DAILY_MAX":
            out[k] = _int_in(v, 1, 200, 30, "推送每日上限")
        elif k == "PUSH_DEDUPE_MIN":
            out[k] = _int_in(v, 0, 10080, 30, "推送去重分钟")
        elif k == "PUSH_LEVEL":
            lv = str(v or "warn").strip().lower()
            if lv not in ("debug", "info", "notice", "warn", "error", "critical"):
                raise ValueError("推送等级不合法（可选 warn/error/info 等）")
            out[k] = lv
        elif k == "UPLOAD_WINDOW":
            out[k] = _window(v, "上传时间窗")
        elif k == "REBOOT_WINDOW":
            out[k] = _window(v, "重启避开时段")
        elif k == "BWLIMIT":
            out[k] = _size_str(v, "带宽限速")
        elif k == "UPLOAD_RATE":
            out[k] = _size_str(v, "上传限速")
        elif k == "TARGET_ROOT":
            s = str(v or "").strip()
            if not s:
                raise ValueError("目标目录不能为空")
            out[k] = s
        elif k == "PUSHPLUS_TOKEN":
            out[k] = str(v or "").strip()
        elif k == "LOCAL_IMAGE_DIR":
            s = str(v or "").strip()
            if s:
                real, err = _validate_local_image_dir(s, create=False)
                if err:
                    raise ValueError(err)
                s = real
            out[k] = s
        elif k in ("SOURCE_DIRS", "EXCLUDES", "CD2_URL", "CD2_USER", "CD2_PASS"):
            out[k] = str(v if v is not None else "").strip()
        else:
            out[k] = str(v if v is not None else "").strip()
    return out


def read_cfg():
    # 纯 Python 解析，绝不 bash source（避免每次轮询 fork bash、命令替换 RCE、空值被忽略）
    raw = nasutil.read_env(CONF)
    cfg = dict(DEFAULTS)
    for k in DEFAULTS:
        if k in raw:
            cfg[k] = raw[k]
    return cfg


def write_cfg(cfg):
    clean = normalize_cfg_updates(cfg)
    # 保留 config.env 中本页面不管理的其它键，不随手抹掉用户手写的高级配置
    raw = nasutil.read_env(CONF)
    q = nasutil.quote_env_value
    lines = [
        "# ===== NAS → 115 自动备份配置（WebUI 维护，也可手改）=====",
        "# 源：要备份的目录，每行一个",
        "SOURCE_DIRS=" + q(clean.get("SOURCE_DIRS", "")), "",
        "# 目标：115 里的目录（支持 cd2:/... 或 /目录 写法，走 115 官方接口直传）",
        "TARGET_ROOT=" + q(clean.get("TARGET_ROOT", DEFAULTS["TARGET_ROOT"])), "",
        "# 兼容保留字段（上传不再使用 CD2 WebDAV）",
        "CD2_URL=" + q(clean.get("CD2_URL", DEFAULTS["CD2_URL"])),
        "CD2_USER=" + q(clean.get("CD2_USER", "")),
        "CD2_PASS=" + q(clean.get("CD2_PASS", "")), "",
        "# 排除的目录名/文件名模式，空格分隔",
        "EXCLUDES=" + q(clean.get("EXCLUDES", DEFAULTS["EXCLUDES"])), "",
        "# 目标端多余文件是否删除（1=镜像删除，0=只增改）",
        "DELETE_EXTRA=" + clean.get("DELETE_EXTRA", "0"), "",
        "# 并发与限速",
        "TRANSFERS=" + clean.get("TRANSFERS", "2"),
        "CHECKERS=" + clean.get("CHECKERS", "4"),
        "BWLIMIT=" + q(clean.get("BWLIMIT", "20M")),
        "# 同步完成后自动核对（1=开）",
        "COMPARE_AFTER=" + clean.get("COMPARE_AFTER", "1"), "",
        "# ===== 上传节流（防运营商误判 PCDN）=====",
        "UPLOAD_WINDOW=" + q(clean.get("UPLOAD_WINDOW", "01:00-06:00")),
        "UPLOAD_RATE=" + q(clean.get("UPLOAD_RATE", "3M")),
        "DUTY_ON=" + clean.get("DUTY_ON", "45"),
        "DUTY_OFF=" + clean.get("DUTY_OFF", "15"),
        "DAILY_MAX_GB=" + clean.get("DAILY_MAX_GB", "40"),
        "# 路由器每日重启时段（如 03:30-03:35），空串=不处理",
        "REBOOT_WINDOW=" + q(clean.get("REBOOT_WINDOW", "")),
        "# 家宽上行带宽（Mbps），用于页面显示占用比例",
        "UPLINK_MBPS=" + clean.get("UPLINK_MBPS", "150"), "",
        "# ===== 告警推送（PushPlus）=====",
        "PUSHPLUS_TOKEN=" + q(clean.get("PUSHPLUS_TOKEN", "")),
        "PUSH_LEVEL=" + q(clean.get("PUSH_LEVEL", "warn")),
        "PUSH_DAILY_MAX=" + clean.get("PUSH_DAILY_MAX", "30"),
        "PUSH_DEDUPE_MIN=" + clean.get("PUSH_DEDUPE_MIN", "30"),
        "PUSH_ENABLED=" + clean.get("PUSH_ENABLED", "1"), "",
        "# ===== 本地电脑快照镜像备份（仅手动操作）=====",
        "# 本地目录必须位于 /volN、/mnt、/media 等存储卷内，留空表示未启用",
        "LOCAL_IMAGE_DIR=" + q(clean.get("LOCAL_IMAGE_DIR", "")), "",
    ]
    for k, v in raw.items():
        if k not in DEFAULTS:
            lines.append(k + "=" + q(v))
    nasutil.atomic_write_text(CONF, "\n".join(lines) + "\n", mode=0o600)


PROC_ROOT = "/proc"


def _iter_procs():
    """遍历 /proc，产出 (pid, argv)。读不到命令行的进程（权限/已退出）跳过。"""
    for d in os.listdir(PROC_ROOT):
        if not d.isdigit() or d == str(os.getpid()):
            continue
        try:
            with open(os.path.join(PROC_ROOT, d, "cmdline"), "rb") as f:
                argv = [x.decode("utf-8", "replace") for x in f.read().split(b"\0") if x]
        except Exception:
            continue
        if argv:
            yield int(d), argv


def procs_running(*names):
    """按脚本文件名精确匹配（argv[0] basename，或 python/sh 的第一个脚本参数 basename），
    绝不因子串出现在编辑器/grep/命令参数里就误判。"""
    want = [n for n in names if n]
    out = set()
    for pid, argv in _iter_procs():
        for n in want:
            if nasutil.match_argv_script(argv, n):
                out.add(pid)
                break
    return sorted(out)


def proc_running(name):
    return bool(procs_running(name))


def syncing():
    return procs_running("sync-to-115.sh", "sync_direct.py")


def _spawn(args, out, env=None):
    try:
        return subprocess.Popen(args, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                start_new_session=True, cwd=ROOT,
                                env=dict(os.environ, **(env or {})))
    except Exception:
        return None


def start_sync(manual=True):
    """manual=True：网页上点「立即同步」，忽略上传时间窗/每日配额（限速仍生效）。
    只走官方接口直传（sync_direct.py），绝不回退到已证伪的 CD2 WebDAV 幻影写入。"""
    pids = syncing()
    if pids:
        return False, "已经在同步中（PID " + ", ".join(str(p) for p in pids[:3]) + "），要重跑请先点“停止”"
    if not os.path.exists(SYNC_PY):
        return False, "缺少 sync_direct.py，安装包不完整"
    if not os.path.exists(COOKIES):
        return False, "还没有 115 Cookie，请先在「备份 → 115 登录」扫码登录或粘贴 Cookie"
    os.makedirs(LOGS, exist_ok=True)
    lp = os.path.join(LOGS, "runner.out")
    py = _py()
    cmdv = [py, SYNC_PY]
    envv = {"NAS2115_MANUAL": "1"} if manual else {}
    unit = "nas2-115-sync-" + str(int(time.time()))
    note = "（手动：忽略时间窗/每日配额，限速仍生效）" if manual else "（定时：按时间窗与配额）"

    # 优先 systemd 独立 scope 启动（重启 WebUI 不杀同步）；已拉起但还没匹配到进程时先多等一会儿，绝不重复拉起
    if os.geteuid() == 0 and os.path.exists("/usr/bin/systemd-run") and os.path.isdir("/run/systemd/system"):
        extra = ["--setenv=NAS2115_MANUAL=1"] if manual else []
        out = open(lp, "ab")
        try:
            p1 = _spawn(["systemd-run", "--scope", "--collect", "-q", "--unit", unit] + extra +
                        ["--"] + cmdv, out, envv)
        finally:
            out.close()
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if syncing():
                return True, "已启动（直传 115，独立 scope: " + unit + "）" + note
            if p1 is not None and p1.poll() not in (None, 0) and not syncing():
                break  # systemd-run 明确失败才回退直接拉起
            time.sleep(0.3)
        if syncing():
            return True, "已启动（直传 115，独立 scope: " + unit + "）" + note

    out = open(lp, "ab")
    try:
        p = _spawn(cmdv, out, envv)
    finally:
        out.close()
    if not p:
        return False, "启动失败：无法创建同步进程"
    deadline = time.time() + 1.2
    while time.time() < deadline:
        if syncing():
            return True, "已启动（直传 115，PID " + str(p.pid) + "）" + note
        rc = p.poll()
        if rc is not None:
            if rc == 0:
                return True, "已启动（任务很快结束，请查看运行记录）" + note
            lines = nasutil.tail_lines(lp, 10)
            return False, "同步启动后立即退出（码 %s）：%s" % (rc, " | ".join(lines[-3:])[-240:])
        time.sleep(0.2)
    return True, "已启动（PID " + str(p.pid) + "，正在加载）" + note


def stop_sync():
    pids = syncing()
    if not pids:
        return False, "当前没有任务在跑"
    for pid in pids:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    time.sleep(1.5)
    for pid in syncing():
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except Exception:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return True, "已停止"


UNIT = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12,
        "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4}


def _to_bytes(num, unit):
    try:
        return float(num) * UNIT.get(unit, 1)
    except Exception:
        return 0.0


def progress():
    try:
        with open(PROG115, encoding="utf-8") as f:
            p = json.load(f)
        live = bool(syncing())
        p_run = bool(p.get("running")) and live
        try:
            age = time.time() - float(p.get("ts") or 0)
        except Exception:
            age = 0.0
        if p_run or age < 86400:
            sp = float(p.get("speed") or 0)
            if not (10240 < sp < 1e9):    # NaN/负数/过小/天文数字一律视为 0
                sp = 0.0
            eta = p.get("eta") or ""
            if not p_run or sp <= 10240 or len(str(eta)) > 12:
                eta = ""
            cur = p.get("current")
            if isinstance(cur, str):
                cur = {"name": cur, "size": 0, "started": 0, "target": p.get("target") or ""}
            elif isinstance(cur, dict):
                cur = dict(cur)
                cur.setdefault("target", p.get("target") or "")
            else:
                cur = {}
            try:
                eta_sec = int(p.get("eta_seconds") or 0) if eta else 0
            except Exception:
                eta_sec = 0
            return {"running": p_run, "src": p.get("src") or "",
                    "copied": p.get("files_done") or 0, "last_file": p.get("last_file") or "",
                    "current": cur, "target": p.get("target") or "", "recent": p.get("recent") or [],
                    "error_list": p.get("error_list") or [], "dirs": p.get("dirs") or [],
                    "skipped": p.get("skipped") or 0, "aborted": bool(p.get("running")) and not live,
                    "stat": {"done": p.get("bytes_done") or 0, "total": p.get("bytes_total") or 0,
                             "percent": int(p.get("pct") or 0),
                             "speed": ("%.1f MB/s" % (sp / 1048576)) if (sp and p_run) else "",
                             "speed_bps": sp if p_run else 0, "eta": eta, "eta_seconds": eta_sec,
                             "stale": not p_run},
                    "overall": {"done": p.get("bytes_done") or 0, "total": p.get("bytes_total") or 0,
                                "percent": int(p.get("pct") or 0),
                                "dir_index": p.get("dir_index") or 0,
                                "dir_count": p.get("dir_count") or len(p.get("dirs") or []),
                                "files_total": p.get("files_total") or 0}}
    except Exception:
        pass
    today = datetime.date.today().strftime("%Y%m%d")
    lp = os.path.join(LOGS, "sync-" + today + ".log")
    running = bool(syncing())
    if not os.path.exists(lp):
        return {"running": running}
    try:
        with open(lp, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 262144))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return {"running": running}
    cur_src = ""
    idx = -1
    for i in range(len(lines) - 1, -1, -1):
        m = re.search(r"==> 同步 (.+?)  →", lines[i])
        if m:
            cur_src = m.group(1).strip()
            idx = i
            break
    seg = lines[idx:] if idx >= 0 else lines
    copied = sum(1 for l in seg if "Copied (" in l)
    last_file = ""
    for l in reversed(seg):
        m = re.search(r": (.+): Copied", l)
        if m:
            last_file = m.group(1)
            break
    st = {}
    for l in reversed(seg[-200:]):
        m = re.search(r"([\d.]+)\s*([KMGT]?i?B)\s*/\s*([\d.]+)\s*([KMGT]?i?B),\s*(\d+)%,\s*([\d.]+)\s*([KMGT]?i?B)/s,\s*ETA\s+(\S+)", l)
        if m:
            done = _to_bytes(m.group(1), m.group(2))
            total = _to_bytes(m.group(3), m.group(4))
            st = {"done": done, "total": total, "percent": int(m.group(5)),
                  "speed": m.group(6) + " " + m.group(7) + "/s",
                  "speed_bps": _to_bytes(m.group(6), m.group(7)),
                  "eta": m.group(8)}
            break
    overall = None
    try:
        c = read_cfg()
        cmpdata = read_compare() or {}
        sizes = {}
        for s in cmpdata.get("sources", []):
            sizes[s.get("src", "")] = s.get("local_bytes") or 0
        order = [x.strip() for x in c.get("SOURCE_DIRS", "").splitlines() if x.strip()]
        if order:
            base = 0.0
            for s in order:
                if s == cur_src:
                    break
                base += sizes.get(s, 0)
            total = sum(sizes.get(s, 0) for s in order) or 0
            done = base + (st.get("done") or 0)
            cur_files = 0
            for s in cmpdata.get("sources", []):
                if s.get("src") == cur_src:
                    cur_files = s.get("local_files") or 0
            overall = {"done": done, "total": total,
                       "percent": int(done * 100 / total) if total else 0,
                       "dir_index": (order.index(cur_src) + 1) if cur_src in order else 0,
                       "dir_count": len(order), "files_total": cur_files}
    except Exception:
        overall = None
    return {"running": running, "src": cur_src, "copied": copied,
            "last_file": last_file, "stat": st, "overall": overall}


SNAP_DB = "/var/apps/trim.snapshots/var/db/snapshots.db"
_SNAP_CACHE = {"at": 0, "v": None}


SNAP_EXPECT_FREQ = "daily"
SNAP_EXPECT_KEEP = 7


def _snap_alerts(p):
    """快照策略漂移检测：期望 每天 + 保留>=7"""
    a = []
    if not p or p.get("err"):
        return ["无法读取快照计划：%s" % (p or {}).get("err", "未知")]
    if str(p.get("status") or "") != "active":
        a.append("定时快照已被停用（status=%s）" % p.get("status"))
    if str(p.get("frequency") or "") != SNAP_EXPECT_FREQ:
        a.append("快照频率已变为 %s（期望每天），回滚窗口会变长" % p.get("frequency"))
    keep = int(p.get("keep") or 0)
    if keep < 3:
        a.append("只保留 %d 份快照，可回滚窗口过短" % keep)
    elif keep < SNAP_EXPECT_KEEP:
        a.append("保留 %d 份，少于期望的 %d 份" % (keep, SNAP_EXPECT_KEEP))
    if str(p.get("latest_status") or "") not in ("success", ""):
        a.append("上次快照状态为 %s" % p.get("latest_status"))
    ts = p.get("latest_ts") or 0
    if ts:
        age_h = (time.time() - ts) / 3600.0
        p["latest_age_hours"] = round(age_h, 1)
        if age_h > 26:
            a.append("最新快照已 %.0f 小时未更新" % age_h)
    return a


def snapshot_policy():
    """读取飞牛快照的执行计划与保留策略（只读 sqlite）"""
    if time.time() - _SNAP_CACHE["at"] < 60 and _SNAP_CACHE["v"]:
        return _SNAP_CACHE["v"]
    out = {}
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % SNAP_DB, uri=True)
        cur = con.cursor()
        row = list(cur.execute("select frequency, week_days, daily_start_at, repeat_seconds, status "
                               "from storage_snapshot_plans where storage_path='/vol1' limit 1"))
        if row:
            f, wd, start, rep, st = row[0]
            out.update({"frequency": f, "week_days": wd, "start": int(start),
                        "repeat": int(rep), "status": st})
        r2 = list(cur.execute("select type, value from storage_snapshot_remain_strategies "
                              "where storage_path='/vol1' limit 1"))
        if r2:
            out.update({"keep_type": r2[0][0], "keep": int(r2[0][1])})
        n = list(cur.execute("select count(*) from storage_snapshots where storage_path='/vol1'"))
        out["count"] = int(n[0][0]) if n else 0
        last = list(cur.execute("select name, generated_at, status from storage_snapshots "
                                "where storage_path='/vol1' order by generated_at desc limit 1"))
        if last:
            out.update({"latest": last[0][0], "latest_ts": int(last[0][1]), "latest_status": last[0][2]})
        con.close()
    except Exception as e:
        out["err"] = str(e)[:80]
    out["alerts"] = _snap_alerts(out)
    _SNAP_CACHE.update({"at": time.time(), "v": out})
    return out


RESTORE_INBOX = os.environ.get("RESTORE_INBOX", "/vol1/恢复包")


def restore_scan(d):
    out = {"dir": d, "files": [], "counts": {}}
    try:
        names = sorted(os.listdir(d))
    except Exception as e:
        out["err"] = str(e)[:100]
        return out
    rx = {"snapshot": r"^snap-(?:root|1000|1001|1002)-.*\.tar\.zst$",
          "config": r"^sysconfig-.*\.tar\.zst$",
          "settings": r"^[0-9a-f]{12}-.*\.bin$",
          "manifest": r"\.manifest\.jsonl\.zst$"}
    for n in names:
        p = os.path.join(d, n)
        if not os.path.isfile(p):
            continue
        kind = "other"
        for k, r in rx.items():
            if re.search(r, n):
                kind = k
                break
        out["files"].append({"name": n, "kind": kind, "size": os.path.getsize(p)})
        out["counts"][kind] = out["counts"].get(kind, 0) + 1
    return out


def proc_alive_py(name):
    return proc_running(name)


def restore_running():
    return proc_running("restore.py")


def snapshot_running():
    return procs_running("snapshot_image.py")


def repair_running():
    return procs_running("repair.py")


def verify_running():
    return procs_running("verify_image.py", "verify_system.py")


def sysbak_running():
    return procs_running("backup_system.py")


def selfcheck_running():
    return procs_running("selfcheck.py")


def drill_running():
    return procs_running("drill.py")


def _age_h(ts):
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)) or str(ts).replace(".", "").isdigit():
        v = float(ts)
        return (time.time() - v) / 3600.0 if v > 1000000000 else None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return (time.time() - datetime.datetime.strptime(str(ts)[:19], fmt).timestamp()) / 3600.0
        except Exception:
            pass
    return None


def _ts_text(v):
    if v is None or v == "":
        return "-"
    if isinstance(v, (int, float)) or str(v).replace(".", "").isdigit():
        f = float(v)
        if f > 1000000000:
            return datetime.datetime.fromtimestamp(f).strftime("%m-%d %H:%M")
    return str(v)[:19]


def health():
    """一键体检：返回每个子系统的 ok/warn/fail 与原因（全部基于真实进程与真实状态字段）"""
    c = read_cfg()
    items = []

    def add(name, level, detail):
        items.append({"name": name, "level": level, "detail": detail})

    add("WebUI", "ok", "端口 %s 正常" % read_web().get("port", 8899))

    # 主同步
    pids = syncing()
    prog = read_json(_sp("progress115.json"), {}) or {}
    rs = read_json(_sp("run_status.json"), {}) or {}
    if pids:
        add("主同步", "ok", "运行中 %.1f%%（%s/%s）" % (prog.get("pct") or 0,
                                                    prog.get("files_done") or 0, prog.get("files_total") or 0))
    else:
        reason = str(rs.get("reason") or "")
        when = _ts_text(rs.get("ts") if rs.get("ts") is not None else rs.get("ts_epoch"))
        age = _age_h(rs.get("ts_epoch") or rs.get("ts"))
        if reason == "done" and rs.get("ok") is not False and (age is None or age < 36):
            add("主同步", "ok", "上次完成于 %s" % when)
        elif reason in ("window", "quota", "deferred"):
            add("主同步", "warn", "上次（%s）因「%s」未跑完，剩余待下轮续传" % (when, reason))
        elif reason in ("blocked", "cooldown"):
            add("主同步", "warn", "上次（%s）因 115 风控冷却中止" % when)
        elif reason in ("error", "exception", "partial_error") or rs.get("ok") is False:
            add("主同步", "warn" if reason == "partial_error" else "fail",
                "上次（%s）未正常完成：%s（失败 %s）" % (when, reason or "未知", rs.get("errors", "?")))
        elif age is not None and age >= 36:
            add("主同步", "warn", "已 %.1f 小时没有主同步运行记录（上次：%s）" % (age, reason or "-"))
        else:
            add("主同步", "warn", "空闲；尚无运行记录")

    # 快照镜像 / 增量
    si = read_json(_sp("snapshot_image.json"), {}) or {}
    st = si.get("stage") or "-"
    si_run = proc_running("snapshot_image.py")
    active_stages = ("packing", "packing_delta", "hashing", "uploading", "verify", "verifying", "packed", "waiting_window")
    if st in active_stages:
        if si_run:
            add("快照镜像", "ok", "进行中（%s）" % st)
        else:
            add("快照镜像", "fail", "状态停在「%s」但镜像进程已退出（可能中断或内存不足被杀），请到备份页重跑/续传" % st)
    elif st == "done":
        age = _age_h(si.get("finished") or si.get("ts"))
        if si.get("verified") is False:
            add("快照镜像", "fail", "最近归档校验未通过（%s）" % si.get("finished", "-"))
        elif age is not None and age > 48:
            add("快照镜像", "warn", "上次镜像完成于 %s（已 %.1f 小时未更新）" % (_ts_text(si.get("finished")), age))
        else:
            add("快照镜像", "ok", "最近镜像已完成（%s）" % _ts_text(si.get("finished") or si.get("ts")))
    elif st == "error":
        add("快照镜像", "fail", "上次镜像失败：%s" % str(si.get("err") or si.get("error") or "")[:100])
    elif st in ("verify_failed", "blocked", "window_over"):
        add("快照镜像", "warn", "上次镜像未完成（%s）：%s" % (st, str(si.get("err") or "")[:60]))
    else:
        add("快照镜像", "warn", "没有镜像记录" if st == "-" else st)

    # 增量链新鲜度（每天应有一份增量）
    ch = read_json(_sp("snap_chain.json"), {}) or {}
    root_ch = ch.get("root") or {}
    incs = root_ch.get("increments") or []
    if root_ch.get("base"):
        last_ts = None
        if incs and isinstance(incs[-1], dict):
            last_ts = incs[-1].get("ts") or incs[-1].get("finished") or incs[-1].get("time")
        last_ts = last_ts or root_ch.get("updated") or root_ch.get("ts")
        ia = _age_h(last_ts)
        if ia is not None and ia > 36:
            add("增量链", "warn", "已 %.1f 小时没有成功的新增量（应每天 03:30 一次）" % ia)
        else:
            add("增量链", "ok" if ia is not None else "warn",
                ("增量 %d 个，最近 %.1f 小时前" % (len(incs), ia)) if ia is not None else "基线存在，最近增量时间未知")

    # 系统配置备份
    sy = read_json(_sp("system_backup.json"), {}) or {}
    age_h = _age_h(sy.get("ts_epoch") or sy.get("ts"))
    stale_days = sy.get("sysrestore_age_days")
    stale = bool(sy.get("stale")) or (isinstance(stale_days, (int, float)) and stale_days > 30)
    if not sy:
        add("系统配置备份", "warn", "还没有记录")
    elif sy.get("ok") is False:
        add("系统配置备份", "warn", "%s 小时前运行未全部通过：%s" % (
            ("%.1f" % age_h) if age_h is not None else "?", str(sy.get("last_error") or "")[:80]))
    elif stale:
        add("系统配置备份", "warn", "飞牛系统配置备份（_sysbackup/sys）已 %s 天未更新（飞牛每天 00:00 自动导出，请检查系统备份服务）" % (
            "%.1f" % stale_days if isinstance(stale_days, (int, float)) else "?"))
    elif age_h is not None and age_h > 36:
        add("系统配置备份", "warn", "%.1f 小时未更新" % age_h)
    else:
        add("系统配置备份", "ok", "%s 小时前，全部通过" % (("%.1f" % age_h) if age_h is not None else "?"))

    # 快照策略
    sp = snapshot_policy() or {}
    al = sp.get("alerts") or []
    add("飞牛快照", "warn" if al else "ok",
        "%s 保留 %s 份，现有 %s 份%s" % (sp.get("frequency", "-"), sp.get("keep", "-"),
                                     sp.get("count", "-"), ("；" + "；".join(al[:2])) if al else ""))

    # 115 登录 / 冷却
    ckst = read_json(_sp("cookie_status.json"), None)
    has_ck = os.path.exists(COOKIES)
    if not has_ck:
        add("115 登录", "fail", "没有 Cookie，请扫码或粘贴 Cookie 登录")
    elif isinstance(ckst, dict) and ckst.get("ok") is False:
        add("115 登录", "fail", "Cookie 验证失败：%s" % str(ckst.get("msg") or "")[:80])
    elif isinstance(ckst, dict) and ckst.get("ok") is True:
        add("115 登录", "ok", "Cookie 已在线验证通过")
    else:
        add("115 登录", "warn", "Cookie 已保存，尚未完成在线验证")
    bl = blocked_left()
    add("风控冷却", "warn" if bl else "ok", ("剩余 %d 分钟" % (bl // 60)) if bl else "无冷却")

    # 定时
    cs = cron_state()
    add("定时任务", "ok" if cs.get("enabled") else "warn",
        cs.get("line", "").split(" root ")[0] if cs.get("enabled") else "主同步定时未开启")

    bad = [i for i in items if i["level"] == "fail"]
    warns = [i for i in items if i["level"] == "warn"]
    return {"ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "items": items,
            "ok": not bad, "fail": len(bad), "warn": len(warns)}


def gov_status(c):
    st = read_json(_sp("governor.json"), {}) or {}
    def size(s):
        s = str(s or "").upper().strip()
        m = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}
        try:
            return int(float(s[:-1]) * m[s[-1]]) if s and s[-1] in m else 0
        except Exception:
            return 0
    today = datetime.date.today().isoformat()
    used = st.get("bytes", 0) if st.get("day") == today else 0
    try:
        daily_max = float(c.get("DAILY_MAX_GB") or 0)
    except Exception:
        daily_max = 0.0
    try:
        duty_on = int(float(c.get("DUTY_ON") or 0))
        duty_off = int(float(c.get("DUTY_OFF") or 0))
    except Exception:
        duty_on, duty_off = 45, 15
    return {"window": (c.get("UPLOAD_WINDOW") or "").strip(),
            "rate": size(c.get("UPLOAD_RATE")),
            "bytes_today": used,
            "daily_max": int(daily_max * 1024 ** 3),
            "duty_on": duty_on, "duty_off": duty_off,
            "reboot": (c.get("REBOOT_WINDOW") or "").strip(),
            "uplink_mbps": float(c.get("UPLINK_MBPS") or 0) if str(c.get("UPLINK_MBPS") or "0").replace(".", "").isdigit() else 150.0}


def test115(cookie_file=None):
    env = dict(os.environ)
    env["COOKIE_FILE"] = cookie_file or COOKIES
    try:
        p = subprocess.run([_py(), os.path.join(ROOT, "test115.py")],
                           capture_output=True, text=True, timeout=60, env=env)
        for line in reversed((p.stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                j = json.loads(line)
                return bool(j.get("ok")), str(j.get("msg", ""))
        detail = ((p.stderr or "") + " " + (p.stdout or "")).strip()
        return False, "测试脚本异常退出（码 %s）：%s" % (p.returncode, detail[-160:] or "无输出")
    except Exception as e:
        return False, "测试失败：" + str(e)[:160]


def blocked_left():
    try:
        with open(BLOCKF, encoding="utf-8") as f:
            until = float(f.read().strip() or 0)
    except Exception:
        return 0
    return max(0, int(until - time.time()))


def qr_running():
    return proc_running("login_qr_web.py")


def _launch_checked(args, log_name, script_name, label, wait=1.0, env=None, conflict_names=None):
    """后台拉起脚本并关闭父进程日志 fd、检查重复运行与启动后秒退。"""
    names = [script_name] if script_name else []
    for n in (conflict_names or []):
        if n and n not in names:
            names.append(n)
    existing = procs_running(*names) if names else []
    if existing:
        return False, "%s已经在运行中（PID %s）" % (label, existing[0])
    os.makedirs(LOGS, exist_ok=True)
    lp = os.path.join(LOGS, log_name)
    out = None
    try:
        out = open(lp, "ab")
        p = _spawn(args, out, env)
    except Exception as e:
        return False, "%s启动失败：%s" % (label, str(e)[:120])
    finally:
        if out is not None:
            try:
                out.close()
            except Exception:
                pass
    if p is None:
        return False, "%s启动失败：无法创建子进程" % label
    if wait > 0:
        time.sleep(wait)
    rc = p.poll()
    if rc is not None and rc != 0 and not (script_name and procs_running(script_name)):
        lines = nasutil.tail_lines(lp, 12)
        tail_txt = " | ".join(x.strip() for x in lines[-4:])[-300:]
        return False, "%s启动后立即退出（码 %s）：%s" % (label, rc, tail_txt or "详见日志 " + log_name)
    return True, "%s已启动（PID %d）" % (label, p.pid)


def start_qr():
    if qr_running():
        return False, "扫码登录已在进行中"
    try:
        for f in (_sp("qr_status.json"), _sp("115_qr.png")):
            try:
                os.remove(f)
            except OSError:
                pass
    except Exception:
        pass
    ok, msg = _launch_checked([_py(), QRPY], "qr.log", "login_qr_web.py", "扫码登录", wait=1.2)
    if not ok:
        return False, msg
    return True, "扫码进程已启动，正在生成二维码（请稍候 1~2 秒刷新）"


def read_json(p, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def cookie_check():
    if not os.path.exists(COOKIES):
        data = {"ok": False, "msg": "还没有保存 Cookie", "ts": time.time()}
    else:
        ok, msg = test115(COOKIES)
        data = {"ok": ok, "msg": msg, "ts": time.time(),
                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    try:
        nasutil.atomic_write_json(_sp("cookie_status.json"), data, mode=0o600)
    except Exception:
        pass
    return data


def cookie_watch():
    fails = 0
    while True:
        try:
            if os.path.exists(COOKIES):
                ok, msg = test115(COOKIES)
                prev = read_json(_sp("cookie_status.json"), {}) or {}
                if ok:
                    fails = 0
                    data = {"ok": True, "msg": msg, "ts": time.time(),
                            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                else:
                    # 网络抖动/单次超时不立刻判 Cookie 死刑：连续 2 次失败才落 ok=False（且保留旧 Cookie）
                    fails += 1
                    data = {"ok": False if fails >= 2 else (prev.get("ok", True)),
                            "warn": fails == 1, "msg": msg, "ts": time.time(),
                            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "fails": fails}
                nasutil.atomic_write_json(_sp("cookie_status.json"), data, mode=0o600)
        except Exception:
            pass
        time.sleep(300)


def comparing():
    return proc_running("compare.py")


def start_compare():
    if comparing():
        return False, "核对已经在进行中"
    if syncing():
        return False, "主同步正在运行，为避免边传边核对产生误报，请等本轮同步结束后再核对"
    bl = blocked_left()
    if bl > 0:
        return False, "115 风控冷却中（剩余约 %d 分钟），请稍后再核对" % max(1, (bl + 59) // 60)
    return _launch_checked([_py(), os.path.join(ROOT, "compare.py")], "compare.log",
                           "compare.py", "核对任务", wait=1.0)


def read_compare():
    try:
        with open(os.path.join(ROOT, "state", "compare.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


COMPARE_PROGRESS = os.path.join(ROOT, "state", "compare_progress.json")


def read_compare_progress():
    """核对实时进度（阶段 / 当前文件 / 计数 / ETA），由 compare.py 定期写入"""
    return read_json(_sp("compare_progress.json"), None)


def mark_compare_aborted(reason="已手动中止"):
    """核对进程被杀/退出时补写 running=False，避免界面一直显示进行中。保留 compare.json 报告。"""
    p = read_compare_progress()
    if not p or not p.get("running"):
        return False
    p["running"] = False
    p["done"] = False
    p["aborted"] = True
    p["phase"] = "aborted"
    p["phase_label"] = "已中止"
    p["msg"] = reason
    p["eta"] = 0
    try:
        nasutil.atomic_write_json(_sp("compare_progress.json"), p)
        return True
    except Exception:
        return False


def cron_state():
    try:
        with open(CRON, encoding="utf-8") as f:
            lines = [l.strip() for l in f.read().splitlines()
                     if l.strip() and not l.strip().startswith("#")]
        first = lines[0] if lines else ""
        m = re.match(r"^(\d+)\s+\*\s+\*\s+\*\s+\*\s+root\s+", first)
        if m and SYNC_PY in first:
            return {"enabled": True, "mode": "hourly", "hour": 0, "minute": int(m.group(1)), "line": first}
        m = re.match(r"^(\d+)\s+(\d+)\s+\*\s+\*\s+\*\s+root\s+", first)
        if m and SYNC_PY in first:
            return {"enabled": True, "mode": "daily", "hour": int(m.group(2)), "minute": int(m.group(1)), "line": first}
    except Exception:
        pass
    return {"enabled": False, "mode": "daily", "hour": 3, "minute": 0, "line": ""}


CRON_DESIRED = os.path.join(ROOT, "state", "cron_desired.json")


def _cron_py():
    # 与 selfcheck.py 的 VENV 保持一致，避免两边互相覆盖 cron 文件
    return os.path.join(ROOT, ".venv", "bin", "python")


def _desired_sync_line_py(d):
    mi = max(0, min(59, int(d.get("minute", 0) or 0)))
    h = max(0, min(23, int(d.get("hour", 1) or 0)))
    sched = ("%d * * * *" % mi) if d.get("mode") == "hourly" else ("%d %d * * *" % (mi, h))
    return "%s root %s %s" % (sched, _cron_py(), SYNC_PY)


def ensure_cron():
    """启动时校正 /etc/cron.d（与 selfcheck C2 使用完全相同的字符串格式，互不打架）"""
    if os.geteuid() != 0:
        return
    try:
        d = read_json(_sp("cron_desired.json"), None)
        if not d:
            return
        if d.get("enabled"):
            exp = _desired_sync_line_py(d) + "\n"
            cur = ""
            if os.path.exists(CRON):
                with open(CRON, encoding="utf-8") as f:
                    cur = f.read()
            if cur != exp:
                nasutil.atomic_write_text(CRON, exp, mode=0o644)
        else:
            if os.path.exists(CRON):
                txt = open(CRON, encoding="utf-8").read()
                act = [l for l in txt.splitlines() if l.strip() and not l.strip().startswith("#")]
                if act and all(SYNC_PY in l or "sync-to-115.sh" in l for l in act):
                    os.remove(CRON)
    except Exception:
        pass


INC_CRON = "/etc/cron.d/nas2-115-inc"
SELF_CRON = "/etc/cron.d/nas2-115-self"
SYS_CRON = "/etc/cron.d/nas2-115-sys"


def ensure_inc_cron():
    """每天 03:30 跑一次快照增量（字符串与 selfcheck C2 完全一致，避免互相重写）"""
    if os.geteuid() != 0:
        return
    try:
        want = "30 3 * * * root %s %s --vol root --incremental\n" % (_cron_py(), os.path.join(ROOT, "snapshot_image.py"))
        cur = ""
        if os.path.exists(INC_CRON):
            with open(INC_CRON, encoding="utf-8") as f:
                cur = f.read()
        if cur != want:
            nasutil.atomic_write_text(INC_CRON, want, mode=0o644)
    except Exception:
        pass


def cron_file_state(path):
    """解析某个 /etc/cron.d 文件的首条有效行，返回 {enabled, minute, hour, line}。"""
    out = {"enabled": False, "minute": 0, "hour": 0, "line": ""}
    try:
        with open(path, encoding="utf-8") as f:
            lines = [l.strip() for l in f.read().splitlines() if l.strip() and not l.strip().startswith("#")]
        first = lines[0] if lines else ""
        if not first:
            return out
        out["line"] = first
        f5 = first.split()
        if len(f5) >= 5:
            out["enabled"] = True
            if f5[0].isdigit():
                out["minute"] = int(f5[0])
            if f5[1].isdigit():
                out["hour"] = int(f5[1])
    except Exception:
        pass
    return out


def ensure_self_cron():
    """每 15 分钟自检（应用中心升级会先跑旧版 uninstall_callback 删掉 cron，启动时必须补回）。"""
    if os.geteuid() != 0:
        return
    try:
        want = "*/15 * * * * root %s %s\n" % (_cron_py(), os.path.join(ROOT, "selfcheck.py"))
        cur = ""
        if os.path.exists(SELF_CRON):
            with open(SELF_CRON, encoding="utf-8") as f:
                cur = f.read()
        if cur != want:
            nasutil.atomic_write_text(SELF_CRON, want, mode=0o644)
    except Exception:
        pass


def ensure_sys_cron():
    """每周日 04:30 系统配置备份 + 云端回读（在默认 01:00-06:00 上传窗口内）。"""
    if os.geteuid() != 0:
        return
    try:
        want = "30 4 * * 0 root %s %s\n" % (_cron_py(), os.path.join(ROOT, "backup_system.py"))
        cur = ""
        if os.path.exists(SYS_CRON):
            with open(SYS_CRON, encoding="utf-8") as f:
                cur = f.read()
        if cur != want:
            nasutil.atomic_write_text(SYS_CRON, want, mode=0o644)
    except Exception:
        pass


def set_cron(enabled, hour, minute, mode="daily"):
    if os.geteuid() != 0:
        return False, "需要 WebUI 以 root 运行才能修改定时任务"
    try:
        h, mi = int(hour), int(minute)
    except Exception:
        return False, "时间格式不正确"
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return False, "时间超出范围（小时 0~23，分钟 0~59）"
    mode = str(mode or "daily")
    if mode not in ("daily", "hourly"):
        return False, "执行频率不合法（仅支持 daily / hourly）"
    try:
        nasutil.atomic_write_json(_sp("cron_desired.json"),
                                  {"enabled": bool(enabled), "hour": h, "minute": mi, "mode": mode})
    except Exception as e:
        return False, "记录定时期望失败：" + str(e)[:100]
    if enabled:
        line = _desired_sync_line_py({"hour": h, "minute": mi, "mode": mode}) + "\n"
        try:
            nasutil.atomic_write_text(CRON, line, mode=0o644)
        except Exception as e:
            return False, "写入定时任务失败：" + str(e)[:120]
        text = ("已设为每小时第 %d 分钟" % mi) if mode == "hourly" else ("已设为每天 %02d:%02d" % (h, mi))
        return True, text
    try:
        if os.path.exists(CRON):
            os.remove(CRON)
    except OSError as e:
        return False, "删除定时文件失败：" + str(e)[:120]
    return True, "已关闭定时任务（重启后也不会自动恢复）"


def tail(path, n=150):
    try:
        lines = nasutil.tail_lines(path, n)
        return "\n".join(lines[-n:]) if lines else ""
    except Exception as e:
        return "（读取失败：" + str(e) + "）"


def _remote_base(path):
    t = str(path or "cd2:/").strip().replace("\\", "/")
    if t.startswith("cd2:"):
        t = t[4:]
    t = t.strip("/")
    segs = [s for s in t.split("/") if s and s not in (".", "..")]
    if segs and segs[0] in ("115open", "115"):
        segs = segs[1:]
    return ("115open:/" + "/".join(segs)) if segs else "115open:/"


def remote_dirs(path):
    """通过 115 官方接口列出云端目录（不再依赖已证伪的 CD2 WebDAV / rclone）。"""
    base = _remote_base(path)
    segs = [s for s in base.split(":/", 1)[1].split("/") if s]
    parent = "115open:/" if len(segs) <= 1 else ("115open:/" + "/".join(segs[:-1]))
    try:
        from sync_direct import Api, Blocked
        api = Api(COOKIES)
        cid = 0
        for seg in segs:
            nxt = None
            for it in api.items(cid):
                if it.get("n") == seg and it.get("cid") and it.get("s") is None:
                    nxt = int(it["cid"])
                    break
            if not nxt:
                return [], parent, "115 上还没有目录「%s」（首次同步后会自动创建）" % seg
            cid = nxt
        items = [it for it in api.items(cid) if it.get("cid") and it.get("s") is None]
        items.sort(key=lambda x: str(x.get("n", "")))
        dirs = [{"name": it["n"],
                 "path": (base.rstrip("/") + "/" + it["n"]) if base != "115open:/" else ("115open:/" + it["n"])}
                for it in items[:500]]
        return dirs, parent, ""
    except Exception as e:
        msg = str(e)
        if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
            return [], parent, "115 接口触发风控限制，请稍后再试"
        return [], parent, "读取 115 目录失败：" + msg[:150]


_BK_VOLS = ("root", "1000", "1001", "1002")
_BK_SNAP_SUB = "系统快照"
_BK_SYS_SUB = "系统备份"


def _bk_day(s):
    s = str(s or "").strip()
    if not s:
        return None, ""
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%d").timestamp(), ""
    except Exception:
        return None, "日期格式应为 YYYY-MM-DD"


def _bk_ts(it):
    try:
        te = float(it.get("te") or 0)
        if te > 1000000000:
            return te
    except Exception:
        pass
    t = str(it.get("t") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(t, fmt).timestamp()
        except Exception:
            pass
    return 0.0


def _bk_in_range(ts, frm, to):
    if frm is not None and ts and ts < frm:
        return False
    if to is not None and ts and ts >= to + 86400:
        return False
    return True


def _bk_remote_items(parts):
    import doh
    doh.install()
    from sync_direct import Api
    api = Api(COOKIES)
    pid = 0
    for seg in parts:
        nxt = None
        for it in api.items(pid):
            if it.get("n") == seg and it.get("cid") and it.get("s") is None:
                nxt = int(it["cid"])
                break
        if not nxt:
            return api, None, []
        pid = nxt
    return api, pid, api.items(pid)


def _bk_snap_parts(vol):
    from sync_direct import target_parts
    return target_parts(read_cfg().get("TARGET_ROOT") or "cd2:/115open/NAS备份") + [_BK_SNAP_SUB, vol]


def _bk_sys_parts():
    from sync_direct import target_parts
    return target_parts(read_cfg().get("TARGET_ROOT") or "cd2:/115open/NAS备份") + [_BK_SYS_SUB]


def _bk_snap_groups(items):
    groups = {}
    for it in items:
        n = str(it.get("n") or "")
        m = re.match(r"^snap-([A-Za-z0-9]+)-(\d{8}-\d{6})(?:\.|$)", n)
        if not m:
            continue
        vol, stamp = m.group(1), m.group(2)
        key = stamp
        g = groups.get(key)
        if g is None:
            try:
                ts = datetime.datetime.strptime(stamp, "%Y%m%d-%H%M%S").timestamp()
            except Exception:
                ts = 0.0
            g = {"key": key, "stamp": stamp, "vol": vol, "files": [], "names": [],
                 "size": 0, "ts": ts, "kind": "unknown",
                 "date": datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else stamp}
            groups[key] = g
        sz = int(it.get("s") or 0)
        g["files"].append({"name": n, "fid": it.get("fid"), "size": sz,
                           "ts": _bk_ts(it), "t": it.get("t") or ""})
        g["names"].append(n)
        g["size"] += sz
        g["ts"] = max(g["ts"], _bk_ts(it))
        if (re.match(r"^snap-%s-%s\.tar\.zst(?:\.part\d+|\.parts\.json)?$" % (vol, stamp), n)
                or re.match(r"^snap-%s-%s\.enc$" % (vol, stamp), n)):
            g["kind"] = "full"
        elif re.search(r"\.(inc\.tar\.zst|delta\.json\.zst|inc\.delta\.json\.zst)", n):
            if g["kind"] != "full":
                g["kind"] = "incremental"
    return groups


def _bk_has_name(names, target):
    """names 里是否有 target（含分片归档 target.partNNN 也算命中）。"""
    if not target:
        return False
    t = str(target)
    for n in names or ():
        s = str(n)
        if s == t or s.startswith(t + ".part"):
            return True
    return False


def _bk_snap_protect(g, chain):
    cv = chain.get(g.get("vol")) if isinstance(chain, dict) else None
    cv = cv if isinstance(cv, dict) else {}
    base = str(cv.get("base") or "")
    incs = cv.get("increments") or []
    names = set(g.get("names") or [])
    if _bk_has_name(names, base):
        deps = [x for x in incs if isinstance(x, dict) and x.get("name")]
        if deps:
            return "该基线仍被 %d 个增量快照依赖，不能删除（请先依次删除最新增量）" % len(deps)
        return ""
    for i, x in enumerate(incs):
        if not isinstance(x, dict):
            continue
        xs = [x.get("name"), x.get("manifest"), x.get("delta")]
        if any(_bk_has_name(names, t) for t in xs if t):
            if i != len(incs) - 1:
                return "该增量之后还有 %d 个增量依赖它，只能从最新的增量开始删除" % (len(incs) - 1 - i)
            return ""
    return ""


def _bk_sys_groups(items):
    groups = {}
    for it in items:
        n = str(it.get("n") or "")
        ts = _bk_ts(it)
        kind = ""
        stamp = ""
        m = re.match(r"^sysconfig-(\d{8}-\d{6})-", n)
        if m:
            kind = "sysconfig"
            stamp = m.group(1)
            key = "sys:" + stamp
            try:
                ts0 = datetime.datetime.strptime(stamp, "%Y%m%d-%H%M%S").timestamp()
            except Exception:
                ts0 = ts
        elif re.search(r"(?:-restore\.bin|-meta\.json|sysrestore[^/]*\.bin)$", n):
            kind = "settings"
            ts0 = ts
            stamp = time.strftime("%Y%m%d-%H%M", time.localtime(ts0)) if ts0 else "unknown"
            key = "settings:" + stamp
        else:
            continue
        g = groups.get(key)
        if g is None:
            g = {"key": key, "stamp": stamp, "kind": kind, "files": [], "names": [],
                 "size": 0, "ts": ts0,
                 "date": datetime.datetime.fromtimestamp(ts0).strftime("%Y-%m-%d %H:%M:%S") if ts0 else stamp}
            groups[key] = g
        sz = int(it.get("s") or 0)
        g["files"].append({"name": n, "fid": it.get("fid"), "size": sz,
                           "ts": ts, "t": it.get("t") or ""})
        g["names"].append(n)
        g["size"] += sz
        if ts:
            g["ts"] = max(g["ts"], ts)
    return groups


def _bk_delete(api, fids):
    fids = [int(x) for x in fids if str(x).isdigit()]
    if not fids:
        return False, "没有可删除的云端文件"
    try:
        r = api.c.fs_delete(fids)
    except Exception as e:
        msg = str(e)
        if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
            return False, "115 接口触发风控限制，请稍后再试"
        return False, "删除失败：%s" % msg[:160]
    if isinstance(r, dict) and r.get("state") is False:
        return False, "115 拒绝删除：%s" % str(r.get("msg") or r.get("error") or r)[:160]
    return True, ""


def _bk_snap_after_delete(vol, deleted_names):
    p = _sp("snap_chain.json")
    chain = read_json(p, {}) or {}
    if not isinstance(chain, dict):
        return
    cv = chain.get(vol)
    if not isinstance(cv, dict):
        return
    base = str(cv.get("base") or "")
    incs = [x for x in (cv.get("increments") or []) if isinstance(x, dict)]
    if _bk_has_name(deleted_names, base):
        if not incs:
            chain.pop(vol, None)
            try:
                nasutil.atomic_write_json(p, chain)
            except Exception:
                pass
            pend = read_json(_sp("image_resume_pending.json"), None)
            if isinstance(pend, dict) and str(pend.get("vol")) == str(vol) and _bk_has_name(deleted_names, pend.get("archive")):
                try:
                    os.remove(_sp("image_resume_pending.json"))
                except OSError:
                    pass
        return
    kept = [x for x in incs
            if not any(_bk_has_name(deleted_names, t)
                       for t in (x.get("name"), x.get("manifest"), x.get("delta")) if t)]
    if len(kept) != len(incs):
        cv["increments"] = kept
        if kept:
            cv["last_manifest"] = kept[-1].get("manifest") or cv.get("last_manifest") or ""
        else:
            cv["last_manifest"] = cv.get("base_manifest") or ""
        chain[vol] = cv
        try:
            nasutil.atomic_write_json(p, chain)
        except Exception:
            pass
    pend = read_json(_sp("image_resume_pending.json"), None)
    if isinstance(pend, dict) and str(pend.get("vol")) == str(vol) and _bk_has_name(deleted_names, pend.get("archive")):
        try:
            os.remove(_sp("image_resume_pending.json"))
        except OSError:
            pass


def _bk_sys_after_delete(deleted_names):
    p = _sp("system_backup.json")
    d = read_json(p, None)
    if not isinstance(d, dict):
        return
    arts = d.get("artifacts")
    if isinstance(arts, list):
        kept = [a for a in arts if not (isinstance(a, dict) and a.get("name") in deleted_names)]
        if len(kept) != len(arts):
            d["artifacts"] = kept
            if not kept:
                d["ok"] = False
                d["note"] = "云端备份文件已删除，等待下一次备份"
            try:
                nasutil.atomic_write_json(p, d, indent=1)
            except Exception:
                pass


def _bk_running_block(kind):
    if kind == "snapshot":
        if procs_running("snapshot_image.py"):
            return "镜像任务正在运行，暂时不能删除云端快照"
        if procs_running("verify_image.py"):
            return "云端镜像回读校验正在运行，暂时不能删除云端快照"
    else:
        if procs_running("backup_system.py"):
            return "系统配置备份正在运行，暂时不能删除云端备份"
        if procs_running("verify_system.py"):
            return "系统配置回读校验正在运行，暂时不能删除云端备份"
    return ""


def _probe_local():
    """只读本地状态速览（不访问云端、不修改文件）。"""
    lines = []
    try:
        st = os.statvfs(ROOT)
        free_gb = st.f_bavail * st.f_frsize / (1024 ** 3)
        lines.append("程序所在分区剩余空间：%.1f GB" % free_gb)
    except Exception as e:
        lines.append("读取磁盘空间失败：%s" % str(e)[:80])
    snap_dir = _sp("snapshots")
    try:
        real = os.path.realpath(snap_dir)
        cnt = sum(1 for n in os.listdir(snap_dir) if n.endswith((".tar.zst", ".json.zst", ".txt.zst"))) if os.path.isdir(snap_dir) else 0
        lines.append("本地快照目录 %s 中本地归档/清单共 %d 个" % (real, cnt))
    except Exception as e:
        lines.append("快照目录读取失败：%s" % str(e)[:80])
    lines.append("115 Cookie 文件：%s" % ("已存在" if os.path.exists(COOKIES) else "未保存"))
    pids = syncing()
    lines.append("当前同步进程：%s" % ("运行中 " + ",".join(map(str, pids)) if pids else "未运行"))
    return "\n".join(lines)


def rclone_test():
    return test115()


SKIP_DIRS = ("/proc", "/sys", "/dev", "/run", "/snap")


def list_dirs(path):
    base = os.path.realpath(path or "/vol1/1000")
    if any(base == s or base.startswith(s + "/") for s in SKIP_DIRS):
        return [], base, "系统目录不允许浏览"
    if not (re.match(r"^/vol\d+(/|$)", base) or base == "/mnt" or base.startswith("/mnt/")
            or base == "/media" or base.startswith("/media/")):
        return [], base, "只允许浏览存储卷目录（/volN、/mnt、/media）"
    items = []
    try:
        names = sorted(os.listdir(base))
    except Exception as e:
        return [], base, str(e)
    for name in names:
        full = os.path.join(base, name)
        try:
            if os.path.isdir(full) and not os.path.islink(full):
                items.append({"name": name, "path": full})
        except Exception:
            pass
    parent = os.path.dirname(base)
    if len(base) <= 1:
        parent = base
    return items[:400], parent, ""


class Handler(BaseHTTPRequestHandler):
    server_version = "nas2-115"
    timeout = 60

    def log_message(self, *a):
        pass

    def _auth_ok(self):
        w = read_web()
        if not w.get("pass"):
            # 密码缺失/读取失败时必须拒绝访问（fail-closed），绝不裸奔。
            return False
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            u, _, p = base64.b64decode(h[6:]).decode("utf-8").partition(":")
        except Exception:
            return False
        return hmac.compare_digest(u, w.get("user", "admin")) and hmac.compare_digest(p, w["pass"])

    def _csrf_ok(self):
        # 跨站表单/脚本提交拦截：浏览器跨站 POST 必带 Sec-Fetch-Site: cross-site。
        # 不强卡 Content-Type 或 Origin（兼容 fnOS 网关 / FNConnect 反代）。
        if self.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return False
        return True

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        raw = body.encode("utf-8") if isinstance(body, str) else body
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _need_auth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="NAS2-115"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _norm(self):
        """剥掉 fnOS 网关前缀 /app/nas2-115，返回应用内部路径"""
        p = self.path or "/"
        pre = os.environ.get("NAS2115_PREFIX", "/app/nas2-115")
        if pre and (p == pre or p.startswith(pre + "/") or p.startswith(pre + "?")):
            p = p[len(pre):] or "/"
            if not p.startswith("/"):
                p = "/" + p
        return p

    def do_GET(self):
        pre = os.environ.get("NAS2115_PREFIX", "/app/nas2-115")
        if pre and self.path.split("?", 1)[0] == pre:
            # 补尾斜杠，保证页面里相对 URL 解析到 /app/nas2-115/ 下
            self.send_response(301)
            self.send_header("Location", pre + "/" + (("?" + self.path.split("?", 1)[1]) if "?" in self.path else ""))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not self._auth_ok():
            return self._need_auth()
        try:
            u = urlparse(self._norm())
            q = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                with open(UI, encoding="utf-8") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/state":
                pids = syncing()
                logs = []
                if os.path.isdir(LOGS):
                    def _mt(n):
                        try:
                            return os.path.getmtime(os.path.join(LOGS, n))
                        except OSError:
                            return 0
                    logs = sorted([x for x in os.listdir(LOGS) if x.endswith((".log", ".out"))], key=_mt)[-30:]
                    today_log = "sync-" + datetime.date.today().strftime("%Y%m%d") + ".log"
                    if os.path.exists(os.path.join(LOGS, today_log)) and today_log not in logs:
                        logs.append(today_log)
                return self._send(200, {"cfg": read_cfg(), "cron": cron_state(), "running": bool(pids),
                                        "pids": pids, "is_root": os.geteuid() == 0, "logs": logs,
                                        "cron_inc": cron_file_state(INC_CRON),
                                        "cron_self": cron_file_state(SELF_CRON),
                                        "cron_sys": cron_file_state(SYS_CRON),
                                        "snapshot_running": snapshot_running(),
                                        "repair_running": repair_running(),
                                        "verify_running": verify_running(),
                                        "sysbak_running": sysbak_running(),
                                        "selfcheck_running": selfcheck_running(),
                                        "drill_running": drill_running(),
                                        "web": {"user": read_web().get("user", "admin")},
                                        "progress": progress(),
                                        "cookie": read_json(_sp("cookie_status.json"), None),
                                        "blocked_left": blocked_left(),
                                        "system": read_json(_sp("system_backup.json"), None),
                                        "system_verify": read_json(_sp("verify_system.json"), None),
                                        "governor": gov_status(read_cfg()),
                                        "run_status": read_json(_sp("run_status.json"), None),
                                        "snapshot_policy": snapshot_policy(),
                                        "drill": read_json(_sp("drill.json"), None),
                                        "repair": read_json(_sp("repair.json"), None),
                                        "verify_image": read_json(_sp("verify_image.json"), None),
                                        "snapshot_image": read_json(_sp("snapshot_image.json"), None),
                                        "snapshot_local": read_json(_sp("snapshot_local.json"), None),
                                        "smb": _smb_public(),
                                        "restore": read_json(_sp("restore.json"), None),
                                        "restore_progress": read_json(_sp("restore_progress.json"), None),
                                        "restore_running": restore_running(),
                                        "restore_inbox": RESTORE_INBOX,
                                        "notify": notifier.status() if notifier else {"token_set": False},
                                        "alerts": notifier.recent(12) if notifier else [],
                                        "today": "sync-" + datetime.date.today().strftime("%Y%m%d") + ".log"})
            if u.path == "/api/alerts":
                try:
                    n = int((q.get("n") or ["50"])[0] or 50)
                except Exception:
                    n = 50
                return self._send(200, {"ok": True, "items": notifier.recent(max(1, min(n, 300))) if notifier else []})
            if u.path == "/api/log":
                name = (q.get("f") or [""])[0]
                if not re.match(r"^[\w.\-]+$", name) or name in (".", ".."):
                    return self._send(400, {"ok": False, "msg": "非法文件名"})
                return self._send(200, {"ok": True, "name": name, "text": tail(os.path.join(LOGS, name))})
            if u.path == "/api/fs":
                p = (q.get("p") or ["/vol1/1000"])[0]
                pr = os.path.realpath(p)
                if pr == SMB_MOUNT_ROOT or pr.startswith(SMB_MOUNT_ROOT + "/"):
                    ok_s, msg_s = _smb_ensure_for_dir(pr)
                    if not ok_s:
                        return self._send(200, {"ok": False, "path": pr, "parent": os.path.dirname(pr),
                                                "dirs": [], "msg": msg_s})
                dirs, parent, err = list_dirs(p)
                return self._send(200, {"ok": not err, "path": os.path.realpath(p), "parent": parent,
                                        "dirs": dirs, "msg": err})
            if u.path == "/api/health":
                return self._send(200, health())
            if u.path == "/api/selfcheck":
                d = read_json(_sp("selfcheck.json"), None)
                hist = []
                try:
                    with open(_sp("selfcheck_hist.jsonl"), encoding="utf-8") as f:
                        hist = [json.loads(x) for x in f.readlines()[-40:] if x.strip()]
                except Exception:
                    pass
                return self._send(200, {"cur": d, "hist": hist})
            if u.path == "/api/activity":
                try:
                    n = max(1, min(500, int((q.get("n") or ["80"])[0])))
                except Exception:
                    n = 80
                try:
                    import activity
                    items = activity.tail(n)
                except Exception:
                    items = []
                return self._send(200, {"items": items})
            if u.path == "/api/live":
                return self._send(200, {"ok": True, "ts": time.time(),
                                        "running": bool(syncing()), "progress": progress(),
                                        "snapshot_image": read_json(_sp("snapshot_image.json"), None),
                                        "snapshot_local": read_json(_sp("snapshot_local.json"), None),
                                        "system_live": read_json(_sp("system_backup_progress.json"), None),
                                        "snapshot_running": snapshot_running(),
                                        "sysbak_running": sysbak_running(),
                                        "verify_running": verify_running(),
                                        "restore_running": restore_running(),
                                        "restore_progress": read_json(_sp("restore_progress.json"), None),
                                        "blocked_left": blocked_left()})
            if u.path == "/api/backups/snapshot":
                vol = (q.get("vol") or ["root"])[0]
                if vol not in _BK_VOLS:
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                frm, e1 = _bk_day((q.get("from") or [""])[0])
                to, e2 = _bk_day((q.get("to") or [""])[0])
                if e1 or e2:
                    return self._send(400, {"ok": False, "msg": e1 or e2})
                if frm is not None and to is not None and frm > to:
                    return self._send(400, {"ok": False, "msg": "开始日期不能晚于结束日期"})
                try:
                    api, pid, items = _bk_remote_items(_bk_snap_parts(vol))
                    chain = read_json(_sp("snap_chain.json"), {}) or {}
                    run_block = _bk_running_block("snapshot")
                    groups = []
                    for g in sorted(_bk_snap_groups(items).values(), key=lambda x: x["ts"], reverse=True):
                        if not _bk_in_range(g["ts"], frm, to):
                            continue
                        g["block_reason"] = _bk_snap_protect(g, chain) or run_block
                        g["file_count"] = len(g["files"])
                        groups.append(g)
                    return self._send(200, {"ok": True, "vol": vol, "groups": groups,
                                            "total": len(groups), "msg": "" if pid is not None else "云端还没有该卷的快照"})
                except Exception as e:
                    msg = str(e)
                    if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
                        msg = "115 接口触发风控限制，请稍后再试"
                    return self._send(200, {"ok": False, "vol": vol, "groups": [],
                                            "msg": "查询失败：%s" % msg[:150]})
            if u.path == "/api/backups/system":
                frm, e1 = _bk_day((q.get("from") or [""])[0])
                to, e2 = _bk_day((q.get("to") or [""])[0])
                if e1 or e2:
                    return self._send(400, {"ok": False, "msg": e1 or e2})
                if frm is not None and to is not None and frm > to:
                    return self._send(400, {"ok": False, "msg": "开始日期不能晚于结束日期"})
                try:
                    api, pid, items = _bk_remote_items(_bk_sys_parts())
                    run_block = _bk_running_block("system")
                    groups = []
                    for g in sorted(_bk_sys_groups(items).values(), key=lambda x: x["ts"], reverse=True):
                        if not _bk_in_range(g["ts"], frm, to):
                            continue
                        g["block_reason"] = run_block
                        g["file_count"] = len(g["files"])
                        groups.append(g)
                    return self._send(200, {"ok": True, "groups": groups,
                                            "total": len(groups), "msg": "" if pid is not None else "云端还没有系统备份"})
                except Exception as e:
                    msg = str(e)
                    if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
                        msg = "115 接口触发风控限制，请稍后再试"
                    return self._send(200, {"ok": False, "groups": [],
                                            "msg": "查询失败：%s" % msg[:150]})
            if u.path == "/api/restore/remote":
                vol = (q.get("vol") or ["root"])[0]
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                try:
                    import doh
                    doh.install()
                    from sync_direct import Api, target_parts
                    api = Api(COOKIES)
                    parts = target_parts(read_cfg().get("TARGET_ROOT") or "cd2:/115open/NAS备份") + ["系统快照", vol]
                    pid = 0
                    for seg in parts:
                        nxt = None
                        for it in api.items(pid):
                            if it.get("n") == seg and it.get("cid") and it.get("s") is None:
                                nxt = int(it["cid"])
                                break
                        if not nxt:
                            return self._send(200, {"ok": True, "vol": vol, "files": [],
                                                    "msg": "115 上还没有该卷的镜像（%s）" % "/".join(parts[:-1])})
                        pid = nxt
                    files = [{"name": i["n"], "size": int(i.get("s") or 0)}
                             for i in api.items(pid) if re.match(r"^snap-%s-.*\.tar\.zst$" % vol, i.get("n", ""))]
                    files.sort(key=lambda x: x["name"], reverse=True)
                    return self._send(200, {"ok": True, "vol": vol, "files": files[:10]})
                except Exception as e:
                    return self._send(200, {"ok": False, "msg": "查询失败：%s" % str(e)[:120]})
            if u.path == "/api/restore/scan":
                return self._send(200, restore_scan((q.get("dir") or [RESTORE_INBOX])[0]))
            if u.path == "/api/probe":
                try:
                    return self._send(200, {"ok": True, "out": _probe_local()})
                except Exception as e:
                    return self._send(200, {"ok": False, "out": str(e)[:200]})
            if u.path == "/api/progress":
                return self._send(200, {"ok": True, "running": bool(syncing()),
                                        "progress": progress(),
                                        "cookie": read_json(_sp("cookie_status.json"), None)})
            if u.path == "/api/qr.png":
                try:
                    with open(_sp("115_qr.png"), "rb") as f:
                        data = f.read()
                except Exception:
                    return self._send(404, {"ok": False, "msg": "还没有二维码"})
                return self._send(200, data, "image/png")
            if u.path == "/api/qr":
                st = read_json(_sp("qr_status.json"), {"state": "idle", "msg": "未开始"})
                return self._send(200, {"ok": True, "running": qr_running(), "status": st})
            if u.path == "/api/compare/progress":
                prg = read_compare_progress()
                run = comparing()
                # 进程没了但进度还写着 running：说明被杀/断电，标记成中断，别让界面一直转
                if prg and prg.get("running") and not run:
                    mark_compare_aborted("核对进程已结束（未跑完）")
                    prg = read_compare_progress()
                return self._send(200, {"ok": True, "running": run,
                                        "progress": prg, "data": read_compare()})
            if u.path == "/api/compare":
                prg = read_compare_progress()
                run = comparing()
                if prg and prg.get("running") and not run:
                    mark_compare_aborted("核对进程已结束（未跑完）")
                    prg = read_compare_progress()
                return self._send(200, {"ok": True, "running": run,
                                        "data": read_compare(),
                                        "progress": prg})
            if u.path == "/api/remote":
                p = (q.get("p") or ["cd2:/"])[0]
                dirs, parent, err = remote_dirs(p)
                return self._send(200, {"ok": not err, "path": _remote_base(p), "parent": parent,
                                        "dirs": dirs, "msg": err})
            return self._send(404, {"ok": False, "msg": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "msg": str(e)[:300]})

    def do_POST(self):
        if not self._auth_ok():
            return self._need_auth()
        if not self._csrf_ok():
            return self._send(403, {"ok": False, "msg": "拒绝跨站请求（CSRF 防护）"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            return self._send(400, {"ok": False, "msg": "非法 Content-Length"})
        if n < 0 or n > 4 * 1024 * 1024:
            return self._send(413, {"ok": False, "msg": "请求体过大"})
        try:
            raw_body = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw_body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("body must be object")
        except Exception:
            return self._send(400, {"ok": False, "msg": "请求体不是合法 JSON 对象"})
        pth = urlparse(self._norm()).path
        try:
            if pth == "/api/config":
                try:
                    clean = normalize_cfg_updates(data)
                    cur = read_cfg()
                    cur.update(clean)
                    write_cfg(cur)
                except ValueError as e:
                    return self._send(400, {"ok": False, "msg": str(e)})
                return self._send(200, {"ok": True, "msg": "配置已保存，下一轮同步生效"})
            if pth == "/api/run":
                return self._send(200, dict(zip(("ok", "msg"),
                                                start_sync(manual=bool(data.get("manual", True))))))
            if pth == "/api/notify/test":
                if not notifier:
                    return self._send(200, {"ok": False, "msg": "推送模块缺失"})
                # 允许页面把「刚粘贴但还没保存」的 token 带过来直接测，避免"先保存才能测"的绕路
                tok = str(data.get("token") or "").strip()
                lv = str(data.get("level") or "").strip().lower()
                if lv and lv not in ("debug", "info", "notice", "warn", "error", "critical"):
                    return self._send(400, {"ok": False, "msg": "推送等级不合法"})
                return self._send(200, notifier.selftest(token=tok or None, level=lv or None))
            if pth == "/api/notify/save":
                cur = read_cfg()
                m = {"token": "PUSHPLUS_TOKEN", "level": "PUSH_LEVEL",
                     "daily_max": "PUSH_DAILY_MAX", "dedupe_min": "PUSH_DEDUPE_MIN",
                     "enabled": "PUSH_ENABLED"}
                changed = 0
                for src, dst in m.items():
                    if src not in data:
                        continue
                    val = str(data[src] if data[src] is not None else "").strip()
                    # 空 token 默认表示「保持不变」：保存其它字段时不该顺手把已存的 token 抹掉。
                    # 要清除必须显式 clear_token。
                    if dst == "PUSHPLUS_TOKEN" and not val and not data.get("clear_token"):
                        if (cur.get("PUSHPLUS_TOKEN") or "").strip():
                            continue
                    cur[dst] = val
                    changed += 1
                if not changed:
                    return self._send(400, {"ok": False, "msg": "没有可保存的字段"})
                try:
                    write_cfg(cur)
                except ValueError as e:
                    return self._send(400, {"ok": False, "msg": str(e)})
                kept = "（token 保持不变）" if ("token" in data and not str(data.get("token") or "").strip()
                                            and not data.get("clear_token")) else ""
                return self._send(200, {"ok": True, "msg": "告警设置已保存" + kept})
            if pth == "/api/stop":
                return self._send(200, dict(zip(("ok", "msg"), stop_sync())))
            if pth == "/api/compare/repair":
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "repair.py")], "repair.out",
                                          "repair.py", "重传任务")
                if ok:
                    msg = "已启动安全重传（先传新文件并核验 → 再把旧文件移入 115 回收站；失败不动旧文件）"
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/selfcheck/run":
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "selfcheck.py")], "selfcheck.out",
                                          "selfcheck.py", "自检")
                return self._send(200, {"ok": ok, "msg": ("自检已启动" if ok else msg)})
            if pth == "/api/restore/start":
                bundle = str(data.get("dir") or RESTORE_INBOX).strip()
                mode = str(data.get("mode") or "dry").strip()
                from115 = bool(data.get("from115"))
                vol = str(data.get("vol") or "root").strip()
                if mode not in ("dry", "check", "apply"):
                    return self._send(400, {"ok": False, "msg": "恢复模式不合法（仅支持 dry/check/apply）"})
                if mode == "apply" and data.get("confirm") is not True:
                    return self._send(400, {"ok": False, "msg": "正式恢复（apply）必须显式确认 confirm=true，未执行任何写入"})
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                target = str(data.get("target") or "/vol1").strip()
                if not os.path.isabs(target) or os.path.realpath(target) in ("/", os.path.realpath(ROOT)):
                    return self._send(400, {"ok": False, "msg": "恢复目标路径不合法（不能是 / 或程序目录）"})
                if not from115 and not os.path.isdir(bundle):
                    return self._send(400, {"ok": False, "msg": "目录不存在：" + bundle})
                if restore_running():
                    return self._send(200, {"ok": False, "msg": "已有恢复任务在运行"})
                args = [_py(), os.path.join(ROOT, "restore.py"), "--bundle", bundle, "--target", target]
                if from115:
                    args += ["--from-115", "--vol", vol]
                if mode == "check":
                    args.append("--check-only")
                elif mode == "apply":
                    args += ["--apply-live", "--confirm-apply"]
                ok, msg = _launch_checked(args, "restore-runner.out", "restore.py", "恢复任务")
                if not ok:
                    return self._send(200, {"ok": False, "msg": msg})
                label = {"check": "仅检查", "dry": "预演恢复", "apply": "正式恢复"}[mode]
                if from115:
                    label = "从 115 下载 + " + label
                return self._send(200, {"ok": True, "msg": "已启动：" + label})
            if pth == "/api/smb/connect":
                host, share, user, passwd, domain, err = _smb_parse(data)
                if err:
                    return self._send(400, {"ok": False, "msg": err})
                if not passwd:
                    old = read_json(_sp("smb.json"), None) or {}
                    if (old.get("host") == host and old.get("share") == share
                            and str(old.get("user") or "") == user):
                        passwd = str(old.get("pass") or "")
                mp, err = _smb_mount(host, share, user, passwd, domain)
                if err:
                    return self._send(200, {"ok": False, "msg": err})
                return self._send(200, {"ok": True, "mountpoint": mp, "smb": _smb_public(),
                                        "msg": "已连接电脑共享：\\\\%s\\%s（备份目录选它下面的文件夹）" % (host, share)})
            if pth == "/api/smb/disconnect":
                d = read_json(_sp("smb.json"), None) or {}
                mp = str(d.get("mountpoint") or "")
                if not mp:
                    return self._send(200, {"ok": True, "msg": "尚未连接电脑共享", "smb": _smb_public()})
                ok, msg = _smb_umount(mp)
                if not ok:
                    return self._send(200, {"ok": False, "msg": msg, "smb": _smb_public()})
                try:
                    os.remove(_sp("smb.json"))
                except Exception:
                    pass
                return self._send(200, {"ok": True, "msg": msg, "smb": _smb_public()})
            if pth == "/api/snapshot_local":
                vol = str(data.get("vol") or "root").strip()
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                raw_dir = str(data.get("dir") or "").strip() or str(read_cfg().get("LOCAL_IMAGE_DIR") or "").strip()
                raw_real = os.path.realpath(raw_dir) if raw_dir else ""
                if raw_real == SMB_MOUNT_ROOT or raw_real.startswith(SMB_MOUNT_ROOT + "/"):
                    ok_s, msg_s = _smb_ensure_for_dir(raw_real)
                    if not ok_s:
                        return self._send(400, {"ok": False, "msg": msg_s})
                real, err = _validate_local_image_dir(raw_dir, create=True)
                if err:
                    return self._send(400, {"ok": False, "msg": err})
                try:
                    cur = read_cfg()
                    cur["LOCAL_IMAGE_DIR"] = real
                    write_cfg(cur)
                except ValueError as e:
                    return self._send(400, {"ok": False, "msg": str(e)})
                if data.get("save_only"):
                    return self._send(200, {"ok": True, "msg": "本地备份目录已保存：" + real, "dir": real})
                args = [_py(), os.path.join(ROOT, "snapshot_image.py"), "--vol", vol,
                        "--local", "--local-dir", real, "--manual"]
                if data.get("incremental"):
                    args.append("--incremental")
                ok, msg = _launch_checked(args, "snapshot-local.out", "snapshot_image.py", "本地镜像备份",
                                          wait=1.2, conflict_names=["restore.py", "verify_image.py"])
                if ok:
                    msg = "本地镜像备份已启动（%s）" % ("增量" if data.get("incremental") else "整体")
                return self._send(200, {"ok": ok, "msg": msg, "dir": real})
            if pth == "/api/snapshot_image":
                vol = str(data.get("vol") or "root").strip()
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                args = [_py(), os.path.join(ROOT, "snapshot_image.py"), "--vol", vol]
                if data.get("manifest_only"):
                    args.append("--manifest-only")
                if data.get("resume"):
                    # 续传走正常流程：打包阶段自动复用本地已存在的产物（snapshot_image.py 内复用逻辑），
                    # 只续传分片（upl_resume.json）；--manual 让用户手动点击时忽略时间窗/配额。
                    args.append("--manual")
                    _prev_si = read_json(_sp("snapshot_image.json"), {}) or {}
                    if data.get("incremental") or _prev_si.get("incremental") is True:
                        args.append("--incremental")
                elif data.get("incremental"):
                    args.append("--incremental")
                ok, msg = _launch_checked(args, "snapshot-image.out", "snapshot_image.py", "镜像任务",
                                          conflict_names=["restore.py", "verify_image.py"])
                if ok:
                    msg = "镜像任务已启动（打包 → 等窗口 → 上传）"
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/snapshot_image/stop":
                pids = procs_running("snapshot_image.py")
                if not pids:
                    try:
                        os.remove(_sp("stop_snapshot_image"))
                    except OSError:
                        pass
                    return self._send(200, {"ok": True, "msg": "当前没有镜像任务在运行"})
                marker = _sp("stop_snapshot_image")
                try:
                    nasutil.atomic_write_text(marker, "stop\n")
                except Exception as e:
                    return self._send(200, {"ok": False, "msg": "写停止标记失败：%s" % str(e)[:120]})
                # 给任务一个优雅退出的机会（打包/哈希循环会检查停止标记）；
                # 超过等待时间仍未退出才按精确 PID 发信号，绝不做子串匹配。
                deadline = time.time() + 8
                while time.time() < deadline and procs_running("snapshot_image.py"):
                    time.sleep(0.5)
                left = procs_running("snapshot_image.py")
                sent = []
                for pid in left:
                    try:
                        os.kill(pid, signal.SIGTERM)
                        sent.append(pid)
                    except OSError:
                        pass
                if sent:
                    deadline = time.time() + 5
                    while time.time() < deadline and procs_running("snapshot_image.py"):
                        time.sleep(0.5)
                    for pid in procs_running("snapshot_image.py"):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                    deadline = time.time() + 3
                    while time.time() < deadline and procs_running("snapshot_image.py"):
                        time.sleep(0.3)
                try:
                    os.remove(marker)
                except OSError:
                    pass
                # 清理被强杀进程遗留的 .part.<pid> 临时文件
                cleaned = []
                snapdir = _sp("snapshots")
                try:
                    names = os.listdir(snapdir)
                except OSError:
                    names = []
                for pid in pids:
                    suffix = ".part.%d" % int(pid)
                    for nm in names:
                        if nm.endswith(suffix):
                            try:
                                os.remove(os.path.join(snapdir, nm))
                                cleaned.append(nm)
                            except OSError:
                                pass
                alive = procs_running("snapshot_image.py")
                if not alive:
                    try:
                        st = read_json(_sp("snapshot_image.json"), {}) or {}
                        if isinstance(st, dict):
                            st.update({
                                "stage": "stopped", "uploading": False, "hashing": False,
                                "user_stopped": True, "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "finished_epoch": time.time(),
                                "msg": "用户手动停止镜像任务", "err": None, "pid": None,
                                "updated_epoch": time.time(),
                            })
                            nasutil.atomic_write_json(_sp("snapshot_image.json"), st)
                    except Exception:
                        pass
                ok = not alive
                msg = "镜像任务已停止" if ok else "已发送停止信号，但仍有镜像进程未退出（PID %s）" % ",".join(str(x) for x in alive)
                if cleaned:
                    msg += "，已清理临时文件 %d 个" % len(cleaned)
                return self._send(200, {"ok": ok, "msg": msg, "cleaned": cleaned, "alive": alive})
            if pth == "/api/drill":
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "drill.py")], "drill-runner.out",
                                          "drill.py", "恢复演练")
                return self._send(200, {"ok": ok, "msg": ("恢复演练已启动（约 1-2 分钟）" if ok else msg)})
            if pth == "/api/verify_system":
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "verify_system.py")], "system-runner.out",
                                          "verify_system.py", "回读校验")
                return self._send(200, {"ok": ok, "msg": ("回读校验已启动（约 10 秒）" if ok else msg)})
            if pth == "/api/verify_image":
                vol = str(data.get("vol") or "root").strip()
                if vol not in ("root", "1000", "1001", "1002"):
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "verify_image.py"), "--vol", vol],
                                          "image-verify.out", "verify_image.py", "镜像回读", wait=1.0,
                                          conflict_names=["snapshot_image.py", "restore.py"])
                return self._send(200, {"ok": ok, "msg": ("镜像回读校验已启动（云端头尾 + 本地备份）" if ok else msg)})
            if pth == "/api/system_backup":
                ok, msg = _launch_checked([_py(), os.path.join(ROOT, "backup_system.py")], "system-runner.out",
                                          "backup_system.py", "系统备份")
                return self._send(200, {"ok": ok, "msg": ("系统备份已启动（后台运行，约 1-2 分钟）" if ok else msg)})
            if pth == "/api/backups/snapshot/delete":
                vol = str(data.get("vol") or "").strip()
                key = str(data.get("key") or "").strip()
                if vol not in _BK_VOLS:
                    return self._send(400, {"ok": False, "msg": "卷名不合法"})
                if not re.match(r"^\d{8}-\d{6}$", key):
                    return self._send(400, {"ok": False, "msg": "快照标识不合法"})
                if data.get("confirm") is not True:
                    return self._send(400, {"ok": False, "msg": "删除云端快照必须显式确认 confirm=true，未执行任何删除"})
                rb = _bk_running_block("snapshot")
                if rb:
                    return self._send(200, {"ok": False, "msg": rb})
                try:
                    api, pid, items = _bk_remote_items(_bk_snap_parts(vol))
                    g = _bk_snap_groups(items).get(key)
                    if not g:
                        return self._send(200, {"ok": False, "msg": "云端找不到该快照（可能已被删除）"})
                    chain = read_json(_sp("snap_chain.json"), {}) or {}
                    br = _bk_snap_protect(g, chain)
                    if br:
                        return self._send(200, {"ok": False, "msg": br, "block_reason": br})
                    ok, msg = _bk_delete(api, [f.get("fid") for f in g["files"]])
                    if not ok:
                        return self._send(200, {"ok": False, "msg": msg})
                    try:
                        _a2, _p2, left = _bk_remote_items(_bk_snap_parts(vol))
                        left_names = {str(it.get("n") or "") for it in left}
                    except Exception:
                        left_names = set()
                    remain = [n for n in g["names"] if n in left_names]
                    if remain:
                        return self._send(200, {"ok": False, "remain": remain,
                                                "msg": "删除接口返回成功，但云端仍能查到 %d 个文件，请稍后重试" % len(remain)})
                    _bk_snap_after_delete(vol, set(g["names"]))
                    return self._send(200, {"ok": True, "deleted": g["names"],
                                            "msg": "已删除 %s 快照 %s（%d 个文件，%.2f GB）" % (
                                                vol, g.get("date") or key, len(g["names"]), g["size"] / 1073741824.0)})
                except Exception as e:
                    msg = str(e)
                    if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
                        msg = "115 接口触发风控限制，请稍后再试"
                    return self._send(200, {"ok": False, "msg": "删除失败：%s" % msg[:160]})
            if pth == "/api/backups/system/delete":
                key = str(data.get("key") or "").strip()
                if not re.match(r"^(sys:\d{8}-\d{6}|settings:(?:\d{8}-\d{4}|unknown))$", key):
                    return self._send(400, {"ok": False, "msg": "备份标识不合法"})
                if data.get("confirm") is not True:
                    return self._send(400, {"ok": False, "msg": "删除云端系统备份必须显式确认 confirm=true，未执行任何删除"})
                rb = _bk_running_block("system")
                if rb:
                    return self._send(200, {"ok": False, "msg": rb})
                try:
                    api, pid, items = _bk_remote_items(_bk_sys_parts())
                    g = _bk_sys_groups(items).get(key)
                    if not g:
                        return self._send(200, {"ok": False, "msg": "云端找不到该备份（可能已被删除）"})
                    ok, msg = _bk_delete(api, [f.get("fid") for f in g["files"]])
                    if not ok:
                        return self._send(200, {"ok": False, "msg": msg})
                    try:
                        _a2, _p2, left = _bk_remote_items(_bk_sys_parts())
                        left_names = {str(it.get("n") or "") for it in left}
                    except Exception:
                        left_names = set()
                    remain = [n for n in g["names"] if n in left_names]
                    if remain:
                        return self._send(200, {"ok": False, "remain": remain,
                                                "msg": "删除接口返回成功，但云端仍能查到 %d 个文件，请稍后重试" % len(remain)})
                    _bk_sys_after_delete(set(g["names"]))
                    return self._send(200, {"ok": True, "deleted": g["names"],
                                            "msg": "已删除系统备份 %s（%d 个文件，%.2f MB）" % (
                                                g.get("date") or key, len(g["names"]), g["size"] / 1048576.0)})
                except Exception as e:
                    msg = str(e)
                    if "405" in msg or "风控" in msg or "Blocked" in type(e).__name__:
                        msg = "115 接口触发风控限制，请稍后再试"
                    return self._send(200, {"ok": False, "msg": "删除失败：%s" % msg[:160]})
            if pth == "/api/unblock":
                try:
                    os.remove(BLOCKF)
                except OSError:
                    pass
                return self._send(200, {"ok": True, "msg": "已清除风控冷却，可以重新同步/核对了"})
            if pth == "/api/qr/stop":
                killed = 0
                pids = procs_running("login_qr_web.py")
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                time.sleep(0.4)
                for pid in procs_running("login_qr_web.py"):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                killed = len(pids)
                if killed:
                    nasutil.atomic_write_json(_sp("qr_status.json"),
                                              {"state": "idle", "msg": "已停止，可重新生成", "ts": time.time()})
                return self._send(200, {"ok": True, "msg": ("已停止 %d 个扫码进程" % killed) if killed else "没有在跑的扫码进程"})
            if pth == "/api/qr/start":
                ok, msg = start_qr()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/cookie":
                raw = str(data.get("raw") or "").strip()
                ck = {}
                if raw.startswith("{"):
                    try:
                        j = json.loads(raw)
                        if isinstance(j, dict):
                            for k in ("UID", "CID", "SEID", "KID"):
                                if j.get(k):
                                    ck[k] = str(j[k]).strip()
                    except Exception:
                        pass
                else:
                    for part in raw.split(";"):
                        if "=" in part:
                            k, v = part.split("=", 1)
                            k = k.strip()
                            if k in ("UID", "CID", "SEID", "KID"):
                                ck[k] = v.strip()
                if not ck.get("UID") or not ck.get("SEID"):
                    return self._send(400, {"ok": False, "msg": "Cookie 缺少 UID 或 SEID，请复制完整的一条"})
                os.makedirs(os.path.dirname(COOKIES), exist_ok=True)
                cand = _sp("115_cookies.cand.%d.json" % os.getpid())
                try:
                    nasutil.atomic_write_json(cand, ck, mode=0o600)
                    ok, msg = test115(cand)
                finally:
                    try:
                        os.remove(cand)
                    except OSError:
                        pass
                if not ok:
                    # 新 Cookie 验证失败时绝不覆盖正在使用的 Cookie！
                    return self._send(200, {"ok": False, "msg": "新 Cookie 验证未通过（原 Cookie 保持不变）：" + msg})
                nasutil.atomic_write_json(COOKIES, ck, mode=0o600)
                nasutil.atomic_write_json(_sp("cookie_status.json"),
                                          {"ok": True, "msg": msg, "ts": time.time(),
                                           "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                           "source": "paste"}, mode=0o600)
                return self._send(200, {"ok": True, "msg": "Cookie 已验证并保存；" + msg})
            if pth == "/api/test115":
                ok, msg = test115()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/compare/stop":
                pids = procs_running("compare.py")
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                deadline = time.time() + 2.5
                while time.time() < deadline and procs_running("compare.py"):
                    time.sleep(0.2)
                for pid in procs_running("compare.py"):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
                # 不删除 compare.json：保留上次完整核对报告供页面继续查看
                mark_compare_aborted("已手动中止（进度停在当前这一步，上次完整报告保留）")
                try:
                    import activity
                    activity.emit("compare", "核对已手动停止", "用户点击停止核对；上次完整报告已保留", "info", notify=False)
                except Exception:
                    pass
                return self._send(200, {"ok": True, "msg": ("已终止 %d 个核对进程" % len(pids)) if pids else "没有在跑的核对"})
            if pth == "/api/compare":
                ok, msg = start_compare()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/cron":
                ok, msg = set_cron(bool(data.get("enabled")), data.get("hour", 3),
                                   data.get("minute", 0), data.get("mode", "daily"))
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/test":
                ok, msg = test115()
                return self._send(200, {"ok": ok, "msg": msg})
            if pth == "/api/webconf":
                u = str(data.get("user") or "").strip()
                p = data.get("pass") or ""
                if len(u) < 2:
                    return self._send(400, {"ok": False, "msg": "用户名至少 2 个字符"})
                if not isinstance(p, str) or len(p) < 6:
                    return self._send(400, {"ok": False, "msg": "密码至少 6 位"})
                w = read_web()
                w["user"] = u
                w["pass"] = p
                write_web(w)
                return self._send(200, {"ok": True, "msg": "已保存，请用新账号重新登录"})
            if pth == "/api/restart":
                import threading
                def _do():
                    time.sleep(1.0)
                    # 只有 systemd 托管（Restart=always）时才允许退出等待拉起；
                    # 应用中心托管时必须原地 re-exec，否则进程死掉没人拉起。
                    active = False
                    try:
                        active = subprocess.run(["systemctl", "is-active", "nas2-115-web"],
                                                capture_output=True, text=True, timeout=5).stdout.strip() == "active"
                    except Exception:
                        active = False
                    if active and os.geteuid() == 0:
                        os._exit(0)
                    os.execv(sys.executable, [sys.executable, os.path.join(ROOT, "app.py")])
                threading.Thread(target=_do, daemon=True).start()
                return self._send(200, {"ok": True, "msg": "服务正在重启，3 秒后刷新页面"})
            return self._send(404, {"ok": False, "msg": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "msg": str(e)[:300]})


def serve_unix(path):
    """在 unix socket 上再开一份 HTTP 服务，供 fnOS 统一网关（/app/<appname>/）反代"""
    import socketserver, threading

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True

    try:
        if os.path.exists(path):
            os.remove(path)
        srv = UnixServer(path, Handler)
        os.chmod(path, 0o777)
    except Exception as e:
        print("unix socket failed: %s" % e, flush=True)
        return
    print("listening on unix:" + path, flush=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


_WEB_LOCK_FH = None


def main():
    global _WEB_LOCK_FH
    import fcntl, signal
    os.makedirs(os.path.join(ROOT, "state"), exist_ok=True)
    fh = open(_sp(".app_web.lock"), "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("另一个 app.py 实例已在运行（持有单实例锁），本次启动直接退出，避免抢占端口与 unix socket", flush=True)
        sys.exit(0)
    _WEB_LOCK_FH = fh
    w = read_web()
    try:
        port = int(w.get("port", 8899))
    except Exception:
        port = 8899
    if not (1 <= port <= 65535):
        port = 8899
    import threading
    ensure_cron()
    ensure_inc_cron()
    ensure_self_cron()
    ensure_sys_cron()
    threading.Thread(target=cookie_watch, daemon=True).start()
    sock = os.environ.get("NAS2115_SOCKET") or ""
    if sock:
        serve_unix(sock)
    if os.environ.get("NAS2115_NO_TCP") == "1":
        print("tcp disabled", flush=True)
        signal.signal(signal.SIGTERM, lambda s, f: os._exit(0))
        while True:
            time.sleep(3600)
    srv = None
    for attempt in range(20):
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError as e:
            if attempt == 0:
                print("等待端口 %d 释放（%s）…" % (port, e), flush=True)
            time.sleep(0.5)
    if srv is None:
        print("端口 %d 持续被占用超过 10 秒，启动失败退出" % port, flush=True)
        sys.exit(1)

    def _term(signum, frame):
        os._exit(0)
    signal.signal(signal.SIGTERM, _term)
    print("listening on 0.0.0.0:" + str(port), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
