# -*- coding: utf-8 -*-
"""核对脚本 compare.py 的离线测试：重点验证"核对结果能不能当验收证据"。

发现的核心问题：compare 会在 15 分钟 TTL 内复用 sync 自己写下的远程索引
（state/remote_index.json），也就是"用被验者的自述当证据"。
下方 test_snapshot_makes_absent_file_look_present 把这一点钉死。

运行：.venv/bin/python -m unittest tests.test_compare_logic -v
"""
import json
import hashlib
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

import fake115  # noqa: E402
import compare as cmp  # noqa: E402


class CompareCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nas2115-cmp-")
        os.makedirs(os.path.join(self.tmp, "state"))
        self.src = os.path.join(self.tmp, "Photos")
        os.makedirs(self.src)
        self.far = fake115.Fake115()
        self._saved = {k: getattr(cmp, k) for k in
                       ("ROOT", "OUT", "cfg", "Api", "CK", "blocked_left", "set_blocked")}
        cmp.ROOT = self.tmp
        cmp.OUT = os.path.join(self.tmp, "state", "compare.json")
        cmp.CK = os.path.join(self.tmp, "state", "115_cookies.json")
        with open(cmp.CK, "w", encoding="utf-8") as f:
            json.dump({"UID": "1"}, f)
        cmp.Api = lambda cookies: fake115.FakeApi(self.far)
        cmp.cfg = lambda: {"SOURCE_DIRS": self.src, "TARGET_ROOT": "cd2:/115open/NAS备份",
                           "EXCLUDES": "@eaDir"}
        cmp.blocked_left = lambda: 0
        self.blocked_calls = []
        cmp.set_blocked = lambda m=120: self.blocked_calls.append(m)
        os.environ.pop("CMP_SNAPSHOT_TTL", None)
        self.root_cid = self.far.put_dir(0, "NAS备份")
        self.photo_cid = self.far.put_dir(self.root_cid, "Photos")

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(cmp, k, v)
        os.environ.pop("CMP_SNAPSHOT_TTL", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------- helpers ----------
    def write(self, rel, content):
        p = os.path.join(self.src, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)

    def run_compare(self):
        self.assertIsNone(cmp.main())
        with open(cmp.OUT, encoding="utf-8") as f:
            return json.load(f)

    def snapshot(self, mapping):
        """伪造 sync 写下的远程索引（键："NAS备份/Photos"）。"""
        with open(os.path.join(self.tmp, "state", "remote_index.json"), "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "index": {"NAS备份/Photos": mapping}}, f)

    # ---------- 核对可信度 ----------
    def test_snapshot_makes_absent_file_look_present(self):
        """已修复：compare 不再采信 sync 自述的 snapshot，直接查真实 115 目录。"""
        self.write("a.txt", "aaaa")
        self.write("b.txt", "bbb")
        self.far.put_file(self.photo_cid, "a.txt", 4)          # 远端真实只有 a.txt
        self.snapshot({"a.txt": 4, "b.txt": 3})                # sync 的自述里有 b.txt
        item = self.run_compare()["sources"][0]
        self.assertEqual(item["counts"]["missing"], 1, "远端缺 b.txt 必须如实报缺失")
        self.assertEqual(item["counts"]["match"], 1)
        self.assertFalse(item["ok"])

    def test_same_state_but_stale_snapshot_reports_missing(self):
        """无论 TTL 设为多少，结论都必须只取决于真实远端：缺 1。"""
        self.write("a.txt", "aaaa")
        self.write("b.txt", "bbb")
        self.far.put_file(self.photo_cid, "a.txt", 4)
        self.snapshot({"a.txt": 4, "b.txt": 3})
        os.environ["CMP_SNAPSHOT_TTL"] = "0"
        item = self.run_compare()["sources"][0]
        self.assertEqual(item["counts"]["missing"], 1)
        self.assertEqual(item["counts"]["match"], 1)
        os.environ["CMP_SNAPSHOT_TTL"] = "900"
        item2 = self.run_compare()["sources"][0]
        self.assertEqual(item2["counts"]["missing"], 1)

    def test_size_mismatch_lists_differ_files(self):
        """differ 不仅给数量，还给可操作的差异清单（path / local / remote），供"一键重传"用。"""
        self.write("a.txt", "aaaa")
        self.far.put_file(self.photo_cid, "a.txt", 9)
        os.environ["CMP_SNAPSHOT_TTL"] = "0"
        item = self.run_compare()["sources"][0]
        self.assertEqual(item["counts"]["differ"], 1)
        self.assertEqual(item["differ_files"], [{"path": "a.txt", "local": 4, "remote": 9}])

    def test_duplicate_remote_names_match_if_any_copy_matches(self):
        """115 同名重复文件：只要有一条与本地 size+sha 一致就算一致（sync 会清理旧件）。"""
        self.write("a.txt", "new")
        self.far.put_file(self.photo_cid, "a.txt", 9, hashlib.sha1(b"oldoldold").hexdigest())
        self.far.add_dup(self.photo_cid, "a.txt", 3, hashlib.sha1(b"new").hexdigest())
        data = self.run_compare()
        item = data["sources"][0]
        self.assertEqual(item["counts"]["match"], 1)
        self.assertEqual(item["counts"]["differ"], 0)
        self.assertIs(data["ok"], True)

    def test_duplicate_remote_names_none_match_reports_differ(self):
        self.write("a.txt", "new")
        self.far.put_file(self.photo_cid, "a.txt", 9, hashlib.sha1(b"oldoldold").hexdigest())
        self.far.add_dup(self.photo_cid, "a.txt", 4, hashlib.sha1(b"diff").hexdigest())
        data = self.run_compare()
        item = data["sources"][0]
        self.assertEqual(item["counts"]["differ"], 1)
        self.assertEqual(item["counts"]["match"], 0)
        self.assertIs(data["ok"], False)

    def test_missing_detail_truncated_without_flag(self):
        """已修复：counts.missing 是真实总数，明细截断到 500 并显式 truncated=True。"""
        for i in range(501):
            self.write("f%03d.bin" % i, "x")
        os.environ["CMP_SNAPSHOT_TTL"] = "0"
        item = self.run_compare()["sources"][0]
        self.assertEqual(item["local_files"], 501)
        self.assertEqual(item["counts"]["missing"], 501)
        self.assertEqual(len(item["new_files"]), 500)
        self.assertIs(item["truncated"], True)
        self.assertEqual(item["failed"], 501)

    def test_missing_count_capped_silently_when_root_dir_missing(self):
        """已修复：远端无备份根目录时 counts.missing 也是真实总数 501，不少报。"""
        for i in range(501):
            self.write("f%03d.bin" % i, "x")
        del self.far.tree[0]["NAS备份"]
        os.environ["CMP_SNAPSHOT_TTL"] = "0"
        data = self.run_compare()
        item = data["sources"][0]
        self.assertEqual(item["local_files"], 501)
        self.assertEqual(item["counts"]["missing"], 501, "总数不能被明细截断长度代替")
        self.assertTrue(item.get("note"))
        self.assertIs(item["truncated"], True)
        self.assertTrue(data["done"], "核对流程跑完了（结论是有差异），done 应为 True")
        self.assertFalse(data["ok"])

    def test_result_has_no_machine_verdict(self):
        """已修复：item 带 ok/verdict/failed，顶层带 ok；一致时 ok=True，有差异时 ok=False。"""
        self.write("a.txt", "aaaa")
        data = self.run_compare()
        item = data["sources"][0]
        self.assertIs(item["ok"], False)
        self.assertEqual(item["verdict"], "diff")
        self.assertIs(data["ok"], False)
        self.assertIs(data["done"], True)
        # 远端补齐后应判定通过
        self.far.put_file(self.photo_cid, "a.txt", 4)
        data2 = self.run_compare()
        self.assertIs(data2["sources"][0]["ok"], True)
        self.assertIs(data2["ok"], True)
        self.assertEqual(cmp.exit_code_for(data), 3)
        self.assertEqual(cmp.exit_code_for(data2), 0)

    def test_blocked_compare_is_saved_as_not_done(self):
        """风控导致没核对任何东西时，落盘必须 done=False + blocked=True，
        界面据此渲染"未核对"，不能当成"完全一致"。"""
        self.write("a.txt", "aaaa")
        cmp.blocked_left = lambda: 7200
        data = self.run_compare()
        self.assertFalse(data["done"])
        self.assertTrue(data.get("blocked"))
        self.assertEqual(data["sources"], [])

    def test_blocked_during_listing_sets_cooldown(self):
        self.write("a.txt", "aaaa")

        def boom(kind, obj):
            if kind == "items":
                raise cmp.Blocked("fake 405")

        self.far.hook = boom
        data = self.run_compare()
        self.assertTrue(data.get("blocked"))
        self.assertTrue(self.blocked_calls, "核对撞上风控也要置冷却，别再连打接口")


if __name__ == "__main__":
    unittest.main(verbosity=2)
