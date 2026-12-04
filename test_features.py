"""Tests for the 3.0 features: prefilter, parallel hashing, rename-proof cache, retention,
quarantine / hard links / undo, companions, rules, folders, import check, pixel keys, CLI."""
import hashlib
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from photodup import actions, cli, db, fsutil, plan, queries, settings
from photodup.folders import folder_overlaps, folder_removal, remove_empty_folders
from photodup.imaging import jpeg_pixel_key, png_pixel_key
from photodup.importcheck import copy_missing, import_check
from photodup.scan import scan
from photodup.similar import cluster_hashes

BIG = 300 * 1024  # larger than 2 * PARTIAL_SPAN


def blob(seed, size=BIG):
    out = bytearray()
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(f'{seed}:{counter}'.encode()).digest()
        counter += 1
    return bytes(out[:size])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # resolve(): on Windows the temp folder may be a short name (C:\Users\RUNNER~1\...).
        self.base = Path(self.tmp.name).resolve()
        self.root = self.base / 'photos'
        self.root.mkdir()
        self.db = self.base / 'test.sqlite3'

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, data):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def scan(self, **kw):
        kw.setdefault('_hasher', hashlib.sha256)
        return scan(self.db, [self.root], **kw)

    def metrics(self, sid):
        with db.connect(self.db) as con:
            return dict(queries.metrics(con, sid))

    def summary(self, sid):
        with db.connect(self.db) as con:
            return dict(queries.summary(con, sid))

    def first_group(self, sid):
        with db.connect(self.db) as con:
            gid = next(queries.group_rows(con, sid))['id']
            return gid, [dict(r) for r in queries.members(con, gid)]


