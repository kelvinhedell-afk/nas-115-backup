"""安装路径的契约测试：脚本可执行、能跑、文档与脚本不互相矛盾。

不需要 root、不联网、不改系统：只做语法检查与「有没有指向已删除文件」的静态检查，
以及 doctor.py 的 JSON 结构断言。
"""
import json
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHELLS = ["bootstrap.sh", "install-web.sh", "run-first.sh", "packaging/build-fpk.sh",
          "fnos-app/cmd/main", "fnos-app/cmd/install_callback", "fnos-app/cmd/upgrade_callback"]


def run(cmd, **kw):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, **kw)


class TestInstallPath(unittest.TestCase):
    def test_shell_scripts_exist_and_parse(self):
        for name in SHELLS:
            path = os.path.join(ROOT, name)
            self.assertTrue(os.path.isfile(path), name + " 不存在")
            r = run(["bash", "-n", path])
            self.assertEqual(r.returncode, 0, name + " 语法错误：" + r.stderr)

    def test_bootstrap_help_lists_flags(self):
        r = run(["bash", "bootstrap.sh", "--help"])
        self.assertEqual(r.returncode, 0, r.stderr)
        for flag in ("--check", "--port", "--uninstall", "--dir"):
            self.assertIn(flag, r.stdout)

    def test_bootstrap_rejects_unknown_flag(self):
        r = run(["bash", "bootstrap.sh", "--nope"])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("未知参数", r.stderr)

    def test_no_reference_to_removed_script(self):
        """run-first.sh 曾调用已删除的 CD2 路线脚本，导致全新安装必失败。"""
        for name in ("run-first.sh", "install-web.sh", "bootstrap.sh"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                code = [l for l in f.read().splitlines() if not l.lstrip().startswith("#")]
            self.assertFalse([l for l in code if "sync-to-115" in l],
                             name + " 仍在代码里引用已删除的 CD2 脚本")

    def test_run_first_calls_direct_uploader(self):
        with open(os.path.join(ROOT, "run-first.sh"), encoding="utf-8") as f:
            self.assertIn("sync_direct.py", f.read())

    def test_doctor_json_schema(self):
        r = run([sys.executable, "doctor.py", "--json"])
        self.assertIn(r.returncode, (0, 1), r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual(d["schema"], 1)
        self.assertGreaterEqual(len(d["checks"]), 10)
        for c in d["checks"]:
            for k in ("id", "name", "level", "detail"):
                self.assertIn(k, c)
            self.assertIn(c["level"], ("ok", "warn", "fail"))
        self.assertEqual(d["fails"], len([c for c in d["checks"] if c["level"] == "fail"]))
        self.assertEqual(d["ok"], d["fails"] == 0)

    def test_agents_md_is_machine_entry(self):
        path = os.path.join(ROOT, "AGENTS.md")
        self.assertTrue(os.path.isfile(path), "AGENTS.md 是给 AI 的入口，不能缺")
        with open(path, encoding="utf-8") as f:
            txt = f.read()
        for needle in ("bootstrap.sh", "/api/health", "/api/run", "验收"):
            self.assertIn(needle, txt)
        self.assertGreater(len(txt), 3000)

    def test_install_doc_has_no_dead_commands(self):
        with open(os.path.join(ROOT, "docs/INSTALL.md"), encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("bootstrap.sh", txt)
        self.assertNotIn("sync-to-115.sh", txt)
        self.assertIn("AGENTS.md", txt)


if __name__ == "__main__":
    unittest.main()
