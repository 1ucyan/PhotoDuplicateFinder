"""«Смена даты»: file creation and modification dates become the shooting date.

Where the shooting date comes from, in this order:
  EXIF   - DateTimeOriginal (then DateTimeDigitized) with OffsetTimeOriginal and SubSecTimeOriginal
           when present: JPEG, TIFF and TIFF-based RAW, CR3, RAF are read directly; HEIC, PNG, WebP
           and AVIF through Pillow;
  video  - MOV/MP4/M4V: Apple's com.apple.quicktime.creationdate (has a time zone), else the movie
           header creation time (UTC by the QuickTime/MP4 specification);
  name   - IMG_20230512_141530.jpg, 2023-05-12 14.15.30.jpg, IMG-20230512-WA0001.jpg (date only: noon).
A time without a zone is taken as local time of this computer, as Windows Explorer shows it.

Only file times change, never the file contents. Old times go to the `date_log` table, so a batch
can be undone from the journal. Caches keyed by the file signature are carried over to the new
times, so the next search does not have to read these files again.
"""
import os
import re
import struct
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .db import connect, exclusive_operation, now
from .fsutil import PHOTO_EXT, VIDEO_EXT, Cancelled, extension, file_id, iter_files, make_stop, signature

SOURCES = {'exif': 'EXIF', 'video': 'Видео', 'name': 'Имя файла', 'name_date': 'Имя файла (только дата)',
           'manual': 'Задана вручную'}
TOLERANCE_NS = 2 * 10 ** 9          # FAT keeps modification time to 2 s; closer than this counts as equal
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)


def _noop(*_):
    pass


@dataclass
class Taken:
    when: datetime          # naive = local time of this computer; aware = exact moment
    source: str             # key of SOURCES

    def text(self):
        return self.when.strftime('%Y-%m-%d %H:%M:%S')


# --- EXIF inside TIFF structures -------------------------------------------------------------

_TIFF_MAGIC = (42, 0x4F52, 0x5352, 0x55)          # TIFF, Olympus ORF, ORF variant, Panasonic RW2
_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}


def _tiff_taken(read):
    """Shooting date from a TIFF structure. read(offset, n) returns bytes relative to the TIFF header."""
    head = read(0, 8)
    e = {b'II': '<', b'MM': '>'}.get(head[:2])
    if e is None or len(head) < 8 or struct.unpack(e + 'H', head[2:4])[0] not in _TIFF_MAGIC:
        return None

    def ifd(offset):
        if not 8 <= offset < 1 << 30:
            return {}
        count = read(offset, 2)
        if len(count) < 2:
            return {}
        n = min(struct.unpack(e + 'H', count)[0], 1000)
        raw = read(offset + 2, 12 * n)
        tags = {}
        for k in range(len(raw) // 12):
            tag, typ, cnt = struct.unpack(e + 'HHI', raw[12 * k:12 * k + 8])
            tags[tag] = (typ, cnt, raw[12 * k + 8:12 * k + 12])
        return tags

    def value(tags, tag):
        if tag not in tags:
            return None
        typ, cnt, raw = tags[tag]
        size = _TYPE_SIZE.get(typ, 1) * min(cnt, 64)
        data = raw[:size] if size <= 4 else read(struct.unpack(e + 'I', raw)[0], size)
        if typ == 2:
            return data.split(b'\x00', 1)[0].decode('ascii', 'replace').strip()
        if typ == 4 and len(data) >= 4:
            return struct.unpack(e + 'I', data[:4])[0]
        return None

    first = ifd(struct.unpack(e + 'I', head[4:8])[0])
    exif = ifd(value(first, 0x8769) or 0)
    for tags in (exif, first):                     # CR3 keeps the EXIF tags in a TIFF of their own
        for date_tag, offset_tag, sub_tag in ((0x9003, 0x9011, 0x9291), (0x9004, 0x9012, 0x9292)):
            when = parse_exif_datetime(value(tags, date_tag), value(tags, offset_tag), value(tags, sub_tag))
            if when:
                return when
    return None


def parse_exif_datetime(text, offset=None, subsec=None):
    """'2023:05:12 14:15:30' (+ '+03:00', '123') -> datetime, aware when the offset is known."""
    if not text:
        return None
    m = re.match(r'\s*(\d{4})[:\-.](\d{2})[:\-.](\d{2})[ T](\d{2}):(\d{2}):(\d{2})', text)
    if not m or m.group(1) == '0000':
        return None
    try:
        when = datetime(*map(int, m.groups()))
    except ValueError:
        return None
    digits = re.sub(r'\D', '', subsec or '')[:6]
    if digits:
        when = when.replace(microsecond=int(digits.ljust(6, '0')))
    zone = re.fullmatch(r'\s*([+-])(\d{2}):?(\d{2})\s*', offset or '')
    if zone:
        minutes = int(zone.group(2)) * 60 + int(zone.group(3))
        if minutes <= 14 * 60:
            when = when.replace(tzinfo=timezone(timedelta(minutes=minutes if zone.group(1) == '+' else -minutes)))
    return when if 1900 < when.year < 2200 else None


def _buffer_reader(data, base=0):
    return lambda off, n: data[base + off:base + off + n] if off >= 0 else b''


def _file_reader(f, base=0):
    def read(off, n):
        if off < 0:
            return b''
        f.seek(base + off)
        return f.read(n)
    return read


def _jpeg_exif(data):
    """Shooting date from the APP1 Exif segment of JPEG bytes (the segment must be inside `data`)."""
    pos = 2
    while pos + 4 <= len(data) and data[pos] == 0xFF:
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0xD9, 0xDA):                 # end of image, start of scan: no metadata after this
            return None
        length = struct.unpack('>H', data[pos + 2:pos + 4])[0]
        if marker == 0xE1 and data[pos + 4:pos + 10] == b'Exif\x00\x00':
            found = _tiff_taken(_buffer_reader(data, pos + 10))
            if found:
                return found
        pos += 2 + length
    return None