class OptimizationTests(Base):
    def test_prefilter_skips_files_with_different_ends(self):
        same = blob('x')
        self.write('a.jpg', same)
        self.write('b.jpg', same)
        self.write('c.jpg', blob('y'))           # same size, different content
        sid = self.scan()
        m = self.metrics(sid)
        self.assertEqual((m['partial_reads'], m['hash_reads']), (3, 2))
        self.assertEqual(self.summary(sid)['groups'], 1)
        with db.connect(self.db) as con:
            status = con.execute("SELECT status FROM files WHERE path LIKE '%c.jpg'").fetchone()[0]
        self.assertEqual(status, 'unique_partial')

    def test_same_ends_different_middle(self):
        a = blob('x')
        b = a[:BIG // 2] + b'Z' + a[BIG // 2 + 1:]
        self.write('a.jpg', a)
        self.write('b.jpg', b)
        self.assertEqual(self.summary(self.scan())['groups'], 0)

    def test_parallel_matches_sequential(self):
        for i in range(6):
            self.write(f'd{i}/x.jpg', blob(i % 3))
        one = self.summary(self.scan(threads=1, incremental=False))
        four = self.summary(self.scan(threads=4, incremental=False))
        self.assertEqual({k: one[k] for k in ('groups', 'copies')}, {k: four[k] for k in ('groups', 'copies')})
        self.assertEqual(four['groups'], 3)

    def test_cache_survives_rename(self):
        self.write('a.jpg', b'same')
        p = self.write('b.jpg', b'same')
        self.scan()
        p.rename(self.root / 'renamed.jpg')
        m = self.metrics(self.scan())
        self.assertEqual((m['hash_reads'], m['identity_hits']), (0, 1))

    def test_history_retention_keeps_log(self):
        self.write('a.jpg', b'same')
        self.write('b.jpg', b'same')
        sids = [self.scan(keep_scans=2) for _ in range(4)]
        with db.connect(self.db) as con:
            left = [r['id'] for r in queries.history(con)]
            self.assertEqual(left, sids[-1:-3:-1])
            self.assertEqual(con.execute('SELECT COUNT(DISTINCT scan_id) FROM files').fetchone()[0], 2)

    def test_garbage_collection(self):
        self.write('a.jpg', b'same')
        p = self.write('b.jpg', b'same')
        self.scan()
        p.unlink()
        self.scan()
        with db.connect(self.db) as con:
            paths = [r[0] for r in con.execute('SELECT path FROM hash_cache')]
            self.assertFalse(any(x.endswith('b.jpg') for x in paths))
            self.assertEqual(con.execute('SELECT COUNT(*) FROM comparison_cache').fetchone()[0], 0)

    def test_auto_threads_never_crashes(self):
        self.assertIn(fsutil.auto_threads([str(self.root)]), (1, 4))


class ActionTests(Base):
    def setUp(self):
        super().setUp()
        self.keep = self.write('keep/IMG_1.HEIC', b'photo')
        self.copy = self.write('copy/IMG_1.HEIC', b'photo')
        self.qdir = self.base / 'quarantine'

    def run_action(self, action, **kw):
        sid = self.scan()
        gid, rows = self.first_group(sid)
        keeper = next(r for r in rows if r['path'] == str(self.keep))
        actions.set_reference(self.db, sid, gid, keeper['id'])
        target = next(r for r in rows if r['path'] == str(self.copy))
        return sid, actions.trash_duplicates(self.db, sid, gid, [target['id']], action=action,
                                             quarantine_dir=str(self.qdir), **kw)

    def test_quarantine_and_undo(self):
        sid, r = self.run_action('quarantine')
        self.assertEqual(r['moved'], 1)
        self.assertFalse(self.copy.exists())
        moved = list(self.qdir.rglob('IMG_1.HEIC'))
        self.assertEqual(len(moved), 1)
        u = actions.undo_batch(self.db, r['batch'])
        self.assertEqual(u['restored'], 1)
        self.assertEqual(self.copy.read_bytes(), b'photo')

    def test_remove_the_kept_file(self):
        # «Убрать оставляемый»: the copy becomes the kept file and the former one goes, in one step
        sid = self.scan()
        gid, rows = self.first_group(sid)
        keeper = next(r for r in rows if r['path'] == str(self.keep))
        heir = next(r for r in rows if r['path'] == str(self.copy))
        actions.set_reference(self.db, sid, gid, keeper['id'])
        r = actions.apply_plan(self.db, sid, [(gid, heir['id'], [keeper['id']])], action='quarantine',
                               quarantine_dir=str(self.qdir))
        self.assertEqual((r['moved'], r['failed'], r['skipped_groups']), (1, 0, 0))
        self.assertFalse(self.keep.exists())
        self.assertEqual(self.copy.read_bytes(), b'photo')
        self.assertEqual(self.summary(sid)['groups'], 0)

    def test_hardlink_and_undo(self):
        try:
            os.link(self.keep, self.base / 'probe')
        except OSError:
            self.skipTest('hardlinks unavailable')
        sid, r = self.run_action('hardlink')
        self.assertEqual(r['moved'], 1)
        self.assertTrue(os.path.samefile(self.keep, self.copy))
        self.assertEqual(self.summary(sid)['groups'], 0)
        actions.undo_batch(self.db, r['batch'])
        self.assertFalse(os.path.samefile(self.keep, self.copy))
        self.assertEqual(self.copy.read_bytes(), b'photo')

    def test_companions_move_with_identical_twin(self):
        self.write('keep/IMG_1.MOV', b'video')
        self.write('copy/IMG_1.MOV', b'video')
        self.write('keep/IMG_1.AAE', b'edit')
        self.write('copy/IMG_1.AAE', b'edit')
        _, r = self.run_action('quarantine')
        self.assertEqual((r['moved'], r['companions']), (1, 2))
        self.assertEqual(sorted(p.name for p in (self.root / 'copy').iterdir()), [])
        self.assertTrue((self.root / 'keep/IMG_1.MOV').exists())

    def test_moved_companion_leaves_its_group(self):
        self.write('keep/IMG_1.MOV', b'video')
        self.write('copy/IMG_1.MOV', b'video')
        sid, r = self.run_action('quarantine', )
        self.assertEqual(r['companions'], 1)
        self.assertEqual(self.summary(sid)['groups'], 0)  # the MOV group lost its moved member

    def test_copy_with_unique_live_video_is_skipped(self):
        self.write('copy/IMG_1.MOV', b'only copy of the video')
        _, r = self.run_action('quarantine')
        self.assertEqual((r['moved'], r['failed']), (0, 1))
        self.assertTrue(self.copy.exists())

    def test_companions_can_be_disabled(self):
        self.write('copy/IMG_1.MOV', b'only copy of the video')
        _, r = self.run_action('quarantine', companions=False)
        self.assertEqual(r['moved'], 1)
        self.assertTrue((self.root / 'copy/IMG_1.MOV').exists())

    def test_remove_similar_checks_signature(self):
        other = self.write('other.jpg', b'other')
        st = os.stat(other)
        entry = dict(path=str(other), size=st.st_size, mtime_ns=st.st_mtime_ns, ino=fsutil.file_id(st.st_ino))
        other.write_bytes(b'changed!')
        r = actions.remove_files(self.db, 0, [entry], str(self.keep), action='quarantine', quarantine_dir=str(self.qdir))
        self.assertEqual(r['failed'], 1)
        self.assertTrue(other.exists())
        with self.assertRaises(ValueError):
            actions.remove_files(self.db, 0, [entry], str(self.keep), action='hardlink')


class PlanTests(Base):
    def test_rules_pick_keeper(self):
        self.write('Archive/2019/a.jpg', b'one')
        self.write('Downloads/a.jpg', b'one')
        self.write('Downloads/a (1).jpg', b'one')
        self.write('x/b copy.jpg', b'two')
        self.write('x/y/b.jpg', b'two')
        sid = self.scan()
        rules = plan.Rules(keep_folders=[str(self.root / 'Archive')])
        with db.connect(self.db) as con:
            items = {Path(it.keeper['path']).name: it for it in plan.build_plan(con, sid, rules)}
        self.assertEqual(set(items), {'a.jpg', 'b.jpg'})
        self.assertIn('Archive', items['a.jpg'].keeper['path'])
        self.assertEqual(len(items['a.jpg'].targets), 2)

    def test_apply_plan(self):
        self.write('Archive/a.jpg', b'one')
        self.write('Downloads/a.jpg', b'one')
        sid = self.scan()
        rules = plan.Rules(keep_folders=[str(self.root / 'Archive')])
        with db.connect(self.db) as con:
            items = plan.plan_items(plan.build_plan(con, sid, rules))
        r = actions.apply_plan(self.db, sid, items, action='quarantine', quarantine_dir=str(self.base / 'q'))
        self.assertEqual(r['moved'], 1)
        self.assertTrue((self.root / 'Archive/a.jpg').exists())
        self.assertFalse((self.root / 'Downloads/a.jpg').exists())

    def test_copy_name_detection(self):
        self.assertTrue(plan.looks_like_copy('IMG_1 (2).jpg'))
        self.assertTrue(plan.looks_like_copy('Фото — копия.jpg'))
        self.assertFalse(plan.looks_like_copy('IMG_1234.jpg'))


class FolderAndImportTests(Base):
    def test_folder_overlap(self):
        for i in range(3):
            self.write(f'Photos/{i}.jpg', f'p{i}'.encode())
            self.write(f'Backup/{i}.jpg', f'p{i}'.encode())
        self.write('Photos/only.jpg', b'only')
        sid = self.scan()
        with db.connect(self.db) as con:
            o = {(Path(x.folder).name, Path(x.other).name): x for x in folder_overlaps(con, sid)}
        self.assertEqual(o[('Backup', 'Photos')].percent, 100.0)
        self.assertNotIn(('Photos', 'Backup'), o)                 # each pair of folders once
        examples = o[('Backup', 'Photos')].examples               # tooltip: the copies, full paths
        self.assertEqual([Path(p).parent.name for p in examples], ['Photos'] * 3)

    def test_folder_overlap_names_the_copy_folder_itself(self):
        # Copies in two subfolders of S, none in S itself: S must never show up as «Её копии лежат в».
        for name in ('S/A', 'S/A — копия', 'S/A — копия (2)'):
            for i in range(2):
                self.write(f'{name}/{i}.jpg', f'p{i}'.encode())
        sid = self.scan()
        with db.connect(self.db) as con:
            rows = folder_overlaps(con, sid)
        s = str(self.root / 'S')
        self.assertEqual(len(rows), 3)                            # A–копия, A–копия (2), копия–копия (2)
        self.assertNotIn(s, {r.other for r in rows} | {r.folder for r in rows})
        self.assertEqual(len({frozenset((r.folder, r.other)) for r in rows}), 3)

    def test_remove_folder_keeps_files_without_copies(self):
        for i in range(3):
            self.write(f'Photos/{i}.jpg', f'p{i}'.encode())
            self.write(f'Backup/{i}.jpg', f'p{i}'.encode())
            self.write(f'Backup/sub/{i}.jpg', f'p{i}'.encode())   # subfolder: a row of its own
        self.write('Old/0.jpg', b'p0')
        self.write('Old/unique.jpg', b'unique')
        sid = self.scan()
        photos, backup, old = (str(self.root / n) for n in ('Photos', 'Backup', 'Old'))
        with db.connect(self.db) as con:
            items, left = folder_removal(con, sid, [(backup, photos), (old, photos)])
        targets = {i for _, _, t in items for i in t}
        with db.connect(self.db) as con:
            paths = {r[0]: r[1] for r in con.execute('SELECT id, path FROM files WHERE scan_id=?', (sid,))}
        self.assertEqual(sorted(os.path.relpath(paths[i], self.root) for i in targets),
                         sorted([os.path.join('Backup', f'{i}.jpg') for i in range(3)] + [os.path.join('Old', '0.jpg')]))
        self.assertEqual(left, {backup: 0, old: 1})
        for _, keeper, _ in items:
            self.assertEqual(os.path.dirname(paths[keeper]), photos)
        r = actions.apply_plan(self.db, sid, items, action='quarantine', quarantine_dir=str(self.base / 'q'))
        self.assertEqual((r['moved'], r['failed']), (4, 0))
        self.assertEqual(remove_empty_folders([backup, old]), [])          # Backup still holds "sub"
        self.assertTrue((self.root / 'Old/unique.jpg').exists())
        self.assertTrue(all((self.root / f'Photos/{i}.jpg').exists() for i in range(3)))
        os.rename(self.root / 'Backup/sub', self.base / 'sub')
        self.assertEqual(remove_empty_folders([backup]), [backup])
        self.assertFalse(os.path.exists(backup))

    def test_remove_both_ways_never_removes_every_copy(self):
        self.write('A/x.jpg', b'same')
        self.write('B/x.jpg', b'same')
        sid = self.scan()
        a, b = str(self.root / 'A'), str(self.root / 'B')
        with db.connect(self.db) as con:
            items, _ = folder_removal(con, sid, [(a, b), (b, a)])
        self.assertEqual(items, [])

    def test_import_check_and_copy(self):
        self.write('2024/a.jpg', b'archived')
        card = self.base / 'card'
        (card / 'DCIM').mkdir(parents=True)
        (card / 'DCIM/a.jpg').write_bytes(b'archived')
        (card / 'DCIM/b.jpg').write_bytes(b'new photo')
        (card / 'DCIM/c.jpg').write_bytes(b'archiveX')  # same size as a.jpg, other content
        r = import_check(self.db, str(card), [str(self.root)], _hasher=hashlib.sha256)
        self.assertEqual([Path(s).name for s, _ in r.found], ['a.jpg'])
        self.assertEqual(sorted(Path(m['path']).name for m in r.missing), ['b.jpg', 'c.jpg'])
        dest = self.base / 'import'
        done, failed = copy_missing([m['path'] for m in r.missing], str(card), str(dest))
        self.assertEqual((len(done), failed), (2, []))
        self.assertEqual((dest / 'DCIM/b.jpg').read_bytes(), b'new photo')
        done, _ = copy_missing([str(card / 'DCIM/b.jpg')], str(card), str(dest))
        self.assertTrue(done[0][1].endswith('b (2).jpg'))  # never overwrites


def _jpeg(app1, scan_data):
    seg = lambda m, body: b'\xff' + bytes([m]) + struct.pack('>H', len(body) + 2) + body
    return (b'\xff\xd8' + seg(0xE1, app1) + seg(0xDB, b'\x00' * 65) + seg(0xC0, b'\x08\x00\x10\x00\x10\x01\x01\x11\x00')
            + seg(0xDA, b'\x01\x01\x00\x00\x3f\x00') + scan_data + b'\xff\xd9')


def _png(text, idat):
    chunk = lambda t, d: struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', b'\x00\x00\x00\x01\x00\x00\x00\x01\x08\x00\x00\x00\x00')
            + chunk(b'tEXt', text) + chunk(b'IDAT', idat) + chunk(b'IEND', b''))


