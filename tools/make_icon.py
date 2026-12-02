"""Write the .ico embedded in the exe (Explorer, Start menu, shortcuts).

Same picture as photodup/ui/icon.py, which draws the window icon at run time: a green tile with two
photos, the front one white with a green landscape, readable at 16 px on light and dark backgrounds.
"""
import sys

from PIL import Image, ImageDraw

TILE = (31, 122, 85, 255)
SUN = (83, 191, 141, 255)
SIZES = [16, 20, 24, 32, 40, 48, 64, 128, 256]


def draw(size):
    big = 1024                                    # draw large, then scale down: smooth edges
    s = big / 256
    im = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    box = lambda x0, y0, x1, y1: [x0 * s, y0 * s, x1 * s, y1 * s]
    d.rounded_rectangle(box(8, 8, 248, 248), radius=52 * s, fill=TILE)
    back = Image.new('RGBA', im.size, (0, 0, 0, 0))
    ImageDraw.Draw(back).rounded_rectangle(box(44, 40, 168, 164), radius=16 * s, fill=(255, 255, 255, 60),
                                           outline=(255, 255, 255, 170), width=int(10 * s))
    im = Image.alpha_composite(im, back)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle(box(86, 90, 214, 218), radius=16 * s, fill=(255, 255, 255, 255))
    scene = Image.new('RGBA', im.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(scene)
    sd.polygon([(x * s, y * s) for x, y in ((96, 210), (134, 150), (156, 178), (172, 160), (206, 210))], fill=TILE)
    sd.ellipse(box(166, 116, 188, 138), fill=SUN)
    mask = Image.new('L', im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(box(100, 104, 200, 204), radius=8 * s, fill=255)
    im.paste(scene, (0, 0), Image.composite(scene.getchannel('A'), Image.new('L', im.size, 0), mask))
    return im.resize((size, size), Image.LANCZOS)


if __name__ == '__main__':
    out = sys.argv[1] if len(sys.argv) > 1 else 'icon.ico'
    images = [draw(n) for n in SIZES]
    images[-1].save(out, sizes=[(n, n) for n in SIZES], append_images=images[:-1])
    print('icon:', out)
