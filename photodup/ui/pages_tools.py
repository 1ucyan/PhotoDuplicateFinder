"""Pages: similar photos, shooting date as file date, import check, operations journal, settings."""
import os
from datetime import datetime

from PySide6.QtCore import QDate, QDateTime, QStandardPaths, Qt, QTime
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDateTimeEdit, QFileDialog, QListWidget,
                               QListWidgetItem, QMenu, QSlider, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from .. import actions, queries
from ..dates import SOURCES, apply_dates, check_dates, local_text, row_state, same_time, to_ns
from ..db import connect, exclusive_operation, prune_history, vacuum
from ..fsutil import QUARANTINE_NAME
from ..importcheck import copy_missing, import_check
from ..similar import find_similar
from .pages_main import Page, action_combo, result_text
from . import theme
from .theme import FONT_SCALES
from .widgets import (FolderList, HeaderSort, LightTable, PathPicker, PhotoCard, ask, button, confirm_removal, count,
                      date_of, error, hrow, human, info, install_path_menu, label, panel, reveal, select_rows,
                      selected_rows, setup_columns)


def _table(ctx, key, headers, left=(), widths=None, fixed=(), stretch=None):
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.verticalHeader().hide()
    t.setShowGrid(False)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    setup_columns(t, ctx, key, left=left, widths=widths, fixed=fixed, stretch=stretch)
    return t


def _cell(table, row, column):
    item = table.item(row, column)
    return item.text() if item else ''


def _fill(table, rows):
    table.setRowCount(len(rows))
    for i, values in enumerate(rows):
        for j, v in enumerate(values):
            item = QTableWidgetItem('' if v is None else str(v))
            if len(item.text()) > 30:
                item.setToolTip(item.text())
            table.setItem(i, j, item)


# --- similar photos ----------------------------------------------------------------------------

SIMILARITY_WORDS = {0: 'почти одинаковые', 4: 'очень похожие', 8: 'похожие', 12: 'отдалённо похожие'}


class SimilarPage(Page):
    key, nav_title = 'similar', 'Похожие'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Похожие снимки', 'Серии кадров, уменьшенные и пересохранённые копии, файлы с изменёнными '
                                      'метаданными. Эти файлы различаются, поэтому решение по каждому за вами.')
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 12)
        self.slider.setValue(ctx.cfg['similar_threshold'])
        self.slider.setFixedWidth(220)
        self.slider_text = label('', 'Muted')
        self.slider.valueChanged.connect(self._slider)
        self._slider(self.slider.value())
        self.find_btn = button('Найти похожие', self.find, 'Primary')
        self.root.addWidget(hrow(label('Насколько похожи'), self.slider, self.slider_text, None, self.find_btn))
        split = QSplitter(Qt.Orientation.Horizontal)
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self.show_cluster)
        split.addWidget(self.list)
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(16, 0, 0, 0)
        rl.setSpacing(10)
        self.cluster_title = label('', 'H2')
        rl.addWidget(self.cluster_title)
        self.light = LightTable('Нажмите «Найти похожие». Первый анализ читает каждое фото и может занять время; '
                                'потом результаты берутся из кеша.')
        rl.addWidget(self.light, 1)
        self.action = action_combo(ctx, allow_hardlink=False)
        self.remove_btn = button('Убрать отмеченные', self.remove, 'Danger')
        self.marked = label('', 'Muted')
        rl.addWidget(hrow(self.marked, None, self.action, self.remove_btn))
        split.addWidget(right)
        split.setSizes([300, 900])
        self.root.addWidget(split, 1)
        self.busy_widgets += [self.find_btn]
        self.clusters, self.cards = [], []
        self._update()

    def _slider(self, v):
        word = next((w for k, w in sorted(SIMILARITY_WORDS.items(), reverse=True) if v >= k), SIMILARITY_WORDS[0])
        self.slider_text.setText(word)

    def find(self):
        if self.ctx.sid is None:
            error(self, 'Сначала выполните поиск дубликатов: похожие ищутся среди найденных файлов.')
            return
        self.ctx.save(similar_threshold=self.slider.value())
        sid, db, threshold = self.ctx.sid, self.ctx.db, self.slider.value()
        threads = self.ctx.cfg['threads']          # «Одновременное чтение файлов», as for the search
        self.ctx.run('Ищу похожие снимки', lambda c, p: find_similar(db, sid, threshold=threshold, cancel=c, progress=p,
                                                                  threads=threads),
                     self.show_clusters)

    def show_clusters(self, clusters):
        self.clusters = clusters
        self.list.clear()
        for c in clusters:
            item = QListWidgetItem(f"{c.title}\n{count(len(c.members), 'фото', 'фото', 'фото')}, "
                                   f"{os.path.basename(c.members[0]['path'])}")
            self.list.addItem(item)
        if clusters:
            self.list.setCurrentRow(0)
        else:
            self.light.set_cards([])
            self.cluster_title.setText('Похожих снимков не найдено')

    def show_cluster(self, row):
        if row < 0 or row >= len(self.clusters):
            return
        c = self.clusters[row]
        self.loader.new_generation()
        best = max(c.members, key=lambda m: ((m['width'] or 0) * (m['height'] or 0), m['size']))
        self.cards = []
        for m in c.members:
            # resolution, shooting date and camera come with the thumbnail, as on the duplicates page
            card = PhotoCard(m, self.loader, meta=f"{human(m['size'])}, изменён {date_of(m['mtime_ns'])}")
            card.set_role('keep' if m is best else 'copy')
            card.toggled.connect(lambda _: self._update())
            card.keep_requested.connect(self._keep)
            self.cards.append(card)
        self.light.set_cards(self.cards)
        self.cluster_title.setText(f"{c.title}: {count(len(c.members), 'фото', 'фото', 'фото')}. "
                                   'Самое крупное отмечено как оставляемое.')
        self._update()

    def _keep(self, card):
        for c in self.cards:
            c.set_role('keep' if c is card else ('copy' if c.role == 'keep' else c.role))
        self._update()

    def _update(self):
        marked = [c for c in self.cards if c.role == 'remove']
        self.marked.setText(f'Отмечено: {len(marked)}' if marked else 'Нажмите на снимок, чтобы отметить его')
        self.remove_btn.setEnabled(bool(marked) and not self.ctx.busy)

    def busy_changed(self, busy):
        self._update()

    def remove(self):
        keeper = next((c for c in self.cards if c.role == 'keep'), None)
        marked = [c for c in self.cards if c.role == 'remove']
        if not keeper or not marked:
            return
        action = self.action.currentData()
        if not confirm_removal(self.ctx, self, 'Подтвердите',
                               f"{actions.ACTIONS[action]}: {count(len(marked), 'снимок', 'снимка', 'снимков')}, "
                               f"{human(sum(c.data['size'] for c in marked))}.\n\nЭто не точные копии: "
                               f"проверьте, что вам не нужны именно эти версии.\n\nОстанется:\n{keeper.path}",
                               actions.ACTIONS[action]):
            return
        ctx, cfg = self.ctx, self.ctx.cfg
        entries = [{k: c.data[k] for k in ('path', 'size', 'mtime_ns', 'ino')} for c in marked]
        row = self.list.currentRow()

        def job(cancel, progress):
            return actions.remove_files(ctx.db, ctx.sid, entries, keeper.path, action=action,
                                        quarantine_dir=cfg['quarantine_dir'], companions=cfg['companions'],
                                        cancel=cancel, progress=progress)

        def done(r):
            gone = {e['path'] for e in entries}
            cluster = self.clusters[row]
            cluster.members = [m for m in cluster.members if not (m['path'] in gone and os.path.lexists(m['path']) is False)]
            if len(cluster.members) < 2:
                self.clusters.pop(row)
                self.list.takeItem(row)
            else:
                self.show_cluster(row)
            ctx.data_changed.emit()
            info(self, 'Готово', result_text(r, action))
        ctx.run('Убираю снимки', job, done)


