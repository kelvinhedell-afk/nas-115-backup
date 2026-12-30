# -*- coding: utf-8 -*-
"""分片上传/恢复、SHA1 缓存、自动续传与 UI hashing 回归测试。"""
import hashlib, json, os, shutil, subprocess, sys, tempfile, types, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import snapshot_image as si
import restore
import snapshot_incr as inc
import image_resume as ir
import selfcheck as sc
import verify_image as vi


def _sha1(data):
    return hashlib.sha1(data).hexdigest().upper()


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _zstd(data, path):
    p = subprocess.run(["zstd", "-q", "-o", path], input=data, check=True)
    return p


class SplitHashTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-hash-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(si, k) for k in (
            "STATE_DIR", "STATE", "WORK", "LOGS", "SHA1_CACHE", "_patch_state", "_log")}
        si.STATE_DIR = os.path.join(self.tmp, "state")
        si.STATE = os.path.join(si.STATE_DIR, "snapshot_image.json")
        si.WORK = os.path.join(si.STATE_DIR, "snapshots")
        si.LOGS = os.path.join(self.tmp, "logs")
        si.SHA1_CACHE = os.path.join(si.STATE_DIR, "image_sha1_cache.json")
        self.patches = []
        self.patches.append(lambda: setattr(si, "_patch_state", lambda **k: None))
        self.patches.append(lambda: setattr(si, "_log", lambda *a, **k: None))
        si._patch_state = lambda **k: None
        si._log = lambda *a, **k: None

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        self._tmp.cleanup()

    def test_split_hash_cache_and_hit(self):
        path = os.path.join(self.tmp, "archive.bin")
        data = b"0123456789"
        _write(path, data)
        whole, parts = si._ensure_hashes(path, "archive.bin", 4)
        self.assertEqual(whole, "")
        self.assertEqual(len(parts), 3)
        self.assertEqual([p["name"] for p in parts],
                         ["archive.bin.part001", "archive.bin.part002", "archive.bin.part003"])
        self.assertEqual([p["sha1"] for p in parts],
                         [_sha1(data[0:4]), _sha1(data[4:8]), _sha1(data[8:10])])
        with open(si.SHA1_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
        self.assertIn(os.path.realpath(path), cache)
        # 第二次应完全命中缓存，不再读取文件
        with mock.patch.object(si, "_sha1_range", side_effect=AssertionError("不应重算")):
            whole2, parts2 = si._ensure_hashes(path, "archive.bin", 4)
        self.assertEqual(whole2, "")
        self.assertEqual(parts2, parts)

    def test_single_file_hash_cache(self):
        path = os.path.join(self.tmp, "small.bin")
        data = b"abcdef"
        _write(path, data)
        whole, parts = si._ensure_hashes(path, "small.bin", 100)
        self.assertEqual(whole, _sha1(data))
        self.assertIsNone(parts)
        with mock.patch.object(si, "_sha1_range", side_effect=AssertionError("不应重算")):
            whole2, parts2 = si._ensure_hashes(path, "small.bin", 100)
        self.assertEqual(whole2, whole)
        self.assertIsNone(parts2)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-reader-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state"))
        self.path = os.path.join(self.tmp, "data.bin")
        _write(self.path, b"0123456789")
        self._saved = {k: getattr(si, k) for k in ("STATE_DIR",)}
        si.STATE_DIR = os.path.join(self.tmp, "state")

    def tearDown(self):
        si.STATE_DIR = self._saved["STATE_DIR"]
        self._tmp.cleanup()

    def test_range_read_seek_tell(self):
        r = si._Reader(self.path, 4, None, offset=3, manual=True)
        try:
            self.assertEqual(r.read(), b"3456")
            self.assertEqual(r.tell(), 4)
            self.assertEqual(r.read(), b"")
            self.assertEqual(r.seek(1), 1)
            self.assertEqual(r.read(2), b"45")
        finally:
            r.close()

    def test_yield_at_aborts(self):
        r = si._Reader(self.path, 10, None, offset=0, length=10, manual=False,
                       yield_at=1.0)
        try:
            with self.assertRaises(si._AbortUpload) as cm:
                r.read(1)
            self.assertIn("root 增量", str(cm.exception))
        finally:
            r.close()


class UploadSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-split-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state", "snapshots"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(si, k) for k in (
            "STATE_DIR", "STATE", "WORK", "LOGS", "BUSY", "SHA1_CACHE",
            "_act", "_log", "_patch_state", "_get_api_client", "_remote_pid", "upload")}
        si.STATE_DIR = os.path.join(self.tmp, "state")
        si.STATE = os.path.join(si.STATE_DIR, "snapshot_image.json")
        si.WORK = os.path.join(si.STATE_DIR, "snapshots")
        si.LOGS = os.path.join(self.tmp, "logs")
        si.BUSY = os.path.join(si.STATE_DIR, "upload_busy")
        si.SHA1_CACHE = os.path.join(si.STATE_DIR, "image_sha1_cache.json")
        self.states = []
        si._patch_state = lambda **k: self.states.append(k)
        si._log = lambda *a, **k: None
        self.path = os.path.join(self.tmp, "snap-root-test.tar.zst")
        self.data = b"0123456789"
        _write(self.path, self.data)
        self.name = "snap-root-test.tar.zst"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        self._tmp.cleanup()

    def test_skip_existing_upload_rest_sidecar(self):
        calls = []
        def fake_upload(path, name, vol, cfgd, gov=None, **kw):
            calls.append((name, kw))
            length = kw.get("length")
            return True, "", (length if length is not None else os.path.getsize(path)), kw.get("precomputed_sha1") or ""
        si.upload = fake_upload
        part1 = self.data[0:4]
        fake_api = mock.Mock()
        fake_api.items.return_value = [
            {"n": "snap-root-test.tar.zst.part001", "s": 4, "sha": _sha1(part1)}]
        si._get_api_client = lambda: (fake_api, object())
        si._remote_pid = lambda api, vol, create=True: 123
        with mock.patch.dict(os.environ, {"IMG_SPLIT_BYTES": "4"}):
            res = si.upload_split(self.path, self.name, "root", {}, manual=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["parts"]), 3)
        self.assertEqual(res["sidecar"], "snap-root-test.tar.zst.parts.json")
        names = [c[0] for c in calls]
        self.assertEqual(names, [
            "snap-root-test.tar.zst.part002",
            "snap-root-test.tar.zst.part003",
            "snap-root-test.tar.zst.parts.json"])
        p2 = calls[0][1]
        self.assertEqual(p2["offset"], 4)
        self.assertEqual(p2["length"], 4)
        self.assertEqual(p2["part_index"], 2)
        self.assertEqual(p2["part_count"], 3)
        self.assertEqual(p2["precomputed_sha1"], _sha1(self.data[4:8]))
        p3 = calls[1][1]
        self.assertEqual(p3["offset"], 8)
        self.assertEqual(p3["length"], 2)
        self.assertEqual(p3["precomputed_sha1"], _sha1(self.data[8:10]))
        sc_path = os.path.join(si.WORK, "snap-root-test.tar.zst.parts.json")
        with open(sc_path, encoding="utf-8") as f:
            sc_obj = json.load(f)
        self.assertEqual(sc_obj["archive"], self.name)
        self.assertEqual(sc_obj["size"], 10)
        self.assertEqual(sc_obj["part_size"], 4)
        self.assertEqual(len(sc_obj["parts"]), 3)
        self.assertEqual(sc_obj["parts"][2]["size"], 2)


class RestoreSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-restore-")
        self.tmp = self._tmp.name
        self.bundle = os.path.join(self.tmp, "bundle")
        os.makedirs(self.bundle)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_split(self, base, data, chunk=37):
        parts = []
        for i in range(0, len(data), chunk):
            idx = len(parts) + 1
            pn = "%s.part%03d" % (base, idx)
            _write(os.path.join(self.bundle, pn), data[i:i + chunk])
            parts.append({"index": idx, "name": pn, "offset": i,
                          "size": len(data[i:i + chunk]), "sha1": _sha1(data[i:i + chunk])})
        sc = {"version": 1, "archive": base, "size": len(data), "part_size": chunk,
              "sha1": "", "parts": parts}
        _write(os.path.join(self.bundle, base + ".parts.json"),
               json.dumps(sc).encode("utf-8"))
        return os.path.join(self.bundle, base)

    def _tar_zst(self, files):
        src = tempfile.mkdtemp(dir=self.tmp)
        for rel, data in files.items():
            _write(os.path.join(src, rel), data)
        p = subprocess.run(["tar", "-C", src, "-cf", "-", "."], capture_output=True, check=True)
        out = os.path.join(self.tmp, "out.zst")
        _zstd(p.stdout, out)
        with open(out, "rb") as f:
            data = f.read()
        os.remove(out)
        shutil.rmtree(src)
        return data

    def test_inventory_check_extract_compare_split(self):
        arc = self._tar_zst({"hello.txt": b"hello split\n"})
        logical = self._make_split("snap-root-20261231-000000.tar.zst", arc)
        inv = restore.inventory(self.bundle)
        self.assertIn(logical, inv["snapshots"])
        self.assertEqual(len(inv["snapshots"]), 1)
        chk = restore.check_archive(logical)
        self.assertTrue(chk["ok"], chk)
        self.assertGreaterEqual(chk["parts"], 3)
        staging = os.path.join(self.tmp, "staging")
        rc, secs, err = restore.extract(logical, staging)
        self.assertEqual(rc, 0, err)
        with open(os.path.join(staging, "hello.txt"), "rb") as f:
            self.assertEqual(f.read(), b"hello split\n")
        cmp = restore.compare(logical, staging)
        self.assertEqual(cmp["rc"], 0, cmp)

    def test_split_delta_json(self):
        obj = {"deleted_paths": ["old.txt"], "changed_paths": [], "inc_version": 2}
        raw = json.dumps(obj).encode("utf-8")
        zpath = os.path.join(self.tmp, "delta.zst")
        _zstd(raw, zpath)
        with open(zpath, "rb") as f:
            zdata = f.read()
        logical = self._make_split("snap-root-20261231-000000.delta.json.zst", zdata, chunk=17)
        got = restore._read_delta_json(logical)
        self.assertEqual(got["deleted_paths"], ["old.txt"])

    def test_apply_chain_with_split_increment(self):
        base_name = "snap-root-20261231-000000.tar.zst"
        _write(os.path.join(self.bundle, base_name),
               self._tar_zst({"a.txt": b"a\n", "old.txt": b"old\n"}))
        inc_name = "snap-root-20261231-010000.inc.tar.zst"
        inc_data = self._tar_zst({"b.txt": b"b\n"})
        self._make_split(inc_name, inc_data, chunk=41)
        dname = restore.delta_name_for(inc_name)
        delta_raw = json.dumps({"deleted_paths": ["old.txt"], "changed_paths": []}).encode("utf-8")
        dz = os.path.join(self.tmp, "d.zst")
        _zstd(delta_raw, dz)
        with open(dz, "rb") as f:
            ddata = f.read()
        self._make_split(dname, ddata, chunk=13)
        staging = os.path.join(self.tmp, "stage2")
        rc, _secs, err = restore.extract(os.path.join(self.bundle, base_name), staging)
        self.assertEqual(rc, 0, err)
        applied = restore.apply_chain(self.bundle, os.path.join(self.bundle, base_name),
                                      staging, inc_names=[inc_name])
        self.assertEqual(len(applied), 1)
        self.assertFalse(os.path.exists(os.path.join(staging, "old.txt")))
        self.assertTrue(os.path.isfile(os.path.join(staging, "a.txt")))
        self.assertTrue(os.path.isfile(os.path.join(staging, "b.txt")))

    def test_split_manifest_iterator(self):
        rows = [{"p": "a.txt", "t": "f", "m": 420, "z": 1},
                {"p": "b.txt", "t": "f", "m": 420, "z": 2}]
        raw = b"\n".join(json.dumps(r).encode("utf-8") for r in rows) + b"\n"
        zpath = os.path.join(self.tmp, "m.zst")
        _zstd(raw, zpath)
        with open(zpath, "rb") as f:
            zdata = f.read()
        logical = self._make_split("snap-root-20261231-000000.manifest.jsonl.zst", zdata, chunk=19)
        got = list(inc._iter_manifest_lines(logical))
        self.assertEqual([r["p"] for r in got], ["a.txt", "b.txt"])


