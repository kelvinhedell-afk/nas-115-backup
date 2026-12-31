# -*- coding: utf-8 -*-
"""快照镜像上传回归测试：直接用 p115oss 分片原语，锁死网页版返回与 positional-only 调用约定。

线上两次事故：
1) 115 网页版 upload_file_init 返回 data["object"]（无 "url"），P115MultipartUpload.from_path
   KeyError: 'url'；
2) p115client 的 P115MultipartUpload.iter_upload 用关键字 url= 调
   oss_multipart_upload_part_iter(url_or_key, /, ...)，因 positional-only 抛 TypeError。
这里用带 positional-only 签名的假 p115oss 模块复刻真实签名，锁定上传/续传/秒传分支。
"""
import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import snapshot_image as si


class Store:
    def __init__(self):
        self.uploads = {}
        self.parts_calls = []
        self.complete_calls = []
        self.resume_calls = []
        self.init_calls = []
        self.init_mode = "object"
        self.resume_reply = None
        self._seq = 0

    def new_upload(self, key, upload_id, parts=None):
        self.uploads[upload_id] = {"key": key, "parts": dict(parts or {}), "done": False}
        return self.uploads[upload_id]


STORE = Store()


def _make_fake_modules():
    fake_oss = types.ModuleType("p115oss")

    def upload_file_init(file, /, pid=0, filename="", filesha1="", filesize=-1,
                         user_id="", user_key="", **kw):
        STORE.init_calls.append((pid, filename, filesize))
        if STORE.init_mode == "fail":
            return {"state": False, "msg": "临时失败"}
        if STORE.init_mode == "reuse":
            return {"state": True, "reuse": True,
                    "data": {"pickcode": "pc", "status": 2}}
        return {"state": True, "reuse": False,
                "data": {"object": "oss/key/abc",
                         "callback": {"callback": "cb", "callback_var": "cv"},
                         "bucket": "fhn", "pickcode": "pc"}}

    def upload_resume(payload, /, **kw):
        STORE.resume_calls.append(dict(payload or {}))
        if STORE.resume_reply is not None:
            return STORE.resume_reply
        return {"state": True, "object": "oss/key/resume",
                "callback": {"callback": "cb-resume", "callback_var": "cv-resume"}}

    def oss_multipart_upload_init(url_or_key, /, token=None, bucket=None, endpoint=None, **kw):
        STORE._seq += 1
        uid = "upload-id-%d" % STORE._seq
        STORE.new_upload(url_or_key, uid)
        return uid

    def oss_multipart_part_iter(url_or_key, /, upload_id, **kw):
        parts = STORE.uploads[upload_id]["parts"]
        for pn in sorted(parts):
            yield {"PartNumber": pn, "Size": len(parts[pn]),
                   "ETag": '"%s"' % hashlib.md5(parts[pn]).hexdigest().upper()}

    def oss_multipart_upload_part_iter(url_or_key, /, upload_id, file,
                                       part_number_start=1, partsize=104857600,
                                       token=None, bucket=None, endpoint=None,
                                       reporthook=None, **kw):
        up = STORE.uploads[upload_id]
        pn = part_number_start
        while True:
            chunk = file.read(partsize)
            if not chunk:
                break
            if pn == part_number_start:
                STORE.parts_calls.append((url_or_key, upload_id, part_number_start))
            if reporthook:
                reporthook(len(chunk))
            up["parts"][pn] = chunk
            yield {"PartNumber": pn, "Size": len(chunk),
                   "ETag": '"%s"' % hashlib.md5(chunk).hexdigest().upper()}
            if len(chunk) < partsize:
                break
            pn += 1

    def oss_multipart_upload_complete(url_or_key, /, upload_id, parts, callback, **kw):
        STORE.complete_calls.append({"key": url_or_key, "upload_id": upload_id,
                                     "parts": list(parts), "callback": callback})
        STORE.uploads[upload_id]["done"] = True
        return {"state": True}

    fake_oss.upload_file_init = upload_file_init
    fake_oss.upload_resume = upload_resume
    fake_oss.oss_multipart_upload_init = oss_multipart_upload_init
    fake_oss.oss_multipart_part_iter = oss_multipart_part_iter
    fake_oss.oss_multipart_upload_part_iter = oss_multipart_upload_part_iter
    fake_oss.oss_multipart_upload_complete = oss_multipart_upload_complete
    return {"p115oss": fake_oss}


class SnapshotUploadWebApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="nas2115-imgup-")
        self.tmp = self._tmp.name
        os.makedirs(os.path.join(self.tmp, "state", "snapshots"))
        os.makedirs(os.path.join(self.tmp, "logs"))
        self._saved = {k: getattr(si, k) for k in (
            "STATE_DIR", "STATE", "WORK", "LOGS", "BUSY", "LOCK_FILE",
            "_act", "_log", "_get_api_client", "_remote_pid", "time")}
        si.STATE_DIR = os.path.join(self.tmp, "state")
        si.STATE = os.path.join(si.STATE_DIR, "snapshot_image.json")
        si.WORK = os.path.join(si.STATE_DIR, "snapshots")
        si.LOGS = os.path.join(self.tmp, "logs")
        si.BUSY = os.path.join(si.STATE_DIR, "upload_busy")
        si.LOCK_FILE = os.path.join(si.STATE_DIR, ".snapshot_image.lock")
        si._act = lambda *a, **k: None
        si._log = lambda *a, **k: None
        STORE.__init__()
        self.data = b"x" * 4096
        self.name = "snap-root-test.inc.tar.zst"
        self.path = os.path.join(self.tmp, self.name)
        with open(self.path, "wb") as f:
            f.write(self.data)
        self.sha1 = hashlib.sha1(self.data).hexdigest().upper()
        self.pid = 777

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        self._tmp.cleanup()

    def _api_pid(self):
        fake_api = mock.Mock()
        fake_api.items.return_value = [
            {"n": self.name, "s": len(self.data), "sha": self.sha1, "fid": "1"}]
        return fake_api, object()

    def _run_upload(self):
        si._get_api_client = self._api_pid
        si._remote_pid = lambda api, vol, create=True: self.pid
        with mock.patch.dict(sys.modules, _make_fake_modules()):
            with mock.patch.object(si.time, "sleep", lambda *_: None):
                return si.upload(self.path, self.name, "root", {}, manual=True)

    def test_web_api_object_response_uploads_and_verifies(self):
        ok, err, rsz, sha = self._run_upload()
        self.assertTrue(ok, err)
        self.assertEqual(rsz, len(self.data))
        self.assertEqual(sha, self.sha1)
        self.assertEqual(len(STORE.uploads), 1)
        up = list(STORE.uploads.values())[0]
        self.assertEqual(up["key"], "oss/key/abc", "应使用网页版返回的 object 作为分片 key")
        self.assertEqual(up["parts"], {1: self.data})
        self.assertTrue(up["done"])
        self.assertEqual(STORE.parts_calls[0][0], "oss/key/abc")
        self.assertEqual(STORE.complete_calls[0]["callback"]["callback"], "cb")
        self.assertEqual(STORE.init_calls[0][0], self.pid)
        self.assertFalse(os.path.exists(os.path.join(si.STATE_DIR, "upl_resume.json")),
                         "成功后应清除续传记录")

    def test_retry_after_init_failure(self):
        calls = {"n": 0}
        orig = _make_fake_modules()["p115oss"].upload_file_init

        def init(path, /, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"state": False, "msg": "临时失败"}
            return orig(path, **kw)

        mods = _make_fake_modules()
        mods["p115oss"].upload_file_init = init
        si._get_api_client = self._api_pid
        si._remote_pid = lambda api, vol, create=True: self.pid
        with mock.patch.dict(sys.modules, mods):
            with mock.patch.object(si.time, "sleep", lambda *_: None):
                ok, err, _rsz, _sha = si.upload(self.path, self.name, "root", {}, manual=True)
        self.assertTrue(ok, err)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(list(STORE.uploads.values())[0]["key"], "oss/key/abc")

    def test_reuse_response_skips_multipart(self):
        STORE.init_mode = "reuse"
        ok, err, rsz, _sha = self._run_upload()
        self.assertTrue(ok, err)
        self.assertEqual(rsz, len(self.data))
        self.assertEqual(STORE.uploads, {}, "秒传复用不应再创建分片上传")
        self.assertEqual(STORE.parts_calls, [])

    def test_resume_record_reused_and_refreshed(self):
        st = os.stat(self.path)
        rec = {"name": self.name, "pid": self.pid, "size": len(self.data),
               "mtime_ns": st.st_mtime_ns, "partsize": 32 * 1024 * 1024,
               "url": "oss/key/old", "callback": {"callback": "cb-old"},
               "upload_id": "upload-old"}
        with open(os.path.join(si.STATE_DIR, "upl_resume.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f)
        STORE.new_upload("oss/key/new", "upload-old", {1: self.data})
        STORE.resume_reply = {"state": True, "object": "oss/key/new",
                              "callback": {"callback": "cb-new", "callback_var": "cv-new"}}
        ok, err, _rsz, _sha = self._run_upload()
        self.assertTrue(ok, err)
        self.assertEqual(STORE.init_calls, [], "续传不应重新调用 upload_file_init")
        self.assertEqual(STORE.parts_calls, [], "已有完整分片不应再上传")
        self.assertEqual(len(STORE.resume_calls), 1)
        self.assertEqual(STORE.complete_calls[0]["key"], "oss/key/new")
        self.assertEqual(STORE.complete_calls[0]["upload_id"], "upload-old")
        self.assertEqual(STORE.complete_calls[0]["parts"][0]["PartNumber"], 1)
        self.assertEqual(STORE.complete_calls[0]["callback"]["callback"], "cb-new")
        self.assertFalse(os.path.exists(os.path.join(si.STATE_DIR, "upl_resume.json")))

    def test_stale_resume_falls_back_to_fresh_init(self):
        st = os.stat(self.path)
        rec = {"name": self.name, "pid": self.pid, "size": len(self.data),
               "mtime_ns": st.st_mtime_ns, "partsize": 32 * 1024 * 1024,
               "url": "oss/key/gone", "callback": {"callback": "cb-old"},
               "upload_id": "upload-gone"}
        with open(os.path.join(si.STATE_DIR, "upl_resume.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f)
        ok, err, _rsz, _sha = self._run_upload()
        self.assertTrue(ok, err)
        self.assertEqual(len(STORE.init_calls), 1, "续传任务失效后应重新初始化")
        self.assertEqual(list(STORE.uploads.values())[0]["key"], "oss/key/abc")

    def test_speed_meter_uses_delta_after_resume_skip(self):
        """续传已有 20GB 分片时，速度只能按新增字节计算，不能拿累计值除以总耗时。"""
        m = si._SpeedMeter(window=1.0, alpha=0.65)
        m.reset(20_000_000_000, now=100.0)
        self.assertEqual(m.update(20_000_000_000, now=100.0), 0)
        self.assertEqual(m.update(20_000_000_000 + 2_000_000, now=101.0), 2_000_000)
        # 下一次采样走 EMA，仍保持在 2MB/s 量级而不是 20GB/s
        self.assertEqual(m.update(20_000_000_000 + 4_000_000, now=102.0), 2_000_000)
        # 乱序/回退的进度不应把速度清零或重置为累计值
        self.assertEqual(m.update(20_000_000_000 + 3_000_000, now=103.0), 2_000_000)

    def test_speed_meter_first_window_and_reset(self):
        m = si._SpeedMeter(window=1.0, alpha=0.65)
        m.reset(0, now=0.0)
        self.assertEqual(m.update(64 << 20, now=0.5), 0, "窗口未满不应输出瞬时值")
        self.assertEqual(m.update(64 << 20, now=1.0), 64 << 20)
        m.reset(0, now=10.0)
        self.assertEqual(m.update(10 << 20, now=11.0), 10 << 20,
                         "reset 后应重新按新增字节计算")


if __name__ == "__main__":
    unittest.main()
