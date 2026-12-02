import hashlib
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from photodup import actions, db, fsutil, queries
from photodup.scan import scan


class ConstantHash:
    """Forces every file into one hash bucket, to test collision handling."""
    def update(self, data): pass
    def hexdigest(self): return '0' * 64


def no_trash(test):
    return lambda p: test.fail('unsafe deletion')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # resolve(): on Windows the temp folder may be a short name (C:\Users\RUNNER~1\...).
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'photos'
        self.root.mkdir()
        self.db = self.base / 'test.sqlite3'
        self.sub = self.root / 'sub'
        self.sub.mkdir()
        for p, b in [('a.HEIC', b'abc'), ('sub/b.heif', b'abc'), ('c.dng', b'xyz'), ('d.jpg', b'xyz'), ('e.png', b'123'),
                     ('f.jpeg', b'longer'), ('g.AAE', b'abc'), ('h.MOV', b'abc')]:
            (self.root / p).write_bytes(b)

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self, hasher=hashlib.sha256, video=False, **kw):
        return scan(self.db, [self.root, self.sub], video, _hasher=hasher, **kw)

    def check_results(self, sid, files, groups, copies, extra):
        with db.connect(self.db) as con:
            self.assertEqual(tuple(queries.summary(con, sid)), (files, groups, copies, extra, 0))
            for g in queries.group_rows(con, sid):
                rows = list(queries.members(con, g['id']))
                self.assertEqual(sum(r['is_reference'] for r in rows), 1)
                self.assertEqual(len({Path(r['path']).read_bytes() for r in rows}), 1)
            self.assertEqual(queries.scan_status(con, sid), 'complete')
            self.assertIsNone(con.execute("SELECT blake3 FROM files WHERE path LIKE '%f.jpeg' AND scan_id=?",
                                          (sid,)).fetchone()[0])

    def metrics(self, sid):
        with db.connect(self.db) as con:
            return dict(queries.metrics(con, sid))

    def group(self, sid):
        with db.connect(self.db) as con:
            gid = next(queries.group_rows(con, sid))['id']
            rows = list(queries.members(con, gid))
        return gid, rows[0], rows[1]


