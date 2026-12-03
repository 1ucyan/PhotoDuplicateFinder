"""Image decoding helpers: thumbnails, pixel-identity keys, perceptual hashes, shooting date.

Pixel keys are computed without decoding where the format allows it:
  JPEG - every segment except APPn/COM (EXIF, XMP, ICC, thumbnails, comments), up to EOI;
  PNG  - IHDR, PLTE, tRNS and IDAT chunks (text and time chunks are metadata).
Two files with the same key show the same pixels even if their metadata differs. Other formats
(HEIC, WebP, TIFF...) are decoded and the pixel buffer is hashed.
"""
import hashlib
import struct
import threading

_heif_lock = threading.Lock()
_heif_ready = False

DECODABLE_EXT = frozenset('jpg jpeg jpe jfif png heic heif hif webp tif tiff bmp dib gif avif'.split())


def decodable_ext():
    """DECODABLE_EXT minus formats this build cannot open.

    The Windows exe leaves out Pillow's AVIF codec (7.5 MB): AVIF files are still compared byte by
    byte as duplicates, they only get no thumbnail and are not analysed for similar photos.
    """
    global _decodable
    if _decodable is None:
        exts = set(DECODABLE_EXT)
        try:
            from PIL import features
            if not features.check('avif'):
                exts.discard('avif')
        except Exception:
            exts.discard('avif')
        _decodable = frozenset(exts)
    return _decodable


_decodable = None


def register_heif():
    global _heif_ready
    with _heif_lock:
        if _heif_ready:
            return
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except ImportError:
            pass
        _heif_ready = True


def make_thumbnail(path, box):
    """RGB PIL image that fits in box, honoring EXIF orientation."""
    from PIL import Image, ImageOps
    register_heif()
    with Image.open(path) as im:
        im.thumbnail(box)  # draft mode: JPEGs are decoded at reduced scale
        im = ImageOps.exif_transpose(im)
        im.thumbnail(box)  # a rotated portrait would otherwise overflow the box
        return im.convert('RGB')


# --- previews for cards: regular images, RAW, video ---------------------------------------

RAW_EXT = frozenset('dng raw cr2 cr3 crw nef nrw arw srf sr2 raf orf rw2 rwl pef srw x3f 3fr fff iiq mos mrw '
                    'erf kdc dcr mef'.split())
_TRANSPOSE = {2: 'FLIP_LEFT_RIGHT', 3: 'ROTATE_180', 4: 'FLIP_TOP_BOTTOM', 5: 'TRANSPOSE', 6: 'ROTATE_270',
              7: 'TRANSVERSE', 8: 'ROTATE_90'}


def _text(value):
    if value is None:
        return ''
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    return str(value).replace('\x00', '').strip()


def _facts(exif, width=None, height=None, orientation=1):
    """What a card shows under the photo: resolution, shooting date, camera."""
    facts = {}
    if width and height:
        if orientation in (5, 6, 7, 8):
            width, height = height, width
        facts['resolution'] = (int(width), int(height))
    if exif is not None:
        try:
            sub = exif.get_ifd(0x8769)
        except Exception:
            sub = {}
        taken = _text(sub.get(36867) or exif.get(306))
        if len(taken) >= 16 and taken[:4].isdigit() and taken[:4] != '0000':
            facts['taken'] = taken[:19]
        make, model = _text(exif.get(271)), _text(exif.get(272))
        if make.lower().endswith(' corporation'):
            make = make[:-12]
        camera = model if model.lower().startswith(make.lower().split(' ')[0]) else f'{make} {model}'.strip()
        if camera:
            facts['camera'] = camera
    return facts


def preview(path, box):
    """(RGB PIL image or None, facts) for a photo card.

    Regular images are decoded at reduced scale. RAW files show the JPEG preview the camera embeds
    in them. Video and anything else fall back to the Windows thumbnail (Shell), when available.
    """
    ext = path.rsplit('.', 1)[-1].lower() if '.' in path else ''
    img, facts = None, {}
    try:
        if ext in RAW_EXT:
            img, facts = _raw_preview(path, box)
        elif ext not in ('mov', 'mp4', 'm4v'):
            img, facts = _image_preview(path, box)
    except Exception:
        img = None
    if ext in ('mov', 'mp4', 'm4v'):
        try:
            from .dates import video_duration
            length = video_duration(path)
            if length:
                facts['duration'] = length      # shown on the thumbnail
        except Exception:                       # a damaged header: no length, the thumbnail still shows
            pass
    if img is None:
        try:
            img = shell_thumbnail(path, max(box))
            if img is not None:
                img.thumbnail(box)
        except Exception:
            img = None
    return img, facts


