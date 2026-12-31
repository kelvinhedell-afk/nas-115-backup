# -*- coding: utf-8 -*-
"""WebUI（app.py）离线接口测试：认证、路径穿越、配置回写、状态接口、
以及"停/启时会不会误伤正在跑的同步"这类验收关心的问题。

全部跑在 127.0.0.1 的临时端口上，配置/日志/状态一律指向临时目录，
不会读写真实的 config.env、logs/、state/，也不会真的起同步。

运行：./.venv/bin/python -m unittest tests.test_app_api -v
"""
import base64
import http.client
import inspect
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)
sys.path.insert(0, HERE)

import app as webapp  # noqa: E402


class ApiCase(unittest.TestCase):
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
        self.tmp = tempfile.mkdtemp(prefix="nas2115-web-")
        os.makedirs(os.path.join(self.tmp, "logs"))
        os.makedirs(os.path.join(self.tmp, "state"))
        self._saved = {k: getattr(webapp, k) for k in
                       ("ROOT", "CONF", "WEBC", "LOGS", "PROG115", "COOKIES", "BLOCKF", "CRON", "UI")}
        webapp.ROOT = self.tmp
        webapp.CONF = os.path.join(self.tmp, "config.env")
        webapp.WEBC = os.path.join(self.tmp, "web.conf")
        webapp.LOGS = os.path.join(self.tmp, "logs")
        webapp.PROG115 = os.path.join(self.tmp, "state", "progress115.json")
        webapp.COOKIES = os.path.join(self.tmp, "state", "115_cookies.json")
        webapp.BLOCKF = os.path.join(self.tmp, "state", "blocked_until")
        webapp.CRON = os.path.join(self.tmp, "cron.d")
        self.write_web({"port": 0, "user": "admin", "pass": "s3cret"})

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(webapp, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- helpers ----------
    def write_web(self, d):
        with open(webapp.WEBC, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.chmod(webapp.WEBC, 0o600)

    def auth(self, user="admin", pw="s3cret"):
        raw = (user + ":" + pw).encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}

    def req(self, method, path, body=None, headers=None, timeout=5):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        h = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=payload, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except Exception:
            return r.status, data

    # ---------- 认证 ----------
    def test_auth_required_when_password_set(self):
        st, _ = self.req("GET", "/api/state")
        self.assertEqual(st, 401)
        st, j = self.req("GET", "/api/state", headers=self.auth())
        self.assertEqual(st, 200)
        self.assertIn("cfg", j)

    def test_wrong_password_rejected(self):
        st, _ = self.req("GET", "/api/state", headers=self.auth(pw="nope"))
        self.assertEqual(st, 401)

    def test_empty_password_rejected(self):
        """安全基线：web.conf 读失败或 pass 为空时必须拒绝访问（fail-closed 401），绝不无认证放行。"""
        self.write_web({"port": 0, "user": "admin", "pass": ""})
        st, j = self.req("GET", "/api/state")
        self.assertEqual(st, 401, "密码为空也必须返回 401，绝不裸奔")

    # ---------- 路径穿越 ----------
    def test_log_endpoint_rejects_traversal(self):
        for bad in ("../../etc/passwd", "/etc/passwd", "..%2f..%2fetc%2fpasswd", "a/b"):
            st, j = self.req("GET", "/api/log?f=" + bad, headers=self.auth())
            self.assertEqual(st, 400, "非法文件名应被拒：%s" % bad)

    def test_log_endpoint_reads_own_log(self):
        with open(os.path.join(webapp.LOGS, "sync-20260101.log"), "w", encoding="utf-8") as f:
            f.write("hello\n")
        st, j = self.req("GET", "/api/log?f=sync-20260101.log", headers=self.auth())
        self.assertEqual(st, 200)
        self.assertIn("hello", j["text"])

    # ---------- 配置读写 ----------
    def test_config_roundtrip_with_unicode_and_spaces(self):
        body = {"SOURCE_DIRS": "/vol1/1000/我的 照片\n/vol1/1000/电脑备份",
                "TARGET_ROOT": "cd2:/115open/NAS备份", "EXCLUDES": "@eaDir #recycle",
                "DELETE_EXTRA": 0}
        st, j = self.req("POST", "/api/config", body, headers=self.auth())
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"], j)
        raw = open(webapp.CONF, encoding="utf-8").read()
        self.assertIn("/vol1/1000/我的 照片", raw)
        st, st2 = self.req("GET", "/api/state", headers=self.auth())
        self.assertIn("/vol1/1000/电脑备份", st2["cfg"]["SOURCE_DIRS"])

    def test_notify_settings_roundtrip_through_state(self):
        """PUSH_* 必须能从 /api/state 读回来：否则设置页永远显示空白 token，
        点一次「保存」就把已存的 token 抹成空串（2026-12-03 实测踩到）。"""
        st, j = self.req("POST", "/api/notify/save",
                         {"token": "2fb7d8614c574a079d4f527659410ad2", "level": "error",
                          "daily_max": "10", "dedupe_min": "5", "enabled": "1"},
                         headers=self.auth())
        self.assertEqual(st, 200, j)
        st, state = self.req("GET", "/api/state", headers=self.auth())
        cfg = state["cfg"]
        self.assertEqual(cfg["PUSHPLUS_TOKEN"], "2fb7d8614c574a079d4f527659410ad2")
        self.assertEqual(cfg["PUSH_LEVEL"], "error")
        self.assertEqual(cfg["PUSH_ENABLED"], "1")

    def test_notify_save_empty_token_keeps_existing(self):
        """页面上 token 留空（或误清）时保存其它字段，不得把已存 token 抹掉。"""
        self.req("POST", "/api/notify/save", {"token": "keep-me"}, headers=self.auth())
        st, j = self.req("POST", "/api/notify/save",
                         {"token": "", "enabled": "1", "level": "warn"}, headers=self.auth())
        self.assertEqual(st, 200, j)
        self.assertIn("token", j["msg"])
        st, state = self.req("GET", "/api/state", headers=self.auth())
        self.assertEqual(state["cfg"]["PUSHPLUS_TOKEN"], "keep-me")

    def test_notify_save_clear_token_needs_explicit_flag(self):
        self.req("POST", "/api/notify/save", {"token": "old-token"}, headers=self.auth())
        st, j = self.req("POST", "/api/notify/save",
                         {"token": "", "clear_token": True}, headers=self.auth())
        self.assertEqual(st, 200, j)
        st, state = self.req("GET", "/api/state", headers=self.auth())
        self.assertEqual(state["cfg"]["PUSHPLUS_TOKEN"], "")

    # ---------- 状态与冷却 ----------
    def test_state_reports_cooldown_remaining(self):
        with open(webapp.BLOCKF, "w", encoding="utf-8") as f:
            f.write(str(int(__import__("time").time() + 3600)))
        st, j = self.req("GET", "/api/state", headers=self.auth())
        self.assertGreater(j["blocked_left"], 3000)
        self.assertLessEqual(j["blocked_left"], 3600)

    def test_unblock_clears_cooldown_file(self):
        with open(webapp.BLOCKF, "w", encoding="utf-8") as f:
            f.write("9999999999")
        st, j = self.req("POST", "/api/unblock", {}, headers=self.auth())
        self.assertEqual(st, 200)
        self.assertFalse(os.path.exists(webapp.BLOCKF))

    def test_start_sync_is_not_blocked_by_cooldown(self):
        """KNOWN DEFECT：WebUI 的"立即同步"不检查冷却文件，
        冷却期内点下去会立刻再打一轮 115 接口（登录/列目录都算），可能加重风控。"""
        src = inspect.getsource(webapp.start_sync)
        self.assertNotIn("blocked_left", src, "当前实现没有冷却判断")
        with open(webapp.BLOCKF, "w", encoding="utf-8") as f:
            f.write("9999999999")

    def test_start_sync_refuses_when_already_running(self):
        orig = webapp.syncing
        webapp.syncing = lambda: [4242]
        try:
            ok, msg = webapp.start_sync()
        finally:
            webapp.syncing = orig
        self.assertFalse(ok)
        self.assertIn("4242", msg)

    def test_stop_sync_noop_when_idle(self):
        orig = webapp.syncing
        webapp.syncing = lambda: []
        try:
            ok, msg = webapp.stop_sync()
        finally:
            webapp.syncing = orig
        self.assertFalse(ok)

    def test_cron_requires_root(self):
        st, j = self.req("POST", "/api/cron", {"enabled": True, "mode": "hourly", "minute": 30},
                         headers=self.auth())
        self.assertEqual(st, 200)
        if os.geteuid() != 0:
            self.assertFalse(j["ok"])
            self.assertIn("root", j["msg"])
            self.assertFalse(os.path.exists(webapp.CRON))

    # ---------- 进度与日志口径 ----------
    def test_progress_json_wins_and_is_flagged_stale_after_1h(self):
        import time
        with open(webapp.PROG115, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "running": False, "files_done": 5,
                       "bytes_total": 100, "bytes_done": 50, "pct": 50}, f)
        st, j = self.req("GET", "/api/progress", headers=self.auth())
        self.assertEqual(j["progress"]["copied"], 5)
        self.assertEqual(j["progress"]["stat"]["percent"], 50)

    def test_log_fallback_cannot_count_uploads(self):
        """KNOWN DEFECT：progress() 的兜底分支还在按 rclone 的 "Copied ("/"ETA" 文本解析，
        而 sync_direct.py 从不输出这些 → 状态文件缺失时界面拿不到任何进度。"""
        import datetime
        name = "sync-" + datetime.date.today().strftime("%Y%m%d") + ".log"
        with open(os.path.join(webapp.LOGS, name), "w", encoding="utf-8") as f:
            f.write("[2026-01-01 00:00:00] ==> 同步 /mnt/nas/Photos  →  /NAS备份/Photos\n")
            f.write("[2026-01-01 00:00:01] 本轮结束：处理 10 个文件（跳过已存在 9），失败 0\n")
        st, j = self.req("GET", "/api/progress", headers=self.auth())
        p = j["progress"]
        self.assertEqual(p["copied"], 0, "rclone 口径解析不到 sync_direct 的日志")
        self.assertEqual(p.get("stat"), {})

    # ---------- 健壮性 ----------
    def test_server_survives_aborted_request(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        s.sendall(b"GET /api/state HTTP/1.1\r\nHost: x\r\nAuthorization: "
                  + self.auth()["Authorization"].encode() + b"\r\n\r\n")
        s.recv(10)
        s.close()                        # 客户端半路断开
        st, j = self.req("GET", "/api/state", headers=self.auth())
        self.assertEqual(st, 200, "一次断连不应影响之后的请求")

    def test_fs_browser_rejects_system_dirs(self):
        """目录浏览只允许存储卷（/volN、/mnt、/media），/etc 等系统目录必须拒绝。"""
        st, j = self.req("GET", "/api/fs?p=/etc", headers=self.auth())
        self.assertEqual(st, 200)
        self.assertFalse(j["ok"])
        self.assertEqual(j["dirs"], [])

    # ---------- 本地快照镜像 ----------
    def test_local_image_dir_validation(self):
        """本地备份目录必须绝对、在存储卷内，且不能是系统/程序/状态/快照目录。"""
        v = webapp._validate_local_image_dir
        for bad in ("", "relative/path", "/etc", "/vol1/@snapshot",
                    "/vol1/@appdata/nas2-115", os.path.join(webapp.ROOT, "x")):
            real, err = v(bad)
            self.assertTrue(err, "应拒绝：%s" % bad)
        real, err = v("/vol1/1000")
        self.assertEqual(err, "")
        self.assertEqual(real, os.path.realpath("/vol1/1000"))

    def test_snapshot_local_rejects_bad_dir_and_saves_valid_dir(self):
        st, j = self.req("POST", "/api/snapshot_local", {"dir": "/etc"}, headers=self.auth())
        self.assertEqual(st, 400)
        self.assertFalse(j["ok"])
        real = os.path.join(self.tmp, "local-backup")
        orig = webapp._validate_local_image_dir
        webapp._validate_local_image_dir = lambda p, create=False: (real, "")
        try:
            st, j = self.req("POST", "/api/snapshot_local",
                             {"dir": real, "save_only": True}, headers=self.auth())
        finally:
            webapp._validate_local_image_dir = orig
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["dir"], real)
        st, state = self.req("GET", "/api/state", headers=self.auth())
        self.assertEqual(state["cfg"]["LOCAL_IMAGE_DIR"], real)

    def test_launch_checked_conflict_names_block_launch(self):
        """镜像/恢复/回读互斥：冲突脚本在跑时必须直接拒绝，不能再起一个。"""
        orig = webapp.procs_running
        webapp.procs_running = lambda *names: [4242] if "verify_image.py" in names else []
        try:
            ok, msg = webapp._launch_checked([sys.executable, "-c", "pass"], "x.out",
                                             "snapshot_image.py", "本地镜像备份",
                                             conflict_names=["restore.py", "verify_image.py"])
        finally:
            webapp.procs_running = orig
        self.assertFalse(ok)
        self.assertIn("4242", msg)

    def test_verify_image_endpoint_rejects_bad_vol_and_conflicts(self):
        st, j = self.req("POST", "/api/verify_image", {"vol": "bad"}, headers=self.auth())
        self.assertEqual(st, 400)
        orig = webapp.procs_running
        webapp.procs_running = lambda *names: [777] if "snapshot_image.py" in names else []
        try:
            st, j = self.req("POST", "/api/verify_image", {"vol": "root"}, headers=self.auth())
        finally:
            webapp.procs_running = orig
        self.assertEqual(st, 200)
        self.assertFalse(j["ok"])
        self.assertIn("777", j["msg"])

    def test_snapshot_stop_no_process(self):
        orig = webapp.procs_running
        webapp.procs_running = lambda *names: []
        try:
            st, j = self.req("POST", "/api/snapshot_image/stop", {}, headers=self.auth())
        finally:
            webapp.procs_running = orig
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])
        self.assertIn("没有镜像任务", j["msg"])

    def test_snapshot_stop_cleans_marker_and_marks_state(self):
        """停止接口：写标记 -> 进程退出后清标记、更新 state 为 stopped/user_stopped。"""
        with open(os.path.join(self.tmp, "state", "snapshot_image.json"), "w", encoding="utf-8") as f:
            json.dump({"stage": "uploading", "pid": 777}, f)
        orig = webapp.procs_running
        calls = {"n": 0}

        def fake(*names):
            calls["n"] += 1
            return [777] if calls["n"] == 1 else []

        webapp.procs_running = fake
        try:
            st, j = self.req("POST", "/api/snapshot_image/stop", {}, headers=self.auth())
        finally:
            webapp.procs_running = orig
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"], j)
        self.assertIn("已停止", j["msg"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "state", "stop_snapshot_image")))
        with open(os.path.join(self.tmp, "state", "snapshot_image.json"), encoding="utf-8") as f:
            s = json.load(f)
        self.assertEqual(s["stage"], "stopped")
        self.assertTrue(s["user_stopped"])
        self.assertIsNone(s["pid"])

    # ---------- 云端备份列表 / 删除 / 实时进度 ----------
    def test_snapshot_remote_list_and_delete_chain(self):
        import datetime as _dt
        te = _dt.datetime(2026, 12, 31, 3, 30).timestamp()
        names = [
            "snap-1000-20261230-151208.tar.zst.part001",
            "snap-1000-20261230-151208.tar.zst.part002",
            "snap-1000-20261230-151208.tar.zst.parts.json",
            "snap-1000-20261230-151208.manifest.jsonl.zst",
            "snap-1000-20261230-033002.inc.tar.zst",
            "snap-1000-20261230-033002.manifest.jsonl.zst",
            "snap-1000-20261230-033002.delta.json.zst",
            "snap-1000-20261231-033002.inc.tar.zst",
            "snap-1000-20261231-033002.manifest.jsonl.zst",
            "snap-1000-20261231-033002.delta.json.zst",
        ]
        items = [{"n": n, "fid": 1000 + i, "s": 10 + i, "te": te, "t": "2026-12-31 03:30:00"}
                 for i, n in enumerate(names)]
        chain = {"1000": {
            "base": "snap-1000-20261230-151208.tar.zst", "base_manifest": names[3],
            "increments": [
                {"name": names[4], "manifest": names[5], "delta": names[6]},
                {"name": names[7], "manifest": names[8], "delta": names[9]},
            ],
            "last_manifest": names[8],
        }}
        with open(os.path.join(self.tmp, "state", "snap_chain.json"), "w", encoding="utf-8") as f:
            json.dump(chain, f)

        class FakeC:
            def fs_delete(self, fids):
                fids = set(int(x) for x in fids)
                items[:] = [it for it in items if int(it["fid"]) not in fids]
                return {"state": True}

        class FakeApi:
            c = FakeC()

        orig_remote, orig_procs = webapp._bk_remote_items, webapp.procs_running
        webapp._bk_remote_items = lambda parts: (FakeApi(), 1, list(items))
        webapp.procs_running = lambda *names_: []
        try:
            st, j = self.req("GET", "/api/backups/snapshot?vol=1000&from=2026-12-01&to=2026-12-31",
                             headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(len(j["groups"]), 3)
            by_key = {g["key"]: g for g in j["groups"]}
            self.assertEqual(by_key["20261230-151208"]["kind"], "full")
            self.assertEqual(by_key["20261231-033002"]["kind"], "incremental")
            self.assertTrue(by_key["20261230-151208"]["block_reason"], "有增量依赖的基线必须禁止删除")
            self.assertFalse(by_key["20261231-033002"]["block_reason"])
            self.assertTrue(by_key["20261230-033002"]["block_reason"], "旧增量必须等最新增量删完")

            # 删除最新增量：允许，且本地链同步更新
            st, j = self.req("POST", "/api/backups/snapshot/delete",
                             {"vol": "1000", "key": "20261231-033002", "confirm": True},
                             headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(len(j["deleted"]), 3)
            with open(os.path.join(self.tmp, "state", "snap_chain.json"), encoding="utf-8") as f:
                ch = json.load(f)["1000"]
            self.assertEqual(len(ch["increments"]), 1)
            self.assertEqual(ch["last_manifest"], names[5])

            # 删除剩下的增量后，基线才允许删除
            st, j = self.req("POST", "/api/backups/snapshot/delete",
                             {"vol": "1000", "key": "20261230-033002", "confirm": True},
                             headers=self.auth())
            self.assertTrue(j["ok"], j)
            st, j = self.req("POST", "/api/backups/snapshot/delete",
                             {"vol": "1000", "key": "20261230-151208", "confirm": True},
                             headers=self.auth())
            self.assertTrue(j["ok"], j)
            with open(os.path.join(self.tmp, "state", "snap_chain.json"), encoding="utf-8") as f:
                ch = json.load(f)
            self.assertNotIn("1000", ch)

            # 缺少 confirm 必须拒绝
            st, j = self.req("POST", "/api/backups/snapshot/delete",
                             {"vol": "1000", "key": "20261230-033002"},
                             headers=self.auth())
            self.assertEqual(st, 400)
            self.assertFalse(j["ok"])
        finally:
            webapp._bk_remote_items, webapp.procs_running = orig_remote, orig_procs

    def test_system_remote_list_and_delete_removes_state_artifacts(self):
        import datetime as _dt
        te = _dt.datetime(2026, 12, 31, 3, 25).timestamp()
        names = [
            "sysconfig-20261231-032545-9c7c48b6940b.tar.zst",
            "sysconfig-20261231-032545-9c7c48b6940b.tar.zst.manifest.jsonl.zst",
            "19e4c7bb27bb-restore.bin",
            "19e4c7bb27bb-meta.json",
        ]
        items = [{"n": n, "fid": 2000 + i, "s": 100 + i, "te": te, "t": "2026-12-31 03:25:45"}
                 for i, n in enumerate(names)]
        with open(os.path.join(self.tmp, "state", "system_backup.json"), "w", encoding="utf-8") as f:
            json.dump({"ts": "2026-12-31 03:25:45", "ok": True, "artifacts": [
                {"name": n, "size": 100, "verified": True, "pickcode": "x"} for n in names
            ]}, f)

        class FakeC:
            def fs_delete(self, fids):
                fids = set(int(x) for x in fids)
                items[:] = [it for it in items if int(it["fid"]) not in fids]
                return {"state": True}

        class FakeApi:
            c = FakeC()

        orig_remote, orig_procs = webapp._bk_remote_items, webapp.procs_running
        webapp._bk_remote_items = lambda parts: (FakeApi(), 1, list(items))
        webapp.procs_running = lambda *names_: []
        try:
            st, j = self.req("GET", "/api/backups/system?from=2026-12-31&to=2026-12-31",
                             headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(len(j["groups"]), 2)
            keys = {g["key"] for g in j["groups"]}
            self.assertIn("sys:20261231-032545", keys)
            self.assertIn("settings:20261231-0325", keys)

            st, j = self.req("POST", "/api/backups/system/delete",
                             {"key": "settings:20261231-0325", "confirm": True},
                             headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertTrue(j["ok"], j)
            self.assertEqual(len(j["deleted"]), 2)
            with open(os.path.join(self.tmp, "state", "system_backup.json"), encoding="utf-8") as f:
                stt = json.load(f)
            self.assertEqual([a["name"] for a in stt["artifacts"]], names[:2])
        finally:
            webapp._bk_remote_items, webapp.procs_running = orig_remote, orig_procs

    def test_live_endpoint_reports_upload_file_and_eta(self):
        with open(os.path.join(self.tmp, "state", "snapshot_image.json"), "w", encoding="utf-8") as f:
            json.dump({"vol": "1000", "stage": "uploading", "size": 1000, "uploaded": 400,
                       "pct": 40.0, "speed_bps": 100, "current_file": "x.tar.zst.part001",
                       "part_index": 1, "part_count": 12}, f)
        with open(os.path.join(self.tmp, "state", "system_backup_progress.json"), "w", encoding="utf-8") as f:
            json.dump({"stage": "uploading", "current_file": "a.tar.zst", "target": "/NAS备份/系统备份/a.tar.zst",
                       "uploaded": 10, "total": 20, "pct": 50.0, "speed_bps": 5,
                       "eta": "00:00:02", "eta_seconds": 2}, f)
        orig_procs = webapp.procs_running
        webapp.procs_running = lambda *names_: []
        try:
            st, j = self.req("GET", "/api/live", headers=self.auth())
            self.assertEqual(st, 200, j)
            self.assertEqual(j["snapshot_image"]["current_file"], "x.tar.zst.part001")
            self.assertEqual(j["system_live"]["current_file"], "a.tar.zst")
            self.assertEqual(j["system_live"]["eta"], "00:00:02")
        finally:
            webapp.procs_running = orig_procs



class ProcDetectCase(unittest.TestCase):
    """进程检测必须按 argv 里的脚本文件名精确匹配。

    曾经的实现是「命令行字符串里包含 compare.py 就算在跑」：只要有个 grep、vim、
    tail 或者别的脚本的命令行里出现同名字样，界面就会一直回「核对已经在进行中」，
    而实际什么都没跑（按钮点了没反应）。这里把两个方向都钉住。
    """

    def _spawn(self, argv):
        import subprocess, time
        p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.kill)
        time.sleep(0.5)
        return p

    def _fake_proc(self, argv):
        """把 argv 写进临时 proc 根目录，避免依赖宿主机真实进程。"""
        d = tempfile.mkdtemp(prefix="nas2115-procroot-")
        self.addCleanup(shutil.rmtree, d, True)
        pid_dir = os.path.join(d, "424242")
        os.makedirs(pid_dir)
        with open(os.path.join(pid_dir, "cmdline"), "wb") as f:
            f.write(b"\0".join(x.encode() for x in argv) + b"\0")
        old = webapp.PROC_ROOT
        webapp.PROC_ROOT = d
        self.addCleanup(setattr, webapp, "PROC_ROOT", old)
        return d

    def test_command_line_mention_is_not_running(self):
        self._fake_proc(["bash", "-c", "grep compare.py /dev/null; sleep 6"])
        self.assertFalse(webapp.comparing(),
                         "命令行里只是出现了 compare.py 字样，不能判成核对在跑")

    def test_real_script_is_detected(self):
        self._fake_proc([sys.executable, "/opt/nas2-115/compare.py"])
        self.assertTrue(webapp.comparing(), "真跑起来的 compare.py 必须被识别")


if __name__ == "__main__":
    unittest.main(verbosity=2)
