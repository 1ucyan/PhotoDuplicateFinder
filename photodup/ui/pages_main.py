"""Pages: scanning and per-group review."""
import os

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFrame, QHBoxLayout, QLineEdit, QMenu,
                               QScrollArea, QSizePolicy, QTableView, QTableWidget, QTableWidgetItem, QVBoxLayout,
                               QWidget)

from .. import actions, queries
from ..scan import scan
from .widgets import (FolderList, HeaderSort, LightTable, PhotoCard, button, confirm_removal, copy_text, count,
                      date_of, error, flow_row, hrow, human, info, install_path_menu, label, open_file, panel,
                      reveal, same_width, setup_columns)

ACTION_ITEMS = list(actions.ACTIONS.items())


class Page(QWidget):
    key = ''
    nav_title = ''
    # A page made only of fields (no table that can give up height) scrolls when the window is low,
    # instead of squeezing its rows into each other: the window's minimum size overrides the layout's.
    scrollable = False

    def __init__(self, ctx, loader, nav):
        super().__init__()
        self.ctx, self.loader, self.nav = ctx, loader, nav
        host = self
        if self.scrollable:
            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)   # long text wraps
            scroll.viewport().setAutoFillBackground(False)
            host = QWidget()
            host.setObjectName('PageBody')
            scroll.setWidget(host)
            outer.addWidget(scroll)
        self.root = QVBoxLayout(host)
        self.root.setContentsMargins(32, 28, 32, 20)
        self.root.setSpacing(16)
        self.busy_widgets = []
        ctx.busy_changed.connect(self._busy)

    def header(self, title, lead=None):
        self.root.addWidget(label(title, 'H1'))
        if lead:
            self.root.addWidget(label(lead, 'Muted', wrap=True))   # wraps at the window width

    def _busy(self, busy):
        for w in self.busy_widgets:
            w.setEnabled(not busy)
        self.busy_changed(busy)

    def busy_changed(self, busy):
        pass

    def activate(self):
        """Called when the page becomes visible."""


def action_combo(ctx, allow_hardlink=True):
    combo = QComboBox()
    for key, title in ACTION_ITEMS:
        if key == 'hardlink' and not allow_hardlink:
            continue
        combo.addItem(title, key)
    i = combo.findData(ctx.cfg['action'])
    combo.setCurrentIndex(max(0, i))
    combo.setToolTip('Корзина: восстановление средствами Windows.\n'
                     'Карантин: папка на том же диске, файлы можно вернуть кнопкой в журнале.\n'
                     'Жёсткая ссылка: место освобождается, а файл остаётся во всех папках.\n'
                     'Изменение одной ссылки меняет и остальные.')
    return combo


def result_text(r, action):
    parts = [f"{actions.ACTIONS[action]}: {count(r['moved'], 'файл', 'файла', 'файлов')}, {human(r['bytes'])}."]
    if r.get('companions'):
        parts.append(f"Вместе с ними: {count(r['companions'], 'сопутствующий файл', 'сопутствующих файла', 'сопутствующих файлов')}.")
    if r.get('failed'):
        parts.append(f"Пропущено: {r['failed']}. Причины — в журнале.")
    if r.get('skipped_groups'):
        parts.append(f"Группы, изменившиеся после поиска: {r['skipped_groups']}.")
    if r.get('stopped'):
        parts.append('Операция остановлена: результат одного файла не удалось подтвердить. Проверьте журнал и выполните поиск заново.')
    elif r.get('cancelled'):
        parts.append('Остановлено по вашей команде.')
    if action == 'quarantine' and r['moved']:
        parts.append('Вернуть файлы можно в журнале.')
    return '\n'.join(parts)


# --- scan ----------------------------------------------------------------------------------