class DlItemTests(unittest.TestCase):
    def test_download_part_verifies_sha1(self):
        with tempfile.TemporaryDirectory(prefix="nas2115-dl-") as tmp:
            dest = os.path.join(tmp, "x.part001")
            data = b"hello-download"
            sha = _sha1(data)
            def fake_run(args, **kw):
                out = args[args.index("-o") + 1]
                with open(out, "wb") as f:
                    f.write(data)
                return types.SimpleNamespace(returncode=0)
            with mock.patch.object(restore, "_get_url", lambda c, pc: "http://127.0.0.1/x"), \
                 mock.patch.object(restore.subprocess, "run", fake_run), \
                 mock.patch.object(restore.time, "sleep", lambda *_: None):
                r = restore._dl_item(object(), {"pc": "pc1", "s": len(data), "sha": sha},
                                     dest, 0, "x.part001", expect_size=len(data),
                                     expect_sha1=sha)
            self.assertEqual(r["size"], len(data))
            self.assertFalse(r["skipped"])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), data)


class ImageResumeTests(unittest.TestCase):
    class GovOn:
        def __init__(self, cfg, path): pass
        def in_window(self, ts=None): return True
        def budget_left(self): return 100
    class GovOff:
        def __init__(self, cfg, path): pass
        def in_window(self, ts=None): return False
        def budget_left(self): return 100
    class GovNoBudget:
        def __init__(self, cfg, path): pass
        def in_window(self, ts=None): return True
        def budget_left(self): return 0

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-resume-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state", "snapshots"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(ir, k) for k in (
            "STATE_DIR", "STATE", "PENDING", "RESUME_STATE", "LOCK", "LOG", "ROOT")}
        ir.STATE_DIR = os.path.join(self.tmp, "state")
        ir.STATE = os.path.join(ir.STATE_DIR, "snapshot_image.json")
        ir.PENDING = os.path.join(ir.STATE_DIR, "image_resume_pending.json")
        ir.RESUME_STATE = os.path.join(ir.STATE_DIR, "image_resume.json")
        ir.LOCK = os.path.join(ir.STATE_DIR, ".image_resume.lock")
        ir.LOG = os.path.join(self.tmp, "logs", "image-resume.log")
        ir.ROOT = self.tmp
        self.state = {"stage": "window_over", "incremental": False,
                      "user_stopped": False, "yielded_for_root": True,
                      "resume_after": "2026-12-31 03:45:00", "vol": "1000",
                      "archive": "a.tar.zst", "manifest": "m.manifest.jsonl.zst"}

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(ir, k, v)
        self._tmp.cleanup()

    def test_check_resume_conditions(self):
        with mock.patch.object(ir, "Governor", self.GovOn):
            ok, why = ir.check_resume(self.state, cfg={}, ignore_time=True)
            self.assertTrue(ok, why)
            for k, v in (("stage", "done"), ("incremental", True),
                         ("user_stopped", True)):
                st = dict(self.state); st[k] = v
                ok2, _why2 = ir.check_resume(st, cfg={}, ignore_time=True)
                self.assertFalse(ok2, k)
            st = dict(self.state); st.pop("yielded_for_root"); st.pop("resume_after")
            ok3, _why3 = ir.check_resume(st, cfg={}, ignore_time=True)
            self.assertFalse(ok3)
            st = dict(self.state); st["resume_after"] = "2099-01-01 00:00:00"
            ok4, why4 = ir.check_resume(st, cfg={}, now=0, ignore_time=False)
            self.assertFalse(ok4)
            self.assertIn("waiting_until", why4)
        with mock.patch.object(ir, "Governor", self.GovOff):
            st = dict(self.state); st["resume_after"] = "2000-01-01 00:00:00"
            ok5, why5 = ir.check_resume(st, cfg={}, ignore_time=False)
            self.assertFalse(ok5)
            self.assertEqual(why5, "outside_window")
        with mock.patch.object(ir, "Governor", self.GovNoBudget):
            st = dict(self.state); st["resume_after"] = "2000-01-01 00:00:00"
            ok6, why6 = ir.check_resume(st, cfg={}, ignore_time=False)
            self.assertFalse(ok6)
            self.assertEqual(why6, "quota")

    def test_maybe_resume_starts_only_when_idle(self):
        work = os.path.join(ir.STATE_DIR, "snapshots")
        _write(os.path.join(work, "a.tar.zst"), b"x")
        _write(os.path.join(work, "m.manifest.jsonl.zst"), b"x")
        proc = types.SimpleNamespace(pid=4321)
        calls = []
        def fake_popen(args, **kw):
            calls.append((args, kw))
            return proc
        with mock.patch.dict(os.environ, {"SNAP_WORK": work}), \
             mock.patch.object(ir, "procs_by_script", lambda n: []), \
             mock.patch.object(ir, "_read_json", lambda p, d=None: self.state), \
             mock.patch.object(ir, "check_resume", lambda si, ignore_time=False: (True, "")), \
             mock.patch.object(ir, "atomic_write_json", lambda p, d: None), \
             mock.patch.object(ir, "_log", lambda m: None), \
             mock.patch.object(ir.subprocess, "Popen", fake_popen):
            r = ir.maybe_resume()
        self.assertTrue(r["resumed"], r)
        self.assertEqual(r["pid"], 4321)
        self.assertEqual(calls[0][0][-2:], ["--vol", "1000"])
        self.assertTrue(calls[0][1].get("start_new_session"))
        with mock.patch.object(ir, "procs_by_script", lambda n: [(99, "snapshot_image.py")]):
            r2 = ir.maybe_resume()
        self.assertFalse(r2["resumed"])
        self.assertEqual(r2["why"], "running")

    def test_maybe_resume_uses_pending_when_state_overwritten(self):
        work = os.path.join(ir.STATE_DIR, "snapshots")
        _write(os.path.join(work, "a.tar.zst"), b"x")
        _write(os.path.join(work, "m.manifest.jsonl.zst"), b"x")
        with open(ir.PENDING, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        with open(ir.STATE, "w", encoding="utf-8") as f:
            json.dump({"stage": "done", "incremental": True, "vol": "root"}, f)
        calls = []
        def fake_popen(args, **kw):
            calls.append((args, kw))
            return types.SimpleNamespace(pid=4321)
        with mock.patch.dict(os.environ, {"SNAP_WORK": work}), \
             mock.patch.object(ir, "procs_by_script", lambda n: []), \
             mock.patch.object(ir, "check_resume", lambda si, ignore_time=False: (True, "")), \
             mock.patch.object(ir, "atomic_write_json", lambda p, d: None), \
             mock.patch.object(ir, "_log", lambda m: None), \
             mock.patch.object(ir.subprocess, "Popen", fake_popen):
            r = ir.maybe_resume()
        self.assertTrue(r["resumed"], r)
        self.assertTrue(r.get("pending"))
        self.assertEqual(calls[0][0][-2:], ["--vol", "1000"])

    def test_stale_pending_ignored_when_same_archive_done(self):
        with open(ir.PENDING, "w", encoding="utf-8") as f:
            json.dump(self.state, f)
        with open(ir.STATE, "w", encoding="utf-8") as f:
            json.dump({"stage": "done", "incremental": False, "vol": "1000",
                       "archive": "a.tar.zst"}, f)
        seen = []
        with mock.patch.object(ir, "procs_by_script", lambda n: []), \
             mock.patch.object(ir, "check_resume", lambda si, ignore_time=False: (seen.append(si) or (False, "stage=done"))), \
             mock.patch.object(ir, "_log", lambda m: None):
            r = ir.maybe_resume()
        self.assertFalse(r["resumed"])
        self.assertEqual(seen[0]["stage"], "done")
        self.assertFalse(os.path.exists(ir.PENDING))


class PendingWriteTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-pending-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state"))
        self._saved = {k: getattr(si, k) for k in ("STATE_DIR", "STATE", "PENDING", "_patch_state", "_log")}
        si.STATE_DIR = os.path.join(self.tmp, "state")
        si.STATE = os.path.join(si.STATE_DIR, "snapshot_image.json")
        si.PENDING = os.path.join(si.STATE_DIR, "image_resume_pending.json")
        si._log = lambda *a, **k: None

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        self._tmp.cleanup()

    def test_handle_yield_writes_and_clears_pending(self):
        patches = []
        with mock.patch.object(si, "_patch_state", lambda **kw: patches.append(kw)), \
             mock.patch.object(si, "_next_window_start", lambda gov: "2027-01-01 01:00:00"), \
             mock.patch.object(si, "_root_resume_after", lambda y: "2027-01-01 03:45:00"):
            si._handle_yield(si._AbortUpload("离开上传窗口"), None, gov=types.SimpleNamespace(),
                             pending={"vol": "1000", "archive": "a.tar.zst", "manifest": "m.zst"})
            self.assertTrue(os.path.exists(si.PENDING))
            with open(si.PENDING, encoding="utf-8") as _f:
                rec = json.load(_f)
            self.assertEqual(rec["vol"], "1000")
            self.assertEqual(rec["resume_after"], "2027-01-01 01:00:00")
            si._handle_yield(si._AbortUpload("收到用户停止指令"), None, gov=types.SimpleNamespace(),
                             pending={"vol": "1000", "archive": "a.tar.zst", "manifest": "m.zst"})
            self.assertFalse(os.path.exists(si.PENDING))


class SelfcheckC5Tests(unittest.TestCase):
    def test_c5_auto_resume_message(self):
        calls = []
        state = {"stage": "window_over", "incremental": False, "user_stopped": False,
                 "yielded_for_root": True, "resume_after": "2026-12-31 03:45:00"}
        fake = types.ModuleType("image_resume")
        fake.maybe_resume = lambda: {"ok": True, "resumed": True, "pid": 42}
        old = sys.modules.get("image_resume")
        sys.modules["image_resume"] = fake
        try:
            with mock.patch.object(sc, "read_json", lambda p, d=None: state if p.endswith("snapshot_image.json") else {}), \
                 mock.patch.object(sc, "proc_alive", lambda n: 0), \
                 mock.patch.object(sc, "add", lambda *a, **k: calls.append(a)):
                sc.c5()
        finally:
            if old is not None:
                sys.modules["image_resume"] = old
            else:
                sys.modules.pop("image_resume", None)
        self.assertTrue(any("自动续传" in str(a[3]) for a in calls), calls)

    def test_c5_user_stopped_not_resumed(self):
        calls = []
        state = {"stage": "window_over", "incremental": False, "user_stopped": True}
        fake = types.ModuleType("image_resume")
        fake.maybe_resume = lambda: (_ for _ in ()).throw(AssertionError("不应续传"))
        old = sys.modules.get("image_resume")
        sys.modules["image_resume"] = fake
        try:
            with mock.patch.object(sc, "read_json", lambda p, d=None: state if p.endswith("snapshot_image.json") else {}), \
                 mock.patch.object(sc, "proc_alive", lambda n: 0), \
                 mock.patch.object(sc, "add", lambda *a, **k: calls.append(a)):
                sc.c5()
        finally:
            if old is not None:
                sys.modules["image_resume"] = old
            else:
                sys.modules.pop("image_resume", None)
        self.assertTrue(any("用户已停止" in str(a[3]) for a in calls), calls)


class UiHashingTests(unittest.TestCase):
    def test_ui_has_hashing_labels(self):
        with open(os.path.join(ROOT, "ui.html"), encoding="utf-8") as f:
            html = f.read()
        for token in ("hashing", "计算 SHA1 校验中", "sha1_pct", "parts_done"):
            self.assertIn(token, html)


class VerifyCloudSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-vsplit-")
        self.tmp = self._tmp.name
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.work)
        self._saved = {k: getattr(vi, k) for k in ("WORK", "CK")}
        vi.WORK = self.work
        vi.CK = os.path.join(self.tmp, "cookies.json")
        _write(vi.CK, b"{}")
        self.data = b"0123456789abcdefghijklmnopqrstuvwxyz"
        self.name = "snap-1000-20261231-000000.tar.zst"
        _write(os.path.join(self.work, self.name), self.data)
        self.parts = []
        for i in range(0, len(self.data), 10):
            idx = len(self.parts) + 1
            pn = "%s.part%03d" % (self.name, idx)
            chunk = self.data[i:i + 10]
            self.parts.append({"index": idx, "name": pn, "offset": i, "size": len(chunk),
                               "sha1": _sha1(chunk)})
        self.sidecar = {"version": 1, "archive": self.name, "size": len(self.data),
                        "part_size": 10, "sha1": "", "parts": self.parts}
        self.sc_bytes = json.dumps(self.sidecar).encode("utf-8")
        self.remote = [{"n": p["name"], "s": p["size"], "sha": p["sha1"],
                        "pc": "pc%d" % p["index"]} for p in self.parts]
        self.remote.append({"n": self.name + ".parts.json", "s": len(self.sc_bytes),
                            "sha": _sha1(self.sc_bytes), "pc": "sc"})
        self.payload = {"sc": self.sc_bytes}
        for p in self.parts:
            self.payload["pc%d" % p["index"]] = self.data[p["offset"]:p["offset"] + p["size"]]

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(vi, k, v)
        self._tmp.cleanup()

    def _run(self, remote=None):
        remote = remote if remote is not None else self.remote
        import sync_direct as sd
        class FakeApi:
            def __init__(self, ck): self.c = object()
            def items(self, pid):
                if pid == 0:
                    return [{"n": "系统快照", "cid": "1", "s": None}]
                if pid == 1:
                    return [{"n": "1000", "cid": "2", "s": None}]
                return remote
        def fake_range(url, start, end):
            key = url.rsplit("/", 1)[-1]
            return self.payload[key][start:end + 1]
        with mock.patch.object(sd, "Api", FakeApi), \
             mock.patch.object(vi, "cfg", lambda: {"TARGET_ROOT": "NAS备份"}), \
             mock.patch.object(vi, "target_parts", lambda root: []), \
             mock.patch("restore._get_url", lambda c, pc: "http://x/" + pc), \
             mock.patch("restore.curl_range_bytes", fake_range):
            return vi.verify_cloud("1000")

    def test_split_cloud_ok(self):
        r = self._run()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["split"])
        self.assertEqual(r["parts"], len(self.parts))
        self.assertEqual(r["parts_checked"], len(self.parts))
        self.assertTrue(r["head_ok"] and r["tail_ok"] and r["parts_ok"])

    def test_split_cloud_sha_mismatch(self):
        remote = [dict(x) for x in self.remote]
        remote[0]["sha"] = "0" * 40
        r = self._run(remote)
        self.assertFalse(r["ok"])
        self.assertIn("SHA1 不符", r["err"])


class ReuseFullTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-reuse-")
        self.tmp = self._tmp.name
        self._old_work = si.WORK
        si.WORK = os.path.join(self.tmp, "snapshots")
        os.makedirs(si.WORK)

    def tearDown(self):
        si.WORK = self._old_work
        self._tmp.cleanup()

    def test_finds_unregistered_full_baseline(self):
        base = "snap-1000-20261230-151208"
        _write(os.path.join(si.WORK, base + ".tar.zst"), b"archive")
        _write(os.path.join(si.WORK, base + ".manifest.jsonl.zst"), b"manifest")
        with mock.patch.object(inc, "load_chain", lambda: {}):
            got = si._find_reusable_full("1000")
        self.assertIsNotNone(got)
        self.assertEqual(got[0], base + ".tar.zst")
        self.assertEqual(got[1], base + ".manifest.jsonl.zst")

    def test_prefers_chain_base(self):
        _write(os.path.join(si.WORK, "snap-1000-20261230-151208.tar.zst"), b"old")
        _write(os.path.join(si.WORK, "snap-1000-20261230-151208.manifest.jsonl.zst"), b"oldm")
        base = "snap-1000-20261231-010000"
        _write(os.path.join(si.WORK, base + ".tar.zst"), b"new")
        _write(os.path.join(si.WORK, base + ".manifest.jsonl.zst"), b"newm")
        with mock.patch.object(inc, "load_chain", lambda: {"1000": {
                "base": base + ".tar.zst", "base_manifest": base + ".manifest.jsonl.zst"}}):
            got = si._find_reusable_full("1000")
        self.assertEqual(got[0], base + ".tar.zst")