def exif_taken(path):
    """Shooting date from the photo's own metadata, or None."""
    ext = extension(path)
    with open(path, 'rb') as f:
        head = f.read(1 << 16)
        if head[:2] == b'\xff\xd8':
            if len(head) == 1 << 16:
                head += f.read(1 << 18)            # EXIF segments may follow large APP segments
            return _jpeg_exif(head)
        if head[:2] in (b'II', b'MM'):
            found = _tiff_taken(_file_reader(f))
            if found:
                return found
        if head.startswith(b'FUJIFILMCCD-RAW') and len(head) >= 92:
            off, length = struct.unpack('>II', head[84:92])
            f.seek(off)
            return _jpeg_exif(f.read(min(length, 1 << 18)))
        if ext == 'cr3':
            f.seek(0)
            data = f.read(1 << 21)
            for box in (b'CMT2', b'CMT1'):
                at = data.find(box)
                if at > 4:
                    found = _tiff_taken(_buffer_reader(data, at + 4))
                    if found:
                        return found
    found = _pillow_taken(path)
    if found:
        return found
    # Last resort (HEIC without the decoder, WebP, PNG eXIf): an Exif block near the start of the file.
    for marker in (b'Exif\x00\x00',):
        at = head.find(marker)
        if at >= 0:
            found = _tiff_taken(_buffer_reader(head, at + len(marker)))
            if found:
                return found
    return None


def _pillow_taken(path):
    try:
        from PIL import Image
        from .imaging import register_heif
        register_heif()
        with Image.open(path) as im:
            exif = im.getexif()
            sub = exif.get_ifd(0x8769)
            for date_tag, offset_tag, sub_tag in ((36867, 36881, 37521), (36868, 36882, 37522)):
                when = parse_exif_datetime(_text(sub.get(date_tag)), _text(sub.get(offset_tag)),
                                           _text(sub.get(sub_tag)))
                if when:
                    return when
    except Exception:
        return None
    return None


def _text(value):
    if value is None:
        return None
    if isinstance(value, bytes):
        value = value.decode('ascii', 'replace')
    return str(value).replace('\x00', '').strip()


# --- QuickTime / MP4 ------------------------------------------------------------------------

def _boxes(data, start=0, end=None):
    """(type, payload_start, payload_end) of the boxes in data[start:end]."""
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack('>I4s', data[pos:pos + 8])
        head = 8
        if size == 1 and pos + 16 <= end:
            size, head = struct.unpack('>Q', data[pos + 8:pos + 16])[0], 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        pos += size


def _moov(f):
    """Bytes of the moov box (at most 64 MB), wherever it is in the file."""
    f.seek(0, os.SEEK_END)
    total = f.tell()
    pos = 0
    while pos + 8 <= total:
        f.seek(pos)
        head = f.read(16)
        size, kind = struct.unpack('>I4s', head[:8])
        offset = 8
        if size == 1:
            size, offset = struct.unpack('>Q', head[8:16])[0], 16
        elif size == 0:
            size = total - pos
        if size < offset:
            return None
        if kind == b'moov':
            if size > 64 << 20:
                return None
            f.seek(pos)
            return f.read(size)
        pos += size
    return None