class ScanPage(Page):
    key, nav_title = 'scan', 'Поиск'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Найти дубликаты',
                    'Программа сравнивает файлы байт в байт. Пока вы не решите, что убрать, на диске ничего не меняется.')
        box, lay = panel()
        lay.addWidget(label('Где искать', 'H2'))
        self.folders = FolderList(ctx.cfg['roots'], 'Добавьте папки с фотографиями')
        self.folders.changed.connect(lambda: ctx.save(roots=self.folders.folders()))
        lay.addWidget(self.folders)
        self.video = QCheckBox('Видео MOV, MP4 и M4V, в том числе половинки Live Photos')
        self.video.setChecked(ctx.cfg['include_video'])
        self.cache = QCheckBox('Не перечитывать файлы, которые не менялись с прошлого поиска')
        self.cache.setChecked(ctx.cfg['incremental'])
        self.prefilter = QCheckBox('Сначала сравнивать начало и конец файла: быстрее на больших RAW')
        self.prefilter.setChecked(ctx.cfg['prefilter'])
        for cb in (self.video, self.cache, self.prefilter):
            lay.addWidget(cb)
        self.min_hint = label('', 'Hint')
        lay.addWidget(self.min_hint)
        ctx.settings_changed.connect(self._min_hint)
        self._min_hint()
        self.start = button('Найти дубликаты', self.run, 'Primary')
        lay.addWidget(hrow(self.start, None))
        self._no_stretch(box)
        self.root.addWidget(box)
        self.busy_widgets += [self.start, self.folders, self.video, self.cache, self.prefilter]

        box, lay = panel()
        lay.addWidget(label('Результат', 'H2'))
        self.summary = label('Поиск ещё не выполнялся.', 'Lead', wrap=True)
        self.metrics = label('', 'Muted', wrap=True)
        lay.addWidget(self.summary)
        lay.addWidget(self.metrics)
        self.open_btn = button('Открыть дубликаты', lambda: nav('groups'), 'Link')
        self.history = QComboBox()
        self.history.setMinimumWidth(300)
        self.history.activated.connect(self._pick_history)
        lay.addWidget(hrow(self.open_btn, None, label('Предыдущие поиски', 'Muted'), self.history))
        self._no_stretch(box)
        self.root.addWidget(box)

        self.errors_title = label('Ошибки и пропуски', 'H2')
        self.errors = QTableWidget(0, 3)
        self.errors.setHorizontalHeaderLabels(['Этап', 'Файл или папка', 'Причина'])
        setup_columns(self.errors, ctx, 'errors', left=(1,), widths={0: 110, 2: 360})
        self.errors.verticalHeader().hide()
        self.errors.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.errors.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.errors.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.errors.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.errors.customContextMenuRequested.connect(self._errors_menu)
        self.errors.itemDoubleClicked.connect(lambda item: self._reveal(self._error_rows([item.row()])[0][1]))
        copy_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Copy), self.errors)
        copy_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        copy_shortcut.activated.connect(lambda: self._copy_rows(self._selected_error_rows()))
        self.error_data = []
        self.errors_sort = HeaderSort(self.errors, lambda *_: self._fill_errors())
        self.errors_hint = label('Правая кнопка мыши: показать файл в папке или скопировать текст ошибки. '
                                 'Ctrl+C копирует выделенные строки.', 'Hint', wrap=True)
        self.root.addWidget(self.errors_title)
        self.root.addWidget(self.errors, 1)
        self.root.addWidget(self.errors_hint)
        # Without errors the free height goes to this spacer, not to the panels above it
        # ("Где искать" used to stretch to the bottom of the window).
        self.root.addStretch(1)
        self._tail = self.root.count() - 1
        ctx.scan_changed.connect(self.refresh)
        ctx.data_changed.connect(self.refresh)
        self.refresh()

    def _min_hint(self):
        n = self.ctx.cfg['min_size']
        self.min_hint.setText(f'Файлы меньше {human(n)} не просматриваются. Изменить можно в настройках.' if n
                              else 'Просматриваются файлы любого размера. Минимальный размер задаётся в настройках.')

    @staticmethod
    def _no_stretch(box):
        # On a tall window the panels used to share the free height, spreading the folder list,
        # its buttons and the checkboxes far apart. A panel is never taller than its content.
        box.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)

    def _show_errors(self, visible):
        for w in (self.errors_title, self.errors, self.errors_hint):
            w.setVisible(visible)
        self.root.setStretch(self._tail, 0 if visible else 1)

    # --- errors list: context menu and copying --------------------------------------------------

    def _error_rows(self, rows):
        out = []
        for i in rows:
            cells = [self.errors.item(i, j) for j in range(3)]
            out.append(tuple(c.text() if c else '' for c in cells))
        return out

    def _selected_error_rows(self):
        return self._error_rows(sorted({ix.row() for ix in self.errors.selectionModel().selectedRows()}))

    def _copy_rows(self, rows):
        if rows:
            copy_text('\n'.join('\t'.join(r) for r in rows))

    def _reveal(self, path):
        if path and os.path.lexists(path):
            reveal(path)
        else:
            info(self, 'Файла нет', f'Файл или папка больше не существует:\n{path}')

    def _errors_menu(self, pos):
        item = self.errors.itemAt(pos)
        if item is None:
            return
        if not self.errors.item(item.row(), 0).isSelected():
            self.errors.selectRow(item.row())
        rows = self._selected_error_rows()
        stage, path, message = self._error_rows([item.row()])[0]
        exists = bool(path) and os.path.lexists(path)
        menu = QMenu(self)

        def act(text, slot, enabled=True):
            a = QAction(text, menu)
            a.triggered.connect(slot)
            a.setEnabled(enabled)
            menu.addAction(a)
        act('Показать в папке', lambda: self._reveal(path), exists)
        act('Открыть', lambda: open_file(path), exists and os.path.isfile(path))
        menu.addSeparator()
        n = f' ({len(rows)})' if len(rows) > 1 else ''
        act('Копировать текст ошибки' + n, lambda: copy_text('\n'.join(r[2] for r in rows)))
        act('Копировать путь' + n, lambda: copy_text('\n'.join(r[1] for r in rows)))
        act('Копировать строку целиком' + n, lambda: self._copy_rows(rows))
        menu.addSeparator()
        act(f'Копировать все ошибки ({self.errors.rowCount()})',
            lambda: self._copy_rows(self._error_rows(range(self.errors.rowCount()))))
        menu.exec(self.errors.viewport().mapToGlobal(pos))

    def run(self):
        roots = self.folders.folders()
        if not roots:
            error(self, 'Добавьте хотя бы одну папку.')
            return
        cfg = self.ctx.cfg
        self.ctx.save(roots=roots, include_video=self.video.isChecked(), incremental=self.cache.isChecked(),
                      prefilter=self.prefilter.isChecked())
        video, inc, pre = self.video.isChecked(), self.cache.isChecked(), self.prefilter.isChecked()
        db = self.ctx.db

        def job(cancel, progress):
            return scan(db, roots, video, cancel, progress, incremental=inc, threads=cfg['threads'],
                        prefilter=pre, keep_scans=cfg['keep_scans'], min_size=cfg['min_size'])

        def failed(e):
            self._reload_latest()
            if e is not None:
                error(self, str(e))
        self.ctx.run('Поиск дубликатов', job, self.ctx.set_scan, failed)

    def _reload_latest(self):
        with self.ctx.db_connect() as con:
            row = con.execute('SELECT id FROM scans ORDER BY id DESC LIMIT 1').fetchone()
        self.ctx.set_scan(row[0] if row else None)

    def _pick_history(self, i):
        sid = self.history.itemData(i)
        if sid and sid != self.ctx.sid:
            self.ctx.set_scan(sid)

    def refresh(self):
        names = {'complete': 'завершён', 'running': 'не завершён', 'cancelled': 'остановлен', 'failed': 'ошибка'}
        with self.ctx.db_connect() as con:
            history = queries.history(con)
            self.history.clear()
            for r in history:
                self.history.addItem(f"{r['started'][:16].replace('T', ' ')}  {names.get(r['status'], r['status'])}", r['id'])
            sid = self.ctx.sid
            if sid is None or not history:
                self.summary.setText('Поиск ещё не выполнялся. Добавьте папки и нажмите «Найти дубликаты».')
                self.metrics.setText('')
                self.open_btn.hide()
                self.errors.setRowCount(0)
                self._show_errors(False)
                return
            self.history.setCurrentIndex(max(0, self.history.findData(sid)))
            s = queries.summary(con, sid)
            status = queries.scan_status(con, sid)
            m = queries.metrics(con, sid)
            errors = list(queries.errors(con, sid))
            latest = history[0]['id'] == sid
        if s['groups']:
            text = (f"{count(s['groups'], 'группа', 'группы', 'групп')} одинаковых файлов: "
                    f"{count(s['copies'], 'лишняя копия', 'лишние копии', 'лишних копий')}, {human(s['extra'])}. "
                    f"Всего просмотрено {count(s['files'], 'файл', 'файла', 'файлов')}.")
        else:
            text = f"Одинаковых файлов нет. Просмотрено {count(s['files'], 'файл', 'файла', 'файлов')}."
        if status != 'complete':
            text += ' Поиск не завершён, результат неполный.'
        if not latest:
            text += ' Это один из прошлых поисков: убирать файлы можно только из последнего.'
        self.summary.setText(text)
        if m:
            self.metrics.setText(
                f"Прочитано полностью: {m['hash_reads']:,}, взято из кеша: {m['hash_hits']:,}"
                f" (в том числе переименованных: {m['identity_hits']:,}). "
                f"Отсеяно по началу и концу: {m['partial_reads'] + m['partial_hits']:,}. "
                f"Побайтовых сверок: {m['compare_reads']:,}, из кеша: {m['compare_hits']:,}.".replace(',', ' '))
        self.open_btn.setVisible(bool(s['groups']))
        stages = {'index': 'Обход', 'hash': 'Чтение', 'compare': 'Сверка', 'recheck': 'Проверка', 'scan': 'Поиск'}
        self.error_data = [(stages.get(r['stage'], r['stage']) or '', r['path'] or '', r['message'] or '')
                           for r in errors]
        self._fill_errors()
        self.errors_title.setText(f'Ошибки и пропуски: {len(errors)}')
        self._show_errors(bool(errors))

    def _fill_errors(self):
        self.error_data = self.errors_sort.sort(self.error_data, {c: (lambda r, c=c: r[c]) for c in range(3)})
        self.errors.setRowCount(len(self.error_data))
        for i, values in enumerate(self.error_data):
            for j, v in enumerate(values):
                item = QTableWidgetItem(v)
                if j:
                    item.setToolTip(v)
                self.errors.setItem(i, j, item)


