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
