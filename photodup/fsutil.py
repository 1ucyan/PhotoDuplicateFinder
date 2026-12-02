"""Filesystem primitives: stable reads, hashing, byte comparison, directory walking, recycle bin."""
import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager

PHOTO_EXT = frozenset(
    'jpg jpeg jpe jfif heic heif hif heics heifs png apng gif tif tiff bmp dib webp avif jxl '
    'jp2 j2k jpf jpx ico dng raw cr2 cr3 crw nef nrw arw srf sr2 raf orf rw2 rwl pef srw x3f '
    '3fr fff iiq mos mrw erf kdc dcr mef'.split())
VIDEO_EXT = frozenset({'mov', 'mp4', 'm4v'})

BLOCK = 4 * 1024 * 1024
# Files compared in one pass. Peak memory of a comparison is about MAX_OPEN * BLOCK.
MAX_OPEN = 8

SIGNATURE_FIELDS = ('size', 'mtime_ns', 'ctime_ns', 'dev', 'ino')


class Cancelled(Exception):
    pass


class Changed(OSError):
    pass


def make_stop(cancel):
    """Return a checkpoint function that raises Cancelled once the event is set."""
    def stop():
        if cancel is not None and cancel.is_set():
            raise Cancelled()
    return stop


def extension(name):
    return os.path.splitext(name)[1][1:].lower()


_INT64 = 1 << 63


def file_id(value):
    """Fit st_dev / st_ino into SQLite's signed 64-bit INTEGER.

    Windows reports values that do not fit: 64-bit volume serial numbers and NTFS file references
    with a high sequence number can reach 2**63 and above, and ReFS (including Dev Drive) uses
    128-bit file IDs. Values that already fit are kept as they are, so databases written by
    earlier versions stay valid. Unsigned 64-bit values are stored in two's complement, which is
    lossless; wider IDs are reduced to a 64-bit BLAKE2b digest, where a collision is astronomically
    unlikely and would at worst make two files look like one hardlink (they are then left alone).
    """
    if -_INT64 <= value < _INT64:
        return value
    if 0 <= value < 2 * _INT64:
        return value - 2 * _INT64
    raw = value.to_bytes((value.bit_length() + 8) // 8, 'little', signed=True)
    return int.from_bytes(hashlib.blake2b(raw, digest_size=8).digest(), 'little', signed=True)


def signature(st):
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, file_id(st.st_dev), file_id(st.st_ino))


def expected(row):
    return tuple(row[k] for k in SIGNATURE_FIELDS)


def _changed(row, fields=()):
    detail = f' (отличается: {", ".join(fields)})' if fields else ''
    return Changed(f'Файл изменился или был заменён во время проверки{detail}: {row["path"]}')


def _differences(st, row, ctime_values):
    found = [k for k, v in zip(('size', 'mtime_ns', 'dev', 'ino'),
                               (st.st_size, st.st_mtime_ns, file_id(st.st_dev), file_id(st.st_ino))) if v != row[k]]
    if row['ctime_ns'] not in ctime_values:
        found.append('ctime_ns')
    return found


def check_stat(st, row):
    """Compare a path stat (os.stat / os.lstat) with the indexed signature."""
    if not stat.S_ISREG(st.st_mode):
        raise _changed(row, ['type'])
    diff = _differences(st, row, (st.st_ctime_ns,))
    if diff:
        raise _changed(row, diff)


def check_handle(st, row):
    """Compare os.fstat of an open file with a signature that came from os.stat.

    On Windows the two disagree about st_ctime: os.stat reports the creation time (kept for
    compatibility), os.fstat the last metadata change (CPython issue #157671). The indexed value is
    accepted if it matches either field, so this keeps working whichever way CPython settles it.
    """
    if not stat.S_ISREG(st.st_mode):
        raise _changed(row, ['type'])
    ctimes = (st.st_ctime_ns, getattr(st, 'st_birthtime_ns', None))
    diff = _differences(st, row, ctimes)
    if diff:
        raise _changed(row, diff)


