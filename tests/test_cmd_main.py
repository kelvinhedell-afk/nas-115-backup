"""cmd/main、install_callback、upgrade_callback 的隔离沙箱测试（绝不触碰生产 /var/apps/nas2-115 或 8899 端口）。"""
import json, os, shutil, socket, subprocess, tempfile, time, unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CMD_SRC = os.path.join(ROOT, "fnos-app", "cmd")
if not os.path.isdir(CMD_SRC):
    CMD_SRC = os.path.join(ROOT, "release", "fnos-app", "cmd")

MINI_APP = r"""import http.server, json, os, sys
webc = os.path.join(os.environ.get("NAS2115_DATA", ""), "web.conf")
port = 0
try:
    port = int(json.load(open(webc)).get("port", 0))
except Exception:
    pass
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        b = b"mini-ok"
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
print("listening", port, flush=True)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
print("bound", flush=True)
srv.serve_forever()
"""

def free_port():
    with socket.socket() as s:
        # 绑 0.0.0.0：cmd/main 的 port_busy 用 ss 查全部地址，
        # 若只绑 127.0.0.1 可能选到仅被其它网卡地址占用的端口（如 DSH Web GUI）。
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]

class CmdMainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-cmdtest-")
        self.vardir = os.path.join(self.tmp, "var", "nas2-115")
        os.makedirs(self.vardir)
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            try: p.kill()
            except Exception: pass
        # 兜底清理沙箱里残留的 mini app
        subprocess.run(["bash", "-c", 'for d in /proc/[0-9]*/cmdline; do tr "\\0" "\\n" < "$d" 2>/dev/null | grep -qx "$1" && kill -9 $(basename $(dirname "$d")) 2>/dev/null; done', "_", self.tmp], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_layout(self, base, layout="target"):
        if layout == "target":
            troot = os.path.join(base, "target")
            cmd_dir = os.path.join(base, "cmd")
        else:
            troot = base
            cmd_dir = os.path.join(base, "cmd")
        appdir = os.path.join(troot, "app")
        rtbin = os.path.join(troot, "runtime", "bin")
        os.makedirs(appdir, exist_ok=True)
        os.makedirs(rtbin, exist_ok=True)
        os.makedirs(cmd_dir, exist_ok=True)
        shutil.copy2(os.path.join(CMD_SRC, "main"), os.path.join(cmd_dir, "main"))
        shutil.copy2(os.path.join(CMD_SRC, "install_callback"), os.path.join(cmd_dir, "install_callback"))
        for f in ("main", "install_callback"):
            os.chmod(os.path.join(cmd_dir, f), 0o755)
        with open(os.path.join(appdir, "app.py"), "w") as f:
            f.write(MINI_APP)
        pybin = shutil.which("python3")
        if not os.path.exists(os.path.join(rtbin, "python3.12")):
            os.symlink(pybin, os.path.join(rtbin, "python3.12"))
        return os.path.join(cmd_dir, "main"), troot, appdir

    def run_cmd(self, main_path, arg, extra_env=None, timeout=20):
        env = dict(os.environ, TRIM_PKGVAR=self.vardir)
        env.pop("TRIM_APPDEST", None)
        env.update(extra_env or {})
        return subprocess.run(["bash", main_path, arg], capture_output=True, text=True, timeout=timeout, env=env)

    def test_prepare_symlinks_and_preserves_data(self):
        base = os.path.join(self.tmp, "std")
        main_path, troot, appdir = self.make_layout(base)
        # app/state 预置真实文件：必须迁移进 DATA/state 后变软链接，绝不丢文件
        os.makedirs(os.path.join(appdir, "state"))
        with open(os.path.join(appdir, "state", "sentinel.json"), "w") as f:
            f.write("{\"keep\":1}")
        r = self.run_cmd(main_path, "prepare")
        self.assertEqual(r.returncode, 0, r.stderr)
        data = os.path.join(self.vardir, "data")
        self.assertTrue(os.path.islink(os.path.join(appdir, "state")))
        self.assertTrue(os.path.islink(os.path.join(appdir, "config.env")))
        self.assertTrue(os.path.isfile(os.path.join(data, "state", "sentinel.json")))
        self.assertTrue(os.path.isfile(os.path.join(data, "web.conf")))
        self.assertTrue(os.access(os.path.join(appdir, ".venv", "bin", "python"), os.X_OK))
        # 第二次 prepare 幂等，不覆盖已有 web.conf
        w1 = open(os.path.join(data, "web.conf")).read()
        r2 = self.run_cmd(main_path, "prepare")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(w1, open(os.path.join(data, "web.conf")).read())

    def test_foreign_trim_pkgvar_not_used(self):
        base = os.path.join(self.tmp, "std")
        main_path, troot, appdir = self.make_layout(base)
        evil = os.path.join(self.tmp, "evil", "fn-deepseek-harness")
        r = self.run_cmd(main_path, "status", extra_env={"TRIM_PKGVAR": evil})
        self.assertEqual(r.returncode, 3)
        self.assertFalse(os.path.exists(evil), "绝不能把调用方的 TRIM_PKGVAR 当自己的数据目录建目录")

    def test_start_status_custom_port_idempotent_stop_decoys_untouched(self):
        base = os.path.join(self.tmp, "std")
        main_path, troot, appdir = self.make_layout(base)
        self.assertEqual(self.run_cmd(main_path, "prepare").returncode, 0)
        port = free_port()
        data = os.path.join(self.vardir, "data")
        with open(os.path.join(data, "web.conf"), "w") as f:
            json.dump({"port": port, "user": "admin", "pass": "secretpw"}, f)
        # 诱饵进程：参数里含 app.py 但不是我们的 app.py
        decoy = subprocess.Popen(["python3", "-c", "import time; time.sleep(30)", "app.py"], start_new_session=True)
        self.procs.append(decoy)
        r = self.run_cmd(main_path, "start")
        self.assertEqual(r.returncode, 0, (r.stdout, r.stderr, open(os.path.join(self.vardir, "info.log")).read()))
        self.assertEqual(self.run_cmd(main_path, "status").returncode, 0)
        import urllib.request
        body = urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=3).read()
        self.assertEqual(body, b"mini-ok")
        # 重复 start 不应拉起第二个进程
        self.assertEqual(self.run_cmd(main_path, "start").returncode, 0)
        # stop 只停我们的 app.py，不动诱饵
        rs = self.run_cmd(main_path, "stop")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertEqual(self.run_cmd(main_path, "status").returncode, 3)
        self.assertIsNone(decoy.poll(), "参数里含 app.py 的无关进程绝不能被 stop 杀掉")
        # 清理 mini app（若在）
        self.run_cmd(main_path, "stop")

    def test_foreign_port_holder_not_killed(self):
        base = os.path.join(self.tmp, "std")
        main_path, troot, appdir = self.make_layout(base)
        self.assertEqual(self.run_cmd(main_path, "prepare").returncode, 0)
        other_dir = os.path.join(self.tmp, "other")
        os.makedirs(other_dir)
        with open(os.path.join(other_dir, "app.py"), "w") as f:
            f.write(MINI_APP)
        port = free_port()
        data = os.path.join(self.vardir, "data")
        with open(os.path.join(data, "web.conf"), "w") as f:
            json.dump({"port": port, "user": "admin", "pass": "secretpw"}, f)
        # 写一个独立 web.conf 给外国占用者
        other_web = os.path.join(self.tmp, "otherweb.json")
        json.dump({"port": port}, open(other_web, "w"))
        env = dict(os.environ, NAS2115_DATA=self.tmp)
        shutil.copy2(other_web, os.path.join(self.tmp, "web.conf"))
        foreign = subprocess.Popen(["python3", os.path.join(other_dir, "app.py")], env=env, start_new_session=True)
        self.procs.append(foreign)
        time.sleep(0.6)
        r = self.run_cmd(main_path, "start")
        self.assertNotEqual(r.returncode, 0, "端口被别人占用时不能报启动成功")
        self.assertIsNone(foreign.poll(), "绝不能杀掉占用端口的外国进程")
        # 外国进程 app.py 不在 nas2-115 路径下，status 也不能因为它在监听就报 0
        self.assertEqual(self.run_cmd(main_path, "status").returncode, 3)

    def test_install_callback_never_starts_and_uses_payload_root(self):
        # 模拟应用中心临时解包目录 /vol1/appcenter-downloads/.manual-install-xxx/payload（没有 target/）
        base = os.path.join(self.tmp, "appcenter-downloads", ".manual-install-123", "payload")
        main_path, troot, appdir = self.make_layout(base, layout="flat")
        r = subprocess.run(["bash", os.path.join(os.path.dirname(main_path), "install_callback")],
                           capture_output=True, text=True, timeout=20,
                           env=dict(os.environ, TRIM_PKGVAR=self.vardir))
        self.assertEqual(r.returncode, 0, r.stderr)
        # 启动器必须生成在 payload/app/.venv 下，而不是凭空 mkdir 出的 payload/target/app/.venv
        self.assertTrue(os.path.isfile(os.path.join(appdir, ".venv", "bin", "python")))
        self.assertFalse(os.path.exists(os.path.join(base, "target")), "不得在临时 payload 里凭空创建 target/ 目录并尝试启动")
        # 回调不能拉起任何 app.py 进程
        self.assertEqual(self.run_cmd(main_path, "status").returncode, 3)

if __name__ == "__main__":
    unittest.main()