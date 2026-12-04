"""Shared widgets and plumbing: background tasks, thumbnails, photo cards, folder lists."""
import os
import subprocess
import sys
import threading
import traceback
from collections import OrderedDict
from datetime import datetime

from PySide6.QtCore import (QByteArray, QEvent, QItemSelection, QItemSelectionModel, QObject, QPoint, QPointF,
                            QRect, QRectF, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal)
from PySide6.QtGui import QAction, QColor, QFontMetrics, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QHeaderView,
                               QLabel, QLayout, QListWidget, QMenu, QProgressBar, QPushButton, QScrollArea,
                               QSizePolicy, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QVBoxLayout, QWidget)

from .. import db as dbmod, settings
from ..fsutil import Cancelled
from ..imaging import preview


# --- formatting -------------------------------------------------------------------------------

def human(n):
    n = float(n or 0)
    for unit in ('Б', 'КБ', 'МБ', 'ГБ'):
        if n < 1024:
            return f'{int(n)} Б' if unit == 'Б' else f'{n:.1f} {unit}'.replace('.', ',')
        n /= 1024
    return f'{n:.1f} ТБ'.replace('.', ',')


def count(n, one, few, many):
    n = int(n)
    if n % 10 == 1 and n % 100 != 11:
        word = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        word = few
    else:
        word = many
    return f'{n:,}'.replace(',', ' ') + ' ' + word


def date_of(ns):
    return datetime.fromtimestamp(ns / 1e9).strftime('%d.%m.%Y %H:%M') if ns else ''


def clip_length(seconds):
    """Length of a video as players show it: '0:07', '12:34', '1:02:03'."""
    seconds = max(0, int(round(seconds)))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def reveal(path):
    if sys.platform == 'win32':
        subprocess.Popen(['explorer.exe', '/select,', os.path.normpath(path)])
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', path])
    else:
        subprocess.Popen(['xdg-open', os.path.dirname(path)])


def open_file(path):
    if sys.platform == 'win32':
        os.startfile(path)  # noqa: S606 - user-requested open
    else:
        subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', path])


def label(text='', name=None, wrap=False):
    w = QLabel(text)
    if name:
        w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


def button(text, slot=None, name=None, tip=None):
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    if slot:
        b.clicked.connect(slot)
    if tip:
        b.setToolTip(tip)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


def panel(layout_cls=QVBoxLayout, margins=16, spacing=10):
    frame = QFrame()
    frame.setObjectName('Panel')
    lay = layout_cls(frame)
    lay.setContentsMargins(margins, margins, margins, margins)
    lay.setSpacing(spacing)
    return frame, lay


def hrow(*widgets, spacing=8, stretch_at=None):
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(spacing)
    for i, x in enumerate(widgets):
        if x is None:
            lay.addStretch(1)
        else:
            lay.addWidget(x, 1 if i == stretch_at else 0)
    return w


class _SameWidth(QObject):
    def __init__(self, widgets, height_of=None):
        super().__init__(widgets[0])
        self.widgets, self.height_of = widgets, height_of
        for w in widgets + ([height_of] if height_of is not None else []):
            w.installEventFilter(self)
        self.fit()

    def fit(self):
        width = max(w.sizeHint().width() for w in self.widgets)
        for w in self.widgets:
            if w.minimumWidth() != width or w.maximumWidth() != width:
                w.setFixedWidth(width)
        if self.height_of is not None:
            height = self.height_of.sizeHint().height()
            for w in self.widgets:
                if w.minimumHeight() != height or w.maximumHeight() != height:
                    w.setFixedHeight(height)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            QTimer.singleShot(0, self.fit)          # after the new text size or theme is in place
        return False


def same_width(*widgets, height_of=None):
    """Give a row of buttons and lists one width, that of the widest; kept when the text size changes.
    With height_of, they also take that widget's height (a search field, say)."""
    return _SameWidth(list(widgets), height_of)