def check_path(row):
    check_stat(os.stat(row['path'], follow_symlinks=False), row)


@contextmanager
def stable_open(row):
    """Open a file only if it still matches its indexed signature, and re-check after reading."""
    check_path(row)
    # Buffered reader: read(n) returns exactly n bytes before EOF, even on network shares.
    with open(row['path'], 'rb', buffering=BLOCK) as f:
        before = os.fstat(f.fileno())
        check_handle(before, row)
        yield f
        after = os.fstat(f.fileno())
        # Same API on both sides, so every field must be unchanged while the file was read.
        if signature(after) != signature(before) or after.st_mode != before.st_mode:
            raise _changed(row, [k for k, a, b in zip(SIGNATURE_FIELDS, signature(after), signature(before)) if a != b])
    check_path(row)


def digest(row, stop, hasher):
    h = hasher()
    buf = bytearray(BLOCK)
    view = memoryview(buf)
    with stable_open(row) as f:
        while True:
            stop()
            n = f.readinto(buf)
            if not n:
                break
            h.update(view[:n])
    return h.hexdigest()


def _partition_once(rows, stop):
    """Split same-size files into byte-identical classes, reading every file exactly once."""
    with ExitStack() as stack:
        handles = [stack.enter_context(stable_open(r)) for r in rows]
        pending, done = [list(range(len(rows)))], []
        while pending:
            stop()
            next_round = []
            for group in pending:
                if len(group) == 1:
                    done.append(group)
                    continue
                by_chunk = {}
                for i in group:
                    by_chunk.setdefault(handles[i].read(BLOCK), []).append(i)
                for chunk, members in by_chunk.items():
                    # An empty chunk means every member of this class reached the end together.
                    (next_round if chunk else done).append(members)
            pending = next_round
    return [[rows[i] for i in sorted(g)] for g in sorted(done, key=min)]


def partition_identical(rows, stop, max_open=MAX_OPEN):
    """Group rows (same size) into classes of byte-identical files, preserving input order.

    Each class starts with its earliest row. New rows are compared in batches together with
    the first row of every class found so far, so a file is not re-read once per copy.
    """
    rows = list(rows)
    classes = []
    position = {id(r): i for i, r in enumerate(rows)}
    queue = rows
    while queue:
        heads = [c[0] for c in classes]
        take = max(max_open - len(heads), 1)
        batch, queue = queue[:take], queue[take:]
        for part in _partition_once(heads + batch, stop):
            known = [c for c in classes if any(c[0] is r for r in part)]
            if len(known) > 1:
                # Two classes that differed earlier now match: content changed under us.
                raise Changed('Содержимое файлов изменилось во время сравнения')
            if known:
                known[0].extend(r for r in part if r is not known[0][0])
            else:
                classes.append(part)
    for c in classes:
        c.sort(key=lambda r: position[id(r)])
    classes.sort(key=lambda c: position[id(c[0])])
    return classes


def files_identical(a, b, stop):
    return len(partition_identical([a, b], stop)) == 1


def _is_junction(entry):
    test = getattr(entry, 'is_junction', None)  # Python 3.12+
    return bool(test and test())


def iter_files(roots, exts, stop, on_error):
    """Yield (path, stat) of regular files with a matching extension.

    Symlinks and junctions are skipped; a directory reachable from several roots is read once.
    Paths are built exactly like os.walk does, so cache keys stay compatible with version 2.0.
    """
    seen = set()
    for root in roots:
        stack = [root]
        while stack:
            folder = stack.pop()
            stop()
            key = os.path.normcase(os.path.realpath(folder))
            if key in seen:
                continue
            seen.add(key)
            try:
                with os.scandir(folder) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError as e:
                on_error(folder, e)
                continue
            subdirs = []
            for entry in entries:
                stop()
                try:
                    if entry.is_symlink() or _is_junction(entry):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(entry.path)
                        continue
                except OSError as e:
                    on_error(entry.path, e)
                    continue
                if extension(entry.name) not in exts:
                    continue
                try:
                    # Full stat is needed: on Windows DirEntry.stat() leaves st_ino/st_dev empty.
                    st = os.stat(entry.path, follow_symlinks=False)
                except OSError as e:
                    on_error(entry.path, e)
                    continue
                if stat.S_ISREG(st.st_mode):
                    yield entry.path, st
            stack.extend(reversed(subdirs))


