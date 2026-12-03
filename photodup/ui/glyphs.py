"""Small line icons for the sidebar corner: theme modes and help.

Each icon is geometry on a 24-unit grid, drawn at run time with QPainter in the theme's colour, so
it stays sharp at any screen scale and needs no image files. The data has no Qt imports, so the
same shapes can be rendered elsewhere for a preview.

Primitives (coordinates in grid units):
  ('ring', cx, cy, r)                      stroked circle
  ('dot', cx, cy, r)                       filled circle
  ('line', x1, y1, x2, y2)                 stroked segment, round ends
  ('halfdisc', cx, cy, r)                  filled right half of a circle
  ('arc', cx, cy, r, a0, a1)               stroked arc, degrees, clockwise on screen (0 = right, 90 = down)
  ('crescent', ax, ay, ar, bx, by, br)     outline of circle A minus circle B
"""
import math

STROKE = 1.9

_RAYS = [(12 + math.cos(math.radians(a)) * 6.9, 12 + math.sin(math.radians(a)) * 6.9,
          12 + math.cos(math.radians(a)) * 9.3, 12 + math.sin(math.radians(a)) * 9.3) for a in range(0, 360, 45)]

GLYPHS = {
    'system': [('ring', 12, 12, 8.6), ('halfdisc', 12, 12, 8.6)],
    'light': [('ring', 12, 12, 3.9)] + [('line', *r) for r in _RAYS],
    'dark': [('crescent', 11.4, 12.6, 8.3, 16.6, 7.4, 6.4)],
    'help': [('ring', 12, 12, 8.6), ('arc', 12, 9.7, 2.65, 180, 390), ('line', 14.3, 11.03, 12, 13.2),
             ('dot', 12, 16.75, 1.2)],
}


def arc_points(cx, cy, r, a0, a1, steps=32):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / steps)),
             cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / steps))) for i in range(steps + 1)]


def qicon(name, color, size=18, hover=None):
    """QIcon of glyph `name` in `color` (and `hover` colour under the mouse), crisp at 1x and 2x."""
    from PySide6.QtGui import QIcon
    icon = QIcon()
    for mode, c in ((QIcon.Mode.Normal, color), (QIcon.Mode.Active, hover or color)):
        for pix in _pixmaps(name, c, size):
            icon.addPixmap(pix, mode)
    return icon


def _pixmaps(name, color, size):
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
    out = []
    for ratio in (1, 2):
        px = size * ratio
        pix = QPixmap(px, px)
        pix.fill(Qt.GlobalColor.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        k = px / 24
        pen = QPen(QColor(color), STROKE * k, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                   Qt.PenJoinStyle.RoundJoin)
        fill = QBrush(QColor(color))

        def pt(x, y):
            return QPointF(x * k, y * k)

        def circle(cx, cy, r):
            return QRectF((cx - r) * k, (cy - r) * k, 2 * r * k, 2 * r * k)
        for shape, *v in GLYPHS[name]:
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            if shape == 'ring':
                p.drawEllipse(circle(*v))
            elif shape == 'line':
                p.drawLine(pt(v[0], v[1]), pt(v[2], v[3]))
            elif shape == 'arc':
                p.drawPolyline(QPolygonF([pt(x, y) for x, y in arc_points(*v)]))
            elif shape == 'crescent':
                a, b = QPainterPath(), QPainterPath()
                a.addEllipse(circle(*v[:3]))
                b.addEllipse(circle(*v[3:]))
                p.drawPath(a.subtracted(b))
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fill)
                if shape == 'dot':
                    p.drawEllipse(circle(*v))
                elif shape == 'halfdisc':
                    cx, cy, r = v
                    p.drawPolygon(QPolygonF([pt(x, y) for x, y in arc_points(cx, cy, r, -90, 90)]))
        p.end()
        pix.setDevicePixelRatio(ratio)
        out.append(pix)
    return out