class FlowLayout(QLayout):
    """Widgets in a row at their own size with a constant gap; what does not fit moves to the next line.

    A QHBoxLayout given less than its minimum (the window's minimum size overrides the layout's) draws
    fixed-width buttons over each other; this layout wraps them instead and asks for the extra height.
    """

    def __init__(self, parent=None, spacing=8):
        super().__init__(parent)
        self._items = []
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(spacing)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._place(QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._place(rect, move=True)

    def sizeHint(self):
        size = QSize()
        for item in self._items:                    # everything on one line
            if not item.isEmpty():
                hint = item.sizeHint()
                size = QSize(size.width() + hint.width() + (self.spacing() if size.width() else 0),
                             max(size.height(), hint.height()))
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def minimumSize(self):
        size = QSize()
        for item in self._items:                    # the widest single widget
            if not item.isEmpty():
                size = size.expandedTo(item.minimumSize())
        m = self.contentsMargins()
        return size + QSize(m.left() + m.right(), m.top() + m.bottom())

    def _place(self, rect, move):
        m = self.contentsMargins()
        area = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        gap = self.spacing()
        x, y, line = area.x(), area.y(), 0
        for item in self._items:
            if item.isEmpty():
                continue
            hint = item.sizeHint()
            if line and x + hint.width() > area.right() + 1:
                x, y, line = area.x(), y + line + gap, 0
            if move:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + gap
            line = max(line, hint.height())
        return y + line - rect.y() + m.bottom()


def flow_row(*widgets, spacing=8):
    """A row of widgets that wraps to the next line in a narrow window (see FlowLayout)."""
    w = QWidget()
    lay = FlowLayout(w, spacing)
    for x in widgets:
        lay.addWidget(x)
    return w


def set_role(widget, role):
    widget.setProperty('role', role)
    widget.style().unpolish(widget)
    widget.style().polish(widget)
    for child in widget.findChildren(QWidget):
        child.style().unpolish(child)
        child.style().polish(child)


class MessageDialog(QDialog):
    """A message in the application's own look.

    QMessageBox is drawn partly by Windows: with the dark theme its text came out light on a light
    background. This dialog is styled entirely by the application stylesheet.
    kind: 'info', 'question' or 'warn'. With `yes`, it asks and offers Cancel.
    """

    MARKS = {'info': 'i', 'question': '?', 'warn': '!'}

    def __init__(self, parent, title, text, kind='info', yes=None, danger=False):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(440)
        self.setMaximumWidth(720)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(18)
        top = QHBoxLayout()
        top.setSpacing(14)
        mark = QLabel(self.MARKS.get(kind, 'i'))
        mark.setObjectName('DialogMark')
        mark.setProperty('kind', kind)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        top.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
        texts = QVBoxLayout()
        texts.setSpacing(6)
        texts.addWidget(label(title, 'H2'))
        body = label(text, 'DialogText', wrap=True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        body.setMinimumWidth(340)
        texts.addWidget(body)
        top.addLayout(texts, 1)
        outer.addLayout(top)
        row = QHBoxLayout()
        row.addStretch(1)
        if yes:
            cancel = button('Отмена', self.reject)
            ok = button(yes, self.accept, 'Danger' if danger else 'Primary')
            row.addWidget(cancel)
            row.addWidget(ok)
            # A destructive question defaults to Cancel: Enter alone must not remove files.
            (cancel if danger else ok).setDefault(True)
            (cancel if danger else ok).setFocus()
        else:
            ok = button('OK', self.accept, 'Primary')
            row.addWidget(ok)
            ok.setDefault(True)
            ok.setFocus()
        outer.addLayout(row)


def ask(parent, title, text, yes='Продолжить', danger=False):
    dialog = MessageDialog(parent, title, text, 'warn' if danger else 'question', yes=yes, danger=danger)
    return dialog.exec() == QDialog.DialogCode.Accepted


def confirm_removal(ctx, parent, title, text, yes):
    """The question before photos or folders are removed, unless switched off in the settings."""
    if ctx.cfg.get('no_confirm'):
        return True
    return ask(parent, title, text, yes, True)


def info(parent, title, text):
    MessageDialog(parent, title, text, 'info').exec()


def error(parent, text, title='Не получилось'):
    MessageDialog(parent, title, text, 'warn').exec()


def copy_text(text):
    QApplication.clipboard().setText(text)


# --- application context and background tasks ----------------------------------------------

class _Bridge(QObject):
    progress = Signal(str, int, int, str, object)
    finished = Signal(object, object, object)   # outcome, value, callbacks


class Context(QObject):
    """State shared by all pages: database, settings, current scan, the one running task."""
    scan_changed = Signal()
    settings_changed = Signal()
    busy_changed = Signal(bool)
    progress = Signal(str, int, int, str, object)    # stage, i, n, path, work: (bytes done, bytes total) or None
    data_changed = Signal()          # files were moved: pages reload what they show

    def __init__(self, db):
        super().__init__()
        self.db = db
        self.cancel = threading.Event()
        self.busy = False
        self.task_title = ''
        self._bridge = _Bridge()
        self._bridge.progress.connect(self.progress)
        self._bridge.finished.connect(self._finished)
        with dbmod.connect(db) as con:
            self.cfg = settings.load(con)
            from ..queries import latest_complete
            row = con.execute('SELECT id FROM scans ORDER BY id DESC LIMIT 1').fetchone()
            self.sid = row[0] if row else latest_complete(con)

    def db_connect(self):
        return dbmod.connect(self.db)

    def save(self, **changes):
        self.cfg.update(changes)
        with self.db_connect() as con:
            settings.save(con, **changes)
        self.settings_changed.emit()

    def reset_settings(self):
        """All settings back to their defaults (the settings table is emptied; nothing else changes)."""
        with self.db_connect() as con:
            settings.reset(con)
            self.cfg = settings.load(con)
        self.settings_changed.emit()

    def set_scan(self, sid):
        self.sid = sid
        self.scan_changed.emit()

    def run(self, title, func, on_done=None, on_error=None):
        """Run func(cancel_event, progress) in a worker thread; callbacks run on the UI thread."""
        if self.busy:
            return False
        self.busy, self.task_title = True, title
        self.cancel.clear()
        self.busy_changed.emit(True)
        bridge = self._bridge
        last = [0.0]

        def progress(stage, i, n, path, work=None):
            import time
            t = time.monotonic()
            if t - last[0] > 0.08 or i in (0, n):
                last[0] = t
                bridge.progress.emit(stage, int(i), int(n), str(path), work)
        progress.wants_work = True        # the scan then reports bytes, for speed and remaining time

        def worker():
            try:
                value = func(self.cancel, progress)
                bridge.finished.emit('ok', value, (on_done, on_error))
            except Cancelled:
                bridge.finished.emit('cancelled', None, (on_done, on_error))
            except Exception as e:  # shown to the user, details in the crash log
                traceback.print_exc()
                bridge.finished.emit('error', e, (on_done, on_error))
        threading.Thread(target=worker, daemon=True, name=title).start()
        return True

    def _finished(self, outcome, value, callbacks):
        on_done, on_error = callbacks
        self.busy = False
        self.busy_changed.emit(False)
        if outcome == 'ok' and on_done:
            on_done(value)
        elif outcome == 'error':
            if on_error:
                on_error(value)
            else:
                error(None, str(value))
        elif outcome == 'cancelled' and on_error:
            on_error(None)


def duration(seconds):
    """'меньше минуты', '7 мин', '1 ч 05 мин'."""
    seconds = int(seconds)
    if seconds < 60:
        return 'меньше минуты'
    minutes = (seconds + 30) // 60
    return f'{minutes} мин' if minutes < 60 else f'{minutes // 60} ч {minutes % 60:02d} мин'


class Rate:
    """Speed and remaining time of the current stage, smoothed over the last ~20 seconds.

    The estimate appears only after a few seconds of a stage, so it does not jump around at start.
    """
    WINDOW, SETTLE = 20.0, 4.0

    def __init__(self):
        self.stage, self.samples, self.started = None, [], 0.0

    def update(self, stage, done, total):
        import time
        now = time.monotonic()
        if stage != self.stage or (self.samples and done < self.samples[-1][1]):
            self.stage, self.samples, self.started = stage, [], now
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.WINDOW:
            self.samples.pop(0)
        t0, d0 = self.samples[0]
        if now - self.started < self.SETTLE or now - t0 < 1.0 or done <= d0:
            return None, None
        speed = (done - d0) / (now - t0)
        left = (total - done) / speed if total and total > done else None
        return speed, left


class TaskBar(QFrame):
    def __init__(self, ctx):
        super().__init__()
        self.setObjectName('TaskBar')
        self.ctx = ctx
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 10, 20, 10)
        lay.setSpacing(14)
        self.title = label('', 'H2')
        self.detail = label('', 'Muted')
        self.detail.setMinimumWidth(100)
        self.detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedWidth(220)
        self.stop = button('Остановить', self._stop)
        lay.addWidget(self.title)
        lay.addWidget(self.bar)
        lay.addWidget(self.detail, 1)
        lay.addWidget(self.stop)
        self.rate = Rate()
        self.hide()
        ctx.busy_changed.connect(self._busy)
        ctx.progress.connect(self._progress)

    def _busy(self, busy):
        self.setVisible(busy)
        self.rate = Rate()
        self.title.setText(self.ctx.task_title)
        self.stop.setEnabled(True)
        self.stop.setText('Остановить')
        self.bar.setRange(0, 0)
        self.detail.setText('')

    def _stop(self):
        self.ctx.cancel.set()
        self.stop.setEnabled(False)
        self.stop.setText('Останавливаю…')

    def _progress(self, stage, i, n, path, work=None):
        if n:
            self.bar.setRange(0, n)
            self.bar.setValue(i)
            text = f'{stage}: {i:,} из {n:,}'.replace(',', ' ')
        else:
            self.bar.setRange(0, 0)
            text = f'{stage}: {i:,}'.replace(',', ' ')
        done, total = work if work else (i, n)
        speed, left = self.rate.update(stage, done, total)
        if work and speed:
            text += f', {human(speed)}/с'
        if left is not None:
            text += f', осталось {duration(left)}'
        tail = os.path.basename(path) if path and os.sep in path else path
        fm = QFontMetrics(self.detail.font())
        self.detail.setText(fm.elidedText(f'{text}   {tail}', Qt.TextElideMode.ElideMiddle, max(100, self.detail.width())))


# --- thumbnails ------------------------------------------------------------------------------

class _ThumbJob(QRunnable):
    def __init__(self, loader, path, size, generation):
        super().__init__()
        self.loader, self.path, self.size, self.generation = loader, path, size, generation

    def run(self):
        if self.generation != self.loader.generation:
            return  # the page moved on; skip stale work
        facts = {}
        try:
            pil, facts = preview(self.path, (self.size, self.size))
            if pil is None:
                img = QImage()
            else:
                data = pil.tobytes('raw', 'RGB')
                img = QImage(data, pil.width, pil.height, 3 * pil.width, QImage.Format.Format_RGB888).copy()
        except Exception:
            img = QImage()
        self.loader.ready.emit(self.path, self.size, img, facts)


class ThumbLoader(QObject):
    """Decodes thumbnails on a small thread pool; keeps the last few hundred in memory."""
    ready = Signal(str, int, QImage, object)      # path, size, image, facts (resolution, taken, camera)

    def __init__(self, limit=300):
        super().__init__()
        self.pool = QThreadPool()
        self.pool.setMaxThreadCount(max(2, min(4, (os.cpu_count() or 2))))
        self.cache = OrderedDict()
        self.limit = limit
        self.generation = 0
        self.ready.connect(self._store)

    def new_generation(self):
        self.generation += 1
        self.pool.clear()

    def request(self, path, size):
        key = (path, size)
        if key in self.cache:
            self.cache.move_to_end(key)
            self.ready.emit(path, size, *self.cache[key])
            return
        self.pool.start(_ThumbJob(self, path, size, self.generation))

    def _store(self, path, size, img, facts):
        self.cache[(path, size)] = (img, facts)
        while len(self.cache) > self.limit:
            self.cache.popitem(last=False)


# --- photo cards on a light table ------------------------------------------------------------

def facts_text(facts):
    """Two short lines: '4032 × 3024, снято 12.05.2023 14:02' and the camera."""
    first = []
    if facts.get('resolution'):
        w, h = facts['resolution']
        first.append(f'{w} × {h}')
    taken = facts.get('taken')
    if taken:
        try:
            d, t = taken.split(' ')[0].split(':'), taken.split(' ')[1][:5]
            first.append(f'снято {d[2]}.{d[1]}.{d[0]} {t}')
        except (IndexError, ValueError):
            pass
    lines = [', '.join(first)] if first else []
    if facts.get('camera'):
        lines.append(facts['camera'])
    return '\n'.join(lines)


class PhotoCard(QFrame):
    """A photo with its name, folder and facts. role: 'keep', 'remove' or 'copy'."""
    toggled = Signal(object)
    keep_requested = Signal(object)

    THUMB = 196

    def __init__(self, data, loader, *, meta='', removable=True, facts=True):
        super().__init__()
        self.show_facts = facts
        self.setObjectName('Card')
        self.data, self.loader, self.removable = data, loader, removable
        self.path = data['path']
        self.role = 'copy'
        self.setFixedWidth(self.THUMB + 24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(4)
        self.image = QLabel()
        self.image.setFixedSize(self.THUMB, int(self.THUMB * 0.75))
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setObjectName('CardMeta')
        self.image.setText('…')
        lay.addWidget(self.image)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.name = label('', 'CardName')
        self.badge = label('', 'KeepBadge')
        self.badge.hide()
        top.addWidget(self.name, 1)
        top.addWidget(self.badge)
        lay.addLayout(top)
        self.folder = label('', 'CardMeta')
        self.meta = label(meta, 'CardMeta')
        self.meta.setWordWrap(True)
        self.facts = label('', 'CardMeta')       # resolution, shooting date, camera: filled with the thumbnail
        self.facts.setWordWrap(True)
        self.facts.hide()
        lay.addWidget(self.folder)
        lay.addWidget(self.meta)
        lay.addWidget(self.facts)
        fm = QFontMetrics(self.font())
        self.name.setText(fm.elidedText(os.path.basename(self.path), Qt.TextElideMode.ElideMiddle, self.THUMB - 70))
        self.folder.setText(fm.elidedText(os.path.dirname(self.path), Qt.TextElideMode.ElideLeft, self.THUMB))
        self.setToolTip(self.path)
        loader.ready.connect(self._thumb)
        loader.request(self.path, self.THUMB)

    def _thumb(self, path, size, img, facts=None):
        if path != self.path or size != self.THUMB:
            return
        try:
            text = facts_text(facts) if self.show_facts and facts else ''
            if text:
                self.facts.setText(text)
                self.facts.setVisible(True)
            length = (facts or {}).get('duration')
            if img.isNull():
                self.image.setText('Нет миниатюры' + (f'\nВидео, {clip_length(length)}' if length else ''))
                return
            pix = QPixmap.fromImage(img).scaled(self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                Qt.TransformationMode.SmoothTransformation)
            if length:
                pix = self._with_length(pix, clip_length(length))
            self.image.setPixmap(pix)
        except RuntimeError:
            pass  # the card was deleted while the thumbnail was decoding

    def _with_length(self, pix, text):
        """The video's length in the lower right corner of its thumbnail, as video players show it."""
        out = QPixmap(pix)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = self.font()
        font.setPointSizeF(font.pointSizeF() * 0.85)
        font.setBold(True)
        p.setFont(font)
        fm = QFontMetrics(font)
        w, h = fm.horizontalAdvance(text) + 10, fm.height() + 2
        box = QRectF(out.width() - w - 6, out.height() - h - 6, w, h)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 170))
        p.drawRoundedRect(box, 4, 4)
        p.setPen(QColor('#FFFFFF'))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
        p.end()
        return out

    def set_role(self, role):
        self.role = role
        self.badge.setVisible(role in ('keep', 'remove'))
        self.badge.setText('Останется' if role == 'keep' else 'Убрать')
        self.badge.setObjectName('KeepBadge' if role == 'keep' else 'RemoveBadge')
        set_role(self, role)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.removable and self.role != 'keep':
            self.set_role('copy' if self.role == 'remove' else 'remove')
            self.toggled.emit(self)
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        open_file(self.path)

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        if self.role != 'keep':
            keep = QAction('Оставить этот файл', menu)
            keep.triggered.connect(lambda: self.keep_requested.emit(self))
            menu.addAction(keep)
        show = QAction('Показать в папке', menu)
        show.triggered.connect(lambda: reveal(self.path))
        menu.addAction(show)
        open_ = QAction('Открыть', menu)
        open_.triggered.connect(lambda: open_file(self.path))
        menu.addAction(open_)
        menu.exec(event.globalPos())