def is_reparse_point(st):
    return bool(getattr(st, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0))


def recycle(path):
    """Move a file to the recycle bin. Never falls back to permanent deletion."""
    if os.name == 'nt':
        # Only the modern IFileOperation backend, and only on fixed local drives.
        from ctypes import windll, create_unicode_buffer
        volume = create_unicode_buffer(32768)
        DRIVE_FIXED = 3
        if (not windll.kernel32.GetVolumePathNameW(str(path), volume, len(volume))
                or windll.kernel32.GetDriveTypeW(volume.value) != DRIVE_FIXED):
            raise OSError('Корзина разрешена только для локального диска фиксированного типа')
        from send2trash.win.modern import send2trash
    else:
        from send2trash import send2trash
    send2trash(path)


# --- partial hashing (fast prefilter) -----------------------------------------------------

PARTIAL_SPAN = 64 * 1024


def partial_digest(row, stop, hasher, span=PARTIAL_SPAN):
    """Hash of the first and last `span` bytes. Only meaningful for files larger than 2*span."""
    h = hasher()
    with stable_open(row) as f:
        stop()
        h.update(f.read(span))
        f.seek(max(row['size'] - span, span))
        h.update(f.read(span))
    return h.hexdigest()


# --- file snapshots -----------------------------------------------------------------------

def snapshot(path):
    """Row-like dict with the current signature of a file, for stable_open / partition_identical."""
    st = os.stat(path, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode):
        raise Changed(f'Не обычный файл: {path}')
    return dict(zip(('path', *SIGNATURE_FIELDS), (path, *signature(st))))


# --- drive type (decides how many reader threads are useful) --------------------------------

def has_seek_penalty(path):
    """True for spinning disks, False for SSD/NVMe, None when unknown (network, other OS quirks)."""
    try:
        if os.name == 'nt':
            return _windows_seek_penalty(path)
        st = os.stat(path)
        base = f'/sys/dev/block/{os.major(st.st_dev)}:{os.minor(st.st_dev)}'
        for p in (base + '/queue/rotational', base + '/../queue/rotational'):
            if os.path.exists(p):
                with open(p) as f:
                    return f.read().strip() == '1'
    except Exception:
        pass
    return None


def _windows_seek_penalty(path):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    volume = ctypes.create_unicode_buffer(260)
    if not k32.GetVolumePathNameW(str(path), volume, 260):
        return None
    root = volume.value.rstrip('\\')
    if len(root) != 2 or root[1] != ':':
        return None  # UNC path or folder mount point
    handle = k32.CreateFileW(f'\\\\.\\{root}', 0, 3, None, 3, 0, None)  # no access rights needed for the query
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        class Query(ctypes.Structure):
            _fields_ = [('PropertyId', ctypes.c_int), ('QueryType', ctypes.c_int), ('Extra', ctypes.c_ubyte * 1)]

        class Descriptor(ctypes.Structure):
            _fields_ = [('Version', wintypes.DWORD), ('Size', wintypes.DWORD), ('IncursSeekPenalty', ctypes.c_ubyte)]
        query, desc, returned = Query(7, 0), Descriptor(), wintypes.DWORD()  # StorageDeviceSeekPenaltyProperty
        ok = k32.DeviceIoControl(handle, 0x2D1400, ctypes.byref(query), ctypes.sizeof(query),  # IOCTL_STORAGE_QUERY_PROPERTY
                                 ctypes.byref(desc), ctypes.sizeof(desc), ctypes.byref(returned), None)
        return bool(desc.IncursSeekPenalty) if ok else None
    finally:
        k32.CloseHandle(handle)


