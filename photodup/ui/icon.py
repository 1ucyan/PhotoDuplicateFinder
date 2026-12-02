"""The application icon, drawn at run time (window title bar, taskbar, Alt+Tab).

Same picture as tools/make_icon.py, which writes the .ico embedded in the exe: a green tile with
two photos, the front one white with a green landscape. A dark-green tile with white shapes stays
readable at 16 px on both light and dark backgrounds.
"""
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF

TILE = QColor('#1F7A55')
SUN = QColor('#53BF8D')
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def draw(size):
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = size / 256

    def rect(x0, y0, x1, y1):
        return QRectF(x0 * s, y0 * s, (x1 - x0) * s, (y1 - y0) * s)

    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(TILE))
    p.drawRoundedRect(rect(8, 8, 248, 248), 52 * s, 52 * s)
    # back photo: translucent white frame
    p.setBrush(QBrush(QColor(255, 255, 255, 60)))
    p.setPen(QPen(QColor(255, 255, 255, 170), max(1.0, 10 * s)))
    p.drawRoundedRect(rect(44, 40, 168, 164), 16 * s, 16 * s)
    # front photo: white card with a green landscape
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(QColor('#FFFFFF')))
    p.drawRoundedRect(rect(86, 90, 214, 218), 16 * s, 16 * s)
    clip = QPainterPath()
    clip.addRoundedRect(rect(100, 104, 200, 204), 8 * s, 8 * s)
    p.setClipPath(clip)
    p.setBrush(QBrush(TILE))
    p.drawPolygon(QPolygonF([QPointF(x * s, y * s) for x, y in
                             ((96, 210), (134, 150), (156, 178), (172, 160), (206, 210))]))
    p.setBrush(QBrush(SUN))
    p.drawEllipse(rect(166, 116, 188, 138))
    p.end()
    return pix


def app_icon():
    icon = QIcon()
    for n in SIZES:
        icon.addPixmap(draw(n))
    return icon