# --- groups --------------------------------------------------------------------------------

class GroupsModel(QAbstractTableModel):
    HEAD = ('Копий', 'Лишнее', 'Файл')
    PAGE = 300

    def __init__(self, ctx):
        super().__init__()
        self.ctx = ctx
        self.rows, self.more, self.sid, self.pattern = [], False, None, None
        self.order, self.kind, self.descending = 'waste', 'all', None
        self.head = list(self.HEAD)

    def reset(self, sid, pattern=None, order='waste', kind='all', descending=None):
        self.beginResetModel()
        self.rows, self.sid, self.pattern, self.more = [], sid, pattern or None, sid is not None
        self.order, self.kind, self.descending = order or 'waste', kind or 'all', descending
        self.endResetModel()
        if self.more:
            self.fetchMore(QModelIndex())

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 3

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.head[section]
        return None

    def setHeaderData(self, section, orientation, value, role=Qt.ItemDataRole.EditRole):
        if orientation != Qt.Orientation.Horizontal or not 0 <= section < len(self.head):
            return False
        self.head[section] = str(value)
        self.headerDataChanged.emit(orientation, section, section)
        return True

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        r = self.rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return (r['copies'], human(r['size'] * (r['copies'] - 1)), os.path.basename(r['reference'] or ''))[index.column()]
        if role == Qt.ItemDataRole.ToolTipRole:
            return r['reference']
        return None

    def canFetchMore(self, parent=QModelIndex()):
        return not parent.isValid() and self.more

    def fetchMore(self, parent=QModelIndex()):
        with self.ctx.db_connect() as con:
            new = [dict(r) for r in queries.group_rows(con, self.sid, self.PAGE, len(self.rows), self.pattern,
                                                        self.order, self.kind, self.descending)]
        self.more = len(new) == self.PAGE
        if new:
            self.beginInsertRows(QModelIndex(), len(self.rows), len(self.rows) + len(new) - 1)
            self.rows.extend(new)
            self.endInsertRows()

    def row_of(self, gid):
        return next((i for i, r in enumerate(self.rows) if r['id'] == gid), -1)

    def set_reference(self, gid, path):
        i = self.row_of(gid)
        if i >= 0:
            self.rows[i]['reference'] = path
            self.dataChanged.emit(self.index(i, 2), self.index(i, 2))


