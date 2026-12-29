# -*- coding: utf-8 -*-
"""应用中心启停脚本（fnos-app/cmd/main）的行为测试。

在临时目录里用假的 Python 环境 + 假 app.py 跑真实的 cmd/main，
验证 start / stop / status 的语义，以及"端口被别的进程占着"时的表现。
全程用随机端口，不碰真实的 8899。

运行：./.venv/bin/python -m unittest tests.test_appcenter_ctl -v
"""
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
CTL_SRC = os.path.join(PROJECT, "fnos-app", "cmd", "main")

MINI_APP = '''import os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *a):
        pass
HTTPServer(("127.0.0.1", int(os.environ.get("TRIM_SERVICE_PORT", "8899"))), H).serve_forever()
'''


def free_port():
    s = socket.socket()
    # 绑 0.0.0.0：被测脚本按 ss 全地址判端口占用，避免选到仅其它网卡占用的端口。
    s.bind(("0.0.0.0", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def port_open(port, timeout=6.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
            return True
        except OSError:
            time.sleep(0.1)
    return False


def port_closed(port, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
            time.sleep(0.1)
        except OSError:
            return True
    return False


class CtlCase(unittest.TestCase):
    def setUp(self):
        # 模拟安装后的布局：<pkg>/cmd/main + <pkg>/target/{app,runtime,pylib}
        self.tmp = tempfile.mkdtemp(prefix="nas2115-ctl-")
        self.pkg = os.path.join(self.tmp, "pkg")
        self.var = os.path.join(self.tmp, "var")
        self.app = os.path.join(self.pkg, "target", "app")
        rt_bin = os.path.join(self.pkg, "target", "runtime", "bin")
        self.ctl = os.path.join(self.pkg, "cmd", "main")
        for d in (self.pkg, self.var, self.app, rt_bin, os.path.dirname(self.ctl),
                  os.path.join(self.pkg, "target", "pylib")):
            os.makedirs(d, exist_ok=True)
        shutil.copy(CTL_SRC, self.ctl)
        os.chmod(self.ctl, 0o755)
        # 假运行环境：runtime/bin/python3.12 指向当前解释器（没有 lib/ 时启动器不会设 PYTHONHOME）
        py = os.path.join(rt_bin, "python3.12")
        os.symlink(sys.executable, py)
        with open(os.path.join(self.app, "app.py"), "w", encoding="utf-8") as f:
            f.write(MINI_APP)
        self.port = free_port()
        self.squatter = None

    def tearDown(self):
        self.ctl_run("stop")
        if self.squatter:
            try:
                self.squatter.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ctl_run(self, action, timeout=25, extra_env=None):
        env = dict(os.environ,
                   TRIM_APPDEST=self.pkg,
                   TRIM_PKGVAR=self.var,
                   TRIM_SERVICE_PORT=str(self.port),
                   TRIM_TEMP_LOGFILE=os.path.join(self.tmp, "temp.log"),
                   TRIM_APPNAME="nas2-115")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(["/bin/bash", self.ctl, action], env=env,
                             capture_output=True, text=True, timeout=timeout)

    # ---------- 启停 ----------
    def test_start_opens_port_and_writes_pid(self):
        r = self.ctl_run("start")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(port_open(self.port), "start 报成功但端口没起来")
        pid_file = os.path.join(self.var, "app.pid")
        self.assertTrue(os.path.exists(pid_file))
        self.assertEqual(self.ctl_run("status").returncode, 0)

    def test_start_is_idempotent(self):
        self.ctl_run("start")
        pid1 = open(os.path.join(self.var, "app.pid")).read().strip()
        r = self.ctl_run("start")
        self.assertEqual(r.returncode, 0)
        pid2 = open(os.path.join(self.var, "app.pid")).read().strip()
        self.assertEqual(pid1, pid2, "重复 start 不应再起一个实例")

    def test_prepare_migrates_legacy_dir_and_links_big_ones(self):
        """从旧版（源码部署）升级：小文件复制进 data/，大目录（如 snapshots 归档）
        只建软链接，避免把几十 GB 归档复制一份。"""
        legacy = os.path.join(self.tmp, "legacy")
        os.makedirs(os.path.join(legacy, "state", "snapshots"))
        os.makedirs(os.path.join(legacy, "logs"))
        pairs = {
            os.path.join(legacy, "config.env"): 'SOURCE_DIRS="/data/a"\n',
            os.path.join(legacy, "web.conf"): '{"port": 8899, "user": "admin", "pass": "pw"}',
            os.path.join(legacy, "state", "progress115.json"): '{"pct": 42}',
            os.path.join(legacy, "state", "snapshots", "big.tar.zst"): "x" * 4096,
            os.path.join(legacy, "logs", "sync-1.log"): "hello\n",
        }
        for path, content in pairs.items():
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        with open(os.path.join(self.app, "project.path"), "w", encoding="utf-8") as f:
            f.write(legacy)

        # 阈值 0：所有目录都按"大目录"处理，确保不复制归档
        r = self.ctl_run("prepare", extra_env={"NAS2115_MIGRATE_BIG_MB": "0"})
        self.assertEqual(r.returncode, 0, r.stderr)

        data = os.path.join(self.var, "data")
        with open(os.path.join(data, "config.env"), encoding="utf-8") as f:
            self.assertIn("/data/a", f.read())
        with open(os.path.join(data, "state", "progress115.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), '{"pct": 42}')
        with open(os.path.join(data, "logs", "sync-1.log"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "hello\n")
        snap = os.path.join(data, "state", "snapshots")
        self.assertTrue(os.path.islink(snap), "大目录应保留原位置并软链接，而不是复制")
        self.assertEqual(os.path.realpath(snap), os.path.realpath(os.path.join(legacy, "state", "snapshots")))
        with open(os.path.join(data, "legacy.path"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), legacy)

    def test_stop_closes_port_and_removes_pid(self):
        self.ctl_run("start")
        r = self.ctl_run("stop")
        self.assertEqual(r.returncode, 0)
        self.assertTrue(port_closed(self.port), "stop 之后端口还在监听")
        self.assertFalse(os.path.exists(os.path.join(self.var, "app.pid")))
        self.assertNotEqual(self.ctl_run("status").returncode, 0)

    def test_start_reports_success_when_port_taken_by_foreign_process(self):
        """已修复的缺陷：端口被外国进程占用时，start 必须返回非 0，绝不报假成功、绝不 kill 外国进程。"""
        self.squatter = socket.socket()
        self.squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.squatter.bind(("127.0.0.1", self.port))
        self.squatter.listen(1)
        r = self.ctl_run("start")
        self.assertNotEqual(r.returncode, 0, "端口被外国进程占用时不应返回 0")
        # 外国进程 socket 仍然存活（未被抢占/杀掉）
        self.squatter.getsockname()
        if os.path.exists(os.path.join(self.var, "app.pid")):
            self.assertEqual(self.ctl_run("status").returncode, 3)
        info = os.path.join(self.var, "info.log")
        text = open(info, encoding="utf-8").read() if os.path.exists(info) else ""
        self.assertNotIn("started pid=", text, "端口未监听成功绝不能写 started pid")

    # ---------- 打包/卸载契约 ----------
    def test_uninstall_does_not_touch_cron_or_sync(self):
        """卸载脚本只清理本应用专属 cron 文件与自身进程，绝不删除 data 目录或动其它应用 cron。"""
        init_p = os.path.join(PROJECT, "fnos-app", "cmd", "uninstall_init")
        cb_p = os.path.join(PROJECT, "fnos-app", "cmd", "uninstall_callback")
        with open(init_p, encoding="utf-8") as f:
            init_body = f.read()
        with open(cb_p, encoding="utf-8") as f:
            cb_body = f.read()
        self.assertIn("nas2-115", cb_body)
        for cron in ("nas2-115", "nas2-115-inc", "nas2-115-self", "nas2-115-sys"):
            self.assertIn("/etc/cron.d/" + cron, cb_body, "卸载必须清理自己的全部定时文件：" + cron)
        for bad in ("@appdata", "data/", "/vol1/1000"):
            self.assertNotIn("rm -rf", cb_body)
            self.assertNotIn("rm -rf", init_body)

    def test_upgrade_callback_does_not_touch_other_services(self):
        """升级回调只碰自己：prepare + 幂等 start，不能 systemctl restart 别的服务。"""
        with open(os.path.join(PROJECT, "fnos-app", "cmd", "upgrade_callback"), encoding="utf-8") as f:
            body = f.read()
        self.assertNotIn("systemctl restart", body)
        self.assertNotIn("systemctl start", body)
        self.assertIn("prepare", body)

    def test_upgrade_restores_selfcheck_cron_on_start(self):
        """应用中心升级会跑旧版 uninstall_callback 删 cron；启动时必须把自检定时补回来。"""
        with open(os.path.join(PROJECT, "app.py"), encoding="utf-8") as f:
            body = f.read()
        self.assertIn("def ensure_self_cron()", body)
        self.assertIn("ensure_self_cron()", body)
        self.assertIn("*/15 * * * * root", body)

    def test_install_callback_disables_legacy_systemd(self):
        with open(os.path.join(PROJECT, "fnos-app", "cmd", "install_callback"), encoding="utf-8") as f:
            self.assertIn("nas2-115-web", f.read())


if __name__ == "__main__":
    unittest.main(verbosity=2)