"""Visual tokens. The interface is a quiet "light table": nearly monochrome chrome, so the
photos carry the colour. One accent (green = the file that stays), one warning colour
(muted red = marked for removal)."""
import os
from string import Template

LIGHT = dict(
    bg='#F3F4F2',        # table surface
    surface='#FFFFFF',   # panels, cards
    sunken='#E8EAE6',    # light table under thumbnails
    line='#DCDFDA',
    grip='#E6E8E4',      # column edges in table headers: barely there
    text='#1E2124',      # graphite
    muted='#687068',
    accent='#1F7A55',    # keeper green
    accent_soft='#E2F0E8',
    on_accent='#FFFFFF',
    danger='#B4442C',
    danger_soft='#F7E7E2',
)

DARK = dict(
    bg='#161718',
    surface='#1E2021',
    sunken='#111213',
    line='#303334',
    grip='#2A2D2E',
    text='#E6E8E4',
    muted='#99A098',
    accent='#53BF8D',
    accent_soft='#1D3128',
    on_accent='#0E1A14',
    danger='#E3846C',
    danger_soft='#3A241F',
)

FONT_FAMILIES = ['Segoe UI Variable Text', 'Segoe UI', 'Inter', 'Noto Sans', 'sans-serif']

QSS = Template('''
* { font-size: 10pt; }
QToolTip { background: $surface; color: $text; border: 1px solid $line; padding: 4px 6px; }

QFrame#Sidebar { background: $bg; border-right: 1px solid $line; }
QLabel#AppName { font-size: 11pt; font-weight: 600; padding: 18px 18px 14px 18px; }
QLabel#Version { color: $muted; font-size: 8.5pt; padding: 12px 18px; }
QListWidget#Nav { background: transparent; border: none; outline: 0; }
QListWidget#Nav::item { padding: 8px 12px; margin: 1px 10px; border-radius: 6px; color: $muted; }
QListWidget#Nav::item:hover { color: $text; }
QListWidget#Nav::item:selected { background: $surface; color: $text; border: 1px solid $line; }

QLabel#H1 { font-size: 19pt; font-weight: 600; }
QLabel#H2 { font-size: 11.5pt; font-weight: 600; }
QLabel#Lead { font-size: 11pt; }
QLabel#Muted, QLabel#Hint { color: $muted; }
QLabel#Banner { background: $danger_soft; color: $text; border-radius: 8px; padding: 8px 12px; }
QLabel#Good { background: $accent_soft; color: $text; border-radius: 8px; padding: 8px 12px; }

QFrame#Panel { background: $surface; border: 1px solid $line; border-radius: 10px; }
QFrame#LightTable { background: $sunken; border-radius: 12px; }
QFrame#LightTable QScrollArea, QWidget#GridHost { background: transparent; }

QFrame#Card { background: $surface; border: 1px solid $line; border-radius: 10px; }
QFrame#Card[role="keep"] { border: 2px solid $accent; }
QFrame#Card[role="remove"] { border: 2px solid $danger; background: $danger_soft; }
QLabel#KeepBadge { background: $accent; color: $on_accent; border-radius: 4px; padding: 1px 7px; font-size: 8.5pt; font-weight: 600; }
QLabel#RemoveBadge { background: $danger; color: $surface; border-radius: 4px; padding: 1px 7px; font-size: 8.5pt; font-weight: 600; }
QLabel#CardName { font-weight: 600; }
QLabel#CardMeta { color: $muted; font-size: 9pt; }

QPushButton { background: $surface; border: 1px solid $line; border-radius: 7px; padding: 6px 14px; min-height: 18px; }
QPushButton:hover { border-color: $muted; }
QPushButton:focus { border: 1px solid $accent; }
QPushButton:disabled { color: $muted; background: $bg; border-color: $line; }
QPushButton#Primary { background: $accent; color: $on_accent; border: 1px solid $accent; font-weight: 600; padding: 7px 18px; }
QPushButton#Primary:disabled { background: $line; color: $muted; border-color: $line; }
QPushButton#Danger { color: $danger; border-color: $danger; font-weight: 600; }
QPushButton#Danger:disabled { color: $muted; border-color: $line; }
QPushButton#Link { border: none; background: transparent; color: $accent; padding: 4px 2px; }
QPushButton#Link:hover { text-decoration: underline; }

QLineEdit, QComboBox, QAbstractSpinBox { background: $surface; border: 1px solid $line; border-radius: 7px; padding: 5px 8px; min-height: 18px; }
QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus { border-color: $accent; }
QAbstractSpinBox { padding-right: 26px; }
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button { subcontrol-origin: border; width: 22px;
    border: none; border-left: 1px solid $line; background: transparent; }
QAbstractSpinBox::up-button { subcontrol-position: top right; border-top-right-radius: 7px; }
QAbstractSpinBox::down-button { subcontrol-position: bottom right; border-bottom-right-radius: 7px; }
QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover { background: $sunken; }
QAbstractSpinBox::up-button:pressed, QAbstractSpinBox::down-button:pressed { background: $line; }
QAbstractSpinBox::up-arrow { image: url("$arrow_up"); width: 10px; height: 10px; }
QAbstractSpinBox::down-arrow { image: url("$arrow_down"); width: 10px; height: 10px; }
QAbstractSpinBox::up-arrow:disabled, QAbstractSpinBox::up-arrow:off { image: url("$arrow_up_off"); }
QAbstractSpinBox::down-arrow:disabled, QAbstractSpinBox::down-arrow:off { image: url("$arrow_down_off"); }
QComboBox QAbstractItemView { background: $surface; border: 1px solid $line; selection-background-color: $accent_soft; selection-color: $text; }

QTableView, QTreeView, QListWidget, QTreeWidget { background: $surface; alternate-background-color: $surface;
    border: 1px solid $line; border-radius: 10px; gridline-color: transparent; outline: 0;
    selection-background-color: $accent_soft; selection-color: $text; }
QTableView::item, QTreeView::item { padding: 4px 6px; border: none; }
QHeaderView { background: transparent; border: none; }
QHeaderView::section { background: $surface; color: $muted; border: none; border-bottom: 1px solid $line;
    border-right: 1px solid $grip; padding: 6px 8px; }
QHeaderView::section:last, QHeaderView::section:only-one { border-right: none; }
QTableCornerButton::section { background: $surface; border: none; }

QProgressBar { background: $sunken; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; }
QProgressBar::chunk { background: $accent; border-radius: 3px; }
QFrame#TaskBar { background: $surface; border-top: 1px solid $line; }

QScrollArea { border: none; background: transparent; }
QWidget#PageBody { background: transparent; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: $line; border-radius: 4px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: $muted; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: $line; border-radius: 4px; min-width: 30px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

QSlider::groove:horizontal { height: 4px; background: $line; border-radius: 2px; }
QSlider::handle:horizontal { background: $accent; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }
QSlider::sub-page:horizontal { background: $accent; border-radius: 2px; }
QSplitter::handle { background: transparent; }
QMenu { background: $surface; border: 1px solid $line; padding: 4px; }
QMenu::item { padding: 6px 18px; border-radius: 5px; }
QMenu::item:selected { background: $accent_soft; color: $text; }
QMessageBox QLabel { background: transparent; }

QDialog { background: $bg; }
QDialog QLabel { background: transparent; }
QLabel#DialogMark { background: $accent; color: $on_accent; border-radius: 15px; font-weight: 700; font-size: 11pt;
    min-width: 30px; max-width: 30px; min-height: 30px; max-height: 30px; }
QLabel#DialogMark[kind="warn"] { background: $danger; color: $surface; }
QLabel#DialogText { font-size: 10.5pt; }

QToolButton#Corner { background: transparent; border: 1px solid transparent; border-radius: 7px;
    padding: 3px 8px; color: $muted; font-size: 11pt; }
QToolButton#Corner:hover { background: $surface; border-color: $line; color: $text; }
QToolButton#Corner:pressed { background: $sunken; }
QToolButton#Corner::menu-indicator { image: none; width: 0px; }

QListWidget#HelpToc { background: transparent; border: none; outline: 0; }
QListWidget#HelpToc::item { padding: 6px 10px; border-radius: 6px; color: $muted; }
QListWidget#HelpToc::item:hover { color: $text; }
QListWidget#HelpToc::item:selected { background: $surface; color: $text; border: 1px solid $line; }
QTextBrowser#Help { background: $surface; border: 1px solid $line; border-radius: 10px; }
''')