class LightTable(QFrame):
    """Scrollable grid of cards that reflows with the window width."""

    def __init__(self, empty_text=''):
        super().__init__()
        self.setObjectName('LightTable')
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.viewport().setAutoFillBackground(False)
        self.host = QWidget()
        self.host.setObjectName('GridHost')
        self.grid = QGridLayout(self.host)
        self.grid.setContentsMargins(16, 16, 16, 16)
        self.grid.setSpacing(14)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.scroll.setWidget(self.host)
        outer.addWidget(self.scroll)
        self.empty = label(empty_text, 'Hint', wrap=True)
        # The hint spans the whole width of the section, its lines justified edge to edge.
        self.empty.setAlignment(Qt.AlignmentFlag.AlignJustify | Qt.AlignmentFlag.AlignTop)
        self.empty.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.cards = []
        self._columns = 0
        self.set_cards([])

    def set_cards(self, cards):
        for c in self.cards:
            c.setParent(None)
            c.deleteLater()
        self.empty.setParent(None)
        self.cards = list(cards)
        self._columns = 0
        if not self.cards:
            # Without AlignLeft the grid fills the width, and the hint with it.
            self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
            self.grid.addWidget(self.empty, 0, 0)
        else:
            self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._reflow()

    def _reflow(self):
        if not self.cards:
            return
        width = self.scroll.viewport().width() - 32
        columns = max(1, (width + 14) // (PhotoCard.THUMB + 24 + 14))
        if columns == self._columns:
            return
        self._columns = columns
        for i, card in enumerate(self.cards):
            self.grid.addWidget(card, i // columns, i % columns)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self._reflow)


# --- tables: resizable columns, alignment, remembered layout ---------------------------------

class AlignDelegate(QStyledItemDelegate):
    """Paths and file names on the left, every other value centred."""

    def __init__(self, parent, left_columns):
        super().__init__(parent)
        self.left = frozenset(left_columns)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        horizontal = Qt.AlignmentFlag.AlignLeft if index.column() in self.left else Qt.AlignmentFlag.AlignHCenter
        option.displayAlignment = horizontal | Qt.AlignmentFlag.AlignVCenter


LAYOUTS = {}        # column layout key -> header, saved when the window closes


class _FirstFill(QObject):
    """Once the table first gets its width, the path columns share the room left by the others."""

    def __init__(self, view, header, left):
        super().__init__(view)
        self.view, self.header, self.left = view, header, list(left)
        view.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show) and self.view.viewport().width() > 300:
            fixed = sum(self.header.sectionSize(c) for c in range(self.header.count()) if c not in self.left)
            room = self.view.viewport().width() - fixed - 2
            if self.left and room > 120 * len(self.left):
                for c in self.left:
                    self.header.resizeSection(c, room // len(self.left))
            self.view.removeEventFilter(self)
        return False


class _ContentHeight(QObject):
    """A short list exactly as tall as its rows: no empty lines under the last one, no scroll bar.

    Recomputed when the list is shown and when the theme or the font size changes row heights.
    """

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.installEventFilter(self)
        self.fit()

    def fit(self):
        v = self.view
        rows = sum(max(0, v.sizeHintForRow(i)) for i in range(v.count()))
        # Border and padding come from the style sheet as well as the frame: once laid out, measure
        # what the list loses around its rows instead of guessing it.
        chrome = v.height() - v.viewport().height() if v.isVisible() else 2 * v.frameWidth() + 2
        if v.height() != rows + chrome:
            v.setFixedHeight(rows + chrome)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.FontChange,
                            QEvent.Type.Resize):
            QTimer.singleShot(0, self.fit)                   # after the new style has set the row heights
        return False


def fit_list_height(view):
    """Make a QListWidget with a fixed set of rows exactly as tall as they are."""
    return _ContentHeight(view)


class _Fit(QObject):
    """Keeps a table exactly as wide as its area, with every column edge draggable.

    When the area changes, only the `grow` columns change, in proportion to their widths. When the
    user drags an edge, the columns to the right of it give or take the difference, so only that
    edge moves and the table still ends at the area's edge. A horizontal scroll bar appears only
    when the columns cannot get any narrower.
    """

    def __init__(self, view, header, grow):
        super().__init__(view)
        self.view, self.header, self.grow, self.busy = view, header, list(grow), False
        view.viewport().installEventFilter(self)
        header.sectionResized.connect(self._dragged)

    def _order(self):
        h = self.header
        return sorted((c for c in range(h.count()) if not h.isSectionHidden(c)), key=h.visualIndex)

    def _give(self, columns, delta):
        """Spread delta pixels over columns (proportionally to width), never below the minimum."""
        h, low = self.header, self.header.minimumSectionSize()
        for _ in range(3):                                   # columns at their minimum drop out
            live = [c for c in columns if delta > 0 or h.sectionSize(c) > low]
            if not live or delta == 0:
                return delta
            total = sum(h.sectionSize(c) for c in live) or 1
            left = delta
            for i, c in enumerate(live):
                share = left if i == len(live) - 1 else round(delta * h.sectionSize(c) / total)
                size = max(low, h.sectionSize(c) + share)
                left -= size - h.sectionSize(c)
                h.resizeSection(c, size)
            delta = left
        return delta

    def fit(self):
        if self.busy:
            return
        self.busy = True
        try:
            h, order = self.header, self._order()
            delta = self.view.viewport().width() - sum(h.sectionSize(c) for c in order)
            grow = [c for c in order if c in self.grow]
            delta = self._give(grow, delta)
            if delta < 0:                                    # still too wide: narrow the others too
                self._give([c for c in reversed(order) if c not in self.grow], delta)
        finally:
            self.busy = False

    def _dragged(self, column, old, new):
        if self.busy or not self.view.isVisible():
            return
        self.busy = True
        try:
            order = self._order()
            after = order[order.index(column) + 1:] if column in order else []
            delta = old - new
            for c in after:                                  # the neighbour on the right first
                delta = self._give([c], delta)
                if not delta:
                    break
        finally:
            self.busy = False
        self.fit()                                           # dragging the last edge, or a neighbour at its minimum

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.fit()
        return False


def setup_columns(view, ctx, key, left=(), widths=None, fixed=(), stretch=None):
    """Column layout of a table, restored between runs. Every column edge can be dragged.

    left: columns with paths or file names (aligned left, elided in the middle); others are centred.
    widths: starting widths by column index (110 px by default, 280 for path columns).
    fixed: columns that keep their width when the window changes (the user can still drag them).
    stretch: the column (or a tuple of columns) that takes whatever width is left, so the table always
             ends at the edge of its area; dragging an edge moves only that edge.
    """
    from .theme import scale
    header = view.horizontalHeader() if hasattr(view, 'horizontalHeader') else view.header()
    n = header.count()
    header.setStretchLastSection(False)
    header.setMinimumSectionSize(44)
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignCenter)
    header.setSectionsMovable(False)
    k = max(1.0, scale())
    stretched = () if stretch is None else (stretch,) if isinstance(stretch, int) else tuple(stretch)

    def width(c):
        return int((widths or {}).get(c, 280 if c in left else 110) * (k if c in fixed else 1))

    for c in range(n):
        header.resizeSection(c, width(c))
    view.setItemDelegate(AlignDelegate(view, left))
    view.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    key = f'{key}/{n}'
    LAYOUTS[key] = header
    saved = ctx.cfg.get('ui', {}).get('columns', {}).get(key)
    if saved:
        header.restoreState(QByteArray.fromBase64(saved.encode('ascii')))
    for c in range(n):                             # a saved state of an older version may hold other modes
        header.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
    if stretched:
        _Fit(view, header, stretched)
    elif not saved:
        _FirstFill(view, header, [c for c in left if c not in fixed])
    return header