class ResetJobStateTests(unittest.TestCase):
    """新任务必须清掉上一轮（尤其是 root 增量）残留的进度字段。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-reset-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(si, k) for k in ("STATE_DIR", "STATE", "LOGS", "_log")}
        si.STATE_DIR = os.path.join(self.tmp, "state")
        si.STATE = os.path.join(si.STATE_DIR, "snapshot_image.json")
        si.LOGS = os.path.join(self.tmp, "logs")
        si._log = lambda *a, **k: None

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        self._tmp.cleanup()

    def test_reset_clears_root_leftovers(self):
        with open(si.STATE, "w", encoding="utf-8") as f:
            json.dump({"vol": "root", "stage": "done", "size": 254296521, "entries": 1632908,
                       "changed": 5786, "deleted": 64, "delta": "snap-root.delta.json.zst",
                       "chain_sig": "root-chain", "current_file": "snap-root.delta.json.zst",
                       "uploaded": 37530, "pct": 100.0, "speed_bps": 37530,
                       "remote_size": 254296521, "verified": True, "finished": "old",
                       "finished_epoch": 1.0, "parts": 3, "sidecar": "old.parts.json"}, f)
        si._reset_job_state(vol="1000", incremental=False, stage="packing",
                            archive="snap-1000-new.tar.zst", manifest="snap-1000-new.manifest.jsonl.zst",
                            started=123.0, pid=4242)
        with open(si.STATE, encoding="utf-8") as f:
            st = json.load(f)
        self.assertEqual(st["vol"], "1000")
        self.assertEqual(st["stage"], "packing")
        self.assertEqual(st["archive"], "snap-1000-new.tar.zst")
        for k in ("size", "entries", "changed", "deleted", "uploaded", "speed_bps",
                  "remote_size", "parts", "sha1_done", "sha1_pct"):
            self.assertEqual(st.get(k), 0, k)
        for k in ("delta", "chain_sig", "current_file", "finished", "finished_epoch", "sidecar"):
            self.assertIsNone(st.get(k), k)
        self.assertEqual(st.get("pct"), 0.0)
        self.assertFalse(st.get("verified"))
        self.assertFalse(st.get("uploading"))
        self.assertFalse(st.get("hashing"))

if __name__ == "__main__":
    unittest.main()
