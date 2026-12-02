"""Cached, optionally parallel file hashing shared by the scan and the import check.

Cache lookup order: same path and signature -> same physical file (dev, ino, size, mtime)
at another path, i.e. a renamed or moved file -> read the file. A wrong cache answer can only
cost a missed duplicate: groups are always confirmed byte by byte, deletion re-reads both files.
"""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

from .db import now
from .fsutil import check_path, digest, expected, partial_digest

ALGORITHM = 'blake3-256'


def default_hasher(threads=1):
    from blake3 import blake3
    if threads > 1:
        return blake3  # parallelism comes from several files at once
    # AUTO lets BLAKE3 hash large blocks on several cores; it matters on fast NVMe drives.
    return lambda: blake3(max_threads=blake3.AUTO)


def hasher_name(hasher):
    name = getattr(hasher, '__qualname__', type(hasher).__name__)
    return f'test:{getattr(hasher, "__module__", "")}.{name}'


class HashStore:
    def __init__(self, con, algorithm, hasher, stop, *, incremental=True, threads=1, partial=False):
        self.con, self.stop = con, stop
        self.algorithm = f'{algorithm}/ht64k' if partial else algorithm
        self.compute = (lambda row: partial_digest(row, stop, hasher)) if partial else (lambda row: digest(row, stop, hasher))
        self.incremental, self.threads = incremental, max(1, int(threads))
        self.hits = self.identity_hits = self.reads = 0

    def cached(self, row):
        if not (self.incremental and row['ino']):
            return None
        hit = self.con.execute('SELECT * FROM hash_cache WHERE path=? AND algorithm=?', (row['path'], self.algorithm)).fetchone()
        if hit is not None and expected(hit) == expected(row):
            return hit['digest']
        hit = self.con.execute(
            'SELECT digest FROM hash_cache WHERE algorithm=? AND ino=? AND dev=? AND size=? AND mtime_ns=? LIMIT 1',
            (self.algorithm, row['ino'], row['dev'], row['size'], row['mtime_ns'])).fetchone()
        if hit is not None:
            self.identity_hits += 1
            self.store(row, hit['digest'])  # remember the new path
            return hit['digest']
        return None

    def store(self, row, h):
        self.con.execute('INSERT OR REPLACE INTO hash_cache VALUES(?,?,?,?,?,?,?,?,?)',
                         (row['path'], self.algorithm, *expected(row), h, now()))

    def hash_rows(self, rows, on_result, on_error, on_progress=None):
        """Call on_result(row, digest) or on_error(row, exc) for every row, on the calling thread.

        Only file reading runs in worker threads; SQLite is touched by the caller's thread only.
        """
        todo, total, done = [], len(rows), 0
        for row in rows:
            self.stop()
            try:
                h = self.cached(row)
                if h is not None:
                    check_path(row)  # a vanished file must not poison its bucket later
            except OSError as e:
                on_error(row, e)
            else:
                if h is None:
                    todo.append(row)
                    continue
                self.hits += 1
                on_result(row, h)
            done += 1
            if on_progress:
                on_progress(done, total, row['path'])
        for row, h, exc in self._read_all(todo):
            done += 1
            if exc is not None:
                on_error(row, exc)
            else:
                self.reads += 1
                self.store(row, h)
                on_result(row, h)
            if on_progress:
                on_progress(done, total, row['path'])

    def _read_all(self, rows):
        if self.threads == 1:
            for row in rows:
                self.stop()
                try:
                    yield row, self.compute(row), None
                except OSError as e:
                    yield row, None, e
            return
        window = self.threads * 4
        pending = {}
        it = iter(rows)
        with ThreadPoolExecutor(self.threads, thread_name_prefix='hash') as pool:
            try:
                while True:
                    while len(pending) < window:
                        row = next(it, None)
                        if row is None:
                            break
                        pending[pool.submit(self.compute, row)] = row
                    if not pending:
                        return
                    finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        row = pending.pop(fut)
                        try:
                            yield row, fut.result(), None
                        except OSError as e:
                            yield row, None, e
            finally:
                for fut in pending:
                    fut.cancel()
