# -*- coding: utf-8 -*-
"""电脑 SMB 共享连接测试：参数校验、挂载点、凭据文件权限、自动重连与 API 不泄露密码。"""
import base64
import http.client
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)
sys.path.insert(0, HERE)

import app as webapp  # noqa: E402


class SmbUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-smb-")
        os.makedirs(os.path.join(self.tmp, "state"))
        self._saved = {k: getattr(webapp, k) for k in ("ROOT", "CONF", "SMB_MOUNT_ROOT")}
        webapp.ROOT = self.tmp
        webapp.CONF = os.path.join(self.tmp, "config.env")
        webapp.SMB_MOUNT_ROOT = os.path.join(self.tmp, "pc")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(webapp, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_valid_and_addr(self):
        h, s, u, p, d, e = webapp._smb_parse({"host": "192.168.31.100", "share": "backup",
                                              "user": "u", "pass": "p", "domain": "WORKGROUP"})
        self.assertEqual((h, s, u, p, d, e), ("192.168.31.100", "backup", "u", "p", "WORKGROUP", ""))
        h, s, u, p, d, e = webapp._smb_parse({"addr": "smb://192.168.31.100/backup"})
        self.assertEqual((h, s, e), ("192.168.31.100", "backup", ""))
        h, s, u, p, d, e = webapp._smb_parse({"addr": "//192.168.31.100/share"})
        self.assertEqual((h, s, e), ("192.168.31.100", "share", ""))

    def test_parse_rejects_bad(self):
        for bad in ({"host": "", "share": "x"}, {"host": "a/b", "share": "x"},
                    {"host": "ok", "share": ""}, {"host": "ok", "share": "../x"},
                    {"host": "ok", "share": "a\\b"}, {"host": "ok", "share": "x", "user": "a\nb"}):
            self.assertTrue(webapp._smb_parse(bad)[5], bad)

    def test_mountpoint_safe_and_stable(self):
        mp1 = webapp._smb_mountpoint("192.168.31.100", "my share")
        mp2 = webapp._smb_mountpoint("192.168.31.100", "my share")
        self.assertEqual(mp1, mp2)
        self.assertTrue(mp1.startswith(webapp.SMB_MOUNT_ROOT + "/"))
        self.assertNotIn(" ", os.path.basename(mp1))
        self.assertNotIn("..", mp1)

    def test_mount_writes_cred_600_and_state_without_plaintext_in_public(self):
        seen = {}

        def fake_run(cmd, capture_output=True, text=True, timeout=30):
            seen["cmd"] = cmd
            seen["ran"] = True
            joined = " ".join(str(x) for x in cmd)
            for part in joined.replace(",", " ").split():
                if part.startswith("credentials="):
                    cred = part.split("=", 1)[1]
                    seen["cred"] = cred
                    seen["mode"] = stat.S_IMODE(os.stat(cred).st_mode)
                    with open(cred, encoding="utf-8") as f:
                        seen["content"] = f.read()
            class R:
                returncode = 0
                stdout = ""
                stderr = ""
            return R()

        orig = (webapp._is_root, webapp._smb_mount_bin, webapp.subprocess.run, webapp._smb_mounted)
        webapp._is_root = lambda: True
        webapp._smb_mount_bin = lambda: "/usr/sbin/mount.cifs"
        webapp.subprocess.run = fake_run
        webapp._smb_mounted = lambda mp: bool(seen.get("ran"))
        try:
            mp, err = webapp._smb_mount("192.168.31.100", "backup", "kelvin", "secret", "WORKGROUP")
        finally:
            webapp._is_root, webapp._smb_mount_bin, webapp.subprocess.run, webapp._smb_mounted = orig
        self.assertEqual(err, "")
        self.assertTrue(os.path.isdir(mp))
        self.assertEqual(seen["mode"], 0o600)
        self.assertIn("username=kelvin", seen["content"])
        self.assertIn("password=secret", seen["content"])
        self.assertIn("domain=WORKGROUP", seen["content"])
        cmd = seen["cmd"]
        self.assertIn("//192.168.31.100/backup", cmd)
        self.assertIn("vers=3.0", " ".join(cmd))
        self.assertIn("credentials=", " ".join(cmd))
        self.assertFalse(os.path.exists(seen["cred"]), "凭据临时文件应已删除")
        cfg = os.path.join(self.tmp, "state", "smb.json")
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)
        pub = webapp._smb_public()
        self.assertTrue(pub["configured"])
        self.assertNotIn("pass", pub)
        self.assertNotIn("secret", json.dumps(pub))

    def test_mount_failure_returns_stderr_tail(self):
        class R:
            returncode = 32
            stdout = ""
            stderr = "mount error(13): Permission denied"

        orig = (webapp._is_root, webapp._smb_mount_bin, webapp.subprocess.run, webapp._smb_mounted)
        webapp._is_root = lambda: True
        webapp._smb_mount_bin = lambda: "/usr/sbin/mount.cifs"
        webapp.subprocess.run = lambda *a, **k: R()
        webapp._smb_mounted = lambda mp: False
        try:
            mp, err = webapp._smb_mount("192.168.31.100", "backup")
        finally:
            webapp._is_root, webapp._smb_mount_bin, webapp.subprocess.run, webapp._smb_mounted = orig
        self.assertEqual(mp, "")
        self.assertIn("Permission denied", err)
        self.assertIn("连接电脑共享失败", err)

    def test_ensure_for_dir_remounts_saved_share(self):
        mp = webapp._smb_mountpoint("192.168.31.100", "backup")
        with open(os.path.join(self.tmp, "state", "smb.json"), "w", encoding="utf-8") as f:
            json.dump({"host": "192.168.31.100", "share": "backup", "user": "u", "pass": "p",
                       "domain": "", "mountpoint": mp}, f)
        calls = []
        orig = (webapp._smb_mounted, webapp._smb_mount)
        webapp._smb_mounted = lambda x: False
        webapp._smb_mount = lambda *a, **k: (calls.append(a) or (mp, ""))
        try:
            ok, err = webapp._smb_ensure_for_dir(os.path.join(mp, "photos"))
        finally:
            webapp._smb_mounted, webapp._smb_mount = orig
        self.assertTrue(ok, err)
        self.assertEqual(calls[0][:2], ("192.168.31.100", "backup"))

    def test_ensure_for_dir_requires_config(self):
        ok, err = webapp._smb_ensure_for_dir(os.path.join(webapp.SMB_MOUNT_ROOT, "x"))
        self.assertFalse(ok)
        self.assertIn("尚未连接电脑共享", err)


class SmbApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = webapp.ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
        cls.port = cls.srv.server_address[1]
        cls.th = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-smbapi-")
        os.makedirs(os.path.join(self.tmp, "logs"))
        os.makedirs(os.path.join(self.tmp, "state"))
        self._saved = {k: getattr(webapp, k) for k in
                       ("ROOT", "CONF", "WEBC", "LOGS", "PROG115", "COOKIES", "BLOCKF", "CRON", "UI",
                        "SMB_MOUNT_ROOT")}
        webapp.ROOT = self.tmp
        webapp.CONF = os.path.join(self.tmp, "config.env")
        webapp.WEBC = os.path.join(self.tmp, "web.conf")
        webapp.LOGS = os.path.join(self.tmp, "logs")
        webapp.PROG115 = os.path.join(self.tmp, "state", "progress115.json")
        webapp.COOKIES = os.path.join(self.tmp, "state", "115_cookies.json")
        webapp.BLOCKF = os.path.join(self.tmp, "state", "blocked_until")
        webapp.CRON = os.path.join(self.tmp, "cron.d")
        webapp.SMB_MOUNT_ROOT = os.path.join(self.tmp, "pc")
        with open(webapp.WEBC, "w", encoding="utf-8") as f:
            json.dump({"port": 0, "user": "admin", "pass": "s3cret"}, f)
        os.chmod(webapp.WEBC, 0o600)

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(webapp, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read().decode("utf-8", "replace")
        c.close()
        try:
            return r.status, json.loads(raw)
        except Exception:
            return r.status, raw

    def auth(self):
        return {"Authorization": "Basic " + base64.b64encode(b"admin:s3cret").decode()}

    def test_connect_state_hides_password_and_disconnect(self):
        mp = os.path.join(webapp.SMB_MOUNT_ROOT, "pc_backup_x")
        os.makedirs(mp, exist_ok=True)
        orig = (webapp._smb_mount, webapp._smb_mounted, webapp._smb_umount)
        def fake_mount(host, share, user="", passwd="", domain=""):
            with open(os.path.join(self.tmp, "state", "smb.json"), "w", encoding="utf-8") as f:
                json.dump({"host": host, "share": share, "user": user, "pass": passwd,
                           "domain": domain, "mountpoint": mp}, f)
            return mp, ""
        webapp._smb_mount = fake_mount
        webapp._smb_mounted = lambda x: True
        webapp._smb_umount = lambda x: (True, "已断开电脑共享")
        try:
            st, j = self.req("POST", "/api/smb/connect",
                             {"host": "192.168.31.100", "share": "backup", "user": "u", "pass": "TOPSECRET"},
                             headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(j["mountpoint"], mp)
            self.assertNotIn("TOPSECRET", json.dumps(j))
            st, state = self.req("GET", "/api/state", headers=self.auth())
            self.assertEqual(st, 200)
            self.assertNotIn("TOPSECRET", json.dumps(state))
            self.assertTrue(state["smb"]["configured"])
            self.assertNotIn("pass", state["smb"])
            st, j2 = self.req("POST", "/api/smb/disconnect", {}, headers=self.auth())
            self.assertEqual(st, 200)
            self.assertTrue(j2["ok"], j2)
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "smb.json")))
        finally:
            webapp._smb_mount, webapp._smb_mounted, webapp._smb_umount = orig

    def test_connect_rejects_bad_host(self):
        st, j = self.req("POST", "/api/smb/connect", {"host": "bad/host", "share": "x"}, headers=self.auth())
        self.assertEqual(st, 400)
        self.assertFalse(j["ok"])


if __name__ == "__main__":
    unittest.main()