class GroupsPage(Page):
    key, nav_title = 'groups', 'Дубликаты'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Дубликаты', 'Зелёная рамка — файл, который останется. Нажмите на копию, чтобы отметить её, '
                                 'правой кнопкой можно выбрать другой оставляемый файл.')
        self.banner = label('', 'Banner', wrap=True)
        self.banner.hide()
        self.root.addWidget(self.banner)
        # The list of groups is as wide as the rules column of «Пакетная очистка» (set_list_width, called
        # by the main window) and does not follow the window: the previews take every change.
        split = QWidget()
        split_lay = QHBoxLayout(split)
        split_lay.setContentsMargins(0, 0, 0, 0)
        split_lay.setSpacing(0)
        left = QWidget()
        left.setFixedWidth(380)
        self.left = left
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Найти по части пути')
        self.search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self, singleShot=True, interval=300)
        self._search_timer.timeout.connect(self.reload)
        self.search.textChanged.connect(self._search_timer.start)
        ll.addWidget(self.search)
        self.order = QComboBox()
        for key, title in (('waste', 'Сначала больше лишнего'), ('copies', 'Сначала больше копий'),
                           ('name', 'По имени файла'), ('folder', 'По папке')):
            self.order.addItem(title, key)
        self.order.setToolTip('Порядок групп')
        self.kind = QComboBox()
        for key, title in (('all', 'Все файлы'), ('photo', 'Фото'), ('raw', 'RAW'), ('video', 'Видео')):
            self.kind.addItem(title, key)
        self.kind.setToolTip('Какие группы показывать')
        ui = ctx.cfg.get('ui', {})
        self.order.setCurrentIndex(max(0, self.order.findData(ui.get('groups_order', 'waste'))))
        self.kind.setCurrentIndex(max(0, self.kind.findData(ui.get('groups_kind', 'all'))))
        order = self.order.currentData()
        saved_desc = ui.get('groups_desc')
        self.descending = saved_desc if isinstance(saved_desc, bool) else queries.GROUP_DESCENDING[order]
        self.order.currentIndexChanged.connect(self._order_chosen)
        self.kind.currentIndexChanged.connect(self.reload)
        ll.addWidget(hrow(self.order, self.kind, stretch_at=0))
        self.model = GroupsModel(ctx)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)   # Ctrl / Shift
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        setup_columns(self.table, ctx, 'groups', left=(2,), widths={0: 64, 1: 90}, fixed=(0, 1), stretch=2)
        install_path_menu(self.table, lambda ix: [(2, 'Оставляемый файл', self.model.rows[ix.row()]['reference'])])
        # A click on «Копий», «Лишнее» or «Файл» orders the groups by it; the list «Порядок групп» follows.
        self.sorter = HeaderSort(self.table, self._header_sort, column=self.ORDER_COLUMNS.get(order),
                                 descending=self.descending)
        self.table.selectionModel().currentRowChanged.connect(lambda cur, prev: self.show_group())
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._update_buttons())
        ll.addWidget(self.table, 1)
        split_lay.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(16, 0, 0, 0)
        rl.setSpacing(10)
        # Buttons on top, above the previews; under them one line about the group. The buttons keep one
        # size (as wide as the widest, as high as the search field) and one gap; a narrow window moves
        # the last of them to a second line instead of drawing them over each other.
        self.action = action_combo(ctx)
        self.remove_keeper = button('Убрать оставляемый', self.remove_keeper_file,
                                    tip='Убрать файл в зелёной рамке. Его копии остаются, одна из них '
                                        'становится оставляемой.')
        self.remove_all = button('Убрать все копии', lambda: self.remove(True),
                                 tip='Убрать все файлы группы, кроме оставляемого. Если слева выделено несколько '
                                     'групп — во всех выделенных группах.')
        self.remove_marked = button('Убрать отмеченные', lambda: self.remove(False), 'Danger',
                                    tip='Убрать копии с красной рамкой (клавиша Delete).')
        self.marked_label = label('', 'Muted')
        self._same_width = same_width(self.remove_keeper, self.remove_all, self.remove_marked, self.action,
                                      height_of=self.search)
        self.buttons_row = flow_row(self.remove_keeper, self.remove_all, self.remove_marked, self.action,
                                    self.marked_label)
        rl.addWidget(self.buttons_row)
        self.group_title = label('', 'CardName')
        self.group_meta = label('', 'Muted')
        self.group_meta.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rl.addWidget(hrow(self.group_title, self.group_meta, None, spacing=14))
        self.table_view = LightTable('Выберите группу слева.')
        rl.addWidget(self.table_view, 1)
        split_lay.addWidget(right, 1)
        self.root.addWidget(split, 1)
        self.busy_widgets += [self.remove_marked, self.remove_all, self.remove_keeper]
        self.delete_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), self)
        self.delete_shortcut.activated.connect(lambda: self.remove(False))
        self.cards, self.gid, self.can_delete = [], None, False
        ctx.scan_changed.connect(self.reload)
        ctx.data_changed.connect(self.reload)
        self.reload()

    ORDER_COLUMNS = {'copies': 0, 'waste': 1, 'name': 2}

    def set_list_width(self, width):
        """The rules column of «Пакетная очистка» changed its width (text size, theme): follow it."""
        if width > 0 and (self.left.minimumWidth(), self.left.maximumWidth()) != (width, width):
            self.left.setFixedWidth(width)

    def _header_sort(self, column, descending):
        key = {v: k for k, v in self.ORDER_COLUMNS.items()}[column]
        self.descending = descending
        self.order.blockSignals(True)
        self.order.setCurrentIndex(max(0, self.order.findData(key)))
        self.order.blockSignals(False)
        self.reload()

    def _order_chosen(self):
        key = self.order.currentData()
        self.descending = queries.GROUP_DESCENDING.get(key, True)
        self.sorter.set(self.ORDER_COLUMNS.get(key), self.descending)
        self.reload()

    def reload(self):
        keep_gid = self.gid
        with self.ctx.db_connect() as con:
            self.can_delete = self.ctx.sid is not None and actions.can_delete(con, self.ctx.sid)
            if self.ctx.sid is not None and not self.can_delete:
                try:
                    actions.require_latest(con, self.ctx.sid)
                except ValueError as e:
                    self.banner.setText(str(e))
        self.banner.setVisible(self.ctx.sid is not None and not self.can_delete)
        self.model.reset(self.ctx.sid, self.search.text().strip(), self.order.currentData(), self.kind.currentData(),
                         self.descending)
        row = self.model.row_of(keep_gid) if keep_gid is not None else -1
        if self.model.rowCount():
            self.table.setCurrentIndex(self.model.index(row if row >= 0 else 0, 0))
        else:
            self.gid = None
            self.cards = []
            self.table_view.set_cards([])
            filtered = self.search.text().strip() or self.kind.currentData() != 'all'
            self.group_title.setText('Поиск ещё не выполнялся' if not self.ctx.sid else
                                     'Нет групп, подходящих под поиск и фильтр' if filtered else 'Дубликатов нет')
            self.group_meta.setText('')
            self._update_buttons()

    def remove_groups(self, groups):
        """«Убрать все копии» for several groups selected on the left: every file except the kept one."""
        if not self.can_delete or self.ctx.busy:
            return
        items = []
        with self.ctx.db_connect() as con:
            for g in groups:
                members = [m for m in queries.members(con, g['id']) if m['status'] == 'duplicate']
                keeper = next((m for m in members if m['is_reference']), None)
                copies = [m['id'] for m in members if keeper is not None and m['id'] != keeper['id']]
                if keeper is not None and copies:
                    items.append((g['id'], keeper['id'], copies))
        if not items:
            return
        action = self.action.currentData()
        files = sum(len(t) for _, _, t in items)
        size = sum(g['size'] * (g['copies'] - 1) for g in groups)
        if not confirm_removal(self.ctx, self, 'Подтвердите',
                               f"{actions.ACTIONS[action]}: {count(files, 'копия', 'копии', 'копий')} "
                               f"в {count(len(items), 'группе', 'группах', 'группах')}, {human(size)}.\n\n"
                               'В каждой группе останется файл в зелёной рамке. Перед операцией каждая копия '
                               'будет заново сверена с оставляемым файлом.', actions.ACTIONS[action]):
            return
        ctx, sid, cfg = self.ctx, self.ctx.sid, self.ctx.cfg

        def job(cancel, progress):
            return actions.apply_plan(ctx.db, sid, items, action=action, quarantine_dir=cfg['quarantine_dir'],
                                      companions=cfg['companions'], cancel=cancel, progress=progress)

        def done(r):
            ctx.data_changed.emit()
            self._report(r, action)
        ctx.run('Обработка копий', job, done, lambda e: (ctx.data_changed.emit(), e and error(self, str(e))))

    def _report(self, r, action):
        """No «Готово» after a removal here: the list and the previews show the result. A message
        appears only when some files were not processed."""
        if r.get('failed') or r.get('stopped') or r.get('skipped_groups'):
            info(self, 'Не все файлы обработаны', result_text(r, action))

    def ui_state(self):
        """What GroupsPage remembers between runs (saved by the main window on exit)."""
        return {'groups_order': self.order.currentData(), 'groups_kind': self.kind.currentData(),
                'groups_desc': bool(self.descending)}

    def show_group(self):
        idx = self.table.currentIndex()
        if not idx.isValid():
            return
        r = self.model.rows[idx.row()]
        self.gid = r['id']
        with self.ctx.db_connect() as con:
            members = [dict(m) for m in queries.members(con, self.gid) if m['status'] == 'duplicate']
        self.loader.new_generation()
        self.cards = []
        for m in members:
            card = PhotoCard(m, self.loader, meta=f"{human(m['size'])}, изменён {date_of(m['mtime_ns'])}",
                             removable=self.can_delete)
            card.set_role('keep' if m['is_reference'] else 'copy')
            card.toggled.connect(lambda c: self._update_buttons())
            card.keep_requested.connect(self.make_keeper)
            self.cards.append(card)
        self.table_view.set_cards(self.cards)
        self.group_title.setText(f"{count(len(members), 'одинаковый файл', 'одинаковых файла', 'одинаковых файлов')} "
                                 f"по {human(r['size'])}")
        self.group_meta.setText(f"BLAKE3 {r['blake3'][:16]}…  Совпадение подтверждено побайтово.")
        self._update_buttons()

    def _selected_groups(self):
        return [self.model.rows[i] for i in sorted({ix.row() for ix in self.table.selectionModel().selectedRows()})
                if i < len(self.model.rows)]

    def _update_buttons(self):
        marked = [c for c in self.cards if c.role == 'remove']
        copies = [c for c in self.cards if c.role != 'keep']
        groups = self._selected_groups()
        ok = self.can_delete and not self.ctx.busy
        self.remove_marked.setEnabled(ok and bool(marked) and len(groups) <= 1)
        self.remove_keeper.setEnabled(ok and bool(copies) and len(groups) <= 1
                                      and any(c.role == 'keep' for c in self.cards))
        # The buttons keep one width, so the number of groups goes to the line next to them.
        if len(groups) > 1:
            self.remove_all.setEnabled(ok)
            self.marked_label.setText(f"Выбрано {count(len(groups), 'группа', 'группы', 'групп')}, лишнее "
                                      f"{human(sum(g['size'] * (g['copies'] - 1) for g in groups))}")
        else:
            self.remove_all.setEnabled(ok and bool(copies))
            self.marked_label.setText(f'Отмечено: {len(marked)}' if marked else '')

    def busy_changed(self, busy):
        self._update_buttons()

    def make_keeper(self, card):
        try:
            actions.set_reference(self.ctx.db, self.ctx.sid, self.gid, card.data['id'])
        except Exception as e:
            error(self, str(e))
            return
        self.model.set_reference(self.gid, card.path)
        self.show_group()

    def remove(self, all_copies):
        if all_copies and len(self._selected_groups()) > 1:
            return self.remove_groups(self._selected_groups())
        if not self.cards or not self.can_delete or self.ctx.busy:
            return
        keeper = next((c for c in self.cards if c.role == 'keep'), None)
        targets = [c for c in self.cards if c.role != 'keep' and (all_copies or c.role == 'remove')]
        if keeper is None or not targets:
            return
        action = self.action.currentData()
        size = sum(c.data['size'] for c in targets)
        if not confirm_removal(self.ctx, self, 'Подтвердите',
                               f"{actions.ACTIONS[action]}: {count(len(targets), 'копия', 'копии', 'копий')}, "
                               f"{human(size)}.\n\nОстанется:\n{keeper.path}\n\nПеред операцией каждая копия "
                               "будет заново сверена с оставляемым файлом.", actions.ACTIONS[action]):
            return
        ctx, sid, gid = self.ctx, self.ctx.sid, self.gid
        ids, keeper_id, cfg = [c.data['id'] for c in targets], keeper.data['id'], ctx.cfg

        def job(cancel, progress):
            return actions.trash_duplicates(ctx.db, sid, gid, ids, expected_keeper=keeper_id, cancel=cancel,
                                            progress=progress, action=action, quarantine_dir=cfg['quarantine_dir'],
                                            companions=cfg['companions'])

        def done(r):
            ctx.data_changed.emit()
            self._report(r, action)
        ctx.run('Обработка копий', job, done, lambda e: (ctx.data_changed.emit(), e and error(self, str(e))))

    def remove_keeper_file(self):
        """«Убрать оставляемый»: the file in the green frame goes, its copies stay. The first copy not
        marked for removal becomes the kept file before the operation, in the same step."""
        if len(self._selected_groups()) > 1 or not self.cards or not self.can_delete or self.ctx.busy:
            return
        keeper = next((c for c in self.cards if c.role == 'keep'), None)
        others = [c for c in self.cards if c is not keeper]
        if keeper is None or not others:
            return
        heir = next((c for c in others if c.role != 'remove'), others[0])
        action = self.action.currentData()
        text = (f"{actions.ACTIONS[action]}: оставляемый файл, {human(keeper.data['size'])}:\n{keeper.path}\n\n"
                f"Оставляемым станет:\n{heir.path}")
        if len(others) > 1:
            text += f"\n\nОстальные {count(len(others) - 1, 'копия остаётся', 'копии остаются', 'копий остаются')} на месте."
        text += '\n\nПеред операцией файл будет заново сверен с тем, что остаётся.'
        if not confirm_removal(self.ctx, self, 'Подтвердите', text, actions.ACTIONS[action]):
            return
        ctx, sid, cfg = self.ctx, self.ctx.sid, self.ctx.cfg
        items = [(self.gid, heir.data['id'], [keeper.data['id']])]

        def job(cancel, progress):
            return actions.apply_plan(ctx.db, sid, items, action=action, quarantine_dir=cfg['quarantine_dir'],
                                      companions=cfg['companions'], cancel=cancel, progress=progress)

        def done(r):
            ctx.data_changed.emit()
            self._report(r, action)
        ctx.run('Обработка копий', job, done, lambda e: (ctx.data_changed.emit(), e and error(self, str(e))))
