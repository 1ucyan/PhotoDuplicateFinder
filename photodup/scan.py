"""Incremental exact-duplicate scan.

Pipeline: index files -> collapse hard links -> drop unique sizes -> head/tail prefilter
-> full BLAKE3 (cached, optionally parallel) -> byte-by-byte confirmation -> store groups
-> prune old history and stale cache entries.
Deletion never trusts this result: it re-reads both files (see actions).
"""
import json
import os
from collections import defaultdict
from pathlib import Path

from .db import connect, exclusive_operation, now, prune_history
from .fsutil import (PARTIAL_SPAN, PHOTO_EXT, VIDEO_EXT, Cancelled, check_path, expected,
                     iter_files, make_stop, partition_identical, signature)
from .hashing import ALGORITHM, HashStore, default_hasher, hasher_name

INDEX_BATCH = 500
COMMIT_EVERY = 100


def _noop(*_):
    pass


def cache_key(row, algorithm, h):
    return json.dumps([algorithm, row['path'], *expected(row), h], ensure_ascii=False, separators=(',', ':'))


def resolve_roots(roots):
    resolved = []
    for p in roots:
        try:
            r = Path(p).resolve(strict=True)
        except OSError:
            raise ValueError(f'Папка не найдена: {p}') from None
        if not r.is_dir():
            raise ValueError(f'Это не папка: {p}')
        resolved.append(str(r))
    if not resolved:
        raise ValueError('Выберите существующие папки')
    return list(dict.fromkeys(resolved))


def scan(db, roots, include_video=False, cancel=None, progress=_noop, *, incremental=True,
         threads=1, prefilter=True, keep_scans=0, min_size=0, _hasher=None):
    """Run a scan and return its id. threads=0 picks 1 (HDD) or 4 (SSD). _hasher replaces BLAKE3 in tests.

    Files smaller than min_size bytes are not indexed at all. A progress callable with the attribute
    `wants_work` also receives work=(bytes done, bytes total) for the stages that read files.
    """
    roots = resolve_roots(roots)
    if not threads:
        from .fsutil import auto_threads
        threads = auto_threads(roots)
    if _hasher is None:
        algorithm, hasher = ALGORITHM, default_hasher(threads)
    else:
        algorithm, hasher = hasher_name(_hasher), _hasher
    exts = PHOTO_EXT | VIDEO_EXT if include_video else PHOTO_EXT
    with exclusive_operation(db), connect(db) as con:
        job = _ScanJob(con, roots, exts, include_video, incremental, algorithm, hasher, make_stop(cancel), progress,
                       threads=threads, prefilter=prefilter, min_size=min_size)
        try:
            job.run()
        except BaseException as e:
            job.finish('cancelled' if isinstance(e, Cancelled) else 'failed', e)
            raise
        job.finish('complete')
        job.collect_garbage()
        prune_history(con, keep_scans)
        return job.sid


