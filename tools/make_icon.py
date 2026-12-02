"""Draw the application icon: two photo frames on the light table, the front one green (the keeper)."""
import sys

from PIL import Image, ImageDraw


def draw(size):
    s = size / 256
    im = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([8 * s, 8 * s, 248 * s, 248 * s], radius=52 * s, fill=(232, 234, 230, 255))
    d.rounded_rectangle([46 * s, 40 * s, 170 * s, 164 * s], radius=18 * s, fill=(255, 255, 255, 255),
                        outline=(150, 156, 150, 255), width=max(1, int(8 * s)))
    d.rounded_rectangle([88 * s, 92 * s, 212 * s, 216 * s], radius=18 * s, fill=(255, 255, 255, 255),
                        outline=(31, 122, 85, 255), width=max(1, int(12 * s)))
    d.polygon([(108 * s, 194 * s), (140 * s, 150 * s), (160 * s, 174 * s), (172 * s, 160 * s), (194 * s, 194 * s)],
              fill=(31, 122, 85, 255))
    d.ellipse([170 * s, 112 * s, 190 * s, 132 * s], fill=(31, 122, 85, 255))
    return im


if __name__ == '__main__':
    out = sys.argv[1] if len(sys.argv) > 1 else 'icon.ico'
    sizes = [16, 24, 32, 48, 64, 128, 256]
    draw(256).save(out, sizes=[(n, n) for n in sizes])
    print('icon:', out)