# --- shooting date as file date -----------------------------------------------------------------

class DatesPage(Page):
    key, nav_title = 'dates', 'Смена даты'
    SHOW = 5000             # rows shown at once; «Сменить даты» still works on all of them
    FILTERS = (('differs', 'Только с другой датой'), ('nodate', 'Без даты съёмки'), ('all', 'Все файлы'))

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Смена даты', 'Дата создания и дата изменения файла становятся датой съёмки. Само фото не '
                                  'меняется. Прежние даты сохраняются в журнале, их можно вернуть.')
        cfg = ctx.cfg
        box, lay = panel()
        lay.addWidget(label('Папки', 'H2'))
        self.folders = FolderList(cfg['date_roots'] or cfg['roots'], 'Добавьте папки с фотографиями', height=80)
        self.folders.changed.connect(lambda: ctx.save(date_roots=self.folders.folders()))
        lay.addWidget(self.folders)
        self.video = QCheckBox('Учитывать видео MOV, MP4 и M4V')
        self.video.setChecked(cfg['date_video'])
        self.video.toggled.connect(lambda v: ctx.save(date_video=v))
        self.names = QCheckBox('Если в файле нет даты съёмки, брать её из имени файла')
        self.names.setToolTip('Например, IMG_20230512_141530.jpg или IMG-20230512-WA0001.jpg (WhatsApp: только '
                              'дата, время ставится 12:00).')
        self.names.setChecked(cfg['date_names'])
        self.names.toggled.connect(lambda v: ctx.save(date_names=v))
        self.shift = QSpinBox()
        self.shift.setRange(-23, 23)
        self.shift.setSuffix(' ч')
        self.shift.setSpecialValueText('без поправки')
        self.shift.setMinimumWidth(130)
        self.shift.setToolTip('Сдвигает все найденные даты съёмки, например если часы камеры отставали или '
                              'снимки сделаны в другом часовом поясе. Применяется при следующей проверке.')
        self.check_btn = button('Проверить', self.check, 'Primary')
        lay.addWidget(self.video)
        lay.addWidget(self.names)
        lay.addWidget(hrow(label('Поправка времени', 'Muted'), self.shift, None, self.check_btn))
        self.root.addWidget(box)

        self.summary = label('Выберите папки и нажмите «Проверить». Файлы при проверке не меняются.', 'Lead', wrap=True)
        self.filter = QComboBox()
        for key, title in self.FILTERS:
            self.filter.addItem(title, key)
        self.filter.currentIndexChanged.connect(self._show_rows)
        self.root.addWidget(hrow(self.summary, self.filter, stretch_at=0))
        self.table = _table(ctx, 'dates', ['Файл', 'Дата съёмки', 'Откуда', 'Дата создания', 'Дата изменения'],
                            left=(0,), widths={1: 150, 2: 130, 3: 150, 4: 150}, fixed=(1, 2, 3, 4), stretch=0)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.itemSelectionChanged.connect(self._update_button)
        self.table.itemDoubleClicked.connect(lambda item: reveal(self.shown[item.row()]['path']))
        install_path_menu(self.table, lambda ix: [(0, 'Файл', self.shown[ix.row()]['path'])])
        self.sorter = HeaderSort(self.table, lambda *_: self._show_rows(), column=0)
        self.root.addWidget(self.table, 1)
        self.apply_btn = button('Сменить даты', self.apply, 'Primary')
        self.root.addWidget(hrow(label('Выделите строки, чтобы сменить даты только у них.', 'Muted'), None,
                                 self.apply_btn))
        # Any date and time, typed in or changed with the arrows, for the selected files.
        self.manual = QDateTimeEdit()
        self.manual.setDisplayFormat('dd.MM.yyyy HH:mm:ss')
        self.manual.setDateTimeRange(QDateTime(QDate(1980, 1, 1), QTime(0, 0)),
                                     QDateTime(QDate(2099, 12, 31), QTime(23, 59, 59)))
        now = QDateTime.currentDateTime()
        self.manual.setDateTime(QDateTime(now.date(), QTime(now.time().hour(), now.time().minute())))
        self.manual.setToolTip('Дата и время, которые станут датой создания и датой изменения выделенных файлов. '
                               'Щёлкните на число и меняйте его стрелками или колесом мыши.')
        self.manual_btn = button('Установить указанную дату и время', self.apply_manual, 'Primary')
        self.root.addWidget(hrow(label('Дата и время для выделенных файлов', 'Muted'), self.manual, None,
                                 self.manual_btn))
        self.busy_widgets += [self.check_btn]
        self.result, self.shown = None, []
        self._update_button()

    def check(self):
        folders = self.folders.folders()
        if not folders:
            error(self, 'Добавьте хотя бы одну папку.')
            return
        video, names, shift = self.video.isChecked(), self.names.isChecked(), self.shift.value()
        threads = self.ctx.cfg['threads'] or 2
        self.ctx.run('Читаю даты съёмки', lambda c, p: check_dates(folders, include_video=video, use_names=names,
                                                                  shift_hours=shift, cancel=c, progress=p,
                                                                  threads=threads), self.show)

    def show(self, result):
        self.result = result
        n = result.counts()
        text = (f"Проверено: {count(len(result.rows), 'файл', 'файла', 'файлов')}. "
                f"Дата отличается от даты съёмки: {n['differs']}. Уже совпадает: {n['same']}. "
                f"Без даты съёмки: {n['nodate']}.")
        if result.errors:
            text += f' Не удалось прочитать: {len(result.errors)}.'
        self.summary.setText(text)
        self._show_rows()

    SORT_KEYS = {0: lambda r: r['path'], 1: lambda r: r['taken'], 2: lambda r: SOURCES.get(r['source'], ''),
                 3: lambda r: r['created_ns'], 4: lambda r: r['mtime_ns']}

    def _show_rows(self):
        if self.result is None:
            return
        chosen = {self.shown[i]['path'] for i in selected_rows(self.table) if i < len(self.shown)}
        want = self.filter.currentData()
        rows = [r for r in self.result.rows if want == 'all' or r['state'] == want]
        rows = self.sorter.sort(rows, self.SORT_KEYS)          # by the clicked column title, by file at first
        self.shown = rows[:self.SHOW]
        t = theme.tokens(self.ctx.cfg['theme'])
        differs = QBrush(QColor(t['danger']))
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self.shown))
        for i, r in enumerate(self.shown):
            values = (r['path'], r['taken'] or '—', SOURCES.get(r['source'], ''),
                      local_text(r['created_ns']), local_text(r['mtime_ns']))
            for j, v in enumerate(values):
                item = QTableWidgetItem(v)
                if j == 0:
                    item.setToolTip(v)
                elif j == 3 and r['target_ns'] is not None and r['created_ns'] is not None \
                        and not same_time(r['created_ns'], r['target_ns']):
                    item.setForeground(differs)
                elif j == 4 and r['target_ns'] is not None and not same_time(r['mtime_ns'], r['target_ns']):
                    item.setForeground(differs)
                self.table.setItem(i, j, item)
        self.table.setUpdatesEnabled(True)
        if chosen:
            select_rows(self.table, [i for i, r in enumerate(self.shown) if r['path'] in chosen])
        if len(rows) > self.SHOW:
            self.summary.setText(self.summary.text().split(' Показаны')[0] +
                                 f' Показаны первые {self.SHOW} из {len(rows)}.')
        self._update_button()

    def _targets(self):
        """Rows «Сменить даты» works on: the selected ones, or every row whose date differs."""
        selected = self._selected()
        if selected:
            return [r for r in selected if r['state'] == 'differs']
        return [r for r in (self.result.rows if self.result else []) if r['state'] == 'differs']

    def _selected(self):
        return [self.shown[i] for i in selected_rows(self.table) if i < len(self.shown)]

    def _update_button(self):
        n = len(self._targets())
        self.apply_btn.setText(f'Сменить даты: {n}' if n else 'Сменить даты')
        self.apply_btn.setEnabled(bool(n) and not self.ctx.busy)
        self.manual_btn.setEnabled(bool(self._selected()) and not self.ctx.busy)

    def busy_changed(self, busy):
        self._update_button()

    def apply(self):
        rows = self._targets()
        if not rows or self.ctx.busy:
            return
        if not ask(self, 'Сменить даты', f"Дата создания и дата изменения станут датой съёмки у "
                                         f"{count(len(rows), 'файла', 'файлов', 'файлов')}.\n\nСамо фото не меняется. "
                                         'Прежние даты сохраняются в журнале, их можно вернуть кнопкой '
                                         '«Вернуть прежние даты».', 'Сменить даты'):
            return
        self._run(rows, {r['path']: r['target_ns'] for r in rows})

    def apply_manual(self):
        """«Установить указанную дату и время»: the typed date becomes the creation and modification date
        of every selected file, whatever its shooting date. Undone from the journal like «Сменить даты»."""
        rows = self._selected()
        if not rows or self.ctx.busy:
            return
        d, t = self.manual.date(), self.manual.time()
        when = datetime(d.year(), d.month(), d.day(), t.hour(), t.minute(), t.second())
        text = when.strftime('%d.%m.%Y %H:%M:%S')
        try:
            target = to_ns(when)
        except (OverflowError, OSError, ValueError):
            error(self, f'Эту дату нельзя записать в файл: {text}.')
            return
        if not ask(self, 'Установить дату и время', f"Дата создания и дата изменения станут {text} у "
                                                   f"{count(len(rows), 'файла', 'файлов', 'файлов')}.\n\nСамо фото не "
                                                   'меняется. Прежние даты сохраняются в журнале, их можно вернуть '
                                                   'кнопкой «Вернуть прежние даты».', 'Установить'):
            return
        jobs = [dict(r, target_ns=target, source='manual', taken=when.strftime('%Y-%m-%d %H:%M:%S')) for r in rows]
        self._run(jobs, {r['path']: target for r in rows})

    def _run(self, rows, new_ns):
        """Write the dates; rows of the check that changed get their new dates and state."""
        db = self.ctx.db

        def done(r):
            changed = r['changed_paths']
            for row in self.result.rows:
                if row['path'] in changed:
                    row['mtime_ns'] = new_ns[row['path']]
                    if row['created_ns'] is not None:
                        row['created_ns'] = new_ns[row['path']]
                    row['state'] = row_state(row['target_ns'], row['created_ns'], row['mtime_ns'])
            self.ctx.data_changed.emit()
            self.show(self.result)
            text = f"Даты изменены: {count(r['changed'], 'файл', 'файла', 'файлов')}."
            if r['failed']:
                text += f" Пропущено: {r['failed']}, причины — в разделе «Журнал»."
            if r['cancelled']:
                text += ' Операция остановлена.'
            info(self, 'Готово', text + '\n\nВернуть прежние даты можно в разделе «Журнал».')
        self.ctx.run('Меняю даты', lambda c, p: apply_dates(db, rows, cancel=c, progress=p), done,
                     lambda e: (self.ctx.data_changed.emit(), e and error(self, str(e))))


