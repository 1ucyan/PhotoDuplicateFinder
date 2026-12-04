"""Main window, crash log, and the --smoke self-test used by the Windows build."""
import os
import sys
import traceback
from pathlib import Path

DATA_DIR = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'PhotoDuplicateFinder'
DB_PATH = DATA_DIR / 'results.sqlite3'


THEMES = (('system', 'Как в Windows'), ('light', 'Светлое'), ('dark', 'Тёмное'))   # glyph names match


def _window_class():
    from PySide6.QtCore import QByteArray, QSize
    from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
    from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QListWidget, QListWidgetItem, QMainWindow,
                                   QMenu, QStackedWidget, QToolButton, QVBoxLayout, QWidget)

    from .. import __version__
    from . import glyphs, theme
    from .help import HelpDialog
    from .pages_clean import FoldersPage, PlanPage
    from .pages_main import GroupsPage, ScanPage
    from .pages_tools import DatesPage, ImportPage, JournalPage, SettingsPage, SimilarPage
    from .widgets import Context, TaskBar, ThumbLoader, ask, info, label, saved_layouts

    class MainWindow(QMainWindow):
        def __init__(self, db):
            super().__init__()
            self.setWindowTitle('Дубликаты фото')
            self.resize(1360, 860)
            self.setMinimumSize(1040, 680)
            self.ctx = Context(db)
            self._applied_theme = self.ctx.cfg['theme']   # main() applied it before creating the window
            self._applied_scale = self.ctx.cfg['font_scale']
            self.loader = ThumbLoader()
            self._close_when_idle = False
            self._settings_reset = False

            central = QWidget()
            outer = QHBoxLayout(central)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(0)
            side = QFrame()
            side.setObjectName('Sidebar')
            side.setFixedWidth(int(208 * max(1.0, theme.scale())))
            self.side = side
            sl = QVBoxLayout(side)
            sl.setContentsMargins(0, 0, 0, 0)
            sl.setSpacing(0)
            sl.addWidget(label('Дубликаты фото', 'AppName'))
            self.navlist = QListWidget()
            self.navlist.setObjectName('Nav')
            sl.addWidget(self.navlist, 1)
            sl.addWidget(self._corner())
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
                          DatesPage(*args), ImportPage(*args), JournalPage(*args), SettingsPage(*args)]
            groups = next(p for p in self.pages if p.key == 'groups')
            plan._fixed.changed.connect(groups.set_list_width)   # one width for both left columns
            groups.set_list_width(plan.rules_scroll.minimumWidth())
            for page in self.pages:
                self.stack.addWidget(page)
                self.navlist.addItem(QListWidgetItem(page.nav_title))
            self.navlist.currentRowChanged.connect(self._switch)
            self.navlist.setCurrentRow(0)
            self.ctx.busy_changed.connect(self._idle_check)
            self.ctx.settings_changed.connect(self._sync_theme)
            self.help_dialog = None
            QShortcut(QKeySequence(QKeySequence.StandardKey.HelpContents), self).activated.connect(self.show_help)
            try:  # follow Windows when the theme is "as in Windows"
                QApplication.styleHints().colorSchemeChanged.connect(self._system_scheme_changed)
            except (AttributeError, RuntimeError):
                pass

        # --- bottom-left corner: version, theme, help ----------------------------------------

        def _corner(self):
            box = QWidget()
            row = QHBoxLayout(box)
            row.setContentsMargins(0, 4, 10, 8)
            row.setSpacing(2)
            row.addWidget(label(f'Версия {__version__}', 'Version'), 1)
            self.theme_btn = QToolButton()
            self.theme_btn.setObjectName('Corner')
            self.theme_btn.setAutoRaise(True)        # lets the icon switch to its hover colour
            self.theme_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(self.theme_btn)
            group = QActionGroup(menu)
            self.theme_actions = {}
            for key, title in THEMES:
                act = QAction(title, menu)
                act.setCheckable(True)
                act.triggered.connect(lambda _checked=False, k=key: self.set_theme(k))
                group.addAction(act)
                menu.addAction(act)
                self.theme_actions[key] = act
            self.theme_btn.setMenu(menu)
            row.addWidget(self.theme_btn)
            self.help_btn = QToolButton()
            self.help_btn.setObjectName('Corner')
            self.help_btn.setAutoRaise(True)
            self.help_btn.setToolTip('Справка (F1)')
            self.help_btn.clicked.connect(self.show_help)
            row.addWidget(self.help_btn)
            self._sync_theme()
            return box

        def set_theme(self, mode):
            """The corner menu and the settings page only save the choice; _sync_theme applies it."""
            if mode != self.ctx.cfg['theme']:
                self.ctx.save(theme=mode)

        def _apply_theme(self, mode):
            self._applied_theme = mode
            # (corner icons are recoloured by _sync_theme / _system_scheme_changed)
            self._applied_scale = self.ctx.cfg['font_scale']
            theme.apply(QApplication.instance(), mode, self._applied_scale)
            self.side.setFixedWidth(int(208 * max(1.0, theme.scale())))
            if self.help_dialog is not None:
                self.help_dialog.set_theme(mode)

        def _sync_theme(self):
            mode = self.ctx.cfg['theme']
            title = dict(THEMES).get(mode, THEMES[0][1])
            self.theme_btn.setToolTip(f'Оформление: {title.lower()}')
            if mode in self.theme_actions:
                self.theme_actions[mode].setChecked(True)
            if (mode != getattr(self, '_applied_theme', mode)
                    or self.ctx.cfg['font_scale'] != getattr(self, '_applied_scale', self.ctx.cfg['font_scale'])):
                self._apply_theme(mode)
            self._corner_icons()

        def _corner_icons(self):
            """Line icons in the theme's colours: muted, darker under the mouse."""
            t = theme.tokens(self._applied_theme)
            size = round(18 * theme.scale())
            mode = self.ctx.cfg['theme'] if self.ctx.cfg['theme'] in dict(THEMES) else 'system'
            for btn, name in ((self.theme_btn, mode), (self.help_btn, 'help')):
                btn.setIcon(glyphs.qicon(name, t['muted'], size, hover=t['text']))
                btn.setIconSize(QSize(size, size))
            for key, act in self.theme_actions.items():
                act.setIcon(glyphs.qicon(key, t['text'], 16))

        def _system_scheme_changed(self, *_):
            # Windows switched light/dark. Applying 'system' again re-reads it; the guard stops the
            # signal that theme.apply itself may cause from looping.
            if self.ctx.cfg['theme'] == 'system' and not getattr(self, '_in_scheme_change', False):
                self._in_scheme_change = True
                try:
                    self._apply_theme('system')
                    self._corner_icons()
                finally:
                    self._in_scheme_change = False

        def show_help(self, section=None):
            if self.help_dialog is None:
                self.help_dialog = HelpDialog(self, self.ctx.cfg['theme'])
            if isinstance(section, str):
                self.help_dialog.show_section(section)
            self.help_dialog.show()
            self.help_dialog.raise_()
            self.help_dialog.activateWindow()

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
            if not self._settings_reset:            # after a reset the defaults must stay
                self.save_layout()
            event.accept()

        def restart(self):
            """Start a fresh copy of the program and close this one (used after a settings reset)."""
            from PySide6.QtCore import QProcess
            self._settings_reset = True
            if getattr(sys, 'frozen', False):
                program, args = sys.executable, sys.argv[1:]
            else:
                program, args = sys.executable, [os.path.abspath(sys.argv[0])] + sys.argv[1:]
            started = QProcess.startDetached(program, args, os.getcwd())
            if isinstance(started, tuple):
                started = started[0]
            if not started:
                info(self, 'Настройки сброшены', 'Закройте программу и откройте её снова.')
                return
            self.close()

        # --- window size, position and table layouts between runs ----------------------------

        def restore_layout(self):
            """Show the window as it was left: size, position, maximized. Returns False the first time."""
            saved = self.ctx.cfg.get('ui', {}).get('geometry')
            if not saved:
                return False
            ok = self.restoreGeometry(QByteArray.fromBase64(saved.encode('ascii')))
            screen = self.screen().availableGeometry() if self.screen() else None
            if screen is not None and not screen.intersects(self.frameGeometry()):
                return False                     # the monitor it was on is gone
            return ok

        def save_layout(self):
            ui = dict(self.ctx.cfg.get('ui') or {})
            ui['geometry'] = bytes(self.saveGeometry().toBase64()).decode('ascii')
            ui['columns'] = {**ui.get('columns', {}), **saved_layouts()}
            ui.update(next(p for p in self.pages if p.key == 'groups').ui_state())
            ui.pop('groups_split', None)         # the divider of «Дубликаты» is gone (the list has a fixed width)
            try:
                self.ctx.save(ui=ui)
            except Exception:
                pass                             # never block closing over a layout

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
                from .widgets import MessageDialog
                MessageDialog(None, 'Ошибка программы', f'{value}\n\nПодробности записаны в {log}', 'warn').exec()
            except Exception:
                pass
    sys.excepthook = hook


