import os, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import backup_system as bs


class CollectSettingsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='nas2115-sysbak-')
        self.tmp = self._tmp.name
        self.snap = os.path.join(self.tmp, 'snap')
        self.vol = os.path.join(self.tmp, 'vol')
        self.sysdir = os.path.join(self.vol, '_sysbackup', 'sys')
        os.makedirs(self.snap, exist_ok=True)
        os.makedirs(self.sysdir, exist_ok=True)
        self._old = (bs.SYSBACKUP_DIR, bs._VOL_ROOT)
        bs.SYSBACKUP_DIR = self.sysdir
        bs._VOL_ROOT = self.vol

    def tearDown(self):
        bs.SYSBACKUP_DIR, bs._VOL_ROOT = self._old
        self._tmp.cleanup()

    def _write(self, base, name, data=b'x', mtime=None):
        os.makedirs(base, exist_ok=True)
        p = os.path.join(base, name)
        with open(p, 'wb') as f:
            f.write(data)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_prefers_daily_export_and_ignores_old_cache(self):
        d1 = self._write(self.sysdir, 'restore.bin', b'new', 2000)
        d2 = self._write(self.sysdir, 'meta.json', b'{}', 2000)
        old_snap = self._write(os.path.join(self.snap, '.cache.trim-sysrestore', 'export'),
                               'old.bin', b'old', 3000)
        old_vol = self._write(os.path.join(self.vol, '.cache.trim-sysrestore', 'export'),
                              'old2.tar.gz', b'old', 3000)
        got = bs.collect_settings(self.snap)
        self.assertEqual(got, [('meta.json', d2), ('restore.bin', d1)])
        names = [n for n, _ in got]
        self.assertNotIn('old.bin', names)
        self.assertNotIn('old2.tar.gz', names)

    def test_falls_back_to_old_cache_when_daily_missing(self):
        old_snap = self._write(os.path.join(self.snap, '.cache.trim-sysrestore', 'export'),
                               'old.bin', b'old', 3000)
        old_vol = self._write(os.path.join(self.vol, '.cache.trim-sysrestore', 'export'),
                              'old2.tar.gz', b'old', 4000)
        got = bs.collect_settings(self.snap)
        self.assertEqual(got, [('old.bin', old_snap), ('old2.tar.gz', old_vol)])

    def test_returns_empty_when_all_missing(self):
        self.assertEqual(bs.collect_settings(self.snap), [])

    def test_max_items_applies_to_fallback(self):
        base = os.path.join(self.snap, '.cache.trim-sysrestore', 'export')
        paths = []
        for i, mt in enumerate((1000, 3000, 2000)):
            paths.append(self._write(base, 'f%d.bin' % i, b'x', mt))
        got = bs.collect_settings(self.snap, max_items=2)
        self.assertEqual(len(got), 2)
        self.assertEqual([n for n, _ in got], ['f1.bin', 'f2.bin'])


if __name__ == '__main__':
    unittest.main()