# --- import check ------------------------------------------------------------------------------

class ImportPage(Page):
    key, nav_title = 'import', 'Импорт'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Проверка импорта', 'Что с карты памяти или телефона ещё не лежит в архиве. «Уже в архиве» '
                                        'программа говорит только после побайтовой сверки.')
        box, lay = panel()
        lay.addWidget(label('Карта памяти или папка телефона', 'H2'))
        self.source = PathPicker('Например, F:\\DCIM', 'Папка с новыми снимками')
        lay.addWidget(self.source)
        lay.addWidget(label('Архив', 'H2'))
        self.archive = FolderList(ctx.cfg['roots'], height=80)
        lay.addWidget(self.archive)
        self.video = QCheckBox('Учитывать видео')
        self.video.setChecked(True)
        self.check_btn = button('Проверить', self.check, 'Primary')
        lay.addWidget(hrow(self.video, None, self.check_btn))
        self.root.addWidget(box)
        self.summary = label('', 'Lead', wrap=True)
        self.root.addWidget(self.summary)
        self.table = _table(ctx, 'import', ['Нет в архиве', 'Размер', 'Изменён'], left=(0,), widths={1: 100, 2: 150},
                            fixed=(1, 2), stretch=0)
        install_path_menu(self.table, lambda ix: [(0, 'Файл', _cell(self.table, ix.row(), 0))])
        self.sorter = HeaderSort(self.table, lambda *_: self._fill())
        self.root.addWidget(self.table, 1)
        self.dest = PathPicker('Куда скопировать', 'Папка в архиве для новых снимков')
        self.layout_box = QComboBox()
        self.layout_box.addItem('Сохранить папки как на карте', 'keep')
        self.layout_box.addItem('Разложить по датам: год, месяц', 'date')
        self.copy_btn = button('Скопировать недостающие', self.copy, 'Primary')
        self.copy_btn.setEnabled(False)
        self.root.addWidget(hrow(self.dest, self.layout_box, self.copy_btn, stretch_at=0))
        self.busy_widgets += [self.check_btn]
        self.result = None

    def check(self):
        src, archive = self.source.text(), self.archive.folders()
        if not src or not archive:
            error(self, 'Укажите карту или папку телефона и хотя бы одну папку архива.')
            return
        db, video, threads = self.ctx.db, self.video.isChecked(), self.ctx.cfg['threads'] or 1
        self.ctx.run('Проверяю импорт', lambda c, p: import_check(db, src, archive, include_video=video, cancel=c,
                                                                  progress=p, threads=threads), self.show)

    def show(self, r):
        self.result = r
        self.summary.setText(f"Уже в архиве: {count(len(r.found), 'файл', 'файла', 'файлов')}. "
                             f"Нет в архиве: {count(len(r.missing), 'файл', 'файла', 'файлов')}."
                             + (f" Не удалось прочитать: {len(r.errors)}." if r.errors else '')
                             + (' Карту можно очищать.' if not r.missing and not r.errors else ''))
        self._fill()
        self.copy_btn.setEnabled(bool(r.missing))

    def _fill(self):
        if self.result is None:
            return
        missing = self.sorter.sort(self.result.missing, {0: lambda m: m['path'], 1: lambda m: m['size'],
                                                         2: lambda m: m['mtime_ns']})
        _fill(self.table, [(m['path'], human(m['size']), date_of(m['mtime_ns'])) for m in missing])

    def copy(self):
        if not self.result or not self.result.missing:
            return
        dest = self.dest.text()
        if not dest:
            error(self, 'Выберите папку, куда скопировать снимки.')
            return
        paths = [m['path'] for m in self.result.missing]
        src, layout = self.source.text(), self.layout_box.currentData()

        def done(res):
            ok, failed = res
            text = f"Скопировано и сверено: {count(len(ok), 'файл', 'файла', 'файлов')}."
            if failed:
                text += f'\nНе удалось: {len(failed)}.\n' + '\n'.join(f'{p}: {m}' for p, m in failed[:10])
            info(self, 'Копирование', text)
            self.check()
        self.ctx.run('Копирую в архив', lambda c, p: copy_missing(paths, os.path.abspath(src), dest, layout=layout,
                                                                  cancel=c, progress=p), done)