class ImageKeyTests(unittest.TestCase):
    def test_jpeg_metadata_ignored(self):
        a = jpeg_pixel_key(_jpeg(b'Exif\x00\x00one', b'\x12\x34\xff\x00\x56'))
        b = jpeg_pixel_key(_jpeg(b'Exif\x00\x00another camera', b'\x12\x34\xff\x00\x56'))
        c = jpeg_pixel_key(_jpeg(b'Exif\x00\x00one', b'\x12\x35\xff\x00\x56'))
        self.assertIsNotNone(a)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_png_metadata_ignored(self):
        idat = zlib.compress(b'\x00\x80')
        self.assertEqual(png_pixel_key(_png(b'Comment\x00one', idat)), png_pixel_key(_png(b'Comment\x00two', idat)))
        self.assertNotEqual(png_pixel_key(_png(b'x', idat)), png_pixel_key(_png(b'x', zlib.compress(b'\x00\x81'))))

    def test_clustering(self):
        items = [{'path': 'a', 'dhash': '0' * 16}, {'path': 'b', 'dhash': '0' * 15 + '7'},
                 {'path': 'c', 'dhash': 'f' * 16}]
        clusters = cluster_hashes(items, 3)
        self.assertEqual([[m['path'] for m in c] for c in clusters], [['a', 'b']])
        self.assertEqual(cluster_hashes(items, 2), [])


class SettingsAndCliTests(Base):
    def test_settings_roundtrip(self):
        with db.connect(self.db) as con:
            settings.save(con, keep_scans=3, rules={'keep_folders': ['D:/x'], 'remove_folders': [], 'prefer': []})
        with db.connect(self.db) as con:
            cfg = settings.load(con)
        self.assertEqual(cfg['keep_scans'], 3)
        self.assertEqual(cfg['rules']['keep_folders'], ['D:/x'])
        self.assertEqual(cfg['action'], 'trash')

    def test_cli_plan_is_dry_run(self):
        self.write('a/x.jpg', b'same')
        self.write('b/x.jpg', b'same')
        self.scan()
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(['--db', str(self.db), '--quiet', 'plan', '--keep-folder', str(self.root / 'a')])
        self.assertEqual(code, 0)
        self.assertIn('пробный запуск', out.getvalue())
        self.assertTrue((self.root / 'b/x.jpg').exists())

    def test_cli_history_json(self):
        self.write('a.jpg', b'x')
        self.scan()
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(['--db', str(self.db), '--json', 'history'])
        self.assertEqual(json.loads(out.getvalue())[0]['status'], 'complete')


