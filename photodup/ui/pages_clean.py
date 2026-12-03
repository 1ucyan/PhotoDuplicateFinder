"""Pages: rule-based batch cleanup and the folder overlap view."""
import os

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QListWidget, QListWidgetItem,
                               QScrollArea, QSplitter, QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from .. import actions
from ..folders import folder_overlaps, folder_removal, remove_empty_folders
from ..plan import CRITERIA, Rules, build_plan, plan_items
from . import theme
from .pages_main import Page, action_combo, result_text
from .widgets import (ColumnBar, FolderList, button, confirm_removal, count, error, hrow, human, info,
                      fit_list_height, install_path_menu, label, panel, reveal, setup_columns)

SHOW_GROUPS = 1500


class PlanPage(Page):
    key, nav_title = 'plan', 'Пакетная очистка'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Пакетная очистка', 'Задайте правила один раз, и программа выберет оставляемый файл в каждой '
                                        'группе. Сначала вы видите план, файлы меняются только после «Применить план».')
        split = QSplitter(Qt.Orientation.Horizontal)

        rules_box, lay = panel(spacing=8)
        rules = Rules.from_dict(ctx.cfg['rules'])
        lay.addWidget(label('Оставлять файлы из папок', 'H2'))
        lay.addWidget(label('Первая папка в списке главнее следующих.', 'Hint', wrap=True))
        self.keep = FolderList(rules.keep_folders, height=80)
        lay.addWidget(self.keep)
        lay.addWidget(label('Убирать копии из папок', 'H2'))
        self.remove = FolderList(rules.remove_folders, height=80)
        lay.addWidget(self.remove)
        self.only_remove = QCheckBox('Не трогать копии за пределами этих папок')
        lay.addWidget(self.only_remove)
        lay.addWidget(label('Если папки не решили', 'H2'))
        lay.addWidget(label('Перетащите, чтобы поменять порядок; снимите флажок, чтобы не учитывать.', 'Hint', wrap=True))
        self.criteria = QListWidget()
        self.criteria.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        order = rules.prefer + [c for c in CRITERIA if c not in rules.prefer]
        for key in order:
            item = QListWidgetItem(CRITERIA[key])
            item.setData(Qt.ItemDataRole.UserRole, key)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsDragEnabled)
            item.setCheckState(Qt.CheckState.Checked if key in rules.prefer else Qt.CheckState.Unchecked)
            self.criteria.addItem(item)
        fit_list_height(self.criteria)            # no empty lines under the last rule
        lay.addWidget(self.criteria)
        lay.addWidget(label('Что делать с копиями', 'H2'))
        self.action = action_combo(ctx)
        lay.addWidget(self.action)
        self.build_btn = button('Составить план', self.build, 'Primary')
        lay.addWidget(hrow(self.build_btn, None))
        lay.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(rules_box)
        scroll.setMinimumWidth(380)
        split.addWidget(scroll)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(16, 0, 0, 0)
        rl.setSpacing(10)
        self.summary = label('План ещё не составлен.', 'Lead', wrap=True)
        rl.addWidget(self.summary)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Файл', 'Папка', 'Размер'])
        setup_columns(self.tree, ctx, 'plan', left=(0, 1), widths={0: 300, 2: 100}, fixed=(2,), stretch=1)
        install_path_menu(self.tree, lambda ix: [(0, 'Файл', self.tree.itemFromIndex(ix).toolTip(0)),
                                                 (1, 'Папка', self.tree.itemFromIndex(ix).text(1))])
        self.tree.setUniformRowHeights(True)
        self.tree.itemDoubleClicked.connect(lambda item, col: item.toolTip(0) and reveal(item.toolTip(0)))
        rl.addWidget(self.tree, 1)
        self.apply_btn = button('Применить план', self.apply, 'Danger')
        self.apply_btn.setEnabled(False)
        rl.addWidget(hrow(label('Двойной щелчок показывает файл в папке.', 'Hint'), None, self.apply_btn))
        split.addWidget(right)
        split.setSizes([420, 860])
        self.root.addWidget(split, 1)
        self.busy_widgets += [self.build_btn]
        self.plan = []
        for w in (self.keep, self.remove):
            w.changed.connect(self.save_rules)
        self.criteria.model().rowsMoved.connect(self.save_rules)
        self.criteria.itemChanged.connect(self.save_rules)
        ctx.scan_changed.connect(self.clear)

    def rules(self):
        prefer = []
        for i in range(self.criteria.count()):
            item = self.criteria.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                prefer.append(item.data(Qt.ItemDataRole.UserRole))
        return Rules(self.keep.folders(), self.remove.folders(), prefer)

    def save_rules(self, *_):
        self.ctx.save(rules=self.rules().to_dict())
        self.clear()

    def prefill(self, keep_folder, remove_folder):
        keep = [keep_folder] + [f for f in self.keep.folders() if f != keep_folder]
        remove = [remove_folder] + [f for f in self.remove.folders() if f != remove_folder]
        self.keep.set_folders(keep)
        self.remove.set_folders(remove)
        self.only_remove.setChecked(True)
        self.save_rules()
        self.build()

    def clear(self):
        self.plan = []
        self.tree.clear()
        self.summary.setText('План ещё не составлен.')
        self.apply_btn.setEnabled(False)

    def build(self):
        if self.ctx.sid is None:
            error(self, 'Сначала выполните поиск дубликатов.')
            return
        rules, sid, db = self.rules(), self.ctx.sid, self.ctx.db
        self.ctx.save(rules=rules.to_dict())
        only = rules.remove_folders if self.only_remove.isChecked() and rules.remove_folders else None
        from ..db import connect

        def job(cancel, progress):
            progress('Составляю план', 0, 0, '')
            with connect(db) as con:
                return build_plan(con, sid, rules, only)
        self.ctx.run('Составляю план', job, self.show_plan)

    def show_plan(self, plan):
        self.plan = plan
        t = theme.tokens(self.ctx.cfg['theme'])
        keep_brush, remove_brush = QBrush(QColor(t['accent'])), QBrush(QColor(t['danger']))
        self.tree.clear()
        copies = sum(len(it.targets) for it in plan)
        size = sum(it.bytes for it in plan)
        if not plan:
            self.summary.setText('По этим правилам убирать нечего.')
            self.apply_btn.setEnabled(False)
            return
        self.summary.setText(f"{count(len(plan), 'группа', 'группы', 'групп')}: останется по одному файлу, "
                             f"{count(copies, 'копия уйдёт', 'копии уйдут', 'копий уйдут')}, {human(size)}.")
        self.tree.setUpdatesEnabled(False)
        for it in plan[:SHOW_GROUPS]:
            top = QTreeWidgetItem([f"Останется: {os.path.basename(it.keeper['path'])}",
                                   os.path.dirname(it.keeper['path']), human(it.keeper['size'])])
            top.setForeground(0, keep_brush)
            top.setToolTip(0, it.keeper['path'])
            for tgt in it.targets:
                child = QTreeWidgetItem([f"Убрать: {os.path.basename(tgt['path'])}", os.path.dirname(tgt['path']),
                                         human(tgt['size'])])
                child.setForeground(0, remove_brush)
                child.setToolTip(0, tgt['path'])
                top.addChild(child)
            self.tree.addTopLevelItem(top)
        self.tree.expandAll()
        self.tree.setUpdatesEnabled(True)
        if len(plan) > SHOW_GROUPS:
            self.summary.setText(self.summary.text() + f' Показаны первые {SHOW_GROUPS} групп, самые крупные.')
        self.apply_btn.setEnabled(not self.ctx.busy)

    def busy_changed(self, busy):
        self.apply_btn.setEnabled(not busy and bool(self.plan))

    def apply(self):
        if not self.plan:
            return
        action = self.action.currentData()
        copies = sum(len(it.targets) for it in self.plan)
        size = sum(it.bytes for it in self.plan)
        if not confirm_removal(self.ctx, self, 'Применить план',
                               f"{actions.ACTIONS[action]}: {count(copies, 'копия', 'копии', 'копий')} "
                               f"в {count(len(self.plan), 'группе', 'группах', 'группах')}, {human(size)}.\n\n"
                               'Каждая копия перед операцией будет заново сверена с оставляемым файлом.',
                               'Применить план'):
            return
        ctx, sid, items, cfg = self.ctx, self.ctx.sid, plan_items(self.plan), self.ctx.cfg

        def job(cancel, progress):
            return actions.apply_plan(ctx.db, sid, items, action=action, quarantine_dir=cfg['quarantine_dir'],
                                      companions=cfg['companions'], cancel=cancel, progress=progress)

        def done(r):
            ctx.data_changed.emit()
            self.clear()
            info(self, 'План применён', result_text(r, action))
        ctx.run('Применяю план', job, done, lambda e: (ctx.data_changed.emit(), e and error(self, str(e))))


