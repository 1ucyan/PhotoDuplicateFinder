"""Read-only queries used by the interface, plus CSV export."""
import csv
import json
import os

_ACTIVE_GROUPS = '''
    FROM duplicate_groups g JOIN group_members m ON m.group_id=g.id JOIN files f ON f.id=m.file_id
    WHERE g.scan_id=? AND f.status='duplicate' GROUP BY g.id HAVING COUNT(*)>1'''


def summary(con, sid):
    return con.execute(f'''SELECT (SELECT COUNT(*) FROM files WHERE scan_id=?) AS files,
        COUNT(*) AS groups, COALESCE(SUM(copies-1),0) AS copies,
        COALESCE(SUM((copies-1)*size),0) AS extra,
        (SELECT COUNT(*) FROM errors WHERE scan_id=?) AS errors
        FROM (SELECT g.size, COUNT(*) AS copies {_ACTIVE_GROUPS})''', (sid, sid, sid)).fetchone()


# {D} is the direction: each order has a natural one (GROUP_DESCENDING), a click on a column title reverses it.
_GROUP_ORDER_SQL = {
    'waste': '(COUNT(*)-1)*g.size {D}, g.id',
    'copies': 'COUNT(*) {D}, (COUNT(*)-1)*g.size DESC, g.id',
    'name': "pd_name(reference) COLLATE NOCASE {D}, reference COLLATE NOCASE {D}, g.id",
    'folder': "pd_folder(reference) COLLATE NOCASE {D}, pd_name(reference) COLLATE NOCASE {D}, g.id",
}
GROUP_DESCENDING = {'waste': True, 'copies': True, 'name': False, 'folder': False}
GROUP_ORDERS = {k: v.format(D='DESC' if GROUP_DESCENDING[k] else 'ASC') for k, v in _GROUP_ORDER_SQL.items()}
GROUP_KINDS = ('all', 'photo', 'raw', 'video')


def file_kind(path):
    """'raw', 'video' or 'photo' by the file extension."""
    from .fsutil import VIDEO_EXT
    from .imaging import RAW_EXT
    ext = os.path.splitext(path or '')[1][1:].lower()
    return 'raw' if ext in RAW_EXT else 'video' if ext in VIDEO_EXT else 'photo'


def _register(con):
    con.create_function('pd_name', 1, lambda p: os.path.basename(p or ''), deterministic=True)
    con.create_function('pd_folder', 1, lambda p: os.path.dirname(p or ''), deterministic=True)
    con.create_function('pd_kind', 1, file_kind, deterministic=True)


def group_rows(con, sid, limit=-1, offset=0, pattern=None, order='waste', kind='all', descending=None):
    """Active groups. pattern: substring that any member path must contain.

    order: 'waste' (biggest waste first), 'copies', 'name' or 'folder' of the kept file.
    descending: True/False reverses or keeps the order; None uses its natural direction.
    kind: 'all', 'photo', 'raw' or 'video', judged by the kept file's extension.
    """
    order = order if order in _GROUP_ORDER_SQL else 'waste'
    if descending is None:
        descending = GROUP_DESCENDING[order]
    # SQLite applies LIMIT/OFFSET after ordering, so the UI never materializes all groups.
    _register(con)
    like = None
    if pattern:
        like = '%' + pattern.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    kind = kind if kind in GROUP_KINDS and kind != 'all' else None
    return con.execute(f'''SELECT g.id, g.size, g.blake3, COUNT(*) AS copies,
        MIN(CASE WHEN m.is_reference=1 THEN f.path END) AS reference {_ACTIVE_GROUPS}
        AND (? IS NULL OR SUM(f.path LIKE ? ESCAPE '\\')>0)
        AND (? IS NULL OR pd_kind(MIN(CASE WHEN m.is_reference=1 THEN f.path END))=?)
        ORDER BY {_GROUP_ORDER_SQL[order].format(D='DESC' if descending else 'ASC')} LIMIT ? OFFSET ?''',
                       (sid, like, like, kind, kind, limit, offset))


def members(con, gid):
    return con.execute('''SELECT f.*, m.is_reference FROM files f JOIN group_members m ON m.file_id=f.id
        WHERE m.group_id=? ORDER BY m.is_reference DESC, f.path''', (gid,))


def history(con):
    return con.execute('SELECT id, started, status FROM scans ORDER BY id DESC').fetchall()


def scan_status(con, sid):
    return con.execute('SELECT status FROM scans WHERE id=?', (sid,)).fetchone()[0]


def last_settings(con):
    """(roots, include_video) of the most recent scan, or None."""
    row = con.execute('SELECT roots, include_video FROM scans ORDER BY id DESC LIMIT 1').fetchone()
    return (json.loads(row['roots']), bool(row['include_video'])) if row else None


def metrics(con, sid):
    return con.execute('SELECT * FROM scan_metrics WHERE scan_id=?', (sid,)).fetchone()


def deletion_log(con, sid):
    return con.execute('SELECT * FROM deletion_log WHERE scan_id=? ORDER BY id DESC', (sid,))


def errors(con, sid):
    return con.execute('SELECT * FROM errors WHERE scan_id=? ORDER BY id', (sid,))


