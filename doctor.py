#!/usr/bin/env python3
"""环境体检 / 安装前预检。

用法：
  python3 doctor.py            # 人类可读表格
  python3 doctor.py --json     # 机器可读（给 AI agent 用）
  python3 doctor.py --quiet    # 只输出失败/警告

退出码：0 = 没有 fail（可以有 warn）；1 = 存在 fail；2 = 脚本自身出错。

只读：不写任何文件、不改系统状态。
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import nasutil
VERSION = "1.4.0"
PORT_DEFAULT = 8899
UNIT = "/etc/systemd/system/nas2-115-web.service"
APPCENTER = "/var/apps/nas2-115"
DATA = "/vol1/@appdata/nas2-115/data"


def sh(cmd, timeout=6):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def read_env(path):
    return nasutil.read_env(path)


def port_of():
    for p in (os.path.join(ROOT, "web.conf"), os.path.join(DATA, "web.conf")):
        d = read_json(p) or {}
        try:
            port = int(d.get("port") or 0)
        except Exception:
            continue
        if 1 <= port <= 65535:
            return port, p
    return PORT_DEFAULT, ""


def list_free(checks, cid, name, level, detail, hint="", fix=""):
    checks.append({"id": cid, "name": name, "level": level, "detail": detail,
                   "hint": hint, "fix": fix})


def check_os(checks):
    rel = ""
    for p in ("/etc/fnnas-release", "/etc/os-release", "/etc/trim-release"):
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    rel = " ".join(f.read().split())[:120]
            except Exception:
                pass
            break
    fnos = os.path.isdir("/usr/trim") or "fnos" in rel.lower() or "飞牛" in rel
    machine = os.uname().machine
    list_free(checks, "os", "操作系统",
              "ok" if fnos else "warn",
              ("飞牛 fnOS" if fnos else "非飞牛 Linux") + " / " + machine,
              "" if fnos else "非飞牛环境：快照镜像相关功能会自动跳过，其余可用",
              "")


def check_root(checks):
    uid = os.geteuid()
    list_free(checks, "root", "运行身份", "ok" if uid == 0 else "fail",
              "root" if uid == 0 else "当前 uid=%d" % uid,
              "" if uid == 0 else "安装与备份必须以 root 运行（飞牛数据卷普通账号读不了）",
              "sudo bash bootstrap.sh")


def check_python(checks):
    ok_py = None
    for cand in ("python3.13", "python3.12"):
        rc, out, _ = sh(cand + " -c 'import sys;print(sys.version.split()[0])'")
        if rc == 0 and out:
            ok_py = (cand, out)
            break
    cur = "%d.%d.%d" % sys.version_info[:3]
    if ok_py:
        list_free(checks, "python", "Python", "ok", "%s (%s)" % (ok_py[1], ok_py[0]), "", "")
    else:
        rc, out, _ = sh("python3 -c 'import sys;print(sys.version.split()[0])'")
        list_free(checks, "python", "Python", "fail",
                  "未找到 3.12+（python3 = %s，本脚本 = %s）" % (out or "缺失", cur),
                  "p115client 需要 Python >= 3.12",
                  "uv python install 3.12   # 或用飞牛安装包 .fpk（自带运行时）")
    return ok_py


def check_systemd(checks):
    rc, out, _ = sh("systemctl --version | head -1")
    list_free(checks, "systemd", "systemd", "ok" if rc == 0 else "warn",
              out or "未检测到 systemd", "" if rc == 0 else "将无法注册开机自启服务，可手动运行 app.py")


def listening(port):
    """返回占用该端口的 ss 行（非 root 看不到 pid，但能看到 socket）"""
    rc, out, _ = sh("ss -ltn 2>/dev/null")
    hits = []
    for line in (out or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4 and parts[3].endswith(":%d" % port):
            hits.append(line)
    return hits


def check_port(checks):
    port, src = port_of()
    hits = listening(port)
    if hits:
        ours = bool(our_app_procs())
        list_free(checks, "port", "WebUI 端口 %d" % port, "ok" if ours else "warn",
                  "已被占用（%s）" % hits[0].split()[3] + ("，是本程序" if ours else "，可能是其它服务"),
                  "" if ours else "换端口：bootstrap.sh --port <其它端口>，或先停掉占用者",
                  "" if ours else "sudo bootstrap.sh --port 8900")
    else:
        list_free(checks, "port", "WebUI 端口 %d" % port, "ok", "空闲", "", "")


def our_app_procs():
    """只匹配真正的 python .../app.py 进程（精确 argv[0]/argv[1]），绝不把编辑器或 grep 参数算进去。"""
    try:
        return [(pid, argv) for pid, argv in nasutil.procs_by_script("app.py")
                if len(argv) > 1 and os.path.basename(argv[1]) == "app.py"]
    except Exception:
        return []


def app_running():
    ps = our_app_procs()
    if ps:
        return "%d %s" % (ps[0][0], " ".join(ps[0][1]))
    return ""


def check_install(checks):
    app = os.path.isdir(APPCENTER)
    proc = app_running()
    if app:
        list_free(checks, "install", "已安装", "ok" if proc else "warn",
                  "应用中心应用 %s%s" % (APPCENTER, ("，进程 %s" % proc.split()[0]) if proc else "，进程未运行"),
                  "" if proc else "到飞牛「应用中心」启动，或升级安装一次",
                  "" if proc else "飞牛桌面 → 应用中心 → 115 自动备份")
        return
    if os.path.exists(UNIT):
        rc, act, _ = sh("systemctl is-active nas2-115-web 2>/dev/null")
        list_free(checks, "install", "已安装", "ok" if act == "active" else "warn",
                  "systemd 单元 %s" % (act or "unknown"),
                  "" if act == "active" else "sudo systemctl start nas2-115-web",
                  "systemctl status nas2-115-web")
        return
    list_free(checks, "install", "已安装", "warn", "未检测到安装",
              "全新安装：sudo bash bootstrap.sh", "sudo bash bootstrap.sh")


def install_dir():
    proc = app_running()
    for tok in proc.split():
        if tok.endswith("app.py") and os.path.isabs(tok):
            return os.path.dirname(tok)
    if os.path.isdir(APPCENTER):
        return os.path.join(APPCENTER, "target", "app")
    return ROOT


def check_cron(checks):
    files = ["/etc/cron.d/nas2-115", "/etc/cron.d/nas2-115-inc", "/etc/cron.d/nas2-115-self",
             "/etc/cron.d/nas2-115-sys"]
    d = install_dir()
    have, ours = [], []
    for f in files:
        if not os.path.exists(f):
            continue
        have.append(f)
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                if d in fh.read():
                    ours.append(f)
        except Exception:  # noqa: BLE001
            pass
    rc, out, _ = sh("systemctl is-active cron 2>/dev/null || systemctl is-active crond 2>/dev/null")
    out = out if out == "active" else ""
    cd = read_json(os.path.join(DATA, "state", "cron_desired.json")) or read_json(os.path.join(ROOT, "state", "cron_desired.json")) or {}
    if len(ours) == 4:
        list_free(checks, "cron", "定时任务", "ok",
                  "四条定时齐全（主同步/增量/自检/系统备份，指向 %s），cron %s" % (d, out or "未运行"),
                  "" if out else "cron 守护进程没在跑：sudo systemctl start cron",
                  "" if out else "sudo systemctl enable --now cron")
    elif cd.get("enabled") is False and len(ours) == 3 and "/etc/cron.d/nas2-115" not in ours:
        list_free(checks, "cron", "定时任务", "ok", "主同步已按用户设置停用；增量/自检/系统备份定时正常", "", "")
    elif not have:
        list_free(checks, "cron", "定时任务", "warn", "未安装（全新安装时由 bootstrap 写入）",
                  "装好后自检会自动补齐四条", "sudo bash bootstrap.sh")
    else:
        bad = [os.path.basename(f) for f in files if f not in ours]
        list_free(checks, "cron", "定时任务", "warn",
                  "缺少或指向旧目录：%s" % ",".join(bad),
                  "跑一次自检自动按当前目录重建（C2 会自愈）",
                  "sudo %s/selfcheck.py" % d)

def check_disk(checks):
    try:
        st = shutil.disk_usage("/")
        free_gb = st.free / 1024 ** 3
        list_free(checks, "disk", "磁盘余量", "ok" if free_gb >= 2 else "fail",
                  "根分区剩余 %.1f GB" % free_gb,
                  "" if free_gb >= 2 else "至少留 2 GB 给程序与临时文件",
                  "")
    except Exception as e:  # noqa: BLE001
        list_free(checks, "disk", "磁盘余量", "warn", "无法检测：%s" % e)


def check_config(checks):
    path = os.path.join(ROOT, "config.env")
    if not os.path.exists(path):
        path2 = os.path.join(DATA, "config.env")
        path = path2 if os.path.exists(path2) else path
    if not os.path.exists(path):
        list_free(checks, "config", "备份配置", "warn", "还没有 config.env",
                  "bootstrap 会自动从 config.example.env 复制一份", "")
        return
    cfg = read_env(path)
    srcs = [x for x in (cfg.get("SOURCE_DIRS") or "").splitlines() if x.strip().startswith("/")]
    real = [s for s in srcs if not s.startswith("/mnt/nas/")]
    if not real:
        list_free(checks, "config", "备份配置", "warn",
                  "SOURCE_DIRS 还是示例值（%s）" % (", ".join(srcs[:2]) or "空"),
                  "安装后在网页里选目录，或改 config.env",
                  "")
    else:
        bad = [s for s in real if not os.path.isdir(s)]
        list_free(checks, "config", "备份配置", "warn" if bad else "ok",
                  "源目录 %d 个" % len(real) + ("，不存在：%s" % ", ".join(bad[:3]) if bad else ""),
                  "" if not bad else "目录不存在或当前身份无权读取", "")


def check_115(checks):
    cookie = None
    for p in (os.path.join(ROOT, "state/115_cookies.json"), os.path.join(DATA, "state/115_cookies.json")):
        cookie = cookie or read_json(p)
    if cookie and (cookie.get("UID") or cookie.get("CID")):
        ckst = read_json(os.path.join(DATA, "state", "cookie_status.json")) or read_json(os.path.join(ROOT, "state", "cookie_status.json")) or {}
        if ckst.get("ok") is False:
            list_free(checks, "115", "115 登录态", "warn", "Cookie 最近验证已失效：%s" % str(ckst.get("msg") or "")[:80],
                      "在网页「备份」页重新扫码登录", "")
        else:
            list_free(checks, "115", "115 登录态", "ok", "已有 Cookie（UID %s）" % str(cookie.get("UID"))[:12], "", "")
    else:
        list_free(checks, "115", "115 登录态", "warn", "未登录",
                  "安装后在网页「备份 → 扫码登录」用手机 115 App 扫一下", "")


def check_health(checks):
    port, _ = port_of()
    web = None
    for p in (os.path.join(ROOT, "web.conf"), os.path.join(DATA, "web.conf")):
        web = web or read_json(p)
    if not web:
        pth = os.path.join(DATA, "web.conf")
        if os.path.exists(pth):
            list_free(checks, "health", "WebUI 体检", "warn",
                      "web.conf 存在但当前身份读不了（600 root）",
                      "用 sudo 再跑一次：sudo python3 doctor.py", "")
        else:
            list_free(checks, "health", "WebUI 体检", "warn", "没有 web.conf（尚未安装）", "", "")
        return
    import base64
    tok = base64.b64encode(("%s:%s" % (web.get("user", "admin"), web.get("pass", ""))).encode()).decode()
    rc, out, _ = sh("curl -s --noproxy '*' -m 5 -H 'Authorization: Basic %s' http://127.0.0.1:%d/api/health" % (tok, port), timeout=8)
    if rc != 0 or not out.startswith("{"):
        list_free(checks, "health", "WebUI 体检", "warn", "接口无响应（服务可能没起）",
                  "systemctl status nas2-115-web", "sudo systemctl start nas2-115-web")
        return
    try:
        d = json.loads(out)
    except Exception:
        list_free(checks, "health", "WebUI 体检", "warn", "返回内容无法解析", "", "")
        return
    bad = [i for i in d.get("items", []) if i.get("level") in ("fail", "warn")]
    list_free(checks, "health", "WebUI 体检",
              "ok" if not bad else "warn",
              "全部正常" if not bad else "、".join("%s:%s" % (i.get("name"), i.get("detail")) for i in bad[:3]),
              "" if not bad else "打开网页「运行中心」看详情", "")


def check_dns(checks):
    try:
        socket.setdefaulttimeout(4)
        ip = socket.gethostbyname("webapi.115.com")
        fake = ip.startswith("198.18.") or ip.startswith("127.")
        list_free(checks, "dns", "115 域名解析", "warn" if fake else "ok",
                  "webapi.115.com -> %s" % ip,
                  "解析到保留地址说明 DNS 被劫持；程序内置 doh.py 会自动绕过" if fake else "",
                  "")
    except Exception as e:  # noqa: BLE001
        list_free(checks, "dns", "115 域名解析", "warn", "解析失败：%s" % str(e)[:60],
                  "离线环境可先安装，联网后再登录 115", "")


def run_all():
    checks = []
    for fn in (check_os, check_root, check_python, check_systemd, check_port,
               check_install, check_cron, check_disk, check_config, check_115,
               check_health, check_dns):
        try:
            fn(checks)
        except Exception as e:  # noqa: BLE001
            list_free(checks, fn.__name__, fn.__name__, "warn", "检查自身出错：%s" % str(e)[:80])
    return checks


ICON = {"ok": "✓", "warn": "!", "fail": "✗"}


def main():
    ap = argparse.ArgumentParser(description="NAS → 115 备份：环境体检")
    ap.add_argument("--json", action="store_true", help="输出 JSON（给 AI / 脚本用）")
    ap.add_argument("--quiet", action="store_true", help="只显示 warn/fail")
    args = ap.parse_args()

    checks = run_all()
    fails = [c for c in checks if c["level"] == "fail"]
    warns = [c for c in checks if c["level"] == "warn"]
    ok = not fails

    if args.json:
        print(json.dumps({
            "schema": 1, "tool": "nas2-115-doctor", "version": VERSION,
            "ok": ok, "fails": len(fails), "warns": len(warns),
            "checks": checks,
            "next": [c["fix"] for c in checks if c.get("fix")],
        }, ensure_ascii=False, indent=2))
    else:
        print("NAS → 115 备份 · 环境体检\n")
        for c in checks:
            if args.quiet and c["level"] == "ok":
                continue
            print(" %s %-12s %s" % (ICON[c["level"]], c["name"], c["detail"]))
            if c.get("hint") and c["level"] != "ok":
                print("   → %s" % c["hint"])
        installed = bool([c for c in checks if c.get("id") == "install" and c["level"] == "ok"])
        if not ok:
            verdict = "有阻塞项，见上"
        elif installed:
            verdict = "已安装，服务正常" + ("（有 %d 项提醒）" % len(warns) if warns else "")
        else:
            verdict = "尚未安装，可以开始"
        print("\n结论：%s（fail %d / warn %d）" % (verdict, len(fails), len(warns)))
        fixes = [c["fix"] for c in checks if c.get("fix")]
        if fixes:
            print("\n下一步：")
            for f in fixes[:4]:
                print("  " + f)
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(2)