def is_dark(mode):
    if mode in ('light', 'dark'):
        return mode == 'dark'
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except Exception:
        return False


def tokens(mode):
    return DARK if is_dark(mode) else LIGHT


def _set_color_scheme(mode):
    """Tell Qt (and through it Windows) which scheme the app uses, so native parts follow it:
    window title bars, system dialogs. 'system' hands the choice back to Windows."""
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication
        hints = QGuiApplication.styleHints()
        scheme = {'light': Qt.ColorScheme.Light, 'dark': Qt.ColorScheme.Dark}.get(mode, Qt.ColorScheme.Unknown)
        hints.setColorScheme(scheme)        # Qt 6.8+
    except Exception:
        pass


_scale = 1.0
FONT_SCALES = (90, 100, 110, 125, 140, 160)


def scale():
    """Current text size factor (1.0 = normal)."""
    return _scale


def scaled_pt(text, factor):
    """Every 'Npt' in a style sheet or HTML multiplied by factor."""
    import re
    return re.sub(r'(\d+(?:\.\d+)?)pt', lambda m: f'{float(m.group(1)) * factor:.2f}pt', text)


def apply(app, mode, font_scale=None):
    """Theme and text size for the whole application. font_scale: percent; None keeps the current one."""
    global _scale
    from PySide6.QtGui import QColor, QFont, QPalette
    if font_scale is not None:
        _scale = max(0.7, min(2.0, float(font_scale) / 100))
    _set_color_scheme(mode)                 # before tokens(): 'system' must read the real Windows value
    t = tokens(mode)
    font = QFont()
    font.setFamilies(FONT_FAMILIES)
    font.setPointSizeF(10 * _scale)
    app.setFont(font)
    pal = QPalette()
    for role, key in ((QPalette.ColorRole.Window, 'bg'), (QPalette.ColorRole.Base, 'surface'),
                      (QPalette.ColorRole.AlternateBase, 'surface'), (QPalette.ColorRole.Button, 'surface'),
                      (QPalette.ColorRole.Text, 'text'), (QPalette.ColorRole.WindowText, 'text'),
                      (QPalette.ColorRole.ButtonText, 'text'), (QPalette.ColorRole.Highlight, 'accent'),
                      (QPalette.ColorRole.HighlightedText, 'on_accent'), (QPalette.ColorRole.PlaceholderText, 'muted'),
                      (QPalette.ColorRole.ToolTipBase, 'surface'), (QPalette.ColorRole.ToolTipText, 'text')):
        pal.setColor(role, QColor(t[key]))
    app.setPalette(pal)
    # Sizes are scaled before the image paths go in: a folder name must never be read as a size.
    app.setStyleSheet(Template(scaled_pt(QSS.template, _scale)).substitute(t, **arrow_images(t)))
    return t


