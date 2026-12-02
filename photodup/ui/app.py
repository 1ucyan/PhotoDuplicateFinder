"""Main window, crash log, and the --smoke self-test used by the Windows build."""
import os
import sys
import traceback
from pathlib import Path

DATA_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'PhotoDuplicateFinder'
DB_PATH = DATA_DIR / 'results.sqlite3'


def _window_class():
    from PySide6.QtWidgets import (QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QMainWindow, QStackedWidget,
                                   QVBoxLayout, QWidget)

    from .. import __version__
    from .pages_clean import FoldersPage, PlanPage
    from .pages_main import GroupsPage, ScanPage
    from .pages_tools import ImportPage, JournalPage, SettingsPage, SimilarPage
    from .widgets import Context, TaskBar, ThumbLoader, ask, label

    class MainWindow(QMainWindow):
        def __init__(self, db):
            super().__init__()
            self.setWindowTitle('Дубликаты фото')
            self.resize(1360, 860)
            self.setMinimumSize(1040, 680)
            self.ctx = Context(db)
            self.loader = ThumbLoader()
            self._close_when_idle = False

            central = QWidget()
            outer = QHBoxLayout(central)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)
            side = QFrame()
            side.setObjectName('Sidebar')
            side.setFixedWidth(208)
            sl = QVBoxLayout(side)
            sl.setContentsMargins(0, 0, 0, 0)
            sl.setSpacing(0)
            sl.addWidget(label('Дубликаты фото', 'AppName'))
            self.navlist = QListWidget()
            self.navlist.setObjectName('Nav')
            sl.addWidget(self.navlist, 1)
            sl.addWidget(label(f'Версия {__version__}', 'Version'))
            outer.addWidget(side)

            body = QWidget()
            bl = QVBoxLayout(body)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(0)
            self.stack = QStackedWidget()
            bl.addWidget(self.stack, 1)
            bl.addWidget(TaskBar(self.ctx))
            outer.addWidget(body, 1)
            self.setCentralWidget(central)

            args = (self.ctx, self.loader, self.nav)
            plan = PlanPage(*args)
            self.pages = [ScanPage(*args), GroupsPage(*args), plan, FoldersPage(*args, plan), SimilarPage(*args),
                          ImportPage(*args), JournalPage(*args), SettingsPage(*args)]
            for page in self.pages:
                self.stack.addWidget(page)
                self.navlist.addItem(QListWidgetItem(page.nav_title))
            self.navlist.currentRowChanged.connect(self._switch)
            self.navlist.setCurrentRow(0)
            self.ctx.busy_changed.connect(self._idle_check)

        def _switch(self, row):
            self.stack.setCurrentIndex(row)
            self.pages[row].activate()

        def nav(self, key):
            for i, page in enumerate(self.pages):
                if page.key == key:
                    self.navlist.setCurrentRow(i)
                    return page

        def _idle_check(self, busy):
            if not busy and self._close_when_idle:
                self.close()

        def closeEvent(self, event):
            if self.ctx.busy:
                if ask(self, 'Идёт операция', 'Остановить её и закрыть программу? Уже обработанные файлы останутся '
                                              'там, куда их переместили.', 'Остановить и закрыть'):
                    self._close_when_idle = True
                    self.ctx.cancel.set()
                event.ignore()
                return
            self.loader.new_generation()
            event.accept()

    return MainWindow


def _install_crash_log(show_dialog=True):
    log = DATA_DIR / 'crash.log'

    def hook(etype, value, tb):
        text = ''.join(traceback.format_exception(etype, value, tb))
        try:
            with open(log, 'a', encoding='utf-8') as f:
                f.write(text + '\n')
        except OSError:
            pass
        if sys.stderr:
            sys.stderr.write(text)
        if show_dialog:
            try:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.critical(None, 'Ошибка программы', f'{value}\n\nПодробности записаны в {log}')
            except Exception:
                pass
    sys.excepthook = hook


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if '--smoke' in argv:
        if sys.stderr is None or sys.stdout is None:
            import io
            sys.stdout = sys.stdout or io.StringIO()
            sys.stderr = sys.stderr or io.StringIO()
        return smoke()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if sys.stderr is None or sys.stdout is None:  # windowed exe: no console streams
        stream = open(DATA_DIR / 'app.log', 'a', encoding='utf-8', buffering=1)
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream
    _install_crash_log()
    from PySide6.QtWidgets import QApplication
    from .. import db as dbmod, settings
    from . import theme
    app = QApplication(sys.argv[:1])
    app.setApplicationName('Дубликаты фото')
    with dbmod.connect(DB_PATH) as con:
        mode = settings.load(con)['theme']
    theme.apply(app, mode)
    window = _window_class()(DB_PATH)
    window.show()
    return app.exec()