class _ScanJob:
    def __init__(self, con, roots, exts, include_video, incremental, algorithm, hasher, stop, progress, *,
                 threads, prefilter, min_size=0):
        self.con, self.roots, self.exts = con, roots, exts
        self.incremental, self.algorithm, self.hasher = incremental, algorithm, hasher
        self.stop, self.progress = stop, progress
        self.wants_work = getattr(progress, 'wants_work', False)
        self.min_size = max(0, int(min_size or 0))
        self.threads, self.prefilter = threads, prefilter
        self.metrics = dict(hash_hits=0, hash_reads=0, compare_hits=0, compare_reads=0,
                            partial_hits=0, partial_reads=0, identity_hits=0)
        self.sid = con.execute(
            'INSERT INTO scans(started,roots,status,include_video) VALUES(?,?,?,?)',
            (now(), json.dumps(roots, ensure_ascii=False), 'running', int(include_video))).lastrowid
        con.execute('INSERT INTO scan_metrics(scan_id,incremental) VALUES(?,?)', (self.sid, int(incremental)))
        con.commit()

    # --- bookkeeping -------------------------------------------------------------------

    def error(self, path, stage, exc, file_id=None):
        self.con.execute('INSERT INTO errors(scan_id,path,stage,message) VALUES(?,?,?,?)',
                         (self.sid, str(path), stage, str(exc)))
        if file_id is not None:
            self.set_status(file_id, 'error')

    def set_status(self, file_id, status):
        self.con.execute('UPDATE files SET status=? WHERE id=?', (status, file_id))

    def finish(self, status, exc=None):
        con = self.con
        cols = ','.join(f'{k}=?' for k in self.metrics)  # internal constant names
        con.execute(f'UPDATE scan_metrics SET {cols} WHERE scan_id=?', (*self.metrics.values(), self.sid))
        con.execute('UPDATE scans SET status=?,finished=? WHERE id=?', (status, now(), self.sid))
        if exc is not None and not isinstance(exc, Cancelled):
            self.error('', 'scan', exc)
        con.commit()

    # --- pipeline ----------------------------------------------------------------------

    def run(self):
        if not self.incremental:
            self.con.execute('DELETE FROM comparison_cache')
            self.con.execute('DELETE FROM hash_cache WHERE algorithm IN (?,?)', (self.algorithm, self.algorithm + '/ht64k'))
            self.con.commit()
        total = self.index()
        rows = self.candidates()
        if self.prefilter:
            rows = self.partial_filter(rows)
        buckets = self.hash_candidates(rows, total)
        self.verify(buckets)
        self.stop()

    def index(self):
        sql = 'INSERT OR IGNORE INTO files(scan_id,path,size,mtime_ns,ctime_ns,dev,ino) VALUES(?,?,?,?,?,?,?)'
        batch, count = [], 0
        for path, st in iter_files(self.roots, self.exts, self.stop, lambda p, e: self.error(p, 'index', e)):
            if st.st_size < self.min_size:
                continue
            batch.append((self.sid, path, *signature(st)))
            count += 1
            if len(batch) >= INDEX_BATCH:
                self.con.executemany(sql, batch)
                self.con.commit()
                batch.clear()
                self.progress('Индексация', count, 0, path)
        self.con.executemany(sql, batch)
        # Hard links are one physical file: keep the first path, the others are not extra copies.
        self.con.execute(
            "UPDATE files SET status='hardlink' WHERE scan_id=:s AND ino<>0 AND EXISTS (SELECT 1 FROM files f2 "
            "WHERE f2.scan_id=:s AND f2.ino=files.ino AND f2.dev=files.dev AND f2.id<files.id)", {'s': self.sid})
        self.con.execute(
            "UPDATE files SET status='unique_size' WHERE scan_id=:s AND status='indexed' AND size IN "
            "(SELECT size FROM files WHERE scan_id=:s AND status='indexed' GROUP BY size HAVING COUNT(*)=1)",
            {'s': self.sid})
        self.con.commit()
        return self.con.execute('SELECT COUNT(*) FROM files WHERE scan_id=?', (self.sid,)).fetchone()[0]

    def candidates(self):
        return self.con.execute("SELECT * FROM files WHERE scan_id=? AND status='indexed' ORDER BY size,path",
                                (self.sid,)).fetchall()

    def report(self, stage, i, n, path, done=0, total=0):
        if self.wants_work and total:
            self.progress(stage, i, n, path, work=(done, total))
        else:
            self.progress(stage, i, n, path)

    def _hash(self, rows, store, stage, on_result, detail='', cost=lambda row: row['size']):
        def failed(row, exc):
            self.error(row['path'], 'hash', exc, row['id'])
        # Work is counted in bytes: files are sorted by size, so counting files would make the
        # remaining time look far too short while the large files are still ahead.
        costs = {r['path']: cost(r) for r in rows}
        total, done = sum(costs.values()), [0]

        def progress(i, n, path):
            if i % COMMIT_EVERY == 0:
                self.con.commit()
            done[0] += costs.get(path, 0)
            self.report(stage, i, n, path, done[0], total)
        self.report(stage, 0, len(rows), detail, 0, total)
        store.hash_rows(rows, on_result, failed, progress)
        self.con.commit()

    def partial_filter(self, rows):
        """Hash 64 KiB at both ends of large files; files whose ends differ from all others are unique."""
        small = [r for r in rows if r['size'] <= 2 * PARTIAL_SPAN]
        large = [r for r in rows if r['size'] > 2 * PARTIAL_SPAN]
        if not large:
            return rows
        store = HashStore(self.con, self.algorithm, self.hasher, self.stop, incremental=self.incremental,
                          threads=self.threads, partial=True)
        buckets = defaultdict(list)
        self._hash(large, store, 'Быстрый отсев', lambda row, h: buckets[(row['size'], h)].append(row),
                   cost=lambda row: 2 * PARTIAL_SPAN)
        self.metrics['partial_hits'] += store.hits
        self.metrics['partial_reads'] += store.reads
        keep = list(small)
        for group in buckets.values():
            if len(group) == 1:
                self.set_status(group[0]['id'], 'unique_partial')
            else:
                keep.extend(group)
        self.con.commit()
        keep.sort(key=lambda r: (r['size'], r['path']))
        return keep

    def hash_candidates(self, rows, total):
        store = HashStore(self.con, self.algorithm, self.hasher, self.stop, incremental=self.incremental,
                          threads=self.threads)
        buckets = defaultdict(list)

        def hashed(row, h):
            self.con.execute("UPDATE files SET blake3=?,status='hashed' WHERE id=?", (h, row['id']))
            buckets[(row['size'], h)].append(row)
        self._hash(rows, store, 'BLAKE3', hashed, f'Найдено файлов: {total}')
        self.metrics['hash_hits'] += store.hits
        self.metrics['hash_reads'] += store.reads
        self.metrics['identity_hits'] += store.identity_hits
        result = []
        for key, group in buckets.items():
            if len(group) == 1:
                self.set_status(group[0]['id'], 'unique_hash')
            else:
                group.sort(key=lambda r: r['path'])
                result.append((key, group))
        self.con.commit()
        result.sort(key=lambda item: (item[0][0], item[1][0]['path']))
        return result

    def verify(self, buckets):
        total = sum(size * len(rows) for (size, _), rows in buckets)
        done = 0
        self.report('Побайтовая проверка', 0, len(buckets), '', 0, total)
        for i, ((size, h), rows) in enumerate(buckets, 1):
            self.stop()
            try:
                classes = self.classify(rows, h)
            except OSError as e:
                # Conservative: one unreadable file fails the whole bucket.
                for r in rows:
                    self.error(r['path'], 'compare', e, r['id'])
            else:
                for cls in classes:
                    self.store_class(size, h, cls)
            if i % COMMIT_EVERY == 0:
                self.con.commit()
            done += size * len(rows)
            self.report('Побайтовая проверка', i, len(buckets), rows[0]['path'], done, total)

    def classify(self, rows, h):
        """Split a hash bucket into byte-identical classes; separates even true hash collisions."""
        head, rest = rows[0], rows[1:]
        hits, to_read = [], []
        for r in rest:
            (hits if self.cached_same(head, r, h) else to_read).append(r)
        classes = partition_identical([head, *to_read], self.stop) if to_read else [[head]]
        self.metrics['compare_hits'] += len(hits)
        self.metrics['compare_reads'] += len(to_read)
        for cls in classes:
            for r in cls[1:]:
                self.remember_same(cls[0], r, h)
        head_class = classes[0]
        for r in to_read:
            if not any(r is x for x in head_class):
                self.forget_pair(head, r, h)
        if hits:
            order = {r['id']: i for i, r in enumerate(rows)}
            head_class.extend(hits)
            head_class.sort(key=lambda r: order[r['id']])
        return classes

    def pair_key(self, a, b, h):
        return sorted((cache_key(a, self.algorithm, h), cache_key(b, self.algorithm, h)))

    def cached_same(self, a, b, h):
        if not (self.incremental and a['ino'] and b['ino']):
            return False
        return self.con.execute('SELECT 1 FROM comparison_cache WHERE key_a=? AND key_b=?',
                                self.pair_key(a, b, h)).fetchone() is not None

    def remember_same(self, a, b, h):
        self.con.execute('INSERT OR REPLACE INTO comparison_cache VALUES(?,?,?)', (*self.pair_key(a, b, h), now()))

    def forget_pair(self, a, b, h):
        self.con.execute('DELETE FROM comparison_cache WHERE key_a=? AND key_b=?', self.pair_key(a, b, h))

    def store_class(self, size, h, cls):
        try:
            for r in cls:
                check_path(r)  # final re-check: what we store is what is on disk now
        except OSError as e:
            for r in cls:
                self.error(r['path'], 'recheck', e, r['id'])
            return
        if len(cls) == 1:
            self.set_status(cls[0]['id'], 'unique_bytes')
            return
        gid = self.con.execute('INSERT INTO duplicate_groups(scan_id,size,blake3,verified_at) VALUES(?,?,?,?)',
                               (self.sid, size, h, now())).lastrowid
        for j, r in enumerate(cls):
            self.con.execute('INSERT INTO group_members VALUES(?,?,?)', (gid, r['id'], int(j == 0)))
            self.set_status(r['id'], 'duplicate')

    # --- cache hygiene -----------------------------------------------------------------

    def collect_garbage(self):
        """Drop cache entries for files under the scanned folders that no longer exist there.

        Entries outside the scanned folders are kept: another scan may still need them.
        """
        prefixes = tuple(os.path.join(r, '') for r in self.roots)
        present = {r[0] for r in self.con.execute('SELECT path FROM files WHERE scan_id=?', (self.sid,))}

        def stale(path):
            return path.startswith(prefixes) and path not in present
        for table in ('hash_cache', 'image_cache'):
            gone = [p for (p,) in self.con.execute(f'SELECT DISTINCT path FROM {table}') if stale(p)]
            self.con.executemany(f'DELETE FROM {table} WHERE path=?', [(p,) for p in gone])
        gone = []
        for a, b in self.con.execute('SELECT key_a, key_b FROM comparison_cache'):
            try:
                if stale(json.loads(a)[1]) or stale(json.loads(b)[1]):
                    gone.append((a, b))
            except (ValueError, IndexError, TypeError):
                gone.append((a, b))
        self.con.executemany('DELETE FROM comparison_cache WHERE key_a=? AND key_b=?', gone)
        self.con.commit()
