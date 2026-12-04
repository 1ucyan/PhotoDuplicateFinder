"""Operations that change files or user choices. Every one re-validates against the disk.

Actions on a copy: move to the recycle bin, move to a quarantine folder on the same drive,
or replace with a hard link to the keeper. Each copy is verified right before its own
operation (not all up front) to keep the window between check and operation short.
"""
import os
import secrets
from datetime import datetime

from .db import connect, exclusive_operation, now
from .fsutil import (Cancelled, Changed, break_hardlink, check_path, check_stat, companion_kind, companions, file_id,
                     files_identical, is_reparse_point, make_stop, move_to_quarantine, recycle,
                     replace_with_hardlink, restore_from_quarantine, snapshot)
from .hashing import ALGORITHM
from .queries import members
from .scan import cache_key

ACTIONS = {
    'trash': 'В корзину',
    'quarantine': 'В карантин',
    'hardlink': 'Заменить жёсткой ссылкой',
}


def _noop(*_):
    pass


def new_batch():
    """An operation's id. The milliseconds come first, then a random part: the journal orders operations
    started in the same second by this id, so the later one is listed first."""
    now = datetime.now()
    return now.strftime('%Y-%m-%d_%H%M%S_') + f'{now.microsecond // 1000:03d}' + secrets.token_hex(1)


def require_latest(con, sid):
    row = con.execute('SELECT id,status FROM scans ORDER BY id DESC LIMIT 1').fetchone()
    if not row or row['id'] != sid or row['status'] != 'complete':
        raise ValueError('Удаление доступно только для последнего завершённого сканирования, '
                         'если более новых попыток нет. Выполните поиск заново.')
    if con.execute("SELECT 1 FROM deletion_log WHERE scan_id=? AND status='pending'", (sid,)).fetchone():
        raise ValueError('Есть незавершённая операция. Проверьте корзину или карантин и выполните поиск заново.')


def can_delete(con, sid):
    try:
        require_latest(con, sid)
        return True
    except ValueError:
        return False


def _set_reference(con, sid, gid, fid):
    row = con.execute(
        "SELECT 1 FROM group_members m JOIN duplicate_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id "
        "WHERE g.scan_id=? AND g.id=? AND f.id=? AND f.status='duplicate'", (sid, gid, fid)).fetchone()
    if not row:
        raise ValueError('Файл недоступен для сохранения')
    con.execute('UPDATE group_members SET is_reference=(file_id=?) WHERE group_id=?', (fid, gid))


def set_reference(db, sid, gid, fid):
    with exclusive_operation(db), connect(db) as con:
        require_latest(con, sid)
        _set_reference(con, sid, gid, fid)


# --- executing one action -------------------------------------------------------------------

class _Executor:
    def __init__(self, action, quarantine_dir, batch, trash=None):
        if action not in ACTIONS:
            raise ValueError(f'Неизвестное действие: {action}')
        self.action, self.quarantine_dir, self.batch = action, quarantine_dir, batch
        self.trash = trash or recycle

    def run(self, path, keeper_path):
        """Perform the action; return the destination path (or None for the recycle bin)."""
        if self.action == 'trash':
            self.trash(path)
            if os.path.lexists(path):
                raise OSError('Путь остался на месте после операции')
            return None
        if self.action == 'quarantine':
            return move_to_quarantine(path, self.quarantine_dir, self.batch)
        replace_with_hardlink(keeper_path, path)
        return keeper_path

    def maybe_done(self, path, keeper_path):
        """After an error: could the OS operation have partly happened?"""
        if self.action == 'hardlink':
            try:
                return not os.path.lexists(path) or os.path.samefile(path, keeper_path)
            except OSError:
                return True
        return not os.path.lexists(path)


class _Log:
    def __init__(self, con, sid, action, batch):
        self.con, self.sid, self.action, self.batch = con, sid, action, batch

    def add(self, gid, file_id, path, keep_path, status, message=None, dest=None):
        log_id = self.con.execute(
            'INSERT INTO deletion_log(scan_id,group_id,file_id,path,keep_path,time,status,message,action,dest,batch) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
            (self.sid, gid, file_id, path, keep_path, now(), status, message, self.action, dest, self.batch)).lastrowid
        self.con.commit()
        return log_id

    def update(self, log_id, status, message=None, dest=None):
        self.con.execute('UPDATE deletion_log SET status=?,message=?,dest=COALESCE(?,dest) WHERE id=?',
                         (status, message, dest, log_id))
        self.con.commit()