def smoke():
    """Build the whole window on a temporary database, visit every page, run each kind of task.

    Run by build.bat with QT_QPA_PLATFORM=offscreen; any exception fails the build.
    """
    errors = []

    def hook(etype, value, tb):
        errors.append(''.join(traceback.format_exception(etype, value, tb)))
    sys.excepthook = hook
    from PySide6.QtWidgets import QApplication, QMessageBox
    QMessageBox.information = lambda *a, **k: QMessageBox.StandardButton.Ok
    QMessageBox.warning = lambda *a, **k: QMessageBox.StandardButton.Ok
    from . import widgets
    widgets.ask = lambda *a, **k: True
    import importlib
    for mod in ('pages_main', 'pages_clean', 'pages_tools', 'app'):
        setattr(importlib.import_module(f'{__package__}.{mod}'), 'ask', lambda *a, **k: True)

    app = QApplication.instance() or QApplication(['smoke'])
    try:
        _smoke_steps(app, errors)
    except Exception:
        errors.append(traceback.format_exc())
    if errors:
        sys.stderr.write('\n'.join(errors))
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            with open(DATA_DIR / 'app.log', 'a', encoding='utf-8') as f:
                f.write('SMOKE FAILED\n' + '\n'.join(errors) + '\n')
        except OSError:
            pass
        print('SMOKE FAILED')
        return 1
    print('SMOKE OK')
    return 0


def _smoke_steps(app, errors):
    import tempfile
    from PySide6.QtCore import QEventLoop, QTimer
    from . import theme
    from .. import scan as scanmod
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'photos'
        for sub in ('Archive', 'Backup'):
            (root / sub).mkdir(parents=True)
        try:
            from PIL import Image
            img = Image.new('RGB', (64, 48), (40, 120, 90))
            img.save(root / 'Archive' / 'a.jpg', quality=90)
            img.save(root / 'Archive' / 'b.png')
        except Exception as e:
            errors.append(f'Pillow: {e}')
            for name in ('a.jpg', 'b.png'):  # keep testing the rest of the interface
                (root / 'Archive' / name).write_bytes(name.encode() * 50)
        for name in ('a.jpg', 'b.png'):
            if (root / 'Archive' / name).exists():
                (root / 'Backup' / name).write_bytes((root / 'Archive' / name).read_bytes())
        db = Path(tmp) / 'smoke.sqlite3'
        scanmod.scan(db, [root])                       # real BLAKE3: checks the bundled library too
        modules = ['blake3', 'PIL', 'pillow_heif', 'pillow_heif._pillow_heif', 'send2trash']
        if sys.platform == 'win32':
            # The recycle bin goes through pywin32 (fsutil.recycle); plain `import send2trash`
            # would quietly fall back to the legacy backend if pywin32 were broken.
            modules += ['pythoncom', 'win32com.shell.shell', 'send2trash.win.modern']
        for module in modules:
            try:
                __import__(module)
            except Exception as e:
                errors.append(f'import {module}: {e}')
        heic = os.environ.get('PHOTODUP_SMOKE_HEIC')   # set by build.bat and the GitHub build
        if heic:
            # The exe carries a stub instead of the HEIC encoder: reading must still work.
            try:
                from ..imaging import analyze, make_thumbnail
                thumb = make_thumbnail(heic, (64, 64))
                key, dhash_value = analyze(heic)[:2]
                if not (thumb.width and thumb.height and key and dhash_value):
                    errors.append('HEIC: empty result')
            except Exception as e:
                errors.append(f'HEIC {heic}: {e!r}')
        import hashlib                                 # built-in hashes, no OpenSSL in the exe
        if hashlib.sha256(b'x').hexdigest()[:8] != '2d711642' or len(hashlib.blake2b(b'x').digest()) != 64:
            errors.append('hashlib: unexpected digest')
        theme.apply(app, 'light')
        window = _window_class()(db)
        window.show()

        def pump(ms=300):
            loop = QEventLoop()
            QTimer.singleShot(ms, loop.quit)
            loop.exec()

        def wait_idle(limit=60000):
            waited = 0
            while window.ctx.busy and waited < limit:
                pump(100)
                waited += 100
        for i, page in enumerate(window.pages):
            window.navlist.setCurrentRow(i)
            pump()
            wait_idle()
        groups = window.nav('groups')
        pump()
        if groups.model.rowCount() < 1:
            errors.append('no duplicate groups shown')
        plan = window.nav('plan')
        plan.keep.set_folders([str(root / 'Archive')])
        plan.build()
        wait_idle()
        if not plan.plan:
            errors.append('plan is empty')
        window.nav('similar').find()
        wait_idle()
        imp = window.nav('import')
        imp.source.set_text(str(root / 'Backup'))
        imp.archive.set_folders([str(root / 'Archive')])
        imp.check()
        wait_idle()
        theme.apply(app, 'dark')
        pump()
        window.close()
        pump()