class WindowsStatTests(Base):
    """On Windows os.fstat puts the metadata change time into st_ctime, os.stat the creation time."""

    def fake_fstat(self, shift):
        """os.fstat as Windows reports it: st_ctime unlike os.stat, the path's ctime in st_birthtime.

        The path value is looked up by file identity, so the fake behaves the same on Linux and on
        real Windows (where os.fstat already differs from os.stat).
        """
        real = os.fstat
        path_ctime = {}
        for p in self.root.rglob('*'):
            st = os.stat(p)
            path_ctime[st.st_dev, st.st_ino] = st.st_ctime_ns

        def fstat(fd):
            st = real(fd)
            fields = {k: getattr(st, k) for k in dir(st) if k.startswith('st_')}
            fields['st_birthtime_ns'] = path_ctime[st.st_dev, st.st_ino]
            fields['st_ctime_ns'] = fields['st_birthtime_ns'] + shift
            return SimpleNamespace(**fields)
        return mock.patch.object(fsutil.os, 'fstat', fstat)

    def test_ctime_mismatch_between_stat_and_fstat_is_tolerated(self):
        self.write('a/x.jpg', blob(1))
        self.write('b/x.jpg', blob(1))
        with self.fake_fstat(12345):
            summary = self.summary(self.scan(incremental=False))
        self.assertEqual((summary['groups'], summary['errors']), (1, 0))

    def test_real_change_is_still_detected(self):
        p = self.write('a/x.jpg', blob(1))
        row = fsutil.snapshot(str(p))
        row['mtime_ns'] += 1
        with self.assertRaises(fsutil.Changed):
            fsutil.digest(row, lambda: None, hashlib.sha256)

    def test_unrelated_ctime_is_rejected(self):
        p = self.write('a/x.jpg', blob(1))
        row = fsutil.snapshot(str(p))
        row['ctime_ns'] += 7
        with self.fake_fstat(12345), mock.patch.object(fsutil, 'check_path', lambda r: None):
            with self.assertRaises(fsutil.Changed):
                fsutil.digest(row, lambda: None, hashlib.sha256)


class _BigIds:
    """A stat result whose st_dev / st_ino do not fit SQLite's signed 64-bit INTEGER, as on Windows
    with ReFS (128-bit file IDs) or 64-bit volume serial numbers."""

    def __init__(self, st):
        self._st = st

    def __getattr__(self, name):
        value = getattr(self._st, name)
        if name == 'st_ino':
            return value + (1 << 100)
        if name == 'st_dev':
            return value + (1 << 63)
        return value

    def __getitem__(self, i):
        return self._st[i]


class BigFileIdMixin:
    def setUp(self):
        super().setUp()
        self._patchers = []
        for name in ('stat', 'lstat', 'fstat'):
            real = getattr(os, name)
            patcher = mock.patch.object(os, name, lambda *a, _real=real, **kw: _BigIds(_real(*a, **kw)))
            patcher.start()
            self._patchers.append(patcher)

    def tearDown(self):
        # Restore os.stat before the temporary folder is removed: shutil.rmtree compares stats.
        for patcher in self._patchers:
            patcher.stop()
        super().tearDown()


class BigFileIdActionTests(BigFileIdMixin, ActionTests):
    """Every action test again, with file IDs that overflow SQLite INTEGER."""


class BigFileIdScanTests(BigFileIdMixin, Base):
    def test_scan_cache_and_hardlinks(self):
        self.write('a/x.jpg', blob(1))
        self.write('b/x.jpg', blob(1))
        try:
            os.link(self.root / 'a/x.jpg', self.root / 'a/z_link.jpg')
        except OSError:
            self.skipTest('hardlinks unavailable')
        first = self.summary(self.scan())
        self.assertEqual((first['groups'], first['copies'], first['errors']), (1, 1, 0))
        with db.connect(self.db) as con:
            ids = con.execute('SELECT dev, ino FROM files').fetchall()
            status = con.execute("SELECT status FROM files WHERE path LIKE '%z_link.jpg'").fetchone()[0]
        self.assertTrue(all(-(1 << 63) <= v < (1 << 63) for row in ids for v in row))
        self.assertEqual(status, 'hardlink')
        second = self.scan()
        with db.connect(self.db) as con:
            m = queries.metrics(con, second)
        self.assertEqual(m['hash_reads'], 0)

    def test_file_id_mapping(self):
        self.assertEqual(fsutil.file_id(12345), 12345)
        self.assertEqual(fsutil.file_id((1 << 64) - 1), -1)
        wide = fsutil.file_id((1 << 100) + 7)
        self.assertTrue(-(1 << 63) <= wide < (1 << 63))
        self.assertEqual(wide, fsutil.file_id((1 << 100) + 7))
        self.assertNotEqual(wide, fsutil.file_id((1 << 100) + 8))