def auto_threads(roots):
    """1 reader for HDD/unknown drives (parallel reads make disks seek), 4 when every root is on SSD."""
    return 4 if roots and all(has_seek_penalty(r) is False for r in roots) else 1


# --- companions: sidecars and Live Photo videos --------------------------------------------

SIDECAR_EXT = frozenset({'aae', 'xmp'})
LIVE_PHOTO_EXT = frozenset({'heic', 'heif', 'jpg', 'jpeg'})


def companions(path):
    """Files that belong to a photo: IMG_1.AAE, IMG_1.XMP, IMG_1.HEIC.xmp and the Live Photo IMG_1.MOV."""
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    wanted = SIDECAR_EXT | ({'mov'} if ext[1:].lower() in LIVE_PHOTO_EXT else frozenset())
    found = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if entry.path == path:
                    continue
                s, x = os.path.splitext(entry.name)
                x = x[1:].lower()
                match = (s.lower() == stem.lower() and x in wanted) or (s.lower() == name.lower() and x == 'xmp')
                if match and entry.is_file(follow_symlinks=False):
                    found.append(entry.path)
    except OSError:
        return []
    return sorted(found)


def companion_kind(path, photo_path):
    """Key that pairs companions of two copies: the part of the name after the photo's stem."""
    stem = os.path.splitext(os.path.basename(photo_path))[0]
    return os.path.basename(path)[len(stem):].lower()


# --- alternative actions: quarantine and hard links -----------------------------------------

QUARANTINE_NAME = 'PhotoDuplicateFinder.quarantine'


def volume_root(path):
    if os.name == 'nt':
        from ctypes import windll, create_unicode_buffer
        buf = create_unicode_buffer(32768)
        if windll.kernel32.GetVolumePathNameW(str(path), buf, len(buf)):
            return buf.value
        return os.path.splitdrive(os.path.abspath(path))[0] + os.sep
    p = os.path.abspath(path)
    while not os.path.ismount(p):
        p = os.path.dirname(p)
    return p


def quarantine_destination(path, quarantine_dir, batch):
    """Where a file goes in quarantine: <quarantine>/<batch>/<path without drive>. Same volume only."""
    base = quarantine_dir or os.path.join(volume_root(path), QUARANTINE_NAME)
    drive, rest = os.path.splitdrive(os.path.abspath(path))
    rest = rest.lstrip('\\/')
    if drive.startswith('\\\\'):  # UNC share: keep server and share as folders
        rest = os.path.join(drive.strip('\\').replace('\\', '_'), rest)
    return os.path.join(base, batch, rest)


def move_to_quarantine(path, quarantine_dir, batch):
    """Rename within the same volume. Never copies, never overwrites."""
    dest = quarantine_destination(path, quarantine_dir, batch)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.stat(os.path.dirname(dest)).st_dev != os.stat(path).st_dev:
        raise OSError('Папка карантина на другом диске: перемещение потребовало бы копирования')
    if os.path.lexists(dest):
        raise OSError(f'В карантине уже есть файл: {dest}')
    os.rename(path, dest)
    return dest


def restore_from_quarantine(dest, path):
    if os.path.lexists(path):
        raise OSError(f'На исходном месте уже есть файл: {path}')
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.rename(dest, path)


def replace_with_hardlink(keeper_path, target_path):
    """Atomically replace target with a hard link to keeper (same volume, NTFS or POSIX)."""
    tmp = f'{target_path}.pdf-{os.getpid()}.tmp'
    os.link(keeper_path, tmp)
    try:
        os.replace(tmp, target_path)
    except BaseException:
        os.unlink(tmp)  # tmp is only our extra link to the keeper
        raise
    if not os.path.samefile(keeper_path, target_path):
        raise OSError('После замены файл не стал жёсткой ссылкой')


def break_hardlink(path):
    """Undo replace_with_hardlink: make `path` an independent copy again."""
    import shutil
    tmp = f'{path}.pdf-{os.getpid()}.tmp'
    shutil.copy2(path, tmp)
    try:
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