# --- journal ------------------------------------------------------------------------------------

STATUS = queries.JOURNAL_STATUS
UNITS = {'KB': 1024, 'MB': 1024 * 1024}


class JournalPage(Page):
    key, nav_title = 'journal', 'Журнал'

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Журнал', 'Каждая операция с файлами. Файлы из карантина и жёсткие ссылки можно вернуть '
                              'как было; из корзины — средствами Windows.')
        self.batches = _table(ctx, 'batches', ['Когда', 'Действие', 'Файлов', 'Выполнено', 'Возвращено', 'Пропущено'],
                              widths={0: 150, 1: 200}, fixed=(0, 2, 3, 4, 5), stretch=1)
        self.batches.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.batches.setMaximumHeight(240)
        self.batches.itemSelectionChanged.connect(self.show_batch)
        self.batches_sort = HeaderSort(self.batches, lambda *_: self._fill_batches(self._current()))
        self.root.addWidget(self.batches)
        self.undo_btn = button('Вернуть файлы этой операции', self.undo, 'Primary')
        self.quarantine_btn = button('Открыть папку карантина', self.open_quarantine)
        self.export_btn = button('Экспорт в CSV')
        menu = QMenu(self.export_btn)
        menu.addAction('Весь журнал…', lambda: self.export(False))
        self.export_selected = menu.addAction('Только выбранную операцию…', lambda: self.export(True))
        self.export_btn.setMenu(menu)
        self.root.addWidget(hrow(self.quarantine_btn, self.export_btn, None, self.undo_btn))
        self.entries = _table(ctx, 'entries', ['Статус', 'Файл', 'Куда', 'Оставлен', 'Сообщение'], left=(1, 2, 3),
                              widths={0: 130, 4: 260}, fixed=(0, 4), stretch=(1, 2, 3))
        install_path_menu(self.entries, lambda ix: [(1, 'Файл', _cell(self.entries, ix.row(), 1))] + (
            [] if self._redate() else [(2, 'Куда', _cell(self.entries, ix.row(), 2)),
                                       (3, 'Оставлен', _cell(self.entries, ix.row(), 3))]))
        self.entry_rows = []
        self.entries_sort = HeaderSort(self.entries, lambda *_: self._fill_entries())
        self.root.addWidget(self.entries, 1)
        self.busy_widgets += [self.undo_btn]
        self.rows = []
        ctx.data_changed.connect(self.refresh)

    def activate(self):
        self.refresh()

    def refresh(self):
        with self.ctx.db_connect() as con:
            self.rows = [dict(r) for r in queries.batches(con)]
            legacy = con.execute('SELECT COUNT(*) FROM deletion_log WHERE batch IS NULL').fetchone()[0]
        if legacy:
            self.rows.append({'batch': None, 'action': 'trash', 'started': 'до версии 3', 'files': legacy,
                              'moved': None, 'restored': None, 'failed': None})
        self._fill_batches(self.rows[0] if self.rows else None)    # the newest operation is selected

    BATCH_KEYS = {0: lambda r: r['started'] if r['batch'] else '', 1: lambda r: JournalPage._action_title(r['action']),
                  2: lambda r: r['files'], 3: lambda r: r['moved'], 4: lambda r: r['restored'],
                  5: lambda r: r['failed']}

    def _fill_batches(self, select=None):
        """Operations in the order of the clicked column title; `select` stays selected."""
        self.rows = self.batches_sort.sort(self.rows, self.BATCH_KEYS)
        self.batches.blockSignals(True)
        _fill(self.batches, [((r['started'] or '')[:16].replace('T', ' '), self._action_title(r['action']),
                              r['files'], r['moved'], r['restored'], r['failed']) for r in self.rows])
        self.batches.blockSignals(False)
        row = next((i for i, r in enumerate(self.rows) if select is not None and r['batch'] == select['batch']), 0)
        if self.rows:
            self.batches.selectRow(row)
        else:
            self.entries.setRowCount(0)
        self.show_batch()

    @staticmethod
    def _action_title(action):
        return queries.REDATE_TITLE if action == queries.REDATE else actions.ACTIONS.get(action, action)

    def _current(self):
        sel = self.batches.selectionModel().selectedRows()
        return self.rows[sel[0].row()] if sel else None

    def _redate(self):
        b = self._current()
        return bool(b and b['action'] == queries.REDATE)

    ENTRY_HEADERS = ['Статус', 'Файл', 'Куда', 'Оставлен', 'Сообщение']
    REDATE_HEADERS = ['Статус', 'Файл', 'Новая дата', 'Прежняя дата', 'Сообщение']

    def show_batch(self):
        b = self._current()
        redate = self._redate()
        self.undo_btn.setText('Вернуть прежние даты' if redate else 'Вернуть файлы этой операции')
        self.undo_btn.setEnabled(bool(b and b['batch'] and b['action'] in ('quarantine', 'hardlink', queries.REDATE)
                                      and b['moved']) and not self.ctx.busy)
        self.entries.setHorizontalHeaderLabels(self.REDATE_HEADERS if redate else self.ENTRY_HEADERS)
        self.entries_sort.titles()                   # the titles were just replaced: the arrow goes back on
        if not b:
            return
        if redate:
            with self.ctx.db_connect() as con:
                rows = con.execute('SELECT * FROM date_log WHERE batch=? ORDER BY id', (b['batch'],)).fetchall()
            self.entry_rows = [(STATUS.get(r['status'], r['status']), r['path'] or '', *queries.redate_texts(r),
                                r['message'] or '') for r in rows]
        else:
            with self.ctx.db_connect() as con:
                if b['batch']:
                    rows = con.execute('SELECT * FROM deletion_log WHERE batch=? ORDER BY id', (b['batch'],)).fetchall()
                else:
                    rows = con.execute('SELECT * FROM deletion_log WHERE batch IS NULL ORDER BY id DESC LIMIT 5000'
                                       ).fetchall()
            self.entry_rows = [(STATUS.get(r['status'], r['status']), r['path'] or '', r['dest'] or '',
                                r['keep_path'] or '', r['message'] or '') for r in rows]
        self._fill_entries()

    def _fill_entries(self):
        self.entry_rows = self.entries_sort.sort(self.entry_rows, {c: (lambda r, c=c: r[c]) for c in range(5)})
        _fill(self.entries, self.entry_rows)

    def busy_changed(self, busy):
        self.show_batch()

    def export(self, selected):
        b = self._current() if selected else None
        if selected and not (b and b['batch']):
            info(self, 'Экспорт журнала', 'Выберите операцию в верхней таблице.')
            return
        stamp = datetime.now().strftime('%Y-%m-%d')
        when = (b['started'] or '')[:16].replace('T', ' ').replace(':', '-') if b else ''
        name = f'Операция {when}.csv' if b else f'Журнал операций {stamp}.csv'
        start = os.path.join(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation), name)
        path, _ = QFileDialog.getSaveFileName(self, 'Сохранить журнал', start, 'CSV для Excel (*.csv)')
        if not path:
            return
        try:
            with self.ctx.db_connect() as con:
                n = queries.export_journal_csv(con, path, b['batch'] if b else None)
        except OSError as e:
            error(self, f'Не удалось сохранить файл: {e}')
            return
        info(self, 'Журнал сохранён', f"{count(n, 'запись', 'записи', 'записей')}:\n{path}\n\n"
                                      'Файл открывается в Excel: разделитель — точка с запятой, кодировка UTF-8.')

    def undo(self):
        b = self._current()
        when = (b or {}).get('started', '')[:16].replace('T', ' ')
        if b and b['action'] == queries.REDATE:
            question = ('Вернуть прежние даты', f'Вернуть файлам операции от {when} даты, которые были до смены?\n'
                                                 'Файлы, изменённые после смены даты, не трогаются.')
        else:
            question = ('Вернуть файлы', f'Вернуть файлы операции от {when}?\nПосле этого выполните поиск заново.')
        if not b or not ask(self, *question, 'Вернуть'):
            return
        db, batch = self.ctx.db, b['batch']

        def done(r):
            self.ctx.data_changed.emit()
            info(self, 'Готово', f"Возвращено: {r['restored']}." + (f" Не удалось: {r['failed']}, причины в списке."
                                                                     if r['failed'] else ''))
        self.ctx.run('Возвращаю файлы', lambda c, p: actions.undo_batch(db, batch, cancel=c, progress=p), done)

    def open_quarantine(self):
        q = self.ctx.cfg['quarantine_dir']
        if q and os.path.isdir(q):
            reveal(os.path.join(q, ''))
            return
        info(self, 'Карантин', f'Папка карантина создаётся в корне диска, где лежал файл: {QUARANTINE_NAME}. '
                               'Её можно задать в настройках.')