class ScanTests(Base):
    def test_hash_and_history(self):
        a = self.run_scan()
        self.check_results(a, 6, 2, 2, 6)
        b = self.run_scan(video=True)
        self.check_results(b, 7, 2, 3, 9)
        self.assertNotEqual(a, b)
        self.check_results(a, 6, 2, 2, 6)

    def test_forced_collision(self):
        self.check_results(self.run_scan(ConstantHash), 6, 2, 2, 6)

    def test_cancel(self):
        e = threading.Event()
        e.set()
        with self.assertRaises(fsutil.Cancelled):
            scan(self.db, [self.root], cancel=e, _hasher=hashlib.sha256)
        with db.connect(self.db) as con:
            self.assertEqual(con.execute('SELECT status FROM scans').fetchone()[0], 'cancelled')

    def test_changed(self):
        def progress(stage, i, n, p):
            if stage == 'BLAKE3' and i == 0:
                (self.root / 'a.HEIC').write_bytes(b'changed')
        sid = scan(self.db, [self.root], progress=progress, _hasher=hashlib.sha256)
        with db.connect(self.db) as con:
            self.assertEqual(queries.summary(con, sid)['errors'], 1)
            self.assertEqual(queries.summary(con, sid)['groups'], 1)

    def test_incremental_and_full(self):
        a = self.run_scan()
        self.assertEqual(self.metrics(a)['hash_reads'], 5)
        m = self.metrics(self.run_scan())
        self.assertEqual((m['hash_hits'], m['hash_reads'], m['compare_hits'], m['compare_reads']), (5, 0, 2, 0))
        (self.root / 'e.png').write_bytes(b'abc')
        c = self.run_scan()
        m = self.metrics(c)
        self.assertEqual((m['hash_hits'], m['hash_reads']), (4, 1))
        self.check_results(c, 6, 2, 3, 9)
        m = self.metrics(scan(self.db, [self.root], incremental=False, _hasher=hashlib.sha256))
        self.assertEqual((m['hash_hits'], m['compare_hits'], m['hash_reads']), (0, 0, 5))

    def test_missing_folder_is_a_clear_error(self):
        with self.assertRaisesRegex(ValueError, 'не найдена'):
            scan(self.db, [self.base / 'nope'], _hasher=hashlib.sha256)

    def test_symlinked_folder_is_skipped(self):
        try:
            os.symlink(self.sub, self.root / 'link', target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        self.check_results(self.run_scan(), 6, 2, 2, 6)


class PartitionTests(Base):
    def rows(self, *contents):
        rows = []
        for i, data in enumerate(contents):
            p = self.base / f'p{i}.bin'
            p.write_bytes(data)
            st = os.stat(p)
            rows.append(dict(path=str(p), size=st.st_size, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns,
                             dev=fsutil.file_id(st.st_dev), ino=fsutil.file_id(st.st_ino)))
        return rows

    def names(self, classes):
        return [[Path(r['path']).stem for r in c] for c in classes]

    def test_classes_preserve_order(self):
        rows = self.rows(b'aa', b'bb', b'aa', b'bb', b'cc', b'aa')
        self.assertEqual(self.names(fsutil.partition_identical(rows, lambda: None)),
                         [['p0', 'p2', 'p5'], ['p1', 'p3'], ['p4']])

    def test_difference_after_first_block(self):
        same = b'x' * (fsutil.BLOCK + 10)
        rows = self.rows(same, same[:-1] + b'y', same)
        self.assertEqual(self.names(fsutil.partition_identical(rows, lambda: None)), [['p0', 'p2'], ['p1']])

    def test_batches_bigger_than_open_limit(self):
        rows = self.rows(*[b'a', b'b'] * 5)
        classes = fsutil.partition_identical(rows, lambda: None, max_open=3)
        self.assertEqual(self.names(classes), [['p0', 'p2', 'p4', 'p6', 'p8'], ['p1', 'p3', 'p5', 'p7', 'p9']])

    def test_each_file_read_once(self):
        rows = self.rows(b'q', b'q', b'q', b'q')
        with patch.object(fsutil, 'stable_open', wraps=fsutil.stable_open) as opened:
            fsutil.partition_identical(rows, lambda: None)
        self.assertEqual(opened.call_count, 4)


class DeleteTests(Base):
    def test_delete_and_keeper(self):
        sid = self.run_scan()
        gid, a, b = self.group(sid)
        with self.assertRaises(ValueError):
            actions.trash_duplicates(self.db, sid, gid, [a['id']], _trash=lambda p: None)
        actions.set_reference(self.db, sid, gid, b['id'])
        with self.assertRaises(ValueError):
            actions.trash_duplicates(self.db, sid, gid, [a['id']], expected_keeper=a['id'], _trash=lambda p: None)
        dest = self.base / 'trash'
        dest.mkdir()
        r = actions.trash_duplicates(self.db, sid, gid, [a['id']], expected_keeper=b['id'],
                                     _trash=lambda p: Path(p).rename(dest / Path(p).name))
        self.assertEqual(r['moved'], 1)
        self.assertTrue(Path(b['path']).exists())
        self.assertFalse(Path(a['path']).exists())
        with db.connect(self.db) as con:
            self.assertEqual(queries.summary(con, sid)['groups'], 1)
            self.assertEqual(con.execute('SELECT status FROM deletion_log').fetchone()[0], 'moved')
        self.assertEqual(self.metrics(sid)['compare_reads'], 2)

    def test_changed_keeper_or_target(self):
        sid = self.run_scan()
        gid, a, b = self.group(sid)
        Path(a['path']).write_bytes(b'new')
        r = actions.trash_duplicates(self.db, sid, gid, [b['id']], _trash=no_trash(self))
        self.assertEqual(r['failed'], 1)
        self.assertTrue(Path(b['path']).exists())

    def test_trash_failure(self):
        sid = self.run_scan()
        gid, a, b = self.group(sid)

        def fail(p): raise OSError('no trash')
        r = actions.trash_duplicates(self.db, sid, gid, [b['id']], _trash=fail)
        self.assertEqual(r['failed'], 1)
        self.assertTrue(Path(b['path']).exists())
        with db.connect(self.db) as con:
            self.assertEqual(queries.summary(con, sid)['copies'], 2)

    def test_old_scan_blocked(self):
        sid = self.run_scan()
        gid, a, b = self.group(sid)
        self.run_scan()
        with self.assertRaises(ValueError):
            actions.trash_duplicates(self.db, sid, gid, [b['id']], _trash=no_trash(self))

    def test_hardlink_is_not_a_copy(self):
        p = self.root / 'link.jpg'
        try:
            os.link(self.root / 'a.HEIC', p)
        except OSError:
            self.skipTest('hardlinks unavailable')
        sid = self.run_scan()
        self.check_results(sid, 7, 2, 2, 6)
        with db.connect(self.db) as con:
            status = con.execute("SELECT status FROM files WHERE path LIKE '%link.jpg'").fetchone()[0]
        self.assertEqual(status, 'hardlink')

    def test_samefile_guard(self):
        p = self.root / 'link.jpg'
        try:
            os.link(self.root / 'a.HEIC', p)
        except OSError:
            self.skipTest('hardlinks unavailable')
        a, b = fsutil.snapshot(str(self.root / 'a.HEIC')), fsutil.snapshot(str(p))
        with self.assertRaisesRegex(fsutil.Changed, 'физический'):
            actions._verify_copy(a, b, lambda: None)

    def test_fresh_comparison_even_on_cache_hit(self):
        self.run_scan()
        sid = self.run_scan()
        gid, a, b = self.group(sid)
        with patch.object(actions, 'files_identical', return_value=False) as fresh:
            r = actions.trash_duplicates(self.db, sid, gid, [b['id']], _trash=no_trash(self))
            self.assertEqual(r['failed'], 1)
            fresh.assert_called_once()

    def test_uncertain_operation(self):
        sid = self.run_scan()
        gid, a, b = self.group(sid)

        def uncertain(p):
            Path(p).rename(self.base / 'moved')
            raise OSError('operation interrupted')
        r = actions.trash_duplicates(self.db, sid, gid, [b['id']], _trash=uncertain)
        self.assertEqual(r['failed'], 1)
        with db.connect(self.db) as con:
            self.assertEqual(con.execute('SELECT status FROM deletion_log').fetchone()[0], 'pending')
            with self.assertRaises(ValueError):
                actions.require_latest(con, sid)

    def test_busy_database(self):
        with db.exclusive_operation(self.db):
            with self.assertRaises(db.Busy):
                self.run_scan()


class SchemaTests(Base):
    def test_upgrade_of_version_2_0_database(self):
        con = sqlite3.connect(self.db)
        con.executescript(db.BASE_SCHEMA)  # what 2.0 created; user_version stays 0
        con.close()
        sid = self.run_scan()
        with db.connect(self.db) as con:
            self.assertEqual(con.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
            names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn('ix_comparison_key_b', names)
        self.check_results(sid, 6, 2, 2, 6)


class RealBlake3Tests(Base):
    def test_real_blake3_if_available(self):
        try:
            from blake3 import blake3
        except ImportError:
            self.skipTest('BLAKE3 is not installed')
        self.assertEqual(blake3(b'').hexdigest(), 'af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262')
        self.check_results(scan(self.db, [self.root]), 6, 2, 2, 6)


if __name__ == '__main__':
    unittest.main()