def _image_preview(path, box):
    from PIL import Image, ImageOps
    register_heif()
    with Image.open(path) as im:
        exif = im.getexif()
        facts = _facts(exif, *im.size, exif.get(0x112, 1))
        im.thumbnail(box)
        im = ImageOps.exif_transpose(im)
        im.thumbnail(box)
        return im.convert('RGB'), facts


def _raw_preview(path, box):
    import io
    from PIL import Image, ImageOps
    facts, orientation = {}, 1
    try:  # most RAW formats are TIFF inside: Pillow reads their tags without decoding the sensor data
        with Image.open(path) as im:
            exif = im.getexif()
            orientation = exif.get(0x112, 1) or 1
            sub = exif.get_ifd(0x8769)
            facts = _facts(exif, sub.get(0xA002), sub.get(0xA003), orientation)
    except Exception:
        pass
    orientation = raw_orientation(path) or orientation
    data = embedded_jpeg(path)
    if data is None:
        return None, facts
    im = Image.open(io.BytesIO(data))
    im.draft('RGB', box)
    im.load()
    own = im.getexif()
    if not facts.get('camera') or not facts.get('taken'):
        facts = {**_facts(own), **facts}
    if own.get(0x112):
        im = ImageOps.exif_transpose(im)
    elif orientation in _TRANSPOSE:
        im = im.transpose(getattr(Image.Transpose, _TRANSPOSE[orientation]))
    im.thumbnail(box)
    return im.convert('RGB'), facts


_TIFF_TYPES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}


