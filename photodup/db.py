"""SQLite storage: schema, migrations, connections and the cross-process operation lock."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

# Base schema, identical to version 2.0 so that existing databases keep working.
BASE_SCHEMA = '''
CREATE TABLE IF NOT EXISTS scans (
 id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT,
 roots TEXT NOT NULL, status TEXT NOT NULL, include_video INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS files (
 id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id),
 path TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
 ctime_ns INTEGER NOT NULL, dev INTEGER NOT NULL, ino INTEGER NOT NULL,
 blake3 TEXT, status TEXT NOT NULL DEFAULT 'indexed', UNIQUE(scan_id,path));
CREATE INDEX IF NOT EXISTS ix_files_size ON files(scan_id,size);
CREATE TABLE IF NOT EXISTS duplicate_groups (
 id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id),
 size INTEGER NOT NULL, blake3 TEXT NOT NULL, verified_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_groups_scan ON duplicate_groups(scan_id);
CREATE TABLE IF NOT EXISTS group_members (
 group_id INTEGER NOT NULL REFERENCES duplicate_groups(id),
 file_id INTEGER NOT NULL REFERENCES files(id), is_reference INTEGER NOT NULL,
 PRIMARY KEY(group_id,file_id), UNIQUE(file_id));
CREATE TABLE IF NOT EXISTS hash_cache (
 path TEXT NOT NULL, algorithm TEXT NOT NULL, size INTEGER NOT NULL,
 mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, dev INTEGER NOT NULL,
 ino INTEGER NOT NULL, digest TEXT NOT NULL, checked_at TEXT NOT NULL,
 PRIMARY KEY(path,algorithm));
CREATE TABLE IF NOT EXISTS comparison_cache (
 key_a TEXT NOT NULL, key_b TEXT NOT NULL, checked_at TEXT NOT NULL,
 PRIMARY KEY(key_a,key_b));
CREATE TABLE IF NOT EXISTS scan_metrics (
 scan_id INTEGER PRIMARY KEY REFERENCES scans(id), incremental INTEGER NOT NULL,
 hash_hits INTEGER NOT NULL DEFAULT 0, hash_reads INTEGER NOT NULL DEFAULT 0,
 compare_hits INTEGER NOT NULL DEFAULT 0, compare_reads INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS deletion_log (
 id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id),
 group_id INTEGER NOT NULL REFERENCES duplicate_groups(id), file_id INTEGER NOT NULL REFERENCES files(id),
 path TEXT NOT NULL, keep_path TEXT NOT NULL, time TEXT NOT NULL, status TEXT NOT NULL, message TEXT);
CREATE TABLE IF NOT EXISTS errors (
 id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL REFERENCES scans(id),
 path TEXT NOT NULL, stage TEXT NOT NULL, message TEXT NOT NULL);
'''

# MIGRATIONS[n] upgrades a database from user_version n-1 to n. Append, never edit.
MIGRATIONS = {
    1: '''
    CREATE INDEX IF NOT EXISTS ix_errors_scan ON errors(scan_id);
    CREATE INDEX IF NOT EXISTS ix_deletion_log_scan ON deletion_log(scan_id,status);
    CREATE INDEX IF NOT EXISTS ix_comparison_key_b ON comparison_cache(key_b);
    ''',
    2: '''
    -- The deletion log becomes self-contained (no foreign keys), so old scans can be pruned
    -- while the audit trail stays. New columns: action, destination, batch id.
    CREATE TABLE deletion_log_v3 (
     id INTEGER PRIMARY KEY, scan_id INTEGER NOT NULL, group_id INTEGER NOT NULL, file_id INTEGER NOT NULL,
     path TEXT NOT NULL, keep_path TEXT NOT NULL, time TEXT NOT NULL, status TEXT NOT NULL, message TEXT,
     action TEXT NOT NULL DEFAULT 'trash', dest TEXT, batch TEXT);
    INSERT INTO deletion_log_v3(id,scan_id,group_id,file_id,path,keep_path,time,status,message)
     SELECT id,scan_id,group_id,file_id,path,keep_path,time,status,message FROM deletion_log;
    DROP TABLE deletion_log;
    ALTER TABLE deletion_log_v3 RENAME TO deletion_log;
    CREATE INDEX IF NOT EXISTS ix_deletion_log_scan ON deletion_log(scan_id,status);
    CREATE INDEX IF NOT EXISTS ix_deletion_log_batch ON deletion_log(batch);
    ALTER TABLE scan_metrics ADD COLUMN partial_hits INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE scan_metrics ADD COLUMN partial_reads INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE scan_metrics ADD COLUMN identity_hits INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX IF NOT EXISTS ix_hash_cache_identity ON hash_cache(algorithm,ino,dev);
    CREATE INDEX IF NOT EXISTS ix_files_identity ON files(scan_id,ino,dev);
    CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS image_cache (
     path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ino INTEGER NOT NULL,
     pixel_key TEXT, dhash TEXT, width INTEGER, height INTEGER, taken TEXT, checked_at TEXT NOT NULL);
    ''',
    3: '''
    -- «Смена даты»: previous file times, so a batch can be undone from the journal.
    CREATE TABLE IF NOT EXISTS date_log (
     id INTEGER PRIMARY KEY, batch TEXT NOT NULL, time TEXT NOT NULL, path TEXT NOT NULL,
     status TEXT NOT NULL, message TEXT, source TEXT, taken TEXT, new_ns INTEGER,
     old_created_ns INTEGER, old_modified_ns INTEGER);
    CREATE INDEX IF NOT EXISTS ix_date_log_batch ON date_log(batch);
    ''',
}
SCHEMA_VERSION = max(MIGRATIONS)


# The code relies on classic implicit transactions plus explicit commit(). Python may change the
# sqlite3 default in a future version, so the mode is requested explicitly where it exists (3.12+).
_TX = {'autocommit': sqlite3.LEGACY_TRANSACTION_CONTROL} if hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL') else {}


def open_db(db):
    return sqlite3.connect(db, timeout=15, **_TX)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _ensure_schema(con):
    # One cheap PRAGMA per connection; the scripts only run on a new or older database.
    version = con.execute('PRAGMA user_version').fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    con.execute('PRAGMA journal_mode=WAL')  # persistent property of the database file
    con.executescript(BASE_SCHEMA)
    for target in range(version + 1, SCHEMA_VERSION + 1):
        con.executescript(MIGRATIONS[target])
    con.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
    con.commit()


@contextmanager
def connect(db):
    """Connection that commits on success and rolls back on any exception."""
    con = open_db(db)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA foreign_keys=ON')
        _ensure_schema(con)
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


class Busy(RuntimeError):
    pass


if os.name == 'nt':
    import msvcrt

    def _lock(f): msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(f): fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(f): fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def exclusive_operation(db):
    """OS-level lock held across filesystem operations and SQLite commits.

    The lock file name is the same as in version 2.0, so both versions exclude each other.
    """
    lock_path = str(Path(db).resolve()) + '.lock'
    with open(lock_path, 'a+b') as f:
        if f.seek(0, os.SEEK_END) == 0:
            f.write(b'0')
            f.flush()
        f.seek(0)
        try:
            _lock(f)
        except OSError as e:
            raise Busy('База занята другой операцией или экземпляром программы') from e
        try:
            yield
        finally:
            _unlock(f)


def prune_history(con, keep):
    """Delete all but the newest `keep` scans. The deletion log is kept: it has no foreign keys."""
    if not keep or keep < 1:
        return 0
    old = [r[0] for r in con.execute('SELECT id FROM scans ORDER BY id DESC LIMIT -1 OFFSET ?', (keep,))]
    for sid in old:
        con.execute('DELETE FROM group_members WHERE group_id IN (SELECT id FROM duplicate_groups WHERE scan_id=?)', (sid,))
        for table in ('duplicate_groups', 'files', 'errors', 'scan_metrics'):
            con.execute(f'DELETE FROM {table} WHERE scan_id=?', (sid,))  # table names are constants
        con.execute('DELETE FROM scans WHERE id=?', (sid,))
    con.commit()
    return len(old)


def vacuum(db):
    con = open_db(db)
    try:
        con.execute('VACUUM')
    finally:
        con.close()