def _set_app_id():
    """Run from source, the process is python.exe, and Windows would group the window under Python's
    icon on the taskbar. An explicit AppUserModelID gives it its own entry with the window icon.
    The built exe does not need it: Windows takes the icon from the exe itself."""
    if sys.platform != 'win32' or getattr(sys, 'frozen', False):
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('PhotoDuplicateFinder.App')
    except Exception:
        pass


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
    _set_app_id()
    app = QApplication(sys.argv[:1])
    app.setApplicationName('Дубликаты фото')
    from .icon import app_icon
    app.setWindowIcon(app_icon())
    with dbmod.connect(DB_PATH) as con:
        cfg = settings.load(con)
    theme.apply(app, cfg['theme'], cfg['font_scale'])
    window = _window_class()(DB_PATH)
    window.restore_layout()                      # size, position and the maximized state of the last run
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
    shown = []
    patches = {'ask': lambda *a, **k: True,
               'info': lambda *a, **k: shown.append(a[1:]),
               'error': lambda *a, **k: shown.append(a[1:])}
    import importlib
    for mod in ('widgets', 'pages_main', 'pages_clean', 'pages_tools', 'app'):
        module = importlib.import_module(f'{__package__}.{mod}')
        for name, fake in patches.items():
            if hasattr(module, name):
                setattr(module, name, fake)

    app = QApplication.instance() or QApplication(['smoke'])
    try:
        _smoke_steps(app, errors, shown)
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


