# -*- coding: utf-8 -*-
"""离线假 115：内存目录树 + 假上传客户端。测试期间绝不出网、绝不碰真实 state/。

用法见 tests/test_sync_engine.py。tree 结构：{cid: {name: (child_cid, size)}}，
size == -1 表示目录（与 sync_direct.Api.index() 的约定一致）。
"""
import hashlib
import os

import sync_direct as sd


class Fake115:
    def __init__(self):
        self.tree = {0: {}}
        self.seq = 1000
        self.calls = {"items": 0, "mkdir": 0, "upload": 0}
        self.mkdir_fail = set()      # 这些名字建目录直接抛错
        self.mkdir_no_cid = set()    # 这些名字建目录成功但拿不到 cid（返回 0）
        self.blocked = False         # True 时所有接口抛 Blocked(405)
        self.uploads = []            # [(pid, name, size, sha1)]
        self.hook = None             # hook(kind, obj)：可在任意一次接口调用处注入异常
        self.upload_fail = set()     # 这些文件名上传返回 state=False
        self.upload_raise = set()    # 这些文件名上传抛异常
        self.dups = {}               # (pid, name) -> [{"fid", "size", "sha"}]，模拟 115 同名重复文件
        self.meta = {}               # (pid, name) -> {"fid", "size", "sha"}
        self.deleted_fids = []       # fs_delete 实际删掉的 fid

    def new_cid(self):
        self.seq += 1
        return self.seq

    def put_dir(self, pid, name):
        cid = self.new_cid()
        self.tree.setdefault(pid, {})[name] = (cid, -1)
        self.tree.setdefault(cid, {})
        return cid

    def put_file(self, pid, name, size, sha1=""):
        cid = self.new_cid()
        self.tree.setdefault(pid, {})[name] = (cid, size)
        self.meta[(pid, name)] = {"fid": cid, "size": size, "sha": (sha1 or "").upper()}
        return cid

    def add_dup(self, pid, name, size, sha1=""):
        """给目录再加一条同名文件（不改 tree 的主条目），返回它的 fid。"""
        fid = self.new_cid()
        self.dups.setdefault((pid, name), []).append(
            {"fid": fid, "size": size, "sha": (sha1 or "").upper()})
        return fid

    def find(self, names):
        """按路径名列表找 cid；找不到返回 None。"""
        cid = 0
        for n in names:
            ent = self.tree.get(cid, {}).get(n)
            if not ent or ent[1] != -1:
                return None
            cid = ent[0]
        return cid

    def listing(self, names):
        cid = self.find(names)
        if cid is None:
            return None
        return {n: s for n, (_c, s) in self.tree.get(cid, {}).items()}


class FakeApi:
    """实现 sync_direct.Api 被用到的三件套：items / index / mkdir。"""

    def __init__(self, far):
        self.far = far
        self.shas = {}
        self.multi = {}
        self.fids = {}

    def items(self, cid):
        f = self.far
        f.calls["items"] += 1
        if f.hook:
            f.hook("items", cid)
        if f.blocked:
            raise sd.Blocked("fake 405 Not Allowed")
        out = []
        for name, (child, size) in f.tree.get(cid, {}).items():
            item = {"n": name, "cid": child, "s": None if size == -1 else size}
            if size != -1:
                item["fid"] = child
                m = f.meta.get((cid, name)) or {}
                if m.get("sha"):
                    item["sha"] = m["sha"]
            out.append(item)
        for name, lst in f.dups.items():
            if name[0] != cid:
                continue
            for e in lst:
                out.append({"n": name[1], "fid": e["fid"], "s": e["size"], "sha": e.get("sha") or ""})
        return out

    def index(self, cid):
        m = {}
        sh = {}
        multi = {}
        fids = {}
        for it in self.items(cid):
            n = it["n"]
            c = int(it.get("cid") or 0)
            sz = -1 if it.get("s") is None else int(it["s"])
            m[n] = (c, sz)
            sha = (it.get("sha") or "").upper()
            if sha:
                sh[n] = sha
            fid = it.get("fid")
            multi.setdefault(n, []).append({"cid": c, "size": sz, "sha": sha, "fid": fid})
            if fid is not None:
                fids.setdefault(n, []).append(fid)
        self.shas[int(cid)] = sh
        self.multi[int(cid)] = multi
        self.fids[int(cid)] = fids
        return m

    def listing(self, cid):
        return {it["n"]: (-1 if it["s"] is None else int(it["s"])) for it in self.items(cid)}

    def mkdir(self, pid, name):
        f = self.far
        f.calls["mkdir"] += 1
        if f.hook:
            f.hook("mkdir", name)
        if f.blocked:
            raise sd.Blocked("fake 405 Not Allowed")
        if name in f.mkdir_fail:
            raise RuntimeError("fake 建目录失败 %s" % name)
        if name in f.mkdir_no_cid:
            # 复刻 115 /files/add 只返回 state 不返回 cid 的形态
            return 0
        return f.put_dir(pid, name)


class FakeClient:
    def __init__(self, far, cookies=None, **kw):
        self.far = far

    def upload_file(self, path, pid=0, **kw):
        f = self.far
        f.calls["upload"] += 1
        if f.hook:
            f.hook("upload", path)
        if f.blocked:
            raise sd.Blocked("fake 405 Not Allowed")
        name = os.path.basename(path)
        if name in f.upload_raise:
            raise RuntimeError("fake 上传异常 " + name)
        if name in f.upload_fail:
            return {"state": False, "msg": "fake 拒绝"}
        with open(path, "rb") as fh:
            data = fh.read()
        sha1 = hashlib.sha1(data).hexdigest()
        f.uploads.append((pid, name, len(data), sha1))
        f.put_file(pid, name, len(data), sha1)
        return {"state": True, "reuse": False, "data": {"file_id": f.seq}}

    def fs_delete(self, fids):
        f = self.far
        if f.blocked:
            raise sd.Blocked("fake 405 Not Allowed")
        if isinstance(fids, (int, str)):
            fids = [fids]
        deleted = []
        for raw in fids:
            fid = int(raw)
            for pid, m in list(f.tree.items()):
                for n, (child, _size) in list(m.items()):
                    if child == fid:
                        del m[n]
                        f.meta.pop((pid, n), None)
                        deleted.append(fid)
            for key, lst in list(f.dups.items()):
                new = [e for e in lst if int(e.get("fid")) != fid]
                if len(new) != len(lst):
                    deleted.append(fid)
                if new:
                    f.dups[key] = new
                else:
                    f.dups.pop(key, None)
        f.deleted_fids.extend(deleted)
        return {"state": True}