def install_path_menu(view, paths_of):
    """Right-click menu for a table or tree that lists files or folders, like «Ошибки и пропуски».

    paths_of(index) -> [(column, title, path), ...] for the row of a model index. The clicked
    column's path comes first in the menu; other path columns get their own «Копировать путь: …».
    Ctrl+C copies the selected rows.
    """
    from PySide6.QtGui import QKeySequence, QShortcut

    def row_text(index):
        model, parent = index.model(), index.parent()
        return '\t'.join(str(model.index(index.row(), c, parent).data() or '') for c in range(model.columnCount(parent)))

    def selected_rows():
        rows = view.selectionModel().selectedRows()
        return sorted(rows, key=lambda ix: (ix.parent().row(), ix.row())) or []

    def copy_rows():
        rows = selected_rows()
        if rows:
            copy_text('\n'.join(row_text(ix) for ix in rows))

    def show(pos):
        index = view.indexAt(pos)
        if not index.isValid():
            return
        entries = [e for e in paths_of(index) if e[2]]
        if not entries:
            return
        entries.sort(key=lambda e: e[0] != index.column())
        column, title, path = entries[0]
        exists = os.path.lexists(path)
        menu = QMenu(view)

        def act(text, slot, enabled=True):
            a = QAction(text, menu)
            a.triggered.connect(slot)
            a.setEnabled(enabled)
            menu.addAction(a)
        act('Показать в папке', lambda: reveal(path), exists)
        act('Открыть', lambda: open_file(path), exists and os.path.isfile(path))
        if not exists:
            act('Файла или папки больше нет на этом месте', lambda: None, False)
        menu.addSeparator()
        act('Копировать путь', lambda: copy_text(path))
        for _, other_title, other in entries[1:]:
            act(f'Копировать путь: {other_title}', lambda checked=False, p=other: copy_text(p))
        for _, other_title, other in entries[1:]:
            if os.path.lexists(other):
                act(f'Показать в папке: {other_title}', lambda checked=False, p=other: reveal(p))
        menu.addSeparator()
        rows = selected_rows()
        act('Копировать строку' if len(rows) <= 1 else f'Копировать выделенные строки ({len(rows)})',
            copy_rows if len(rows) > 1 else (lambda: copy_text(row_text(index))))
        menu.exec(view.viewport().mapToGlobal(pos))

    view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    view.customContextMenuRequested.connect(show)
    shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Copy), view)
    shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
    shortcut.activated.connect(copy_rows)