class PathAliasTests(Base):
    """Folders given in another form than the scanned paths (Windows short names such as
    C:\\Users\\RUNNER~1, junctions, symlinks) must still match. A symlink stands in for the alias."""

    def alias(self):
        link = self.base.parent / (self.base.name + '_alias')
        try:
            os.symlink(self.base, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks unavailable')
        self.addCleanup(os.unlink, link)
        return link

    def test_rule_folder_given_through_alias(self):
        alias = self.alias()
        older = self.write('Downloads/a.jpg', b'one')
        self.write('Archive/2019/deep/a.jpg', b'one')
        os.utime(older, ns=(1_000_000_000, 1_000_000_000))  # without the rule, Downloads would win
        sid = self.scan()
        rules = plan.Rules(keep_folders=[str(alias / 'photos' / 'Archive')])
        with db.connect(self.db) as con:
            [item] = plan.build_plan(con, sid, rules)
        self.assertIn('Archive', item.keeper['path'])

    def test_copy_with_source_and_dest_through_alias(self):
        alias = self.alias()
        card = self.base / 'card'
        self.write('../card/DCIM/b.jpg', b'new photo')
        done, failed = copy_missing([str(card / 'DCIM/b.jpg')], str(alias / 'card'), str(alias / 'import'))
        self.assertEqual((len(done), failed), (1, []))
        self.assertEqual((self.base / 'import/DCIM/b.jpg').read_bytes(), b'new photo')

    def test_file_outside_source_is_not_copied(self):
        outside = self.write('elsewhere/x.jpg', b'x')
        (self.base / 'card').mkdir()
        done, failed = copy_missing([str(outside)], str(self.base / 'card'), str(self.base / 'import'))
        self.assertEqual((done, len(failed)), ([], 1))
        self.assertEqual(sorted(p for p in self.base.rglob('*') if p.is_file() and p.suffix == '.jpg'), [outside])


class BuildTrimTests(unittest.TestCase):
    """tools/pyi_trim.py decides what the exe carries; keep what the program loads, drop the rest."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('pyi_trim', Path(__file__).parent / 'tools' / 'pyi_trim.py')
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)

    def test_needed_parts_stay(self):
        for dest in ('PySide6\\Qt6Core.dll', 'PySide6\\Qt6Gui.dll', 'PySide6\\Qt6Widgets.dll',
                     'PySide6\\QtWidgets.pyd', 'PySide6\\pyside6.abi3.dll', 'shiboken6\\shiboken6.abi3.dll',
                     'PySide6\\plugins\\platforms\\qwindows.dll', 'PySide6\\plugins\\platforms\\qoffscreen.dll',
                     'PySide6\\plugins\\styles\\qmodernwindowsstyle.dll', 'PySide6\\MSVCP140.dll',
                     'python315.dll', 'PIL\\_imaging.cp315-win_amd64.pyd', 'pillow_heif\\_pillow_heif.pyd',
                     'pywin32_system32\\pythoncom315.dll'):
            self.assertTrue(self.mod.keep(dest), dest)

    def test_unused_parts_go(self):
        for dest in ('PySide6\\opengl32sw.dll', 'PySide6\\d3dcompiler_47.dll', 'PySide6\\Qt6Pdf.dll',
                     'PySide6\\Qt6Network.dll', 'PySide6\\Qt6Svg.dll', 'PySide6\\Qt6Qml.dll',
                     'PySide6\\Qt6VirtualKeyboard.dll', 'PySide6\\translations\\qtbase_ru.qm',
                     'PySide6\\plugins\\imageformats\\qjpeg.dll', 'PySide6\\plugins\\iconengines\\qsvgicon.dll',
                     'PySide6\\plugins\\platforminputcontexts\\qtvirtualkeyboardplugin.dll',
                     'PySide6\\plugins\\tls\\qschannelbackend.dll', 'PySide6\\plugins\\platforms\\qdirect2d.dll'):
            self.assertFalse(self.mod.keep(dest), dest)

    def load_tool(self, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / 'tools' / f'{name}.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_x265_stub_is_a_dll_exporting_zero_functions(self):
        stub = self.load_tool('x265_stub')
        data = stub.build_stub('libx265-217-abc.dll', ['x265_cleanup', 'x265_api_get_217'])
        self.assertEqual(data[:2], b'MZ')
        self.assertEqual(stub.pe_exports(data), ['x265_api_get_217', 'x265_cleanup'])
        self.assertEqual(stub.pe_imports(data), {})
        for i in range(2):                     # code at file offset 0x200, 16 bytes per function
            self.assertEqual(data[0x200 + 16 * i:0x200 + 16 * i + 3], b'\x31\xC0\xC3')

    def test_x265_stub_only_for_known_imports(self):
        stub = self.load_tool('x265_stub')
        heif = self.tmp_file('libheif-1.dll', b'MZ')
        x265 = self.tmp_file('libx265-217-abc.dll', b'MZ' + b'\0' * 4096)
        toc = [('libheif-1.dll', heif, 'BINARY'), ('libx265-217-abc.dll', x265, 'BINARY'),
               ('python315.dll', heif, 'BINARY')]
        work = str(Path(heif).parent / 'stub')
        with mock.patch.object(stub, 'pe_imports', return_value={'libx265-217-abc.dll': ['x265_api_get_217', 'x265_cleanup']}):
            new = stub.stub_x265(toc, work, log=lambda m: None)
        self.assertNotEqual(new[1][1], x265)
        self.assertEqual((new[0], new[2]), (toc[0], toc[2]))
        self.assertEqual(stub.pe_exports(Path(new[1][1]).read_bytes()), ['x265_api_get_217', 'x265_cleanup'])
        with mock.patch.object(stub, 'pe_imports',
                               return_value={'libx265-217-abc.dll': ['x265_api_get_217', 'x265_encoder_open_217']}):
            self.assertIs(stub.stub_x265(toc, work, log=lambda m: None), toc)

    def tmp_file(self, name, data):
        folder = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, folder, True)
        path = os.path.join(folder, name)
        with open(path, 'wb') as f:
            f.write(data)
        return path

    def test_avif_skipped_without_codec(self):
        from photodup import imaging
        import sys
        features = SimpleNamespace(check=lambda name: name != 'avif')
        fake_pil = SimpleNamespace(features=features)
        with mock.patch.object(imaging, '_decodable', None), \
                mock.patch.dict(sys.modules, {'PIL': fake_pil, 'PIL.features': features}):
            self.assertNotIn('avif', imaging.decodable_ext())
            self.assertIn('heic', imaging.decodable_ext())

    def test_trim_keeps_toc_shape(self):
        toc = [('PySide6\\Qt6Core.dll', 'C:/x/Qt6Core.dll', 'BINARY'), ('PySide6\\opengl32sw.dll', 'C:/x/o.dll', 'BINARY')]
        self.assertEqual(self.mod.trim(toc), toc[:1])


def _tiff_with_preview(jpeg, orientation=6):
    """A minimal TIFF-based 'RAW': IFD0 with orientation and an embedded JPEG preview (0x201/0x202)."""
    entries = [(0x112, 3, 1, orientation), (0x201, 4, 1, 0), (0x202, 4, 1, len(jpeg))]
    ifd_size = 2 + 12 * len(entries) + 4
    offset = 8 + ifd_size
    entries[1] = (0x201, 4, 1, offset)
    out = b'II*\x00' + struct.pack('<I', 8) + struct.pack('<H', len(entries))
    for tag, typ, cnt, val in entries:
        out += struct.pack('<HHII', tag, typ, cnt, val)
    return out + struct.pack('<I', 0) + jpeg


class SettingsResetTests(Base):
    def test_reset_keeps_scans_and_journal(self):
        self.write('a/x.jpg', b'same')
        self.write('b/x.jpg', b'same')
        sid = self.scan()
        with db.connect(self.db) as con:
            settings.save(con, theme='dark', min_size=1, roots=['C:/Фото'], ui={'geometry': 'x'})
        with db.connect(self.db) as con:
            settings.reset(con)
        with db.connect(self.db) as con:
            self.assertEqual(settings.load(con), settings.DEFAULTS)
            self.assertEqual(queries.latest_complete(con), sid)
        self.assertEqual(self.summary(sid)['groups'], 1)


class PreviewAndViewTests(Base):
    def test_raw_preview_is_found_and_rotated(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is not installed')
        from photodup import imaging
        buf = io.BytesIO()
        Image.new('RGB', (64, 32), (200, 30, 30)).save(buf, 'JPEG')
        raw = self.write('cam/IMG_1.NEF', _tiff_with_preview(buf.getvalue()))
        self.assertEqual(imaging.embedded_jpeg(str(raw)), buf.getvalue())
        img, facts = imaging.preview(str(raw), (100, 100))
        self.assertEqual(img.size, (32, 64))          # orientation 6: rotated to portrait

    def test_photo_facts(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is not installed')
        from photodup import imaging
        im = Image.new('RGB', (80, 60))
        exif = Image.Exif()
        exif[271], exif[272] = 'Canon', 'Canon EOS R6'
        exif[306] = '2024:05:12 14:02:33'
        path = self.root / 'a.jpg'
        im.save(path, exif=exif)
        img, facts = imaging.preview(str(path), (40, 40))
        self.assertEqual(facts, {'resolution': (80, 60), 'taken': '2024:05:12 14:02:33', 'camera': 'Canon EOS R6'})
        self.assertEqual(img.size, (40, 30))

    def test_min_size_skips_small_files(self):
        self.write('a/small.jpg', b'x' * 100)
        self.write('b/small.jpg', b'x' * 100)
        self.write('a/big.jpg', b'y' * 3000)
        self.write('b/big.jpg', b'y' * 3000)
        sid = self.scan(min_size=1024)
        self.assertEqual((self.summary(sid)['files'], self.summary(sid)['groups']), (2, 1))

    def test_group_order_and_kind(self):
        self.write('a/zz.jpg', b'1' * 10)
        self.write('b/zz.jpg', b'1' * 10)
        self.write('c/zz.jpg', b'1' * 10)
        self.write('a/aa.dng', b'2' * 40)
        self.write('b/aa.dng', b'2' * 40)
        sid = self.scan()
        with db.connect(self.db) as con:
            names = lambda **kw: [Path(r['reference']).name for r in queries.group_rows(con, sid, **kw)]
            self.assertEqual(names(), ['aa.dng', 'zz.jpg'])          # more waste first
            self.assertEqual(names(order='copies'), ['zz.jpg', 'aa.dng'])
            self.assertEqual(names(order='name'), ['aa.dng', 'zz.jpg'])
            # a click on a column title reverses the natural direction
            self.assertEqual(names(descending=False), ['zz.jpg', 'aa.dng'])         # less waste first
            self.assertEqual(names(order='copies', descending=False), ['aa.dng', 'zz.jpg'])
            self.assertEqual(names(order='name', descending=True), ['zz.jpg', 'aa.dng'])
            self.assertEqual(queries.GROUP_ORDERS['waste'], '(COUNT(*)-1)*g.size DESC, g.id')
            self.assertEqual(names(kind='raw'), ['aa.dng'])
            self.assertEqual(names(kind='photo'), ['zz.jpg'])
            self.assertEqual(names(kind='video'), [])

    def test_journal_csv(self):
        self.write('a/x.jpg', b'same')
        self.write('b/=x.jpg', b'same')
        sid = self.scan()
        gid, members = self.first_group(sid)
        keeper = next(m for m in members if m['is_reference'])
        copy = next(m for m in members if not m['is_reference'])
        actions.trash_duplicates(self.db, sid, gid, [copy['id']], expected_keeper=keeper['id'],
                                 action='quarantine', quarantine_dir=str(self.base / 'q'))
        out = self.base / 'journal.csv'
        with db.connect(self.db) as con:
            n = queries.export_journal_csv(con, out)
        rows = out.read_text(encoding='utf-8-sig').splitlines()
        self.assertEqual(n, 1)
        self.assertEqual(rows[0].split(';'), queries.JOURNAL_HEADER)
        cells = rows[1].split(';')
        self.assertEqual(cells[1:3], ['В карантин', 'Выполнено'])
        self.assertEqual(cells[3], copy['path'])
        self.assertEqual(queries._cell('=SUM(A1)'), "'=SUM(A1)")      # no formulas from file names


# --- «Смена даты» ----------------------------------------------------------------------------

def exif_jpeg(taken, offset=None, subsec=None, body=b'pixels'):
    """Minimal JPEG whose APP1 holds IFD0 -> Exif IFD with DateTimeOriginal (+ offset, subseconds)."""
    tags = [(0x9003, taken.encode() + b'\x00')]
    if offset:
        tags.append((0x9011, offset.encode() + b'\x00'))
    if subsec:
        tags.append((0x9291, subsec.encode() + b'\x00'))
    ifd0_at = 8
    exif_at = ifd0_at + 2 + 12 + 4
    data_at = exif_at + 2 + 12 * len(tags) + 4
    tiff = b'II*\x00' + struct.pack('<I', ifd0_at)
    tiff += struct.pack('<H', 1) + struct.pack('<HHII', 0x8769, 4, 1, exif_at) + b'\x00' * 4
    entries, blobs, at = b'', b'', data_at
    for tag, value in tags:
        if len(value) <= 4:
            entries += struct.pack('<HHI', tag, 2, len(value)) + value.ljust(4, b'\x00')
        else:
            entries += struct.pack('<HHII', tag, 2, len(value), at)
            blobs += value
            at += len(value)
    tiff += struct.pack('<H', len(tags)) + entries + b'\x00' * 4 + blobs
    app1 = b'Exif\x00\x00' + tiff
    return (b'\xff\xd8' + b'\xff\xe0' + struct.pack('>H', 16) + b'JFIF\x00' + b'\x00' * 9 +
            b'\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1 +
            b'\xff\xda' + struct.pack('>H', 2) + body + b'\xff\xd9')


def box(kind, payload):
    return struct.pack('>I', len(payload) + 8) + kind + payload


def mp4(seconds_since_1904=None, apple=None, timescale=0, duration=0):
    """Tiny MP4: ftyp, mdat, then moov with mvhd and optionally Apple's creationdate key."""
    children = b''
    if seconds_since_1904 is not None:
        children += box(b'mvhd', b'\x00\x00\x00\x00' + struct.pack('>IIII', seconds_since_1904, 0, timescale, duration)
                        + b'\x00' * 80)
    if apple:
        key = b'com.apple.quicktime.creationdate'
        keys = box(b'keys', b'\x00' * 4 + struct.pack('>I', 1) + struct.pack('>I', len(key) + 8) + b'mdta' + key)
        item = box(struct.pack('>I', 1), box(b'data', struct.pack('>II', 1, 0) + apple.encode()))
        children += box(b'meta', box(b'hdlr', b'\x00' * 24) + keys + box(b'ilst', item))
    return box(b'ftyp', b'qt  \x00\x00\x00\x00') + box(b'mdat', b'\x00' * 64) + box(b'moov', children)


class DateSourceTests(unittest.TestCase):
    def test_exif_date_with_offset_and_subseconds(self):
        from photodup import dates
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'a.jpg'
            p.write_bytes(exif_jpeg('2021:06:15 10:20:30', '+03:00', '25'))
            when = dates.exif_taken(str(p))
            self.assertEqual(when.isoformat(), '2021-06-15T10:20:30.250000+03:00')
            self.assertEqual(dates.to_ns(when), (1623741630 * 10 ** 9) + 250_000_000)
            p.write_bytes(exif_jpeg('2021:06:15 10:20:30'))
            when = dates.exif_taken(str(p))
            self.assertIsNone(when.tzinfo)                    # local time of this computer
            self.assertEqual(dates.shooting_date(str(p)).source, 'exif')
            p.write_bytes(exif_jpeg('0000:00:00 00:00:00'))
            self.assertIsNone(dates.exif_taken(str(p)))

    def test_video_dates(self):
        from photodup import dates
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'v.mp4'
            seconds = 2082844800 + 1623752430                 # 1904 -> 1970, then 2021-06-15 10:20:30 UTC
            p.write_bytes(mp4(seconds))
            self.assertEqual(dates.video_taken(str(p)).isoformat(), '2021-06-15T10:20:30+00:00')
            p.write_bytes(mp4(seconds, apple='2021-06-15T13:20:30+0300'))
            when = dates.video_taken(str(p))
            self.assertEqual(when.isoformat(), '2021-06-15T13:20:30+03:00')
            self.assertEqual(dates.to_ns(when), 1623752430 * 10 ** 9)
            p.write_bytes(mp4(0))
            self.assertIsNone(dates.video_taken(str(p)))
            self.assertEqual(dates.shooting_date(str(p), use_names=False), None)

    def test_video_duration(self):
        from photodup import dates, imaging
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / 'v.mov'
            p.write_bytes(mp4(3_000_000_000, timescale=600, duration=600 * 75 + 300))
            self.assertEqual(dates.video_duration(str(p)), 75.5)
            img, facts = imaging.preview(str(p), (40, 40))
            self.assertEqual(facts.get('duration'), 75.5)            # drawn on the thumbnail
            p.write_bytes(mp4(3_000_000_000))                         # no time scale: length unknown
            self.assertIsNone(dates.video_duration(str(p)))
            mvhd = box(b'mvhd', b'\x01\x00\x00\x00' + struct.pack('>QQIQ', 1, 2, 1000, 3_725_000) + b'\x00' * 80)
            p.write_bytes(box(b'ftyp', b'qt  \x00\x00\x00\x00') + box(b'moov', mvhd))
            self.assertEqual(dates.video_duration(str(p)), 3725.0)   # version 1 header, 1:02:05
            p.write_bytes(b'not a video')
            self.assertIsNone(dates.video_duration(str(p)))

    def test_row_state(self):
        from photodup.dates import row_state
        self.assertEqual(row_state(None, 5, 5), 'nodate')
        self.assertEqual(row_state(10 ** 10, None, 10 ** 10 + 10 ** 9), 'same')   # within 2 s
        self.assertEqual(row_state(10 ** 10, 1, 10 ** 10), 'differs')

    def test_names(self):
        from photodup.dates import name_taken
        cases = {'IMG_20230512_141530.jpg': ('2023-05-12 14:15:30', 'name'),
                 'PXL_20230512_141530123.jpg': ('2023-05-12 14:15:30', 'name'),
                 '2023-05-12 14.15.30.jpg': ('2023-05-12 14:15:30', 'name'),
                 'Screenshot_2023-05-12-14-15-30.png': ('2023-05-12 14:15:30', 'name'),
                 'IMG-20230512-WA0001.jpg': ('2023-05-12 12:00:00', 'name_date'),
                 'VID_20230230_101010.mp4': None,                   # 30 February
                 'IMG_1234.JPG': None, 'DSC01234.jpg': None}
        for name, want in cases.items():
            got = name_taken(name)
            self.assertEqual((got.text(), got.source) if got else None, want, name)


class DateChangeTests(Base):
    def test_check_apply_undo(self):
        from photodup import dates
        photo = self.write('Trip/a.jpg', exif_jpeg('2021:06:15 10:20:30', '+00:00'))
        self.write('Backup/a.jpg', photo.read_bytes())                    # a duplicate: its hash is cached
        self.write('Trip/b.jpg', exif_jpeg('2021:06:15 10:20:30', '+00:00', body=b'other'))
        self.write('Chat/IMG-20200101-WA0001.jpg', b'\xff\xd8no exif\xff\xd9')
        self.write('Chat/unknown.jpg', b'\xff\xd8no exif either\xff\xd9')
        target = 1623752430 * 10 ** 9
        dates.set_times(str(self.root / 'Trip' / 'b.jpg'), target, target)  # already right (on Windows: both dates)
        sid = self.scan()
        r = dates.check_dates([self.root])
        by_name = {Path(x['path']).name: x for x in r.rows}
        self.assertEqual(r.counts(), {'differs': 3, 'same': 1, 'nodate': 1})
        self.assertEqual(by_name['a.jpg']['target_ns'], target)
        self.assertEqual(by_name['IMG-20200101-WA0001.jpg']['source'], 'name_date')
        self.assertEqual(dates.check_dates([self.root], use_names=False).counts()['nodate'], 2)
        shifted = {Path(x['path']).name: x for x in dates.check_dates([self.root], shift_hours=2).rows}
        self.assertEqual(shifted['a.jpg']['taken'][-8:], '12:20:30')
        self.assertEqual(shifted['a.jpg']['target_ns'], target + 2 * 3600 * 10 ** 9)
        before = os.stat(photo).st_mtime_ns
        with db.connect(self.db) as con:
            cached = con.execute('SELECT mtime_ns FROM hash_cache WHERE path=?', (str(photo),)).fetchone()
        self.assertEqual(cached[0], before)

        result = dates.apply_dates(self.db, [x for x in r.rows if x['state'] == 'differs'])
        self.assertEqual((result['changed'], result['failed']), (3, 0))
        self.assertEqual(os.stat(photo).st_mtime_ns, target)
        if sys.platform == 'win32':
            self.assertTrue(dates.same_time(dates.created_ns(os.stat(photo)), target))
        with db.connect(self.db) as con:
            # caches follow the new times: the next search does not read the file again
            self.assertEqual(con.execute('SELECT mtime_ns FROM hash_cache WHERE path=?', (str(photo),)).fetchone()[0],
                             target)
            self.assertEqual(con.execute('SELECT mtime_ns FROM files WHERE path=? AND scan_id=?',
                                         (str(photo), sid)).fetchone()[0], target)
            ops = [dict(b) for b in queries.batches(con)]
        self.assertEqual([(b['action'], b['files'], b['moved']) for b in ops], [('redate', 3, 3)])
        self.assertEqual(self.metrics(self.scan())['hash_reads'], 0)

        # a second apply with the old rows: the files changed since the check, nothing happens
        again = dates.apply_dates(self.db, [by_name['a.jpg']])
        self.assertEqual((again['changed'], again['failed']), (0, 1))

        undone = actions.undo_batch(self.db, result['batch'])
        self.assertEqual((undone['restored'], undone['failed']), (3, 0))
        self.assertEqual(os.stat(photo).st_mtime_ns, before)
        with db.connect(self.db) as con:
            self.assertEqual({r['status'] for r in con.execute('SELECT status FROM date_log WHERE batch=?',
                                                               (result['batch'],))}, {'restored'})

    def test_undo_leaves_files_changed_after(self):
        from photodup import dates
        photo = self.write('a.jpg', exif_jpeg('2021:06:15 10:20:30', '+00:00'))
        result = dates.apply_dates(self.db, dates.check_dates([self.root]).rows)
        later = 1700000000 * 10 ** 9
        os.utime(photo, ns=(later, later))                     # edited after the date change
        undone = actions.undo_batch(self.db, result['batch'])
        self.assertEqual((undone['restored'], undone['failed']), (0, 1))
        self.assertEqual(os.stat(photo).st_mtime_ns, later)

    def test_manual_date_for_any_file(self):
        # «Установить указанную дату и время»: a typed date, also for files without a shooting date
        from datetime import datetime
        from photodup import dates
        photo = self.write('a.jpg', exif_jpeg('2021:06:15 10:20:30', '+00:00'))
        self.write('plain.jpg', b'\xff\xd8no exif\xff\xd9')
        rows = dates.check_dates([self.root], use_names=False).rows
        before = os.stat(photo).st_mtime_ns
        when = datetime(2019, 3, 4, 5, 6, 7)
        target = dates.to_ns(when)
        jobs = [dict(r, target_ns=target, source='manual', taken=when.strftime('%Y-%m-%d %H:%M:%S')) for r in rows]
        result = dates.apply_dates(self.db, jobs)
        self.assertEqual((result['changed'], result['failed']), (2, 0))
        for name in ('a.jpg', 'plain.jpg'):
            self.assertTrue(dates.same_time(os.stat(self.root / name).st_mtime_ns, target))
        with db.connect(self.db) as con:
            texts = [queries.redate_texts(r) for r in con.execute('SELECT * FROM date_log ORDER BY id')]
        self.assertEqual(texts[0][0], '2019-03-04 05:06:07 (Задана вручную)')
        undone = actions.undo_batch(self.db, result['batch'])
        self.assertEqual(undone['restored'], 2)
        self.assertEqual(os.stat(photo).st_mtime_ns, before)

    def test_journal_export(self):
        from photodup import dates
        self.write('a.jpg', exif_jpeg('2021:06:15 10:20:30', '+00:00'))
        result = dates.apply_dates(self.db, dates.check_dates([self.root]).rows)
        out = self.base / 'journal.csv'
        with db.connect(self.db) as con:
            n = queries.export_journal_csv(con, out, result['batch'])
        cells = out.read_text(encoding='utf-8-sig').splitlines()[1].split(';')
        self.assertEqual(n, 1)
        self.assertEqual(cells[1:3], ['Смена даты', 'Выполнено'])
        self.assertTrue(cells[4].startswith('2021-06-15 ') and cells[4].endswith('(EXIF)'), cells[4])


if __name__ == '__main__':
    unittest.main()


class BatchOrderTests(unittest.TestCase):
    def test_batches_started_in_one_second_keep_their_order(self):
        """The journal lists operations of one second by id: a later id must sort after an earlier one."""
        from unittest import mock
        from datetime import datetime as real
        from photodup import actions

        class Clock(real):
            ticks = iter([real(2026, 12, 4, 7, 6, 2, 1000), real(2026, 12, 4, 7, 6, 2, 999000)])

            @classmethod
            def now(cls, tz=None):
                return next(cls.ticks)
        with mock.patch.object(actions, 'datetime', Clock):
            first, second = actions.new_batch(), actions.new_batch()
        self.assertTrue(first.startswith('2026-12-04_070602_001'))
        self.assertLess(first, second)
