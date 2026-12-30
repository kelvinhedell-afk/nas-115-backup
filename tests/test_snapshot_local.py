# -*- coding: utf-8 -*-
"""本地电脑快照镜像回归测试：目录校验、整体/增量备份、链与清单、本地完整性回读。"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

import snapshot_image as si
import verify_image as vi


def _digest(path):
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        data = f.read()
    head = data[:vi.SLICE]
    tail = data[-vi.SLICE:] if size > vi.SLICE else head
    return {'size': size, 'sha256': hashlib.sha256(data).hexdigest(),
            'head_sha256': hashlib.sha256(head).hexdigest(),
            'tail_sha256': hashlib.sha256(tail).hexdigest()}


class LocalImageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='nas2115-localimg-')
        self.snap_root = os.path.join(self.tmp, 'snap')
        self.src = os.path.join(self.snap_root, 'root', 'UTC+08-2026.12.31-07.00.00')
        os.makedirs(self.src)
        self.local = os.path.join(self.tmp, 'local')
        self.work = os.path.join(self.tmp, 'work')
        os.makedirs(self.work)
        self.state = os.path.join(self.tmp, 'state')
        os.makedirs(self.state)
        self._saved = {k: getattr(si, k) for k in
                       ('SNAP', 'WORK', 'STATE_DIR', 'LOCAL_STATE', 'LOCAL_CHAIN', 'LOCAL_HIST',
                        'LOCAL_ROOTS', 'CK', '_act', '_local_cloud_link')}
        si.SNAP = self.snap_root
        si.WORK = self.work
        si.STATE_DIR = self.state
        si.LOCAL_STATE = os.path.join(self.state, 'snapshot_local.json')
        si.LOCAL_CHAIN = os.path.join(self.state, 'snap_chain_local.json')
        si.LOCAL_HIST = os.path.join(self.state, 'snap_manifests_local')
        si.LOCAL_ROOTS = ('/tmp',)
        si.CK = os.path.join(self.tmp, 'no-cookie.json')
        si._act = lambda *a, **k: None
        si._local_cloud_link = lambda vol, man: {
            'checked': 'test', 'linked': True, 'same_manifest': True,
            'detail': '本地清单与云端最新清单 SHA1 一致', 'local_sha1': 'X',
            'cloud_manifest': os.path.basename(man), 'cloud_sha1': 'X'}

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(si, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        p = os.path.join(self.src, name)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(text)
        return p

    def test_validate_local_dir_rules(self):
        with self.assertRaises(ValueError):
            si._validate_local_dir('')
        with self.assertRaises(ValueError):
            si._validate_local_dir('relative/path')
        with self.assertRaises(ValueError):
            si._validate_local_dir('/etc')
        with self.assertRaises(ValueError):
            si._validate_local_dir('/vol1/@snapshot')
        with self.assertRaises(ValueError):
            si._validate_local_dir(os.path.join(PROJECT, 'x'))
        real = si._validate_local_dir(self.local, create=True)
        self.assertEqual(real, os.path.realpath(self.local))
        self.assertTrue(os.path.isdir(real))

    def test_full_backup_writes_chain_manifest_and_verifies(self):
        self._write('a.txt', 'hello')
        self._write('c.txt', 'to be deleted')
        rc = si.run_local_full(None, 'root', self.local)
        self.assertEqual(rc, 0)
        st = json.load(open(si.LOCAL_STATE, encoding='utf-8'))
        self.assertEqual(st['stage'], 'done')
        self.assertTrue(st['verified'])
        self.assertEqual(st['vol'], 'root')
        self.assertFalse(st['incremental'])
        self.assertEqual(st['cloud']['detail'], '本地清单与云端最新清单 SHA1 一致')
        self.assertTrue(st['verify']['ok'])
        chain = json.load(open(si.LOCAL_CHAIN, encoding='utf-8'))
        c = chain['root']
        self.assertEqual(c['dir'], self.local)
        for n in (c['base'], c['base_manifest']):
            self.assertTrue(os.path.isfile(os.path.join(self.local, n)), n)
        self.assertTrue(os.path.isfile(os.path.join(self.local, 'snap_chain.json')))
        self.assertTrue(os.path.isfile(os.path.join(si.LOCAL_HIST, 'root.manifest.jsonl.zst')))

    def test_incremental_then_no_change(self):
        self._write('a.txt', 'hello')
        self._write('c.txt', 'to be deleted')
        self.assertEqual(si.run_local_full(None, 'root', self.local), 0)
        self._write('a.txt', 'hello changed')
        self._write('b.txt', 'new file')
        os.remove(os.path.join(self.src, 'c.txt'))
        rc = si.run_local_incremental(None, 'root', self.local)
        self.assertEqual(rc, 0)
        st = json.load(open(si.LOCAL_STATE, encoding='utf-8'))
        self.assertEqual(st['stage'], 'done')
        self.assertTrue(st['incremental'])
        self.assertTrue(st['verified'])
        self.assertEqual(st['changed'], 2)
        self.assertEqual(st['deleted'], 1)
        chain = json.load(open(si.LOCAL_CHAIN, encoding='utf-8'))
        c = chain['root']
        self.assertEqual(len(c['increments']), 1)
        inc = c['increments'][0]
        for n in (inc['name'], inc['manifest'], inc['delta']):
            self.assertTrue(os.path.isfile(os.path.join(self.local, n)), n)
        # 没有变化时不应生成新的增量包，且状态仍为完成
        rc = si.run_local_incremental(None, 'root', self.local)
        self.assertEqual(rc, 0)
        chain = json.load(open(si.LOCAL_CHAIN, encoding='utf-8'))
        self.assertEqual(len(chain['root']['increments']), 1)
        st = json.load(open(si.LOCAL_STATE, encoding='utf-8'))
        self.assertEqual(st['stage'], 'done')
        self.assertEqual(st['changed'], 0)
        self.assertEqual(st['deleted'], 0)

    def test_incremental_without_baseline_falls_back_to_full(self):
        self._write('a.txt', 'hello')
        rc = si.run_local_incremental(None, 'root', self.local)
        self.assertEqual(rc, 0)
        st = json.load(open(si.LOCAL_STATE, encoding='utf-8'))
        self.assertFalse(st['incremental'])
        self.assertEqual(st['stage'], 'done')
        chain = json.load(open(si.LOCAL_CHAIN, encoding='utf-8'))
        self.assertTrue(chain['root']['base'])


class LocalVerifyCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='nas2115-localverify-')
        self.local = os.path.join(self.tmp, 'local')
        os.makedirs(self.local)
        self.base = os.path.join(self.local, 'snap-root-1.tar.zst')
        self.man = os.path.join(self.local, 'snap-root-1.manifest.jsonl.zst')
        with open(self.base, 'wb') as f:
            f.write(b'BASE' * 1000)
        with open(self.man, 'wb') as f:
            f.write(b'MANIFEST' * 1000)
        self.chain = {'root': {
            'base': os.path.basename(self.base), 'base_manifest': os.path.basename(self.man),
            'dir': self.local, 'increments': [],
            'files': {os.path.basename(self.base): _digest(self.base),
                      os.path.basename(self.man): _digest(self.man)}}}
        self.chain_path = os.path.join(self.tmp, 'snap_chain_local.json')
        with open(self.chain_path, 'w', encoding='utf-8') as f:
            json.dump(self.chain, f)
        with open(os.path.join(self.local, 'snap_chain.json'), 'w', encoding='utf-8') as f:
            json.dump(self.chain, f)
        self._saved = {k: getattr(vi, k) for k in ('LOCAL_CHAIN', 'OUT', 'LOCK_FILE', 'log', 'verify_cloud')}
        vi.LOCAL_CHAIN = self.chain_path

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(vi, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_local_verify_passes_then_detects_corruption(self):
        r = vi.verify_local()
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['configured'])
        self.assertEqual(r['files_checked'], 2)
        self.assertEqual(r['files_ok'], 2)
        self.assertEqual(r['dirs'], [self.local])
        # 篡改归档头部：必须报失败
        with open(self.base, 'r+b') as f:
            f.seek(0)
            f.write(b'XXXX')
        r = vi.verify_local()
        self.assertFalse(r['ok'])
        self.assertIn('头部哈希不符', r['detail'])

    def test_local_verify_unconfigured_is_ok_but_not_configured(self):
        vi.LOCAL_CHAIN = os.path.join(self.tmp, 'none.json')
        r = vi.verify_local()
        self.assertTrue(r['ok'])
        self.assertFalse(r['configured'])

    def test_main_combines_cloud_and_local(self):
        vi.OUT = os.path.join(self.tmp, 'verify_image.json')
        vi.LOCK_FILE = os.path.join(self.tmp, '.verify_image.lock')
        vi.log = lambda *a, **k: None
        vi.verify_cloud = lambda vol, extra=(): {'vol': vol, 'ok': True, 'file': 'snap-root-1.tar.zst'}
        rc = vi.main([])
        self.assertEqual(rc, 0)
        out = json.load(open(vi.OUT, encoding='utf-8'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['cloud_ok'])
        self.assertTrue(out['local_ok'])
        self.assertIn('cloud', out)
        self.assertIn('local', out)
        self.assertEqual(out['cloud']['file'], 'snap-root-1.tar.zst')

    def test_main_returns_failure_when_local_corrupt(self):
        vi.OUT = os.path.join(self.tmp, 'verify_image.json')
        vi.LOCK_FILE = os.path.join(self.tmp, '.verify_image.lock')
        vi.log = lambda *a, **k: None
        vi.verify_cloud = lambda vol, extra=(): {'vol': vol, 'ok': True, 'file': 'snap-root-1.tar.zst'}
        with open(self.base, 'r+b') as f:
            f.seek(0)
            f.write(b'XXXX')
        rc = vi.main([])
        self.assertEqual(rc, 5)
        out = json.load(open(vi.OUT, encoding='utf-8'))
        self.assertFalse(out['ok'])
        self.assertTrue(out['cloud_ok'])
        self.assertFalse(out['local_ok'])
        self.assertIn('本地备份回读失败', out['err'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