def video_taken(path):
    with open(path, 'rb') as f:
        moov = _moov(f)
    if not moov:
        return None
    created, apple = None, None
    for kind, a, b in _boxes(moov, 8):
        if kind == b'mvhd' and b - a >= 12:
            seconds = struct.unpack('>Q', moov[a + 4:a + 12])[0] if moov[a] == 1 else \
                struct.unpack('>I', moov[a + 4:a + 8])[0]
            if seconds:
                when = _QT_EPOCH + timedelta(seconds=seconds)
                if when.year >= 1971:
                    created = when
        elif kind == b'meta':                       # QuickTime meta: no version field; ISO meta: 4 bytes of it
            apple = _apple_creationdate(moov, a, b) or _apple_creationdate(moov, a + 4, b) or apple
        elif kind == b'udta':
            for k2, a2, b2 in _boxes(moov, a, b):
                if k2 == b'meta':
                    apple = _apple_creationdate(moov, a2, b2) or _apple_creationdate(moov, a2 + 4, b2) or apple
    return apple or created


def video_duration(path):
    """Length of a MOV/MP4/M4V in seconds from its movie header (mvhd), or None."""
    with open(path, 'rb') as f:
        moov = _moov(f)
    if not moov:
        return None
    for kind, a, b in _boxes(moov, 8):
        if kind != b'mvhd':
            continue
        if moov[a] == 1 and b - a >= 32:
            scale, length = struct.unpack('>IQ', moov[a + 20:a + 32])
            unknown = 0xFFFFFFFFFFFFFFFF
        elif b - a >= 20:
            scale, length = struct.unpack('>II', moov[a + 12:a + 20])
            unknown = 0xFFFFFFFF
        else:
            return None
        return length / scale if scale and length != unknown else None
    return None


def _apple_creationdate(data, a, b):
    """com.apple.quicktime.creationdate from a QuickTime meta box (keys + ilst)."""
    keys, items = [], {}
    for kind, x, y in _boxes(data, a, b):
        if kind == b'keys' and y - x >= 8:
            count = struct.unpack('>I', data[x + 4:x + 8])[0]
            pos = x + 8
            for _ in range(min(count, 512)):
                if pos + 8 > y:
                    break
                size = struct.unpack('>I', data[pos:pos + 4])[0]
                if size < 8:
                    break
                keys.append(data[pos + 8:pos + size].decode('utf-8', 'replace'))
                pos += size
        elif kind == b'ilst':
            for item, p, q in _boxes(data, x, y):
                index = struct.unpack('>I', item)[0]
                for k3, r, s in _boxes(data, p, q):
                    if k3 == b'data' and s - r > 8:
                        items[index] = data[r + 8:s]
    for i, key in enumerate(keys, 1):
        if key == 'com.apple.quicktime.creationdate' and i in items:
            text = items[i].decode('utf-8', 'replace').strip()
            m = re.match(r'(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?([+-]\d{2}:?\d{2}|Z)?', text)
            if m:
                zone = m.group(7)
                zone = '+00:00' if zone == 'Z' else zone
                return parse_exif_datetime(f'{m.group(1)}:{m.group(2)}:{m.group(3)} '
                                           f'{m.group(4)}:{m.group(5)}:{m.group(6)}', zone)
    return None


# --- file name ------------------------------------------------------------------------------

_NAME_DATETIME = re.compile(r'(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_ T.]{0,3}'
                            r'(\d{2})[-_.:h]?(\d{2})[-_.:m]?(\d{2})(?:\d{1,3})?(?!\d)')
_NAME_DATE = re.compile(r'(?<!\d)((?:19|20)\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)')


def name_taken(path):
    name = os.path.splitext(os.path.basename(path))[0]
    latest = datetime.now().year + 1
    for m in _NAME_DATETIME.finditer(name):
        try:
            when = datetime(*map(int, m.groups()))
        except ValueError:
            continue
        if 1990 <= when.year <= latest:
            return Taken(when, 'name')
    for m in _NAME_DATE.finditer(name):
        try:
            when = datetime(*map(int, m.groups()), 12, 0, 0)
        except ValueError:
            continue
        if 1990 <= when.year <= latest:
            return Taken(when, 'name_date')
    return None


def shooting_date(path, use_names=True):
    """Taken(...) for a photo or video, or None when nothing tells the shooting date."""
    when, source = None, None
    try:
        if extension(path) in VIDEO_EXT:
            when, source = video_taken(path), 'video'
        else:
            when, source = exif_taken(path), 'exif'
    except (OSError, struct.error, ValueError, OverflowError):
        when = None
    if when:
        return Taken(when, source)
    return name_taken(path) if use_names else None


# --- times ----------------------------------------------------------------------------------

