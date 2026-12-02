"""Import check: which files of a memory card or phone folder are not in the archive yet.

"Already in the archive" is only claimed after a byte-by-byte comparison with an archive
file: a false positive could make someone format a card that holds the only copy.
"""
import os
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .db import connect, exclusive_operation
from .fsutil import (PHOTO_EXT, VIDEO_EXT, SIGNATURE_FIELDS, files_identical, iter_files, make_stop,
                     signature, snapshot)
from .hashing import ALGORITHM, HashStore, default_hasher, hasher_name
from .scan import resolve_roots


def _noop(*_):
    pass


@dataclass
class ImportResult:
    found: list = field(default_factory=list)     # (source_path, archive_path)
    missing: list = field(default_factory=list)   # source rows (dicts)
    errors: list = field(default_factory=list)    # (path, message)


def _row(path, st):
    return dict(zip(('path', *SIGNATURE_FIELDS), (path, *signature(st))))


def import_check(db, source, archive_roots, *, include_video=True, cancel=None, progress=_noop, threads=1,
                 _hasher=None):
    source = resolve_roots([source])[0]
    archive_roots = resolve_roots(archive_roots)
    stop = make_stop(cancel)
    exts = PHOTO_EXT | VIDEO_EXT if include_video else PHOTO_EXT
    algorithm, hasher = (ALGORITHM, default_hasher(threads)) if _hasher is None else (hasher_name(_hasher), _hasher)
    result = ImportResult()

    def err(path, e):
        result.errors.append((str(path), str(e)))
    source_prefix = os.path.join(source, '')
    by_size = defaultdict(list)
    count = 0
    for path, st in iter_files(archive_roots, exts, stop, err):
        if path.startswith(source_prefix):
            continue  # the card folder inside the archive must not match itself
        by_size[st.st_size].append(_row(path, st))
        count += 1
        if count % 1000 == 0:
            progress('Чтение архива', count, 0, path)
    sources = [_row(p, st) for p, st in iter_files([source], exts, stop, err)]

    with exclusive_operation(db), connect(db) as con:
        store = HashStore(con, algorithm, hasher, stop, threads=threads)
        need = [s for s in sources if by_size.get(s['size'])]
        result.missing.extend(s for s in sources if not by_size.get(s['size']))
        candidates = {a['path']: a for s in need for a in by_size[s['size']]}
        digests = {}
        to_hash = need + list(candidates.values())
        store.hash_rows(to_hash, lambda row, h: digests.__setitem__(row['path'], h),
                        lambda row, e: err(row['path'], e),
                        lambda i, n, p: progress('Хеширование', i, n, p))
        con.commit()
        for i, s in enumerate(need, 1):
            stop()
            match = None
            h = digests.get(s['path'])
            if h is not None:
                for a in by_size[s['size']]:
                    if a['path'] in candidates and digests.get(a['path']) == h:
                        try:
                            if files_identical(s, a, stop):
                                match = a['path']
                                break
                        except OSError as e:
                            err(a['path'], e)
            if match:
                result.found.append((s['path'], match))
            elif h is not None:
                result.missing.append(s)
            progress('Сравнение', i, len(need), s['path'])
    result.missing.sort(key=lambda r: r['path'])
    return result


def _taken_date(path):
    """EXIF DateTimeOriginal when readable, else the modification time."""
    try:
        from PIL import Image
        from .imaging import register_heif
        register_heif()
        with Image.open(path) as im:
            exif = im.getexif()
            raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            if raw:
                return datetime.strptime(str(raw).strip()[:19], '%Y:%m:%d %H:%M:%S')
    except Exception:
        pass
    return datetime.fromtimestamp(os.stat(path).st_mtime)


def _free_name(path):
    if not os.path.lexists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.lexists(f'{stem} ({n}){ext}'):
        n += 1
    return f'{stem} ({n}){ext}'


def _inside(path, root):
    """Path relative to root; refuses a file that is not inside root (it would land outside the archive)."""
    for candidate in (path, os.path.realpath(path)):
        try:
            rel = os.path.relpath(candidate, root)
        except ValueError:      # another drive on Windows
            continue
        if rel != os.pardir and not rel.startswith(os.pardir + os.sep) and not os.path.isabs(rel):
            return rel
    raise OSError(f'Файл не находится в папке источника {root}')


def copy_missing(paths, source_root, dest_root, *, layout='keep', cancel=None, progress=_noop):
    """Copy files into the archive. layout: 'keep' = same subfolders, 'date' = YYYY/MM by shooting date.

    Never overwrites; every copy is read back and compared with the original.
    """
    stop = make_stop(cancel)
    done, failed = [], []
    # Scanned paths are in their final long form; the folders may be given as short names or links.
    source_root = os.path.realpath(source_root)
    dest_root = os.path.realpath(dest_root)
    for i, src in enumerate(paths, 1):
        stop()
        try:
            if layout == 'date':
                d = _taken_date(src)
                rel = os.path.join(f'{d:%Y}', f'{d:%m}', os.path.basename(src))
            else:
                rel = _inside(src, source_root)
            dest = _free_name(os.path.join(dest_root, rel))
            if os.path.commonpath([dest_root, os.path.realpath(dest)]) != dest_root:
                raise OSError(f'Копия оказалась бы вне папки архива: {dest}')
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.copy2(src, dest)
            if not files_identical(snapshot(src), snapshot(dest), stop):
                raise OSError('Копия не совпала с оригиналом')
            done.append((src, dest))
        except OSError as e:
            failed.append((src, str(e)))
        progress('Копирование', i, len(paths), src)
    return done, failed
