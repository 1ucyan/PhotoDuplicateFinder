"""Write a small HEIC photo for the self-test of the built exe (`--smoke` with PHOTODUP_SMOKE_HEIC).

Runs with the full libraries of the build environment: saving needs the real x265 encoder, which
the exe replaces with a stub (tools/x265_stub.py). The exe must still be able to read the file.
"""
import os
import sys

from PIL import Image, ImageDraw
from pillow_heif import register_heif_opener


def main(path):
    register_heif_opener()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    im = Image.new('RGB', (96, 64), (31, 122, 85))
    draw = ImageDraw.Draw(im)
    draw.rectangle((12, 10, 60, 50), fill=(243, 244, 242))
    draw.ellipse((50, 20, 86, 56), fill=(180, 68, 44))
    im.save(path, format='HEIF', quality=90)
    with Image.open(path) as check:
        assert check.size == (96, 64), check.size
    print('HEIC sample:', path, os.path.getsize(path), 'bytes')


if __name__ == '__main__':
    main(sys.argv[1])