def _smoke_steps(app, errors, shown):
    """shown: messages the patched info() and error() received."""
    import tempfile
    from PySide6.QtCore import QEventLoop, Qt, QTimer
    from PySide6.QtWidgets import QApplication
    from . import theme
    from .. import scan as scanmod
    with tempfile.TemporaryDirectory() as tmp:
        # resolve(): on the build server the temp folder has a short 8.3 name (RUNNER~1), while the
        # program stores full paths; comparisons below must use the same spelling.
        root = Path(tmp).resolve() / 'photos'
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
        for sub in ('Phone', 'Phone2'):                # a pair of its own for «Убрать оставляемый»
            (root / sub).mkdir()
            (root / sub / 'c.jpg').write_bytes(b'phone photo ' * 400)
        db = Path(tmp) / 'smoke.sqlite3'
        scanmod.scan(db, [root])                       # real BLAKE3: checks the bundled library too
        modules = ['blake3', 'PIL', 'pillow_heif', '_pillow_heif', 'send2trash']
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
        from .icon import app_icon
        icon = app_icon()
        if icon.isNull() or icon.pixmap(16, 16).isNull():
            errors.append('app icon is empty')
        app.setWindowIcon(icon)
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
        # number fields: the arrows are drawn into image files the style sheet points to
        for name, path in theme.arrow_images(theme.tokens('light')).items():
            if not (os.path.isfile(path) and os.path.isfile(path[:-4] + '@2x.png')):
                errors.append(f'spin box arrow {name} missing: {path}')
        # an empty light table: the hint runs across the whole section
        similar_page = window.nav('similar')
        pump(80)
        hint, area = similar_page.light.empty, similar_page.light.scroll.viewport()
        if not hint.isVisible() or hint.width() < area.width() - 40:
            errors.append(f'empty hint is not as wide as its section: {hint.width()} of {area.width()} px')
        groups = window.nav('groups')
        pump()
        if groups.model.rowCount() < 1:
            errors.append('no duplicate groups shown')
        # sort order and type filter on the duplicates page
        groups.kind.setCurrentIndex(groups.kind.findData('video'))
        pump(50)
        if groups.model.rowCount():
            errors.append('type filter "Видео" still shows photo groups')
        groups.kind.setCurrentIndex(0)
        groups.order.setCurrentIndex(groups.order.findData('name'))
        pump(50)
        if groups.model.rowCount() < 1:
            errors.append('sorting by name lost the groups')
        groups.order.setCurrentIndex(0)
        # several groups selected on the left: «Убрать все копии» names how many
        groups.table.selectAll()
        pump(50)
        if groups.model.rowCount() > 1 and ('Выбрано' not in groups.marked_label.text()
                                            or not groups.remove_all.isEnabled() or groups.remove_keeper.isEnabled()):
            errors.append(f'multi-group selection not reflected: {groups.marked_label.text()!r}')
        groups.table.clearSelection()
        groups.table.selectRow(0)
        pump(50)
        widths = {w.width() for w in (groups.remove_keeper, groups.remove_all, groups.remove_marked, groups.action)}
        if len(widths) != 1:
            errors.append(f'duplicates buttons differ in width: {widths}')
        # ...and are as high as the search field; a narrow window wraps them, never draws one over another,
        # and the gap between neighbours stays the same
        buttons = (groups.remove_keeper, groups.remove_all, groups.remove_marked, groups.action)
        heights = {w.height() for w in buttons}
        if heights != {groups.search.height()}:
            errors.append(f'duplicates buttons {heights} px high, search field {groups.search.height()} px')
        # every button looks the same: an enabled one is filled with the accent colour, as on «Папки»
        from PySide6.QtGui import QPalette
        accent = QApplication.palette().color(QPalette.ColorRole.Highlight).name()     # theme.apply sets it
        enabled = [b for b in buttons[:3] if b.isEnabled()]
        if not enabled:
            errors.append('no enabled button on «Дубликаты» to check the fill')
        for b in enabled:
            img = b.grab().toImage()
            got = img.pixelColor(img.width() // 12, img.height() // 2).name()
            if got != accent:
                errors.append(f'button «{b.text()}» filled with {got}, accent is {accent}')
        size = window.size()
        for width in (window.minimumWidth(), size.width() + 200):
            window.resize(width, size.height())
            pump(80)
            rects = [w.geometry() for w in buttons]
            if any(a.intersects(b) for i, a in enumerate(rects) for b in rects[i + 1:]):
                errors.append(f'duplicates buttons overlap at window width {window.width()}: {rects}')
            if any(r.right() >= groups.buttons_row.width() for r in rects):
                errors.append(f'duplicates buttons cut at window width {window.width()}')
            gaps = {b.x() - a.right() - 1 for a, b in zip(rects, rects[1:]) if a.y() == b.y()}
            if gaps - {groups.buttons_row.layout().spacing()}:
                errors.append(f'duplicates buttons gaps {gaps} at window width {window.width()}')
        window.resize(size)
        pump(80)
        # a click on a column title sorts the groups and sets «Порядок групп»; a second click reverses
        groups.sorter._clicked(2)
        pump(50)
        names = [os.path.basename(r['reference']).casefold() for r in groups.model.rows]
        if groups.order.currentData() != 'name' or names != sorted(names) or \
                not groups.model.headerData(2, Qt.Orientation.Horizontal).endswith('↑'):
            errors.append(f'groups not sorted by the clicked title: {names}')
        groups.sorter._clicked(2)
        pump(50)
        names = [os.path.basename(r['reference']).casefold() for r in groups.model.rows]
        if names != sorted(names, reverse=True):
            errors.append(f'second click did not reverse the groups: {names}')
        groups.order.setCurrentIndex(0)
        pump(50)
        if groups.descending is not True or not groups.model.headerData(1, Qt.Orientation.Horizontal).endswith('↓'):
            errors.append('«Порядок групп» did not move the arrow back to «Лишнее»')
        groups.table.selectRow(0)
        # column layouts: every edge draggable, the table exactly as wide as its area; a window resize
        # changes only the stretch columns, a drag moves only the dragged edge
        from PySide6.QtWidgets import QHeaderView
        journal = window.nav('journal')
        for key, view, keep in (('groups', groups.table, (0, 1)), ('plan', window.nav('plan').tree, (2,)),
                                ('folders', window.nav('folders').table, (2, 3, 4)),
                                ('journal', journal.batches, (0, 2, 3, 4, 5)), ('journal', journal.entries, (0, 4)),
                                ('import', window.nav('import').table, (1, 2)),
                                ('dates', window.nav('dates').table, (1, 2, 3, 4))):
            window.nav(key)
            pump(80)
            h = view.horizontalHeader() if hasattr(view, 'horizontalHeader') else view.header()
            name = f'{key}/{type(view).__name__}'

            def fits(when):
                total = sum(h.sectionSize(c) for c in range(h.count()) if not h.isSectionHidden(c))
                if abs(total - view.viewport().width()) > 1:
                    errors.append(f'{name} {when}: columns {total} px, area {view.viewport().width()} px')
            if any(h.sectionResizeMode(c) != QHeaderView.ResizeMode.Interactive for c in range(h.count())):
                errors.append(f'{name}: a column edge cannot be dragged')
            fits('shown')
            before = [h.sectionSize(c) for c in keep]
            window.resize(window.width() + 120, window.height())
            pump(80)
            fits('after a wider window')
            if [h.sectionSize(c) for c in keep] != before:
                errors.append(f'{name}: fixed columns changed with the window')
            h.resizeSection(0, h.sectionSize(0) + 30)          # as if the first edge were dragged
            pump(20)
            fits('after a drag')
            window.resize(window.width() - 120, window.height())
            pump(80)
            fits('after a narrower window')
        # «Если папки не решили»: the list is exactly as tall as its rows, nothing empty under the last
        plan_page = window.nav('plan')
        pump(80)
        crit = plan_page.criteria
        rows = sum(crit.sizeHintForRow(i) for i in range(crit.count()))
        if crit.count() == 0 or rows <= 0 or not (rows <= crit.viewport().height() <= rows + 6):
            errors.append(f'criteria list: rows {rows} px, list area {crit.viewport().height()} px')
        # the rules column is as wide as the longest rule and does not follow the window
        rules_width = plan_page.rules_scroll.width()
        if crit.sizeHintForColumn(0) > crit.viewport().width():
            errors.append(f'longest rule cut: {crit.sizeHintForColumn(0)} px in {crit.viewport().width()} px')
        window.resize(window.width() + 160, window.height())
        pump(80)
        if plan_page.rules_scroll.width() != rules_width:
            errors.append(f'rules column changed with the window: {rules_width} -> {plan_page.rules_scroll.width()}')
        window.resize(window.width() - 160, window.height())
        pump(80)
        # the list of «Дубликаты» is exactly as wide as the rules column and does not follow the window either
        window.nav('groups')
        pump(80)
        if groups.left.width() != plan_page.rules_scroll.width():
            errors.append(f'duplicates list {groups.left.width()} px, rules column {plan_page.rules_scroll.width()} px')
        list_width = groups.left.width()
        window.resize(window.width() + 160, window.height())
        pump(80)
        if groups.left.width() != list_width:
            errors.append(f'duplicates list changed with the window: {list_width} -> {groups.left.width()}')
        window.resize(window.width() - 160, window.height())
        window.nav('plan')
        pump(80)
        # a click on a rule's box toggles it (the box is drawn by the program, see CheckListDelegate)
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QMouseEvent
        item = crit.item(0)
        before = item.checkState()
        centre = QPointF(crit.itemDelegate()._box(crit.visualItemRect(item)).center())
        for kind, buttons in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                              (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
            QApplication.sendEvent(crit.viewport(), QMouseEvent(kind, centre, crit.viewport().mapToGlobal(centre),
                                                                Qt.MouseButton.LeftButton, buttons,
                                                                Qt.KeyboardModifier.NoModifier))
        if crit.item(0).checkState() == before:
            errors.append('a click on a rule\'s check box did not toggle it')
        crit.item(0).setCheckState(before)
        window.nav('groups')
        pump(50)
        # corner icons are drawn
        if window.theme_btn.icon().isNull() or window.help_btn.icon().isNull():
            errors.append('corner icons are empty')
        # card facts and Windows thumbnails
        from ..imaging import preview, shell_thumbnail
        img, facts = preview(str(root / 'Archive' / 'a.jpg'), (64, 64))
        if img is None or facts.get('resolution') != (64, 48):
            errors.append(f'photo preview or its facts are wrong: {facts}')
        if sys.platform == 'win32':
            try:
                shot = shell_thumbnail(str(root / 'Archive' / 'a.jpg'), 64)
                print('Windows thumbnail:', shot.size if shot is not None else 'none')
            except Exception as e:
                errors.append(f'Windows thumbnail: {e!r}')
        # text size
        window.ctx.save(font_scale=125)
        pump(100)
        if abs(theme.scale() - 1.25) > 0.01:
            errors.append('text size setting was not applied')
        window.ctx.save(font_scale=100)
        pump(50)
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
        # folder pairs: several rows, buttons above their columns, removal of a backup folder
        folders = window.nav('folders')
        wait_idle()
        if not folders.rows:
            errors.append('no folder pairs shown')
        else:
            folders.table.selectAll()
            pump(50)
            if not folders.remove_folder_btn.isEnabled() or folders.use_btn.isEnabled() != (len(folders.rows) == 1):
                errors.append('folder buttons do not follow a multi-row selection')
            header = folders.table.horizontalHeader()
            if abs(folders.remove_copy_btn.x() - header.sectionViewportPosition(1)) > 6:
                errors.append('"Удалить копию папки" is not above its column')
            folders.sorter._clicked(0)
            pump(20)
            listed = [folders.table.item(i, 0).text() for i in range(folders.table.rowCount())]
            if listed != [o.folder for o in folders.rows] or [t.casefold() for t in listed] != \
                    sorted(t.casefold() for t in listed) or len(folders._selected()) != len(folders.rows):
                errors.append(f'folders not sorted by «Папка» (or selection lost): {listed}')
            backup = str(root / 'Backup')
            pairs = [(o.folder, o.other) for o in folders.rows]
            if len({frozenset(p) for p in pairs}) != len(pairs):
                errors.append(f'a folder pair is listed twice: {pairs}')
            # Backup may be in either column: each pair is listed once, in one direction.
            pick = [(i, o.other == backup) for i, o in enumerate(folders.rows) if backup in (o.folder, o.other)]
            if not pick:
                errors.append(f'no folder pair for {backup}: {pairs}')
            else:
                folders.table.clearSelection()
                folders.table.selectRow(pick[0][0])
                folders.action.setCurrentIndex(folders.action.findData('quarantine'))
                window.ctx.save(no_confirm=True, quarantine_dir=str(root.parent / 'quarantine'))
                folders.remove(copy=pick[0][1])
                wait_idle()
                window.ctx.save(no_confirm=False)
                if not all((root / 'Archive' / n).exists() for n in ('a.jpg', 'b.png')):
                    errors.append('folder removal touched the kept folder')
                if (root / 'Backup').exists() and any((root / 'Backup').iterdir()):
                    errors.append(f'Backup not emptied: {[p.name for p in (root / "Backup").iterdir()]}')
        # «Убрать оставляемый»: the green file goes, its copy stays and becomes the kept one; no «Готово»
        groups = window.nav('groups')
        pump()
        row = next((i for i, r in enumerate(groups.model.rows) if 'Phone' in (r['reference'] or '')), -1)
        if row < 0:
            errors.append('no Phone group for «Убрать оставляемый»')
        else:
            groups.table.clearSelection()
            groups.table.selectRow(row)
            pump(50)
            keeper = next(c.path for c in groups.cards if c.role == 'keep')
            heir = next(c.path for c in groups.cards if c.role != 'keep')
            groups.action.setCurrentIndex(groups.action.findData('quarantine'))
            window.ctx.save(no_confirm=True, quarantine_dir=str(root.parent / 'quarantine'))
            messages = len(shown)
            if not groups.remove_keeper.isEnabled():
                errors.append('«Убрать оставляемый» is disabled')
            groups.remove_keeper_file()
            wait_idle()
            pump(50)
            window.ctx.save(no_confirm=False)
            if os.path.exists(keeper) or not os.path.exists(heir):
                errors.append(f'«Убрать оставляемый»: kept file still there or its copy gone ({keeper}, {heir})')
            if len(shown) != messages:
                errors.append(f'a message after removal on «Дубликаты»: {shown[messages:]}')
        # «Смена даты»: file dates follow the shooting date in EXIF, the journal gives the old ones back
        import struct
        from datetime import datetime
        from .. import dates as datesmod
        shot_dir = Path(tmp).resolve() / 'dates'
        shot_dir.mkdir()
        shot = shot_dir / 'IMG_1.jpg'
        value = b'2021:06:15 10:20:30\x00'            # IFD0 at 8 -> Exif IFD at 26 -> DateTimeOriginal at 44
        tiff = (b'II*\x00' + struct.pack('<IH', 8, 1) + struct.pack('<HHII', 0x8769, 4, 1, 26) + b'\x00' * 4 +
                struct.pack('<H', 1) + struct.pack('<HHII', 0x9003, 2, len(value), 44) + b'\x00' * 4 + value)
        app1 = b'Exif\x00\x00' + tiff
        plain = (root / 'Archive' / 'a.jpg').read_bytes()
        shot.write_bytes(plain[:2] + b'\xff\xe1' + struct.pack('>H', len(app1) + 2) + app1 + plain[2:])
        old = 1500000000 * 10 ** 9
        os.utime(shot, ns=(old, old))
        old_created = datesmod.created_ns(os.stat(shot))
        target = int(datetime(2021, 6, 15, 10, 20, 30).timestamp()) * 10 ** 9
        dates_page = window.nav('dates')
        pump()
        dates_page.folders.set_folders([str(shot_dir)])
        dates_page.check()
        wait_idle()
        pump(50)
        rows = dates_page.result.rows if dates_page.result else []
        if len(rows) != 1 or rows[0]['state'] != 'differs' or rows[0]['target_ns'] != target \
                or dates_page.table.rowCount() != 1 or not dates_page.apply_btn.isEnabled():
            errors.append(f'dates check: {rows}')
        else:
            dates_page.apply()
            wait_idle()
            pump(50)
            st = os.stat(shot)
            if not datesmod.same_time(st.st_mtime_ns, target):
                errors.append(f'dates: modification time not set ({st.st_mtime_ns} != {target})')
            if sys.platform == 'win32' and not datesmod.same_time(datesmod.created_ns(st), target):
                errors.append(f'dates: creation time not set ({datesmod.created_ns(st)} != {target})')
            journal = window.nav('journal')
            pump()
            if not journal.rows or journal.rows[0]['action'] != 'redate':
                errors.append(f'dates: no journal entry ({journal.rows[:1]})')
            else:
                journal.batches.selectRow(0)
                pump(50)
                if journal.entries.horizontalHeaderItem(2).text() != 'Новая дата' or not journal.undo_btn.isEnabled():
                    errors.append('dates: journal does not offer «Вернуть прежние даты»')
                journal.undo()
                wait_idle()
                pump(50)
                st = os.stat(shot)
                if st.st_mtime_ns != old or (old_created is not None and
                                             not datesmod.same_time(datesmod.created_ns(st), old_created)):
                    errors.append('dates: undo did not restore the previous dates')
            # «Установить указанную дату и время» for the selected file
            dates_page = window.nav('dates')
            dates_page.filter.setCurrentIndex(dates_page.filter.findData('all'))
            dates_page.check()
            wait_idle()
            pump(50)
            dates_page.table.selectRow(0)
            pump(20)
            from PySide6.QtCore import QDate, QDateTime, QTime
            dates_page.manual.setDateTime(QDateTime(QDate(2020, 2, 3), QTime(4, 5, 6)))
            if not dates_page.manual_btn.isEnabled():
                errors.append('dates: «Установить указанную дату и время» disabled with a row selected')
            dates_page.apply_manual()
            wait_idle()
            pump(50)
            manual = int(datetime(2020, 2, 3, 4, 5, 6).timestamp()) * 10 ** 9
            st = os.stat(shot)
            if not datesmod.same_time(st.st_mtime_ns, manual) or (
                    sys.platform == 'win32' and not datesmod.same_time(datesmod.created_ns(st), manual)):
                errors.append(f'dates: the typed date was not set ({st.st_mtime_ns} != {manual})')
        # journal export and the remembered window layout
        from .. import queries
        with window.ctx.db_connect() as con:
            exported = queries.export_journal_csv(con, str(Path(tmp) / 'journal.csv'))
        if exported < 1:
            errors.append('journal export wrote no rows')
        window.save_layout()
        ui = window.ctx.cfg.get('ui', {})
        if not ui.get('geometry') or not ui.get('columns') or not ui.get('groups_order'):
            errors.append(f'window layout not saved: {sorted(ui)}')
        # themed message dialog: build and close without waiting for a click
        from .widgets import MessageDialog
        for kind, yes in (('info', None), ('question', 'Продолжить'), ('warn', 'Убрать')):
            dlg = MessageDialog(window, 'Проверка', 'Текст сообщения', kind, yes=yes, danger=kind == 'warn')
            dlg.show()
            pump(50)
            dlg.reject()
        # search page on a tall window: the folder panel keeps its height
        scan_page = window.nav('scan')
        scan_page._show_errors(False)
        window.resize(1200, 2200)
        pump(200)
        gap = scan_page.video.y() - (scan_page.folders.y() + scan_page.folders.height())
        if gap > 40:
            errors.append(f'"Где искать" stretches on a tall window: {gap}px between folders and options')
        window.resize(1200, 800)
        # errors list: context-menu helpers and copying
        scan_page.errors.setRowCount(1)
        from PySide6.QtWidgets import QTableWidgetItem
        for j, v in enumerate(('Чтение', str(root / 'Archive' / 'a.jpg'), 'проверка')):
            scan_page.errors.setItem(0, j, QTableWidgetItem(v))
        row = scan_page._error_rows([0])
        if row != [('Чтение', str(root / 'Archive' / 'a.jpg'), 'проверка')]:
            errors.append(f'errors list rows read back wrong: {row}')
        scan_page._copy_rows(row)   # the clipboard itself is not checked: a build server may have none
        # help window and the corner theme switch
        window.show_help('plan')
        pump()
        if not window.help_dialog.isVisible() or 'Пакетная очистка' not in window.help_dialog.text.toPlainText():
            errors.append('help window did not open')
        window.help_dialog.search.setText('карантин')
        window.help_dialog.find_next()
        for mode in ('dark', 'light', 'system'):
            window.set_theme(mode)
            pump(100)
            if window._applied_theme != mode or window.ctx.cfg['theme'] != mode:
                errors.append(f'theme switch to {mode} failed')
        settings_page = window.nav('settings')
        if settings_page.theme.currentData() != 'system':
            errors.append('settings page theme selector out of step')
        window.help_dialog.close()
        # settings reset: back to defaults, the database keeps its scans; the restart itself is not run here
        restarted = []
        window.restart = lambda: restarted.append(True)
        window.ctx.save(min_size=5 * 1024 * 1024, font_scale=125, roots=[str(root)])
        pump(50)
        window.nav('settings').reset_settings()
        pump(100)
        from .. import settings as settingsmod
        cfg = window.ctx.cfg
        if restarted != [True] or cfg['min_size'] != settingsmod.DEFAULTS['min_size'] or cfg['roots'] != [] \
                or cfg['font_scale'] != 100 or abs(theme.scale() - 1.0) > 0.01:
            errors.append(f'settings reset incomplete: restart={restarted}, min_size={cfg["min_size"]}, '
                          f'roots={cfg["roots"]}, font_scale={cfg["font_scale"]}')
        if window.ctx.sid is None:
            errors.append('settings reset lost the scan results')
        theme.apply(app, 'dark')
        pump()
        window.close()
        pump()
