"""Similar photos: same pixels with different metadata, and visually similar shots (dHash).

Advisory only: unlike exact duplicates these files differ, so the user decides per photo.
Exact duplicates are collapsed to their keeper before the analysis.
"""
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .db import connect, now
from .fsutil import make_stop
from .imaging import analyze, decodable_ext


def _noop(*_):
    pass


@dataclass
class Cluster:
    kind: str                       # 'pixels' (same image, other metadata) or 'similar'
    members: list = field(default_factory=list)

    @property
    def title(self):
        return 'Одинаковые пиксели, разные метаданные' if self.kind == 'pixels' else 'Похожие снимки'


def _candidates(con, sid):
    rows = con.execute('''SELECT f.path, f.size, f.mtime_ns, f.ino, f.status, m.is_reference
        FROM files f LEFT JOIN group_members m ON m.file_id=f.id
        WHERE f.scan_id=? AND f.status NOT IN ('removed','linked','hardlink','error')
        ORDER BY f.path''', (sid,)).fetchall()
    result = []
    exts = decodable_ext()
    for r in rows:
        if r['status'] == 'duplicate' and not r['is_reference']:
            continue  # an exact copy: already handled on the duplicates page
        if r['path'].rsplit('.', 1)[-1].lower() in exts:
            result.append(dict(r))
    return result


def _analyze_safe(path):
    try:
        return analyze(path)
    except Exception:
        return None, None, None, None, None


def hamming(a, b):
    return (int(a, 16) ^ int(b, 16)).bit_count()


def cluster_hashes(items, threshold):
    """Leader clustering with a band index (pigeonhole: within distance d, one of d+1 bands is equal)."""
    bands = threshold + 1
    width = max(1, 64 // bands)
    spans = [(i * width, 64 if i == bands - 1 else (i + 1) * width) for i in range(bands)]
    index = [defaultdict(list) for _ in spans]
    leaders, clusters = [], []
    for item in items:
        value = int(item['dhash'], 16)
        parts = [(value >> (64 - hi)) & ((1 << (hi - lo)) - 1) for lo, hi in spans]
        seen, best = set(), None
        for b, part in enumerate(parts):
            for c in index[b].get(part, ()):
                if c in seen:
                    continue
                seen.add(c)
                d = (leaders[c] ^ value).bit_count()
                if d <= threshold and (best is None or d < best[0]):
                    best = (d, c)
        if best is None:
            c = len(leaders)
            leaders.append(value)
            clusters.append([])
            for b, part in enumerate(parts):
                index[b][part].append(c)
            best = (0, c)
        clusters[best[1]].append({**item, 'distance': best[0]})
    return [c for c in clusters if len(c) > 1]


def find_similar(db, sid, *, threshold=6, cancel=None, progress=_noop, threads=0):
    """threads: files read at once, the same setting as for the duplicate search.

    0 picks it the same way as the search does: 1 when a scanned folder is on a hard disk
    (parallel reads make it seek), 4 when every folder is on an SSD.
    """
    stop = make_stop(cancel)
    with connect(db) as con:
        if not threads:
            from .fsutil import auto_threads
            from .queries import scan_roots
            threads = auto_threads([r for r in scan_roots(con, sid) if os.path.isdir(r)])
        files = _candidates(con, sid)
        cached = {r['path']: r for r in con.execute('SELECT * FROM image_cache')}
        todo, ready = [], []
        for f in files:
            c = cached.get(f['path'])
            if c is not None and (c['size'], c['mtime_ns'], c['ino']) == (f['size'], f['mtime_ns'], f['ino']):
                ready.append({**f, **{k: c[k] for k in ('pixel_key', 'dhash', 'width', 'height', 'taken')}})
            else:
                todo.append(f)
        progress('Анализ изображений', len(ready), len(files), '')
        with ThreadPoolExecutor(threads, thread_name_prefix='image') as pool:
            for i, (f, res) in enumerate(zip(todo, pool.map(lambda f: (stop(), _analyze_safe(f['path']))[1], todo)), 1):
                stop()
                key, dh, w, h, taken = res
                con.execute('INSERT OR REPLACE INTO image_cache VALUES(?,?,?,?,?,?,?,?,?,?)',
                            (f['path'], f['size'], f['mtime_ns'], f['ino'], key, dh, w, h, taken, now()))
                ready.append({**f, 'pixel_key': key, 'dhash': dh, 'width': w, 'height': h, 'taken': taken})
                if i % 100 == 0:
                    con.commit()
                progress('Анализ изображений', len(files) - len(todo) + i, len(files), f['path'])
        con.commit()

    ready.sort(key=lambda r: r['path'])
    result = []
    by_pixels = defaultdict(list)
    for r in ready:
        if r['pixel_key']:
            by_pixels[r['pixel_key']].append(r)
    representatives = []
    for group in by_pixels.values():
        if len(group) > 1:
            result.append(Cluster('pixels', [{**m, 'distance': 0} for m in group]))
        representatives.append(group[0])
    representatives += [r for r in ready if not r['pixel_key'] and r['dhash']]
    representatives = [r for r in representatives if r['dhash']]
    representatives.sort(key=lambda r: r['path'])
    for members in cluster_hashes(representatives, threshold):
        result.append(Cluster('similar', members))
    result.sort(key=lambda c: (c.kind != 'pixels', -len(c.members), c.members[0]['path']))
    return result