def _verify_copy(keeper, row, stop):
    """Raise Changed unless row is still a separate, byte-identical copy of keeper."""
    for r in (keeper, row):
        st = os.stat(r['path'], follow_symlinks=False)
        check_stat(st, r)
        if is_reparse_point(st):
            raise Changed('Точка повторной обработки Windows; файл пропущен')
    if os.path.samefile(keeper['path'], row['path']):
        raise Changed('Один физический файл (жёсткая ссылка или псевдоним); файл пропущен')
    # Always a fresh read, never the scan cache.
    if not files_identical(keeper, row, stop):
        raise Changed('Содержимое больше не идентично')


def _companion_pairs(keeper_path, copy_path, stop):
    """Pair each sidecar / Live Photo video of the copy with an identical one next to the keeper.

    A copy whose companion has no identical twin at the keeper is skipped as a whole:
    removing it would lose an edit (AAE/XMP) or the video half of a Live Photo.
    """
    if _stem_shared(copy_path):
        return []  # another photo in that folder uses the same companions: leave them in place
    theirs = {companion_kind(p, keeper_path): p for p in companions(keeper_path)}
    pairs = []
    for mine in companions(copy_path):
        if mine in theirs.values():
            continue  # same folder: the file belongs to the keeper as well
        twin = theirs.get(companion_kind(mine, copy_path))
        name = os.path.basename(mine)
        if twin is None:
            raise Changed(f'Рядом с копией есть {name}, а рядом с эталоном такого файла нет. Копия пропущена')
        if not files_identical(snapshot(twin), snapshot(mine), stop):
            raise Changed(f'{name} отличается от файла рядом с эталоном. Копия пропущена')
        pairs.append((mine, twin))
    return pairs


def _forget_path(con, sid, path):
    """A file moved as a companion is gone from its own duplicate group too."""
    con.execute("UPDATE files SET status='removed' WHERE scan_id=? AND path=? AND status<>'removed'", (sid, path))
    con.execute('DELETE FROM hash_cache WHERE path=?', (path,))
    con.execute('DELETE FROM image_cache WHERE path=?', (path,))
    con.commit()


def _process_targets(con, log, gid, keeper, targets, ex, stop, progress, result, with_companions, counter):
    """Returns False when the whole operation must stop (cancel or uncertain outcome)."""
    for row in targets:
        counter[0] += 1
        log_id = None
        try:
            stop()
            progress('Проверка', counter[0] - 1, counter[1], row['path'])
            _verify_copy(keeper, row, stop)
            pairs = (_companion_pairs(keeper['path'], row['path'], stop)
                     if with_companions and ex.action != 'hardlink' else [])
            stop()
            log_id = log.add(gid, row['id'], row['path'], keeper['path'], 'pending')
            check_path(keeper)
            check_path(row)
        except Cancelled:
            result['cancelled'] = True
            return False
        except OSError as e:
            if log_id is None:
                log.add(gid, row['id'], row['path'], keeper['path'], 'failed', str(e))
            else:
                log.update(log_id, 'failed', str(e))
            result['failed'] += 1
            continue

        try:
            dest = ex.run(row['path'], keeper['path'])
        except Exception as e:
            # The OS operation may have partly succeeded: stop and require a rescan if unsure.
            uncertain = ex.maybe_done(row['path'], keeper['path'])
            log.update(log_id, 'pending' if uncertain else 'failed', str(e))
            result['failed'] += 1
            if uncertain:
                result['stopped'] = True
                return False
            continue

        log.update(log_id, 'moved', None, dest)
        con.execute('UPDATE files SET status=? WHERE id=?', ('linked' if ex.action == 'hardlink' else 'removed', row['id']))
        con.execute('DELETE FROM hash_cache WHERE path=?', (row['path'],))
        key = cache_key(row, ALGORITHM, row['blake3'])
        con.execute('DELETE FROM comparison_cache WHERE key_a=? OR key_b=?', (key, key))
        con.commit()
        result['moved'] += 1
        result['bytes'] += row['size']
        for mine, twin in pairs:
            try:
                dest = ex.run(mine, twin)
                log.add(gid, 0, mine, twin, 'moved', None, dest)
                _forget_path(con, log.sid, mine)
                result['companions'] += 1
            except Exception as e:
                log.add(gid, 0, mine, twin, 'failed', str(e))
        progress('Готово', counter[0], counter[1], row['path'])
    return True