# --- settings -----------------------------------------------------------------------------------

class SettingsPage(Page):
    key, nav_title = 'settings', 'Настройки'
    scrollable = True

    def __init__(self, ctx, loader, nav):
        super().__init__(ctx, loader, nav)
        self.header('Настройки')
        cfg = ctx.cfg
        box, lay = panel(spacing=12)

        self.theme = QComboBox()
        for key, title in (('system', 'Как в Windows'), ('light', 'Светлое'), ('dark', 'Тёмное')):
            self.theme.addItem(title, key)
        self.theme.setCurrentIndex(max(0, self.theme.findData(cfg['theme'])))
        self.theme.currentIndexChanged.connect(self._theme)
        lay.addWidget(self._row('Оформление', self.theme))

        self.font_scale = QComboBox()
        for pct in FONT_SCALES:
            self.font_scale.addItem('Обычный' if pct == 100 else f'{pct} %', pct)
        self.font_scale.setCurrentIndex(max(0, self.font_scale.findData(cfg['font_scale'])))
        self.font_scale.currentIndexChanged.connect(lambda: ctx.save(font_scale=self.font_scale.currentData()))
        lay.addWidget(self._row('Размер шрифта', self.font_scale))

        self.threads = QComboBox()
        for n, title in ((0, 'Автоматически'), (1, '1, для обычного жёсткого диска'), (2, '2'),
                         (4, '4, для SSD'), (8, '8, для быстрого NVMe')):
            self.threads.addItem(title, n)
        self.threads.setCurrentIndex(max(0, self.threads.findData(cfg['threads'])))
        self.threads.currentIndexChanged.connect(lambda: ctx.save(threads=self.threads.currentData()))
        lay.addWidget(self._row('Одновременное чтение файлов', self.threads))

        unit = cfg.get('min_size_unit') if cfg.get('min_size_unit') in UNITS else 'KB'
        self.min_size = QSpinBox()
        self.min_size.setRange(0, 1024 * 1024)
        self.min_size.setKeyboardTracking(False)       # saved when Enter is pressed or the field is left
        self.min_size.setSpecialValueText('Искать все файлы')
        self.min_size.setValue(int(cfg['min_size'] // UNITS[unit]))
        self.min_unit = QComboBox()
        for key, title in (('KB', 'КБ'), ('MB', 'МБ')):
            self.min_unit.addItem(title, key)
        self.min_unit.setCurrentIndex(self.min_unit.findData(unit))
        self.min_size.valueChanged.connect(self._min_size)
        self.min_unit.currentIndexChanged.connect(self._min_size)
        row = hrow(self.min_size, self.min_unit, None)
        lay.addWidget(self._row('Минимальный размер файла: не искать среди файлов меньше', row))

        self.keep = QSpinBox()
        self.keep.setRange(0, 200)
        self.keep.setSpecialValueText('Хранить все')
        self.keep.setValue(cfg['keep_scans'])
        self.keep.valueChanged.connect(lambda v: ctx.save(keep_scans=v))
        lay.addWidget(self._row('Сколько прошлых поисков хранить', self.keep))

        self.action = action_combo(ctx)
        self.action.currentIndexChanged.connect(lambda: ctx.save(action=self.action.currentData()))
        lay.addWidget(self._row('Что делать с копиями по умолчанию', self.action))

        self.quarantine = PathPicker(f'Не задана: {QUARANTINE_NAME} в корне того же диска', 'Папка карантина')
        self.quarantine.set_text(cfg['quarantine_dir'])
        self.quarantine.changed.connect(lambda t: ctx.save(quarantine_dir=t.strip()))
        lay.addWidget(self._row('Папка карантина', self.quarantine))

        self.companions = QCheckBox('Вместе с фото убирать AAE, XMP и видео Live Photo. Копия пропускается, '
                                    'если у оставляемого файла нет таких же.')
        self.companions.setChecked(cfg['companions'])
        self.companions.toggled.connect(lambda v: ctx.save(companions=v))
        lay.addWidget(self.companions)
        self.no_confirm = QCheckBox('Не требовать подтверждения удаления фото и папок')
        self.no_confirm.setToolTip('Кнопки «Убрать…», «Применить план» и «Удалить папку» сразу выполняют действие, '
                                   'без вопроса. Побайтовая проверка копий перед операцией остаётся.')
        self.no_confirm.setChecked(cfg['no_confirm'])
        self.no_confirm.toggled.connect(lambda v: ctx.save(no_confirm=v))
        lay.addWidget(self.no_confirm)
        self.root.addWidget(box)

        box, lay = panel(spacing=10)
        lay.addWidget(label('База данных', 'H2'))
        self.db_size = label('', 'Muted')
        lay.addWidget(self.db_size)
        self.compact_btn = button('Удалить старые поиски и сжать базу', self.compact)
        lay.addWidget(hrow(self.compact_btn, button('Показать файл базы', lambda: reveal(str(ctx.db))), None))
        self.root.addWidget(box)

        box, lay = panel(spacing=10)
        lay.addWidget(label('Сброс настроек', 'H2'))
        lay.addWidget(label('Возвращает все настройки программы к первоначальным: оформление, размер шрифта, папки '
                            'поиска, флажки, правила пакетной очистки, действие с копиями, папку карантина, размер '
                            'окна и ширину столбцов. Результаты поисков, кеш, журнал операций и файлы в карантине '
                            'остаются. После сброса программа перезапустится.', 'Muted', wrap=True))
        self.reset_btn = button('Сбросить настройки', self.reset_settings, 'Danger')
        lay.addWidget(hrow(self.reset_btn, None))
        self.root.addWidget(box)
        self.root.addStretch(1)
        self.busy_widgets += [self.compact_btn, self.reset_btn]
        ctx.settings_changed.connect(self._settings_changed)

    def _row(self, title, widget):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(label(title, 'Muted'))
        widget.setMaximumWidth(560)
        lay.addWidget(widget)
        return w

    def activate(self):
        self.db_size.setText(f'Размер: {human(queries.database_size(self.ctx.db))}. Расположение: {self.ctx.db}')

    def reset_settings(self):
        if self.ctx.busy:
            return
        # Always asked, even with «не требовать подтверждения»: that setting is about files.
        if not ask(self, 'Сбросить настройки', 'Все настройки программы вернутся к первоначальным, программа '
                                              'перезапустится.\n\nРезультаты поисков, кеш, журнал операций и файлы '
                                              'в карантине не удаляются.', 'Сбросить и перезапустить', True):
            return
        self.ctx.reset_settings()
        window = self.window()
        if hasattr(window, 'restart'):
            window.restart()

    def _min_size(self, *_):
        unit = self.min_unit.currentData()
        self.ctx.save(min_size=self.min_size.value() * UNITS[unit], min_size_unit=unit)

    def _theme(self):
        # The main window applies the theme when settings change (it also keeps its corner menu in step).
        self.ctx.save(theme=self.theme.currentData())

    def _settings_changed(self):
        j = self.font_scale.findData(self.ctx.cfg['font_scale'])
        if j >= 0 and j != self.font_scale.currentIndex():
            self.font_scale.blockSignals(True)
            self.font_scale.setCurrentIndex(j)
            self.font_scale.blockSignals(False)
        i = self.theme.findData(self.ctx.cfg['theme'])
        if i >= 0 and i != self.theme.currentIndex():
            self.theme.blockSignals(True)
            self.theme.setCurrentIndex(i)
            self.theme.blockSignals(False)

    def compact(self):
        db, keep = self.ctx.db, self.ctx.cfg['keep_scans']

        def job(cancel, progress):
            progress('Сжимаю базу', 0, 0, '')
            with exclusive_operation(db), connect(db) as con:
                removed = prune_history(con, keep)
            vacuum(db)
            return removed

        def done(removed):
            self.activate()
            self.ctx.data_changed.emit()
            info(self, 'Готово', f'Удалено старых поисков: {removed}. {self.db_size.text()}')
        self.ctx.run('Сжимаю базу', job, done)