SORT_ARROWS = {False: ' ↑', True: ' ↓'}


def _header(view):
    return view.horizontalHeader() if hasattr(view, 'horizontalHeader') else view.header()


def sort_rows(rows, key, descending=False):
    """rows ordered by key(row); text ignores case. Empty values (None, '') stay at the end either way."""
    def value(row):
        v = key(row)
        return v.casefold() if isinstance(v, str) else v
    present, empty = [], []
    for r in rows:
        (empty if key(r) in (None, '') else present).append(r)
    return sorted(present, key=value, reverse=descending) + empty


class HeaderSort(QObject):
    """Click a column title to sort the table by that column, click it again to reverse the order.

    The arrow after the title shows the order: ↑ ascending (А→Я, small first), ↓ descending. The
    page orders its own list (on_sort(column, descending) refills the table), so row i of the table
    is always item i of the page's list; sort() orders a list the same way when the page refills it.
    columns: the columns that can be sorted (all by default).
    """

    def __init__(self, view, on_sort, columns=None, column=None, descending=False):
        super().__init__(view)
        self.view, self.on_sort = view, on_sort
        self.columns = None if columns is None else frozenset(columns)
        self.column, self.descending = column, descending
        header = _header(view)
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(False)          # the arrow is in the title: visible in every theme
        header.sectionClicked.connect(self._clicked)
        self.titles()

    def _clicked(self, column):
        if self.columns is not None and column not in self.columns:
            return
        self.descending = not self.descending if column == self.column else False
        self.column = column
        self.titles()
        self.on_sort(column, self.descending)

    def set(self, column, descending=False):
        """Show an order chosen elsewhere (None: no arrow); the table is not refilled."""
        self.column, self.descending = column, descending
        self.titles()

    def titles(self):
        """Put the arrow after the sorted column's title (call again after the titles are replaced)."""
        model = self.view.model()
        for c in range(model.columnCount()):
            text = str(model.headerData(c, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) or '')
            base = text[:-2] if text[-2:] in SORT_ARROWS.values() else text
            want = base + (SORT_ARROWS[self.descending] if c == self.column else '')
            if want != text:
                model.setHeaderData(c, Qt.Orientation.Horizontal, want, Qt.ItemDataRole.DisplayRole)
        header = _header(self.view)
        if self.column is not None and 0 <= self.column < header.count():
            need = header.sectionSizeHint(self.column)      # a narrow column («Копий») widens for its arrow
            if header.sectionSize(self.column) < need:
                header.resizeSection(self.column, need)

    def sort(self, rows, keys):
        """rows in the current order; keys: {column: function(row) -> value}. Unsorted: as they are."""
        if self.column is None or self.column not in keys:
            return list(rows)
        return sort_rows(rows, keys[self.column], self.descending)