_arrow_dir = None


def arrow_images(t):
    """Paths of the spin box arrows in the theme's colours, for the style sheet.

    A style sheet that gives number fields a border must also give their arrows an image, or Windows
    draws no arrows at all. The arrows are drawn once per colour into a temporary folder (1x and @2x
    for high-DPI screens), so the program needs no image files of its own.
    """
    global _arrow_dir
    import atexit
    import shutil
    import tempfile
    if _arrow_dir is None or not os.path.isdir(_arrow_dir):
        _arrow_dir = tempfile.mkdtemp(prefix='photodup-ui-')
        atexit.register(shutil.rmtree, _arrow_dir, True)
    out = {}
    for name, color in (('arrow_up', t['muted']), ('arrow_down', t['muted']),
                        ('arrow_up_off', t['line']), ('arrow_down_off', t['line'])):
        path = os.path.join(_arrow_dir, f"{name.split('_')[1]}-{color.lstrip('#')}.png")
        if not os.path.exists(path):
            _draw_arrow(path, color, name.startswith('arrow_up'))
        out[name] = path.replace(os.sep, '/')
    return out


def _draw_arrow(path, color, up):
    """A small chevron, 10 px and 20 px (path@2x.png)."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QPen
    for ratio, target in ((1, path), (2, path[:-4] + '@2x.png')):
        size = 10 * ratio
        img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(color), 1.6 * ratio, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                      Qt.PenJoinStyle.RoundJoin))
        k = size / 10
        y0, y1 = (6.5, 3.5) if up else (3.5, 6.5)
        p.drawPolyline([QPointF(2 * k, y0 * k), QPointF(5 * k, y1 * k), QPointF(8 * k, y0 * k)])
        p.end()
        img.save(target, 'PNG')