def _tiff_previews(f, size):
    """(offset, length) of JPEG streams referenced by a TIFF-based RAW (CR2, NEF, ARW, DNG, PEF, RW2…)."""
    f.seek(0)
    head = f.read(8)
    e = {b'II': '<', b'MM': '>'}.get(head[:2])
    if e is None or len(head) < 8:
        return []
    if struct.unpack(e + 'H', head[2:4])[0] not in (42, 0x4F52, 0x5352, 0x55):   # TIFF, ORF, RW2
        return []
    found, seen, queue = [], set(), [struct.unpack(e + 'I', head[4:8])[0]]
    while queue and len(seen) < 32:
        off = queue.pop(0)
        if off in seen or not 8 <= off < size - 2:
            continue
        seen.add(off)
        f.seek(off)
        n = struct.unpack(e + 'H', f.read(2))[0]
        if n > 1000:
            continue
        entries = f.read(12 * n)
        tags = {}
        for k in range(len(entries) // 12):
            tag, typ, cnt = struct.unpack(e + 'HHI', entries[12 * k:12 * k + 8])
            tags[tag] = (typ, cnt, entries[12 * k + 8:12 * k + 12])
        nxt = f.read(4)

        def values(tag):
            typ, cnt, raw = tags[tag]
            fmt = {3: 'H', 4: 'I', 13: 'I'}.get(typ)
            if fmt is None:
                return []
            width = struct.calcsize(fmt)
            if width * cnt <= 4:
                data = raw[:width * cnt]
            else:
                f.seek(struct.unpack(e + 'I', raw)[0])
                data = f.read(min(width * cnt, 4096))
            return list(struct.unpack(e + fmt * (len(data) // width), data[:len(data) // width * width]))
        try:
            if 0x201 in tags and 0x202 in tags:
                found.append((values(0x201)[0], values(0x202)[0]))
            if 0x103 in tags and (values(0x103) or [0])[0] in (6, 7) and 0x111 in tags and 0x117 in tags:
                offsets, counts = values(0x111), values(0x117)
                if len(offsets) == 1 and counts:
                    found.append((offsets[0], counts[0]))
            if 0x2E in tags:                      # Panasonic RW2: JpgFromRaw stored as the tag value
                typ, cnt, raw = tags[0x2E]
                if cnt > 4:
                    found.append((struct.unpack(e + 'I', raw)[0], cnt))
            if 0x14A in tags:                     # SubIFDs: DNG and NEF keep previews there
                queue.extend(values(0x14A))
        except (struct.error, IndexError):
            pass
        if len(nxt) == 4:
            queue.append(struct.unpack(e + 'I', nxt)[0])
    return found


def raw_orientation(path):
    """EXIF orientation (1-8) from the first IFD of a TIFF-based RAW, or None."""
    try:
        with open(path, 'rb') as f:
            head = f.read(8)
            e = {b'II': '<', b'MM': '>'}.get(head[:2])
            if e is None or len(head) < 8:
                return None
            f.seek(struct.unpack(e + 'I', head[4:8])[0])
            n = struct.unpack(e + 'H', f.read(2))[0]
            entries = f.read(12 * min(n, 1000))
            for k in range(len(entries) // 12):
                tag, typ = struct.unpack(e + 'HH', entries[12 * k:12 * k + 4])
                if tag == 0x112 and typ == 3:
                    value = struct.unpack(e + 'H', entries[12 * k + 8:12 * k + 10])[0]
                    return value if 1 <= value <= 8 else None
    except (OSError, struct.error):
        return None
    return None


def _jpeg_decodable(head):
    """True if the JPEG starting with `head` is baseline or progressive (not lossless raw data)."""
    pos = 2
    while pos + 4 <= len(head):
        if head[pos] != 0xFF:
            return False
        marker = head[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0xC0, 0xC1, 0xC2):
            return True
        if marker in (0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF, 0xD9, 0xDA):
            return False
        pos += 2 + struct.unpack('>H', head[pos + 2:pos + 4])[0]
    return False


def embedded_jpeg(path, scan_limit=8 * 1024 * 1024):
    """Bytes of the largest viewable JPEG preview inside a RAW file, or None."""
    import os
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        head = f.read(96)
        spots = []
        if head.startswith(b'FUJIFILMCCD-RAW'):
            spots.append(struct.unpack('>II', head[84:92]))
        spots += _tiff_previews(f, size)
        best = None
        for off, length in sorted(set(spots), key=lambda s: -s[1]):
            if not (0 < off and 1024 <= length and off + length <= size):
                continue
            f.seek(off)
            start = f.read(min(length, 65536))
            if start[:2] != b'\xff\xd8' or not _jpeg_decodable(start):
                continue
            best = start + f.read(length - len(start))
            break
        if best is not None:
            return best
        # Other layouts (CR3, ORF, X3F…): look for JPEG streams near the start of the file.
        f.seek(0)
        data = f.read(scan_limit)
    import io
    from PIL import Image
    choice, area, pos = None, 0, 0
    for _ in range(40):
        pos = data.find(b'\xff\xd8\xff', pos)
        if pos < 0:
            break
        if _jpeg_decodable(data[pos:pos + 65536]):
            try:
                with Image.open(io.BytesIO(data[pos:])) as im:
                    w, h = im.size
                if w * h > area:
                    choice, area = pos, w * h
            except Exception:
                pass
        pos += 3
    return data[choice:] if choice is not None else None


def shell_thumbnail(path, size=256):
    """Thumbnail made by Windows itself (the one Explorer shows), as an RGB PIL image, or None.

    Used for video (first frame chosen by Windows) and for anything Pillow cannot open, such as
    RAW formats without an embedded preview when the Windows RAW extension is installed.
    """
    import sys
    if sys.platform != 'win32':
        return None
    import ctypes
    import uuid
    from ctypes import POINTER, byref, c_int, c_int32, c_long, c_uint, c_uint16, c_uint32, c_ulong, c_void_p

    class GUID(ctypes.Structure):
        _fields_ = [('d1', c_uint32), ('d2', c_uint16), ('d3', c_uint16), ('d4', ctypes.c_ubyte * 8)]

    class SIZE(ctypes.Structure):
        _fields_ = [('cx', c_long), ('cy', c_long)]

    class BITMAP(ctypes.Structure):
        _fields_ = [('type', c_long), ('width', c_long), ('height', c_long), ('stride', c_long),
                    ('planes', c_uint16), ('bits', c_uint16), ('data', c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [('size', c_uint32), ('width', c_int32), ('height', c_int32), ('planes', c_uint16),
                    ('bits', c_uint16), ('compression', c_uint32), ('image', c_uint32), ('xppm', c_int32),
                    ('yppm', c_int32), ('used', c_uint32), ('important', c_uint32)]

    ole32, shell32 = ctypes.WinDLL('ole32'), ctypes.WinDLL('shell32')
    gdi32, user32 = ctypes.WinDLL('gdi32'), ctypes.WinDLL('user32')
    ole32.CoInitializeEx.argtypes = [c_void_p, c_uint32]
    ole32.CoInitializeEx(None, 0x2 | 0x4)       # apartment-threaded, no OLE1; harmless if already done
    shell32.SHCreateItemFromParsingName.argtypes = [ctypes.c_wchar_p, c_void_p, POINTER(GUID), POINTER(c_void_p)]
    shell32.SHCreateItemFromParsingName.restype = c_long
    gdi32.GetObjectW.argtypes = [c_void_p, c_int, c_void_p]
    gdi32.GetDIBits.argtypes = [c_void_p, c_void_p, c_uint, c_uint, c_void_p, c_void_p, c_uint]
    gdi32.DeleteObject.argtypes = [c_void_p]
    user32.GetDC.argtypes = [c_void_p]
    user32.GetDC.restype = c_void_p
    user32.ReleaseDC.argtypes = [c_void_p, c_void_p]

    iid = GUID.from_buffer_copy(uuid.UUID('bcc18b79-ba16-442f-80c4-8a59c30c463b').bytes_le)  # IShellItemImageFactory
    factory = c_void_p()
    if shell32.SHCreateItemFromParsingName(path, None, byref(iid), byref(factory)) != 0 or not factory:
        return None
    vtable = ctypes.cast(factory, POINTER(POINTER(c_void_p))).contents
    release = ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vtable[2])
    get_image = ctypes.WINFUNCTYPE(c_long, c_void_p, SIZE, c_int, POINTER(c_void_p))(vtable[3])
    bitmap = c_void_p()
    try:
        # SIIGBF_BIGGERSIZEOK | SIIGBF_THUMBNAILONLY: a real thumbnail, never the file type icon
        hr = get_image(factory, SIZE(size, size), 0x1 | 0x8, byref(bitmap))
    finally:
        release(factory)
    if hr != 0 or not bitmap:
        return None
    try:
        info = BITMAP()
        if not gdi32.GetObjectW(bitmap, ctypes.sizeof(info), byref(info)):
            return None
        w, h = info.width, abs(info.height)
        header = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        dc = user32.GetDC(None)
        try:
            lines = gdi32.GetDIBits(dc, bitmap, 0, h, buf, byref(header), 0)
        finally:
            user32.ReleaseDC(None, dc)
        if lines != h:
            return None
        from PIL import Image
        return Image.frombuffer('RGBA', (w, h), buf.raw, 'raw', 'BGRA', 0, 1).convert('RGB')
    finally:
        gdi32.DeleteObject(bitmap)


# --- pixel identity without decoding -------------------------------------------------------

def jpeg_pixel_key(data):
    if data[:2] != b'\xff\xd8':
        return None
    h = hashlib.blake2b(digest_size=20)
    pos, n = 2, len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            return None
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker == 0xD9:
            break
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            pos += 2
            continue
        length = struct.unpack('>H', data[pos + 2:pos + 4])[0]
        end = pos + 2 + length
        if marker == 0xDA:  # start of scan: entropy-coded data (and later scans) up to EOI
            eoi = data.find(b'\xff\xd9', end)
            if eoi < 0:
                return None
            h.update(data[pos:eoi + 2])
            return 'jpeg:' + h.hexdigest()
        if not (0xE0 <= marker <= 0xEF or marker == 0xFE):  # skip APPn and comments
            h.update(data[pos:end])
        pos = end
    return None


_PNG_PIXEL_CHUNKS = {b'IHDR', b'PLTE', b'tRNS', b'IDAT'}


def png_pixel_key(data):
    if data[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    h = hashlib.blake2b(digest_size=20)
    pos = 8
    while pos + 8 <= len(data):
        length, ctype = struct.unpack('>I4s', data[pos:pos + 8])
        if ctype in _PNG_PIXEL_CHUNKS:
            h.update(ctype + data[pos + 8:pos + 8 + length])
        if ctype == b'IEND':
            return 'png:' + h.hexdigest()
        pos += 12 + length
    return None


def decoded_pixel_key(im):
    h = hashlib.blake2b(digest_size=20)
    h.update(f'{im.mode}:{im.size}'.encode())
    h.update(im.tobytes())
    return 'pix:' + h.hexdigest()


# --- perceptual hash -------------------------------------------------------------------------

def dhash(im):
    """64-bit difference hash of an (already oriented) image, as 16 hex digits."""
    from PIL import Image
    small = im.convert('L').resize((9, 8), Image.Resampling.LANCZOS)
    px = list(small.getdata())
    bits = 0
    for y in range(8):
        row = px[y * 9:(y + 1) * 9]
        for x in range(8):
            bits = (bits << 1) | (row[x] < row[x + 1])
    return f'{bits:016x}'


def _taken(im):
    try:
        exif = im.getexif()
        raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)
        return str(raw).strip()[:19] if raw else None
    except Exception:
        return None


def analyze(path):
    """(pixel_key, dhash, width, height, taken); decoding problems yield None fields."""
    from PIL import Image, ImageOps
    register_heif()
    ext = path.rsplit('.', 1)[-1].lower()
    key = None
    if ext in ('jpg', 'jpeg', 'jpe', 'jfif', 'png'):
        with open(path, 'rb') as f:
            data = f.read()
        key = jpeg_pixel_key(data) if ext != 'png' else png_pixel_key(data)
    with Image.open(path) as im:
        width, height = im.size
        taken = _taken(im)
        if key is None:
            im.load()
            key = decoded_pixel_key(im)
            small = im.copy()
            small.thumbnail((256, 256))
        else:
            im.draft('RGB', (256, 256))
            small = im.copy()
            small.thumbnail((256, 256))
        small.info = im.info
        try:
            small = ImageOps.exif_transpose(small)
        except Exception:
            pass
        return key, dhash(small), width, height, taken