def selected_rows(view):
    return sorted({ix.row() for ix in view.selectionModel().selectedRows()})


def select_rows(view, rows):
    """Select whole rows of a table (after it was refilled in another order)."""
    model, sel = view.model(), QItemSelection()
    last = model.columnCount() - 1
    for r in rows:
        sel.select(model.index(r, 0), model.index(r, last))
    view.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.ClearAndSelect)


class CheckListDelegate(QStyledItemDelegate):
    """Rows of a list with check boxes that the program draws itself.

    With the application's style sheet, Windows drew the check boxes of list rows invisibly, in the
    light and in the dark theme. Here the box is painted in the theme's colours: an accent square
    with a tick when checked, an outlined square when not. A click on the box (or Space) toggles it.
    """
    PAD = 8

    def _box(self, rect):
        from .theme import scale
        size = round(16 * max(1.0, scale()))
        return QRect(rect.left() + self.PAD, rect.top() + (rect.height() - size) // 2, size, size)

    @staticmethod
    def _checked(index):
        state = index.data(Qt.ItemDataRole.CheckStateRole)
        return getattr(state, 'value', state) == Qt.CheckState.Checked.value

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ''
        opt.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        widget = opt.widget
        style = widget.style() if widget else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)   # background, selection
        pal = QApplication.palette()
        box = QRectF(self._box(opt.rect)).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._checked(index):
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(pal.color(pal.ColorRole.Highlight))
            painter.drawRoundedRect(box, 3.5, 3.5)
            k = box.width() / 16
            pen = QPen(pal.color(pal.ColorRole.HighlightedText), 2 * k, Qt.PenStyle.SolidLine,
                       Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            x, y = box.left(), box.top()
            painter.drawPolyline([QPointF(x + 4 * k, y + 8.3 * k), QPointF(x + 6.8 * k, y + 11 * k),
                                  QPointF(x + 12 * k, y + 5.2 * k)])
        else:
            painter.setPen(QPen(pal.color(pal.ColorRole.PlaceholderText), 1.2))
            painter.setBrush(pal.color(pal.ColorRole.Base))
            painter.drawRoundedRect(box, 3.5, 3.5)
        right = int(box.right()) + self.PAD
        area = QRect(right, opt.rect.top(), opt.rect.right() - right - 4, opt.rect.height())
        painter.setFont(opt.font)
        painter.setPen(pal.color(pal.ColorRole.Text))
        painter.drawText(area, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         opt.fontMetrics.elidedText(text, Qt.TextElideMode.ElideRight, area.width()))
        painter.restore()

    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        box = self._box(QRect(0, 0, 100, 100)).width()
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or '')
        width = self.PAD + box + self.PAD + option.fontMetrics.horizontalAdvance(text) + 12
        return QSize(width, max(hint.height(), box + 10))

    def editorEvent(self, event, model, option, index):
        if not index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return False
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            if event.button() != Qt.MouseButton.LeftButton or \
                    not self._box(option.rect).adjusted(-4, -4, 4, 4).contains(event.position().toPoint()):
                return False
            if kind != QEvent.Type.MouseButtonRelease:
                return True                         # a press on the box neither selects nor starts a drag
        elif not (kind == QEvent.Type.KeyPress and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Select)):
            return False
        state = Qt.CheckState.Unchecked if self._checked(index) else Qt.CheckState.Checked
        return model.setData(index, state.value, Qt.ItemDataRole.CheckStateRole)