def _group_state(con, sid, gid):
    if not con.execute('SELECT 1 FROM duplicate_groups WHERE id=? AND scan_id=?', (gid, sid)).fetchone():
        raise ValueError('Группа не принадлежит сканированию')
    rows = {r['id']: r for r in members(con, gid) if r['status'] == 'duplicate'}
    keepers = [r for r in rows.values() if r['is_reference']]
    if len(keepers) != 1:
        raise ValueError('Не найден сохраняемый экземпляр')
    return keepers[0], rows


def _new_result(batch):
    return {'moved': 0, 'failed': 0, 'companions': 0, 'bytes': 0, 'cancelled': False, 'stopped': False, 'batch': batch}


def trash_duplicates(db, sid, gid, target_ids, *, expected_keeper=None, cancel=None, progress=_noop,
                     action='trash', quarantine_dir='', companions=True, batch=None, _trash=None):
    """Process the selected copies of one group. Never touches the keeper, never unlinks."""
    batch = batch or new_batch()
    ex = _Executor(action, quarantine_dir, batch, _trash)
    stop = make_stop(cancel)
    result = _new_result(batch)
    with exclusive_operation(db), connect(db) as con:
        require_latest(con, sid)
        keeper, rows = _group_state(con, sid, gid)
        if expected_keeper is not None and keeper['id'] != expected_keeper:
            raise ValueError('Сохраняемый экземпляр был изменён. Подтвердите операцию заново.')
        ids = list(dict.fromkeys(target_ids))
        if not ids or any(fid not in rows or fid == keeper['id'] for fid in ids):
            raise ValueError('Выберите только копии; сохраняемый экземпляр удалять нельзя')
        _process_targets(con, _Log(con, sid, action, batch), gid, keeper, [rows[f] for f in ids], ex, stop,
                         progress, result, companions, [0, len(ids)])
    return result


process_group = trash_duplicates


def apply_plan(db, sid, items, *, action='trash', quarantine_dir='', companions=True, cancel=None,
               progress=_noop, _trash=None):
    """Apply a batch plan: items are (group_id, keeper_file_id, [copy_file_ids]).

    The keeper of each group is set as planned, then its copies are processed one by one.
    """
    batch = new_batch()
    ex = _Executor(action, quarantine_dir, batch, _trash)
    stop = make_stop(cancel)
    result = _new_result(batch)
    result['skipped_groups'] = 0
    counter = [0, sum(len(t) for _, _, t in items)]
    with exclusive_operation(db), connect(db) as con:
        require_latest(con, sid)
        log = _Log(con, sid, action, batch)
        for gid, keeper_id, target_ids in items:
            try:
                keeper, rows = _group_state(con, sid, gid)
                if keeper_id not in rows or any(t not in rows or t == keeper_id for t in target_ids):
                    raise ValueError('Состав группы изменился')
            except ValueError:
                result['skipped_groups'] += 1
                counter[0] += len(target_ids)
                continue
            if keeper['id'] != keeper_id:
                _set_reference(con, sid, gid, keeper_id)
                con.commit()
                keeper = {**dict(rows[keeper_id]), 'is_reference': 1}
            if not _process_targets(con, log, gid, keeper, [rows[t] for t in target_ids], ex, stop, progress,
                                    result, companions, counter):
                break
    return result