def to_ns(when, shift_hours=0):
    """Moment as nanoseconds since 1970 UTC; a naive time is local time of this computer."""
    when = when + timedelta(hours=shift_hours)
    if when.tzinfo is None:
        seconds = int(when.replace(microsecond=0).timestamp())     # local zone with its summer time
        return seconds * 10 ** 9 + when.microsecond * 1000
    delta = when - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 10 ** 9 + delta.microseconds * 1000


def local_text(ns):
    if ns is None:
        return ''
    return datetime.fromtimestamp(ns / 1e9).strftime('%Y-%m-%d %H:%M:%S')


def created_ns(st):
    """Creation time on Windows; None elsewhere, where this program cannot set it."""
    if sys.platform != 'win32':
        return None
    value = getattr(st, 'st_birthtime_ns', None)
    return st.st_ctime_ns if value is None else value     # before 3.12 st_ctime was the creation time


def same_time(a, b):
    return a is not None and b is not None and abs(a - b) <= TOLERANCE_NS


def set_times(path, created, modified):
    """Write creation (Windows only; None keeps it) and modification time, in ns since 1970 UTC."""
    if sys.platform == 'win32':
        _set_times_windows(path, created, modified)
        return
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, modified))


def _set_times_windows(path, created, modified):
    import ctypes
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [('low', wintypes.DWORD), ('high', wintypes.DWORD)]

    def filetime(ns):
        value = ns // 100 + 116444736000000000
        return FILETIME(value & 0xFFFFFFFF, value >> 32)
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    k32.SetFileTime.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    full = os.path.abspath(path)
    if len(full) >= 248 and not full.startswith('\\\\'):
        full = '\\\\?\\' + full
    # FILE_WRITE_ATTRIBUTES, share read/write/delete, OPEN_EXISTING, do not follow reparse points
    handle = k32.CreateFileW(full, 0x100, 0x7, None, 3, 0x00200000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        c = filetime(created) if created is not None else None
        m = filetime(modified)
        if not k32.SetFileTime(handle, ctypes.byref(c) if c else None, None, ctypes.byref(m)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)


# --- check ----------------------------------------------------------------------------------

@dataclass
class DateCheck:
    rows: list = field(default_factory=list)       # dicts, see _row
    errors: list = field(default_factory=list)     # (path, message)

    def counts(self):
        out = {'differs': 0, 'same': 0, 'nodate': 0}
        for r in self.rows:
            out[r['state']] += 1
        return out


def row_state(target, created, modified):
    """'nodate' without a shooting date, 'same' when the file dates already match it, else 'differs'."""
    if target is None:
        return 'nodate'
    if same_time(modified, target) and (created is None or same_time(created, target)):
        return 'same'
    return 'differs'


def _row(path, st, taken, shift_hours):
    created, modified = created_ns(st), st.st_mtime_ns
    try:
        target = to_ns(taken.when, shift_hours) if taken else None
    except (OSError, OverflowError, ValueError):     # a date the system clock cannot express
        taken, target = None, None
    state = row_state(target, created, modified)
    return {'path': path, 'size': st.st_size, 'mtime_ns': modified, 'created_ns': created,
            'ino': file_id(st.st_ino), 'source': taken.source if taken else None,
            'taken': (taken.when + timedelta(hours=shift_hours)).strftime('%Y-%m-%d %H:%M:%S') if taken else '',
            'target_ns': target, 'state': state}


def check_dates(roots, *, include_video=True, use_names=True, shift_hours=0, cancel=None, progress=_noop,
                threads=1):
    """Read the shooting date of every photo (and video) under roots; nothing is changed."""
    from .scan import resolve_roots
    stop = make_stop(cancel)
    result = DateCheck()
    exts = PHOTO_EXT | VIDEO_EXT if include_video else PHOTO_EXT
    files = []
    for path, st in iter_files(resolve_roots(roots), exts, stop, lambda p, e: result.errors.append((str(p), str(e)))):
        files.append((path, st))
        if len(files) % 1000 == 0:
            progress('Ищу файлы', len(files), 0, path)
    total = len(files)

    def one(item):
        stop()
        path, st = item
        return _row(path, st, shooting_date(path, use_names), shift_hours)
    with ThreadPoolExecutor(max_workers=max(1, threads)) as pool:
        for i, row in enumerate(pool.map(one, files), 1):
            result.rows.append(row)
            if i % 25 == 0 or i == total:
                progress('Читаю даты съёмки', i, total, row['path'])
    return result


# --- apply and undo -------------------------------------------------------------------------

def _carry_caches(con, path, old, new):
    """The file contents did not change: caches keyed by its signature follow the new times."""
    size, mtime, ctime, dev, ino = old
    con.execute('UPDATE hash_cache SET mtime_ns=?, ctime_ns=? WHERE path=? AND size=? AND mtime_ns=? AND ctime_ns=? '
                'AND dev=? AND ino=?', (new[1], new[2], path, size, mtime, ctime, dev, ino))
    con.execute('UPDATE files SET mtime_ns=?, ctime_ns=? WHERE path=? AND size=? AND mtime_ns=? AND ctime_ns=? '
                'AND dev=? AND ino=?', (new[1], new[2], path, size, mtime, ctime, dev, ino))
    con.execute('UPDATE image_cache SET mtime_ns=? WHERE path=? AND size=? AND mtime_ns=?',
                (new[1], path, size, mtime))


def apply_dates(db, rows, *, cancel=None, progress=_noop):
    """Set creation and modification time of each row to its shooting date (rows from check_dates).

    A file that changed since the check is skipped.
    Returns {'changed', 'failed', 'cancelled', 'batch', 'changed_paths'}.
    """
    from .actions import new_batch
    stop = make_stop(cancel)
    batch = new_batch()
    result = {'changed': 0, 'failed': 0, 'cancelled': False, 'batch': batch, 'changed_paths': set()}
    rows = [r for r in rows if r.get('target_ns') is not None]
    with exclusive_operation(db), connect(db) as con:
        for i, r in enumerate(rows, 1):
            try:
                stop()
            except Cancelled:
                result['cancelled'] = True
                break
            path, target = r['path'], r['target_ns']
            log_id = None
            try:
                st = os.stat(path, follow_symlinks=False)
                if (st.st_size, st.st_mtime_ns, file_id(st.st_ino)) != (r['size'], r['mtime_ns'], r['ino']):
                    raise OSError('Файл изменился после проверки; дата не изменена')
                old = signature(st)
                log_id = con.execute(
                    'INSERT INTO date_log(batch,time,path,status,source,taken,new_ns,old_created_ns,old_modified_ns) '
                    "VALUES(?,?,?,'pending',?,?,?,?,?)",
                    (batch, now(), path, r['source'], r['taken'], target, created_ns(st), st.st_mtime_ns)).lastrowid
                con.commit()
                set_times(path, target, target)
                after = os.stat(path, follow_symlinks=False)
                if not same_time(after.st_mtime_ns, target):
                    raise OSError('Система не приняла новую дату')
                _carry_caches(con, path, old, signature(after))
                con.execute("UPDATE date_log SET status='changed' WHERE id=?", (log_id,))
                result['changed'] += 1
                result['changed_paths'].add(path)
            except OSError as e:
                message = str(e)
                if log_id is None:
                    con.execute("INSERT INTO date_log(batch,time,path,status,message,source,taken,new_ns) "
                                "VALUES(?,?,?,'failed',?,?,?,?)",
                                (batch, now(), path, message, r['source'], r['taken'], target))
                else:
                    con.execute("UPDATE date_log SET status='failed', message=? WHERE id=?", (message, log_id))
                result['failed'] += 1
            con.commit()
            progress('Меняю даты', i, len(rows), path)
    return result


def undo_dates(db, batch, *, cancel=None, progress=_noop):
    """Give the files of a batch their previous dates back, unless a file changed again since."""
    stop = make_stop(cancel)
    result = {'restored': 0, 'failed': 0, 'skipped': 0, 'cancelled': False}
    with exclusive_operation(db), connect(db) as con:
        rows = con.execute("SELECT * FROM date_log WHERE batch=? AND status='changed' ORDER BY id DESC",
                           (batch,)).fetchall()
        for i, r in enumerate(rows, 1):
            try:
                stop()
            except Cancelled:
                result['cancelled'] = True
                break
            try:
                st = os.stat(r['path'], follow_symlinks=False)
                if not same_time(st.st_mtime_ns, r['new_ns']):
                    raise OSError('Файл изменён после смены даты; прежняя дата не возвращена')
                old = signature(st)
                set_times(r['path'], r['old_created_ns'], r['old_modified_ns'])
                _carry_caches(con, r['path'], old, signature(os.stat(r['path'], follow_symlinks=False)))
            except OSError as e:
                con.execute('UPDATE date_log SET message=? WHERE id=?', (f'Откат не выполнен: {e}', r['id']))
                result['failed'] += 1
            else:
                con.execute("UPDATE date_log SET status='restored', message=NULL WHERE id=?", (r['id'],))
                result['restored'] += 1
            con.commit()
            progress('Возвращаю даты', i, len(rows), r['path'])
    return result