_CSV_HEADER = ['scan_id', 'scan_status', 'group_id', 'reference', 'size_bytes', 'blake3', 'path', 'verified_at', 'file_status']
_FORMULA_PREFIXES = ('=', '+', '-', '@', '\t', '\r', '\n')


def export_csv(con, sid, path):
    """Write the scan's groups to a CSV readable by Excel (UTF-8 BOM, ';')."""
    rows = con.execute('''SELECT g.scan_id, s.status, g.id, m.is_reference, f.size, g.blake3, f.path,
        g.verified_at, f.status FROM duplicate_groups g JOIN scans s ON s.id=g.scan_id
        JOIN group_members m ON m.group_id=g.id JOIN files f ON f.id=m.file_id
        WHERE g.scan_id=? ORDER BY g.id, m.is_reference DESC, f.path''', (sid,))
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f, delimiter=';')
        w.writerow(_CSV_HEADER)
        for r in rows:
            values = list(r)
            if values[6].startswith(_FORMULA_PREFIXES):  # spreadsheet formula injection via file names
                values[6] = "'" + values[6]
            w.writerow(values)


JOURNAL_STATUS = {'moved': 'Выполнено', 'changed': 'Выполнено', 'failed': 'Пропущено',
                  'pending': 'Не подтверждено', 'restored': 'Возвращено'}
REDATE = 'redate'                    # action name of «Смена даты» batches (they live in date_log)
REDATE_TITLE = 'Смена даты'
JOURNAL_HEADER = ['Время', 'Действие', 'Статус', 'Файл', 'Куда перемещён', 'Оставлен файл', 'Сообщение', 'Операция']


def _cell(value):
    text = '' if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text   # no formulas from file names


def export_journal_csv(con, path, batch=None):
    """Write file operations to a CSV readable by Excel (UTF-8 BOM, ';'). batch=None: the whole journal.

    Returns the number of rows written.
    """
    from .actions import ACTIONS
    if batch is None:
        rows = con.execute('SELECT * FROM deletion_log ORDER BY id').fetchall()
        dated = con.execute('SELECT * FROM date_log ORDER BY id').fetchall()
    else:
        rows = con.execute('SELECT * FROM deletion_log WHERE batch=? ORDER BY id', (batch,)).fetchall()
        dated = con.execute('SELECT * FROM date_log WHERE batch=? ORDER BY id', (batch,)).fetchall()
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f, delimiter=';')
        w.writerow(JOURNAL_HEADER)
        for r in rows:
            w.writerow([(r['time'] or '')[:19].replace('T', ' '), ACTIONS.get(r['action'], r['action']),
                        JOURNAL_STATUS.get(r['status'], r['status'])] +
                       [_cell(r[k]) for k in ('path', 'dest', 'keep_path', 'message')] + [r['batch'] or 'до версии 3'])
        for r in dated:                     # «Куда» holds the new date, «Оставлен файл» the previous dates
            new, old = redate_texts(r)
            w.writerow([(r['time'] or '')[:19].replace('T', ' '), REDATE_TITLE,
                        JOURNAL_STATUS.get(r['status'], r['status']), _cell(r['path']), new, old,
                        _cell(r['message']), r['batch']])
    return len(rows) + len(dated)


def redate_texts(r):
    """(new date, previous dates) of a date_log row, as the journal shows them."""
    from .dates import SOURCES, local_text
    new = r['taken'] or ''
    if r['source']:
        new += f" ({SOURCES.get(r['source'], r['source'])})"
    created, modified = local_text(r['old_created_ns']), local_text(r['old_modified_ns'])
    if not modified:
        old = ''
    elif created and created != modified:
        old = f'создан {created}, изменён {modified}'
    else:
        old = modified
    return new, old


def latest_complete(con):
    row = con.execute("SELECT id FROM scans WHERE status='complete' ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else None


def scan_roots(con, sid):
    row = con.execute('SELECT roots FROM scans WHERE id=?', (sid,)).fetchone()
    return json.loads(row[0]) if row else []


def operations(con, limit=5000):
    """All file operations, newest first, across scans (the log outlives pruned scans)."""
    return con.execute('SELECT * FROM deletion_log ORDER BY id DESC LIMIT ?', (limit,)).fetchall()


def batches(con):
    """Operations, newest first: file actions (deletion_log) and date changes (date_log).

    `moved` counts files still changed by the operation, so it says whether undo has anything to do.
    """
    return con.execute('''SELECT * FROM (
        SELECT batch, action, MIN(time) AS started, COUNT(*) AS files,
         SUM(status='moved') AS moved, SUM(status='restored') AS restored, SUM(status='failed') AS failed
         FROM deletion_log WHERE batch IS NOT NULL GROUP BY batch
        UNION ALL
        SELECT batch, 'redate', MIN(time), COUNT(*), SUM(status='changed'), SUM(status='restored'),
         SUM(status='failed') FROM date_log GROUP BY batch)
        ORDER BY started DESC, batch DESC''').fetchall()


def database_size(db):
    import os
    total = 0
    for suffix in ('', '-wal', '-shm'):
        try:
            total += os.path.getsize(str(db) + suffix)
        except OSError:
            pass
    return total
