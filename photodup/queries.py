"""Read-only queries used by the interface, plus CSV export."""
import csv
import json

_ACTIVE_GROUPS = '''
    FROM duplicate_groups g JOIN group_members m ON m.group_id=g.id JOIN files f ON f.id=m.file_id
    WHERE g.scan_id=? AND f.status='duplicate' GROUP BY g.id HAVING COUNT(*)>1'''


def summary(con, sid):
    return con.execute(f'''SELECT (SELECT COUNT(*) FROM files WHERE scan_id=?) AS files,
        COUNT(*) AS groups, COALESCE(SUM(copies-1),0) AS copies,
        COALESCE(SUM((copies-1)*size),0) AS extra,
        (SELECT COUNT(*) FROM errors WHERE scan_id=?) AS errors
        FROM (SELECT g.size, COUNT(*) AS copies {_ACTIVE_GROUPS})''', (sid, sid, sid)).fetchone()


def group_rows(con, sid, limit=-1, offset=0, pattern=None):
    """Active groups, biggest waste first. pattern: substring that any member path must contain."""
    # SQLite applies LIMIT/OFFSET after ordering, so the UI never materializes all groups.
    like = None
    if pattern:
        like = '%' + pattern.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    return con.execute(f'''SELECT g.id, g.size, g.blake3, COUNT(*) AS copies,
        MIN(CASE WHEN m.is_reference=1 THEN f.path END) AS reference {_ACTIVE_GROUPS}
        AND (? IS NULL OR SUM(f.path LIKE ? ESCAPE '\\')>0)
        ORDER BY (COUNT(*)-1)*g.size DESC, g.id LIMIT ? OFFSET ?''', (sid, like, like, limit, offset))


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
    return con.execute('''SELECT batch, action, MIN(time) AS started, COUNT(*) AS files,
        SUM(status='moved') AS moved, SUM(status='restored') AS restored, SUM(status='failed') AS failed
        FROM deletion_log WHERE batch IS NOT NULL GROUP BY batch ORDER BY MIN(id) DESC''').fetchall()


def database_size(db):
    import os
    total = 0
    for suffix in ('', '-wal', '-shm'):
        try:
            total += os.path.getsize(str(db) + suffix)
        except OSError:
            pass
    return total