def remove_files(db, sid, entries, keep_path, *, action='trash', quarantine_dir='', companions=True,
                 cancel=None, progress=_noop, _trash=None):
    """Remove similar (not identical) photos chosen by the user. Hard links are not allowed here.

    entries: dicts with path, size, mtime_ns, ino captured during analysis; a file that changed
    since then is skipped. Sidecars and Live Photo videos go together with their photo.
    """
    if action == 'hardlink':
        raise ValueError('Похожие фото различаются, их нельзя заменять ссылками')
    batch = new_batch()
    ex = _Executor(action, quarantine_dir, batch, _trash)
    stop = make_stop(cancel)
    result = _new_result(batch)
    with exclusive_operation(db), connect(db) as con:
        log = _Log(con, sid or 0, action, batch)
        if not os.path.isfile(keep_path):
            raise ValueError(f'Оставляемый файл не найден: {keep_path}')
        for i, e in enumerate(entries, 1):
            path = e['path']
            try:
                stop()
                if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(keep_path)):
                    raise Changed('Это оставляемый файл')
                st = os.stat(path, follow_symlinks=False)
                if (st.st_size, st.st_mtime_ns, file_id(st.st_ino)) != (e['size'], e['mtime_ns'], e['ino']):
                    raise Changed('Файл изменился после анализа')
                extra = companions_of(path, keep_path) if companions else []
                dest = ex.run(path, keep_path)
            except Cancelled:
                result['cancelled'] = True
                break
            except Exception as exc:
                log.add(0, 0, path, keep_path, 'failed', str(exc))
                result['failed'] += 1
                continue
            log.add(0, 0, path, keep_path, 'moved', None, dest)
            con.execute("UPDATE files SET status='removed' WHERE scan_id=? AND path=?", (sid or 0, path))
            con.execute('DELETE FROM hash_cache WHERE path=?', (path,))
            con.execute('DELETE FROM image_cache WHERE path=?', (path,))
            con.commit()
            result['moved'] += 1
            result['bytes'] += e['size']
            for c in extra:
                try:
                    log.add(0, 0, c, keep_path, 'moved', None, ex.run(c, keep_path))
                    _forget_path(con, sid or 0, c)
                    result['companions'] += 1
                except Exception as exc:
                    log.add(0, 0, c, keep_path, 'failed', str(exc))
            progress('Готово', i, len(entries), path)
    return result


def companions_of(path, keep_path=None):
    """Companions that belong to this photo alone (not shared with the kept file or another photo)."""
    if _stem_shared(path):
        return []
    shared = set(companions(keep_path)) if keep_path else set()
    return [c for c in companions(path) if c not in shared]


def _stem_shared(path):
    """True if another photo/video in the same folder has the same base name (IMG_1.HEIC + IMG_1.JPG)."""
    from .fsutil import PHOTO_EXT, SIDECAR_EXT, extension
    folder, name = os.path.split(path)
    stem = os.path.splitext(name)[0].lower()
    try:
        with os.scandir(folder) as it:
            for entry in it:
                s, x = os.path.splitext(entry.name)
                if (entry.path != path and s.lower() == stem and extension(entry.name) in PHOTO_EXT
                        and extension(entry.name) not in SIDECAR_EXT):
                    return True
    except OSError:
        return True
    return False


def undo_batch(db, batch, *, cancel=None, progress=_noop):
    """Undo a batch: move quarantined files back, turn hard links back into independent copies.

    Files sent to the recycle bin are restored from the recycle bin by the user. A «Смена даты» batch
    gets its previous file dates back.
    """
    with connect(db) as con:
        redate = con.execute('SELECT 1 FROM date_log WHERE batch=? LIMIT 1', (batch,)).fetchone()
    if redate:
        from .dates import undo_dates
        return undo_dates(db, batch, cancel=cancel, progress=progress)
    stop = make_stop(cancel)
    result = {'restored': 0, 'failed': 0, 'skipped': 0, 'cancelled': False}
    with exclusive_operation(db), connect(db) as con:
        rows = con.execute("SELECT * FROM deletion_log WHERE batch=? AND status='moved' ORDER BY id DESC", (batch,)).fetchall()
        for i, r in enumerate(rows, 1):
            try:
                stop()
            except Cancelled:
                result['cancelled'] = True
                break
            try:
                if r['action'] == 'quarantine':
                    restore_from_quarantine(r['dest'], r['path'])
                elif r['action'] == 'hardlink':
                    if not os.path.samefile(r['path'], r['keep_path']):
                        raise OSError('Файл уже не является ссылкой на эталон')
                    break_hardlink(r['path'])
                else:
                    result['skipped'] += 1
                    continue
            except OSError as e:
                con.execute('UPDATE deletion_log SET message=? WHERE id=?', (f'Откат не выполнен: {e}', r['id']))
                result['failed'] += 1
            else:
                con.execute("UPDATE deletion_log SET status='restored',message=NULL WHERE id=?", (r['id'],))
                result['restored'] += 1
            con.commit()
            progress('Откат', i, len(rows), r['path'])
    return result