class FoldersPage(Page):
    key, nav_title = 'folders', 'Папки'

    def __init__(self, ctx, loader, nav, plan_page):
        super().__init__(ctx, loader, nav)
        self.plan_page = plan_page
        self.header('Папки-копии', 'Часто дублируется не отдельный файл, а целая папка: старый бэкап, выгрузка '
                                   'с телефона. Здесь видно, какая папка почти целиком повторяет другую. '
                                   'Можно выделить несколько строк с Ctrl или Shift.')
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(['Папка', 'Её копии лежат в', 'Совпадает', 'Файлов', 'Объём'])
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        setup_columns(self.table, ctx, 'folders', left=(0, 1), widths={0: 340, 2: 100, 3: 110, 4: 100},
                      fixed=(2, 3, 4), stretch=1)
        install_path_menu(self.table, lambda ix: [(0, 'Папка', self.rows[ix.row()].folder),
                                                  (1, 'Её копии', self.rows[ix.row()].other)])
        self.table.itemSelectionChanged.connect(self._selection)
        self.table.itemDoubleClicked.connect(
            lambda item: reveal(self.rows[item.row()].other if item.column() == 1 else self.rows[item.row()].folder))

        # Each button stands above the column whose folder it removes.
        self.remove_folder_btn = button('Удалить папку', lambda: self.remove(copy=False), 'Primary')
        self.remove_folder_btn.setToolTip('Убрать из папки первого столбца файлы, копии которых есть в папке '
                                          'второго столбца. Опустевшая папка удаляется.')
        self.remove_copy_btn = button('Удалить копию папки', lambda: self.remove(copy=True), 'Primary')
        self.remove_copy_btn.setToolTip('Убрать из папки второго столбца файлы, копии которых есть в папке '
                                        'первого столбца. Опустевшая папка удаляется.')
        self.action = action_combo(ctx)
        self.root.addWidget(ColumnBar(self.table, {0: self.remove_folder_btn, 1: self.remove_copy_btn},
                                      right=self.action))
        self.root.addWidget(self.table, 1)
        self.use_btn = button('Оставлять во второй папке, убирать из первой', self.use)
        self.show_btn = button('Показать первую папку', lambda: self._current() and reveal(self._current().folder))
        self.root.addWidget(hrow(self.show_btn, None, self.use_btn))
        self.rows, self.loaded_for, self.can_delete = [], None, False
        self._selection()
        ctx.scan_changed.connect(lambda: setattr(self, 'loaded_for', None))
        ctx.data_changed.connect(lambda: setattr(self, 'loaded_for', None))

    def activate(self):
        if self.loaded_for != self.ctx.sid and self.ctx.sid is not None and not self.ctx.busy:
            sid, db = self.ctx.sid, self.ctx.db
            from ..db import connect

            def job(cancel, progress):
                progress('Сравниваю папки', 0, 0, '')
                with connect(db) as con:
                    return folder_overlaps(con, sid), actions.can_delete(con, sid)
            self.loaded_for = sid
            self.ctx.run('Сравниваю папки', job, self.show)

    def show(self, result):
        rows, self.can_delete = result
        self.rows = rows[:3000]
        self.table.setRowCount(len(self.rows))
        for i, o in enumerate(self.rows):
            values = (o.folder, o.other, f'{o.percent:.0f} %', f'{o.shared} из {o.total}', human(o.bytes))
            for j, v in enumerate(values):
                item = QTableWidgetItem(v)
                if j == 0:
                    item.setToolTip(v)
                elif j == 1:
                    item.setToolTip(self._copies_tip(o))
                self.table.setItem(i, j, item)
        self._selection()

    @staticmethod
    def _copies_tip(o):
        """Full path of the copy folder and some of the copies, so it is plain where they lie."""
        lines = [o.other, '', 'Копии в этой папке (без подпапок), например:']
        lines += [f'  {os.path.basename(p)}' for p in o.examples]
        if o.shared > len(o.examples):
            lines.append('  …')
        return '\n'.join(lines)

    def _selected(self):
        return [self.rows[i] for i in sorted({ix.row() for ix in self.table.selectionModel().selectedRows()})]

    def _current(self):
        idx = self.table.currentIndex()
        if idx.isValid() and self.table.selectionModel().isRowSelected(idx.row()):
            return self.rows[idx.row()]
        selected = self._selected()
        return selected[0] if selected else None

    def _selection(self):
        selected = self._selected()
        one = len(selected) == 1
        self.use_btn.setEnabled(one)
        self.show_btn.setEnabled(one)
        ok = bool(selected) and self.can_delete and not self.ctx.busy
        self.remove_folder_btn.setEnabled(ok)
        self.remove_copy_btn.setEnabled(ok)

    def busy_changed(self, busy):
        self._selection()

    def use(self):
        o = self._current()
        if o:
            self.nav('plan')
            self.plan_page.prefill(o.other, o.folder)

    def remove(self, copy):
        selected = self._selected()
        if not selected or not self.can_delete or self.ctx.busy:
            return
        # (folder to remove from, folder where its copies stay)
        pairs = [(o.other, o.folder) if copy else (o.folder, o.other) for o in selected]
        with self.ctx.db_connect() as con:
            items, left = folder_removal(con, self.ctx.sid, pairs)
        files = sum(len(t) for _, _, t in items)
        if not files:
            info(self, 'Нечего удалять', 'В выбранных папках нет файлов, копии которых остались бы в парных папках.')
            return
        action = self.action.currentData()
        folders = sorted(left)
        size = self._size(items)
        stay = [f for f in folders if left[f] > 0]
        text = [f"{actions.ACTIONS[action]}: {count(files, 'файл', 'файла', 'файлов')}, {human(size)}, "
                f"из {count(len(folders), 'папки', 'папок', 'папок')}:"]
        text += [f'  {f}' for f in folders[:8]] + ([f'  … и ещё {len(folders) - 8}'] if len(folders) > 8 else [])
        text.append('\nУбираются только файлы, копия которых есть в парной папке; перед операцией каждый файл '
                    'будет заново сверен с копией.')
        if stay:
            text.append(f"В {count(len(stay), 'папке', 'папках', 'папках')} есть файлы без копий: они останутся, "
                        'и такие папки не удаляются.')
        if action == 'hardlink':
            text.append('Жёсткие ссылки остаются в папке, поэтому сами папки не удаляются.')
        else:
            text.append('Папки, которые станут пустыми, будут удалены.')
        title = 'Удалить копию папки' if copy else 'Удалить папку'
        if not confirm_removal(self.ctx, self, title, '\n'.join(text), actions.ACTIONS[action]):
            return
        ctx, sid, cfg = self.ctx, self.ctx.sid, self.ctx.cfg

        def job(cancel, progress):
            r = actions.apply_plan(ctx.db, sid, items, action=action, quarantine_dir=cfg['quarantine_dir'],
                                   companions=cfg['companions'], cancel=cancel, progress=progress)
            r['folders_removed'] = [] if action == 'hardlink' else remove_empty_folders(folders)
            return r

        def done(r):
            ctx.data_changed.emit()
            self.loaded_for = None
            msg = result_text(r, action)
            if r['folders_removed']:
                msg += f"\nУдалено пустых папок: {len(r['folders_removed'])}."
            info(self, 'Готово', msg)
            self.activate()
        ctx.run(title, job, done, lambda e: (ctx.data_changed.emit(), e and error(self, str(e))))

    def _size(self, items):
        ids = [i for _, _, t in items for i in t]
        with self.ctx.db_connect() as con:
            total = 0
            for k in range(0, len(ids), 500):
                chunk = ids[k:k + 500]
                total += con.execute(f"SELECT COALESCE(SUM(size),0) FROM files WHERE id IN ({','.join('?' * len(chunk))})",
                                     chunk).fetchone()[0]
        return total
