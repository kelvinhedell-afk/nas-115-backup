# -*- coding: utf-8 -*-
"""同步引擎离线回归测试（不出网、不碰真实 state/）。

覆盖：增量（重复跑不重传）、大小相同但内容变化、上传失败/异常恢复、
建目录失败、风控 Blocked 冷却、冷却期内跳过、远程索引落盘时机、排除规则。

运行：.venv/bin/python -m unittest tests.test_sync_engine -v
标注 KNOWN DEFECT 的用例断言的是"当前的错误行为"，用于把缺陷钉住：
一旦行为被修好，该用例会失败，提醒把断言改成正确语义。
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
sys.path.insert(0, PROJECT)
sys.path.insert(0, HERE)

import sync_direct as sd  # noqa: E402
import fake115  # noqa: E402


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-sync-")
        os.makedirs(os.path.join(self.tmp, "state"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(sd, k) for k in
                       ("ROOT", "PROG", "LOGS", "CK", "BLOCK_FILE", "cfg", "Api", "P115Client",
                        "Governor", "CONF")}
        # 上传闸门按真实时钟判断"是否在 01:00-06:00 窗口内"，会让用例在
        # 白天全部走 defer 分支、随运行时刻飘。这里换成恒定放行的替身，
        # 闸门本身的窗口/占空比逻辑由 tests/test_governor.py 用假时钟单独测。
        class _AllowAll(object):
            last_reason = ""
            def __init__(self, *a, **kw):
                self.window = "00:00-24:00"
                self.rate = 0
                self.on = 0
                self.off = 0
                self.daily = 0
            def wait_or_stop(self, log=print):
                return True
            def wait_online(self, limit=900, log=print):
                return True
            def pace(self, size, secs):
                return None
            def add(self, size):
                return None
        sd.Governor = _AllowAll
        sd.ROOT = self.tmp
        sd.PROG = os.path.join(self.tmp, "state", "progress115.json")
        sd.LOGS = os.path.join(self.tmp, "logs")
        sd.CK = os.path.join(self.tmp, "state", "115_cookies.json")
        sd.BLOCK_FILE = os.path.join(self.tmp, "state", "blocked_until")
        with open(sd.CK, "w", encoding="utf-8") as f:
            json.dump({"UID": "1", "CID": "2", "SEID": "s", "KID": "k"}, f)

        self.src = os.path.join(self.tmp, "Photos")
        os.makedirs(self.src)
        self.far = fake115.Fake115()
        self.client = fake115.FakeClient(self.far)
        sd.Api = lambda cookies: fake115.FakeApi(self.far)
        sd.P115Client = lambda cookies=None, **kw: self.client
        self.conf = {"SOURCE_DIRS": self.src, "TARGET_ROOT": "cd2:/115open/NAS备份",
                     "EXCLUDES": "@eaDir *.tmp"}
        sd.cfg = lambda: dict(self.conf)

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(sd, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- helpers ----------
    def write(self, rel, content):
        p = os.path.join(self.src, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p

    def run_main(self):
        self.assertIsNone(sd.main())  # main() 正常返回即"没有异常退出"

    def log_text(self):
        out = []
        for n in sorted(os.listdir(sd.LOGS)):
            with open(os.path.join(sd.LOGS, n), encoding="utf-8") as f:
                out.append(f.read())
        return "\n".join(out)

    def remote(self):
        return self.far.listing(["NAS备份", os.path.basename(self.src)])

    # ---------- 增量正确性 ----------
    def test_first_run_uploads_all_with_correct_placement(self):
        self.write("a.txt", "aaa")
        self.write("b.bin", "b" * 10)
        self.write("sub/c.txt", "cccc")
        self.run_main()
        self.assertEqual(self.far.calls["upload"], 3)
        r = self.remote()
        self.assertEqual(r, {"a.txt": 3, "b.bin": 10, "sub": -1})
        sub = self.far.listing(["NAS备份", os.path.basename(self.src), "sub"])
        self.assertEqual(sub, {"c.txt": 4})
        pids = {name: pid for pid, name, _s, _h in self.far.uploads}
        self.assertTrue(all(pid for pid in pids.values()), "上传 pid 不能是 0（会落到网盘根目录）")

    def test_second_run_is_noop(self):
        self.write("a.txt", "aaa")
        self.write("sub/c.txt", "cccc")
        self.run_main()
        before = self.far.calls["upload"]
        self.run_main()
        self.assertEqual(self.far.calls["upload"], before, "第二轮不应重传未变化的文件")
        prog = json.load(open(sd.PROG, encoding="utf-8"))
        self.assertEqual(prog["skipped"], 2)
        self.assertEqual(prog["errors"], 0)

    def test_new_file_in_existing_dir_is_uploaded(self):
        self.write("a.txt", "aaa")
        self.run_main()
        self.write("new.txt", "n")
        self.run_main()
        self.assertEqual(self.client.far.listing(["NAS备份", os.path.basename(self.src)]).get("new.txt"), 1)

    @unittest.expectedFailure
    def test_edited_file_same_size_should_be_reuploaded(self):
        """KNOWN DEFECT：引擎只比大小，同尺寸改内容永远不会重传。"""
        p = self.write("a.txt", "AAAA")
        self.run_main()
        with open(p, "w", encoding="utf-8") as f:
            f.write("BBBB")           # 同尺寸、不同内容
        self.run_main()
        ups = [u for u in self.far.uploads if u[1] == "a.txt"]
        self.assertEqual(len(ups), 2, "内容变了（同尺寸）也应重传")

    def test_modified_file_with_new_size_is_uploaded(self):
        p = self.write("a.txt", "AAAA")
        self.run_main()
        with open(p, "w", encoding="utf-8") as f:
            f.write("AAAAZZ")
        self.run_main()
        self.assertEqual(self.far.listing(["NAS备份", os.path.basename(self.src)]).get("a.txt"), 6)

    def test_local_delete_does_not_delete_remote(self):
        """KNOWN DEFECT：DELETE_EXTRA 在 sync_direct.py 里根本没有实现。"""
        self.write("a.txt", "aaa")
        self.run_main()
        os.remove(os.path.join(self.src, "a.txt"))
        self.config_delete_extra = True   # 配置项即便为 1 也不生效
        self.run_main()
        self.assertEqual(self.remote().get("a.txt"), 3, "当前实现不会删远端（配置项悬空）")

    def test_excludes_skip_dirs_and_files(self):
        self.write("@eaDir/x.txt", "xxx")
        self.write("keep.txt", "k")
        self.write("junk.tmp", "tmp")
        self.write("sub/@eaDir.yaml", "y")
        self.run_main()
        names = set(self.remote())
        self.assertNotIn("@eaDir", names)
        self.assertNotIn("junk.tmp", names)
        self.assertIn("keep.txt", names)

    # ---------- 失败与恢复 ----------
    def test_upload_state_false_is_counted_and_retried_next_run(self):
        self.write("a.txt", "aaa")
        self.far.upload_fail.add("a.txt")
        self.run_main()
        prog = json.load(open(sd.PROG, encoding="utf-8"))
        self.assertEqual(prog["errors"], 1)
        self.assertTrue(prog["error_list"], "失败要留下可读的原因")
        self.assertNotIn("a.txt", self.remote())
        # 下一轮故障消失 → 必须补上
        self.far.upload_fail.clear()
        self.run_main()
        self.assertEqual(self.remote().get("a.txt"), 3)

    def test_upload_exception_does_not_abort_run(self):
        self.write("bad.txt", "x")
        self.write("good.txt", "y")
        self.far.upload_raise.add("bad.txt")
        self.run_main()
        self.assertEqual(self.remote().get("good.txt"), 1, "单个文件异常不应中断整轮")
        self.assertEqual(json.load(open(sd.PROG, encoding="utf-8"))["errors"], 1)

    def test_mkdir_failure_is_visible_and_files_are_retried(self):
        self.write("sub/a.txt", "aaa")
        self.far.mkdir_fail.add("sub")
        self.run_main()
        txt = self.log_text()
        self.assertIn("目录失败", txt)
        prog = json.load(open(sd.PROG, encoding="utf-8"))
        self.assertGreaterEqual(prog["errors"], 1)
        self.far.mkdir_fail.clear()
        self.run_main()
        sub = self.far.listing(["NAS备份", os.path.basename(self.src), "sub"])
        self.assertEqual(sub, {"a.txt": 3}, "恢复后应补传")

    def test_mkdir_without_cid_falls_back_to_pid_zero(self):
        """KNOWN DEFECT：/files/add 不返回 cid 时 mkdir 返回 0，
        之后该目录下所有文件都上传到 pid=0（网盘根），远端目录变成空。"""
        self.write("sub/a.txt", "aaa")
        self.far.mkdir_no_cid.add("sub")
        self.run_main()
        pids = [pid for pid, name, _s, _h in self.far.uploads if name == "a.txt"]
        self.assertEqual(pids, [0], "当前实现会把文件传到根目录（应为：建目录失败即跳过该目录）")

    # ---------- 风控冷却 ----------
    def test_blocked_mid_run_arms_cooldown_and_exits_zero(self):
        """405 在文件上传处发生：main() 吞掉异常正常返回 → 进程退出码 0。"""
        self.write("a.txt", "aaa")

        def boom(kind, obj):
            if kind == "upload":
                raise sd.Blocked("fake 405 Not Allowed")

        self.far.hook = boom
        self.run_main()                       # 注意：这里断言"没有异常退出"
        self.assertTrue(os.path.exists(sd.BLOCK_FILE), "遇到 405 必须落冷却文件")
        self.assertGreater(sd.blocked_left(), 0)
        self.assertEqual(self.far.calls["upload"], 1)
        self.assertIn("风控", self.log_text())

    def test_blocked_at_root_escapes_main(self):
        """同一个 405，若发生在解析源根目录时，会一路抛到模块顶层（退出码 2）。
        也就是说：风控中止有 0 和 2 两种退出码，结论不一致。"""
        self.write("a.txt", "aaa")

        def boom(kind, obj):
            if kind == "items":
                raise sd.Blocked("fake 405 Not Allowed")

        self.far.hook = boom
        with self.assertRaises(sd.Blocked):
            sd.main()

    def test_cooldown_skips_whole_run(self):
        self.write("a.txt", "aaa")
        sd.set_blocked(30)
        self.run_main()
        self.assertEqual(self.far.calls["upload"], 0)
        self.assertEqual(self.far.calls["items"], 0, "冷却期内不应再打 115 接口")
        self.assertIn("冷却中", self.log_text())

    def test_expired_cooldown_runs_normally(self):
        self.write("a.txt", "aaa")
        with open(sd.BLOCK_FILE, "w", encoding="utf-8") as f:
            f.write(str(int(time.time() - 1)))
        self.run_main()
        self.assertEqual(self.far.calls["upload"], 1)
        self.assertEqual(sd.blocked_left(), 0)

    def test_blocked_leaves_remote_index_stale(self):
        """KNOWN DEFECT：风控中止时直接 return，跳过了 dump_index()。
        随后 compare.py 会在 15 分钟 TTL 内复用上一轮（可能更旧）的快照。"""
        self.write("a.txt", "aaa")
        self.run_main()                      # 先正常跑一轮，落下一份索引
        idx_path = os.path.join(self.tmp, "state", "remote_index.json")
        self.assertTrue(os.path.exists(idx_path))
        old = open(idx_path, encoding="utf-8").read()
        self.write("b.txt", "bb")

        def boom(kind, obj):
            if kind == "upload":
                raise sd.Blocked("fake 405 Not Allowed")

        self.far.hook = boom
        self.run_main()                      # 风控中止
        self.assertEqual(open(idx_path, encoding="utf-8").read(), old,
                         "中止时索引没有刷新（compare 会读到过期快照）")

    # ---------- 兼容/解析 ----------
    def test_target_parts_accepts_cd2_forms(self):
        self.assertEqual(sd.target_parts("cd2:/115open/NAS备份"), ["NAS备份"])
        self.assertEqual(sd.target_parts("cd2:/115open/a/b"), ["a", "b"])
        self.assertEqual(sd.target_parts(""), [])

    def test_real_config_env_parses(self):
        # 仓库里不含真实 config.env（含个人路径），只有 config.example.env；
        # 本地装了 config.env 时优先用真实的，否则用示例文件验解析。
        real = os.path.join(PROJECT, "config.env")
        if not os.path.exists(real):
            real = os.path.join(PROJECT, "config.example.env")
        self.assertTrue(os.path.exists(real), "仓库里至少要有一个配置样例")
        sd.cfg = self._saved["cfg"]
        sd.CONF = real
        c = sd.cfg()
        self.assertTrue(c["SOURCE_DIRS"].strip())
        self.assertTrue(len(c["SOURCE_DIRS"].strip().splitlines()) >= 1)
        self.assertTrue(sd.target_parts(c["TARGET_ROOT"]), "TARGET_ROOT 要能解析出 115 路径")


if __name__ == "__main__":
    unittest.main(verbosity=2)