def saved_layouts():
    """{key: base64 header state} of every table set up with setup_columns."""
    out = {}
    for key, header in list(LAYOUTS.items()):
        try:
            out[key] = bytes(header.saveState().toBase64()).decode('ascii')
        except RuntimeError:                          # the table no longer exists
            LAYOUTS.pop(key, None)
    return out


class ColumnBar(QWidget):
    """A strip above a table that keeps each widget lined up with the left edge of its column,
    whatever the window width or column sizes. An optional widget sits at the right end."""

    def __init__(self, table, widgets, right=None):
        super().__init__()
        self.table, self.widgets, self.right = table, dict(widgets), right
        for w in list(self.widgets.values()) + ([right] if right else []):
            w.setParent(self)
        height = max(w.sizeHint().height() for w in list(self.widgets.values()) + ([right] if right else []))
        self.setFixedHeight(height + 2)
        header = table.horizontalHeader()
        header.sectionResized.connect(lambda *_: self._place())
        header.geometriesChanged.connect(self._place)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def showEvent(self, event):
        super().showEvent(event)
        self._place()

    def _place(self):
        header = self.table.horizontalHeader()
        origin = self.table.viewport().mapTo(self.table, QPoint(0, 0)).x() + self.table.x() - self.x()
        right_edge = self.width()
        if self.right is not None:
            hint = self.right.sizeHint()
            self.right.setGeometry(self.width() - hint.width(), 1, hint.width(), hint.height())
            right_edge = self.width() - hint.width() - 8
        placed = [(max(0, origin + header.sectionViewportPosition(col)), w) for col, w in sorted(self.widgets.items())]
        for i, (x, w) in enumerate(placed):
            limit = placed[i + 1][0] - 8 if i + 1 < len(placed) else right_edge
            hint = w.sizeHint()
            width = min(hint.width(), max(0, limit - x))   # never cover the neighbour
            w.setGeometry(x, 1, width, hint.height())
            w.setVisible(width >= hint.width() * 2 // 3)


class FolderList(QWidget):
    """List of folders with add/remove buttons."""
    changed = Signal()

    def __init__(self, folders=(), empty_hint='Папок пока нет', height=110):
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.list = QListWidget()
        self.list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.list.setFixedHeight(height)
        self.list.setToolTip(empty_hint)
        lay.addWidget(self.list)
        self.add_btn = button('Добавить папку', self.add)
        self.remove_btn = button('Убрать из списка', self.remove)
        lay.addWidget(hrow(self.add_btn, self.remove_btn, None))
        self.set_folders(folders)

    def folders(self):
        return [self.list.item(i).text() for i in range(self.list.count())]

    def set_folders(self, folders):
        self.list.clear()
        for f in folders:
            self.list.addItem(os.path.normpath(f))

    def add(self):
        path = QFileDialog.getExistingDirectory(self, 'Выберите папку')
        if path and os.path.normpath(path) not in self.folders():
            self.list.addItem(os.path.normpath(path))
            self.changed.emit()

    def remove(self):
        for item in self.list.selectedItems():
            self.list.takeItem(self.list.row(item))
        self.changed.emit()


class PathPicker(QWidget):
    changed = Signal(str)

    def __init__(self, placeholder, dialog_title):
        super().__init__()
        from PySide6.QtWidgets import QLineEdit
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText(placeholder)
        self.edit.textChanged.connect(self.changed)
        self.title = dialog_title
        lay.addWidget(self.edit, 1)
        lay.addWidget(button('Выбрать…', self._pick))

    def _pick(self):
        path = QFileDialog.getExistingDirectory(self, self.title, self.edit.text())
        if path:
            self.edit.setText(os.path.normpath(path))

    def text(self):
        return self.edit.text().strip()

    def set_text(self, text):
        self.edit.setText(text)


def size_hint_card():
    return QSize(PhotoCard.THUMB + 24, PhotoCard.THUMB)
