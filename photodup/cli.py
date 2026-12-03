"""Command-line interface. Everything that changes files is a dry run unless --apply is given.

Examples:
  photodup-cli scan D:\\Photos E:\\Backup --video
  photodup-cli plan --keep-folder D:\\Photos --remove-folder E:\\Backup
  photodup-cli plan --keep-folder D:\\Photos --apply --action quarantine
  photodup-cli import-check F:\\DCIM --archive D:\\Photos --copy-missing D:\\Photos\\Import --layout date
  photodup-cli similar --threshold 6
  photodup-cli undo 2026-12-01_231500_ab12
"""
import argparse
import json
import os
import sys

from . import __version__, actions, db as dbmod, queries, settings
from .fsutil import Cancelled


def default_db():
    from pathlib import Path
    base = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'PhotoDuplicateFinder'
    base.mkdir(parents=True, exist_ok=True)
    return base / 'results.sqlite3'


def human(n):
    n = float(n)
    for unit in ('Б', 'КБ', 'МБ', 'ГБ'):
        if n < 1024:
            return f'{int(n)} Б' if unit == 'Б' else f'{n:.1f} {unit}'
        n /= 1024
    return f'{n:.1f} ТБ'


class Progress:
    def __init__(self, quiet):
        self.quiet, self.last = quiet, None

    def __call__(self, stage, i, n, path):
        if self.quiet:
            return
        text = f'\r{stage}: {i}' + (f'/{n}' if n else '')
        if text != self.last:
            sys.stderr.write(text.ljust(40))
            sys.stderr.flush()
            self.last = text

    def done(self):
        if not self.quiet and self.last:
            sys.stderr.write('\n')


def _latest(con, args):
    sid = args.scan or queries.latest_complete(con)
    if sid is None:
        raise SystemExit('Нет завершённых сканирований. Сначала выполните: scan <папки>')
    return sid


def cmd_scan(args, db):
    from .scan import scan
    with dbmod.connect(db) as con:
        cfg = settings.load(con)
    p = Progress(args.quiet)
    sid = scan(db, args.roots, args.video, None, p, incremental=not args.full,
               threads=args.threads if args.threads is not None else cfg['threads'],
               prefilter=not args.no_prefilter, keep_scans=cfg['keep_scans'],
               min_size=args.min_size * 1024 if args.min_size is not None else cfg['min_size'])
    p.done()
    with dbmod.connect(db) as con:
        s = queries.summary(con, sid)
    _out(args, {'scan': sid, **dict(s)},
         f"Сканирование #{sid}: файлов {s['files']}, групп {s['groups']}, лишних копий {s['copies']} "
         f"({human(s['extra'])}), ошибок {s['errors']}")


def cmd_history(args, db):
    with dbmod.connect(db) as con:
        rows = [dict(r) for r in queries.history(con)]
    _out(args, rows, '\n'.join(f"#{r['id']}  {r['started']}  {r['status']}" for r in rows) or 'История пуста')


def cmd_groups(args, db):
    with dbmod.connect(db) as con:
        sid = _latest(con, args)
        rows = [dict(r) for r in queries.group_rows(con, sid, args.limit, 0)]
    _out(args, rows, '\n'.join(f"{r['id']:>7}  {r['copies']} шт.  {human(r['size']):>10}  {r['reference']}" for r in rows))


def cmd_export(args, db):
    with dbmod.connect(db) as con:
        queries.export_csv(con, _latest(con, args), args.file)
    print(f'CSV сохранён: {args.file}')


def _rules(args, cfg):
    from .plan import CRITERIA, Rules
    rules = Rules.from_dict(cfg['rules'])
    if args.keep_folder:
        rules.keep_folders = args.keep_folder
    if args.remove_folder:
        rules.remove_folders = args.remove_folder
    if args.prefer:
        unknown = [c for c in args.prefer.split(',') if c not in CRITERIA]
        if unknown:
            raise SystemExit(f'Неизвестные правила: {unknown}. Доступны: {", ".join(CRITERIA)}')
        rules.prefer = args.prefer.split(',')
    return rules


def cmd_plan(args, db):
    from .plan import build_plan, plan_items
    with dbmod.connect(db) as con:
        cfg = settings.load(con)
        sid = _latest(con, args)
        plan = build_plan(con, sid, _rules(args, cfg), args.only_under)
    total = sum(len(it.targets) for it in plan)
    size = sum(it.bytes for it in plan)
    if not args.apply:
        for it in plan[:args.show]:
            print(f"оставить {it.keeper['path']}")
            for t in it.targets:
                print(f"   убрать {t['path']}")
        print(f'План: групп {len(plan)}, копий {total}, {human(size)}. Это пробный запуск: добавьте --apply.')
        return
    action = args.action or cfg['action']
    p = Progress(args.quiet)
    r = actions.apply_plan(db, sid, plan_items(plan), action=action, quarantine_dir=args.quarantine_dir or cfg['quarantine_dir'],
                           companions=cfg['companions'], progress=p)
    p.done()
    _out(args, r, f"{actions.ACTIONS[action]}: {r['moved']} ({human(r['bytes'])}), ошибок {r['failed']}, "
                  f"сопутствующих файлов {r['companions']}. Пакет для отката: {r['batch']}")


def cmd_import(args, db):
    from .importcheck import copy_missing, import_check
    p = Progress(args.quiet)
    r = import_check(db, args.source, args.archive, include_video=not args.no_video, progress=p)
    p.done()
    print(f'Уже в архиве: {len(r.found)}. Нет в архиве: {len(r.missing)}. Ошибок: {len(r.errors)}.')
    for m in r.missing[:args.show]:
        print(f"   нет в архиве: {m['path']}")
    if args.copy_missing and r.missing:
        done, failed = copy_missing([m['path'] for m in r.missing], os.path.abspath(args.source), args.copy_missing,
                                    layout=args.layout, progress=p)
        p.done()
        print(f'Скопировано и проверено: {len(done)}. Не удалось: {len(failed)}.')
        for src, msg in failed:
            print(f'   {src}: {msg}')


def cmd_similar(args, db):
    from .similar import find_similar
    with dbmod.connect(db) as con:
        cfg = settings.load(con)
        sid = _latest(con, args)
    p = Progress(args.quiet)
    clusters = find_similar(db, sid, threshold=args.threshold if args.threshold is not None else cfg['similar_threshold'],
                            progress=p, threads=cfg['threads'])
    p.done()
    for c in clusters[:args.show]:
        print(c.title)
        for m in c.members:
            print(f"   {m['path']}  {m['width']}×{m['height']}  {human(m['size'])}")
    print(f'Наборов: {len(clusters)}')


def cmd_undo(args, db):
    r = actions.undo_batch(db, args.batch)
    print(f"Возвращено: {r['restored']}, не удалось: {r['failed']}, из корзины вручную: {r['skipped']}")


def cmd_batches(args, db):
    with dbmod.connect(db) as con:
        rows = [dict(r) for r in queries.batches(con)]
    _out(args, rows, '\n'.join(f"{r['batch']}  {r['action']}  файлов {r['files']}, перемещено {r['moved']}, "
                               f"возвращено {r['restored']}" for r in rows) or 'Операций не было')


def cmd_maintenance(args, db):
    with dbmod.exclusive_operation(db), dbmod.connect(db) as con:
        removed = dbmod.prune_history(con, args.keep) if args.keep else 0
    dbmod.vacuum(db)
    print(f'Удалено старых сканирований: {removed}. Размер базы: {human(queries.database_size(db))}')


def _out(args, data, text):
    print(json.dumps(data, ensure_ascii=False, indent=1, default=str) if args.json else text)


def build_parser():
    ap = argparse.ArgumentParser(prog='photodup-cli', description=f'Photo Duplicate Finder {__version__}')
    ap.add_argument('--db', help='путь к базе (по умолчанию как у программы)')
    ap.add_argument('--json', action='store_true', help='вывод в JSON')
    ap.add_argument('--quiet', action='store_true', help='без индикатора прогресса')
    sub = ap.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('scan', help='найти точные дубликаты')
    s.add_argument('roots', nargs='+')
    s.add_argument('--video', action='store_true', help='включить MOV/MP4/M4V')
    s.add_argument('--full', action='store_true', help='без кеша: перечитать все файлы')
    s.add_argument('--threads', type=int, help='потоков чтения (0 = авто)')
    s.add_argument('--no-prefilter', action='store_true', help='без быстрого отсева по началу и концу файла')
    s.add_argument('--min-size', type=int, metavar='КБ',
                   help='не искать среди файлов меньше этого размера в КБ (по умолчанию как в настройках программы)')
    s.set_defaults(func=cmd_scan)

    sub.add_parser('history', help='история сканирований').set_defaults(func=cmd_history)

    g = sub.add_parser('groups', help='группы дубликатов')
    g.add_argument('--scan', type=int)
    g.add_argument('--limit', type=int, default=50)
    g.set_defaults(func=cmd_groups)

    e = sub.add_parser('export', help='CSV со всеми группами')
    e.add_argument('file')
    e.add_argument('--scan', type=int)
    e.set_defaults(func=cmd_export)

    p = sub.add_parser('plan', help='пакетная очистка по правилам (по умолчанию пробный запуск)')
    p.add_argument('--keep-folder', action='append', help='оставлять файлы в этой папке (можно несколько)')
    p.add_argument('--remove-folder', action='append', help='убирать копии из этой папки')
    p.add_argument('--only-under', action='append', help='трогать только копии внутри этих папок')
    p.add_argument('--prefer', help='порядок правил через запятую: not_copy_name,oldest,newest,shallowest,shortest_path,longest_path')
    p.add_argument('--action', choices=list(actions.ACTIONS))
    p.add_argument('--quarantine-dir')
    p.add_argument('--apply', action='store_true', help='выполнить план')
    p.add_argument('--show', type=int, default=20, help='сколько групп показать в пробном запуске')
    p.add_argument('--scan', type=int)
    p.set_defaults(func=cmd_plan)

    i = sub.add_parser('import-check', help='что с карты памяти ещё не лежит в архиве')
    i.add_argument('source')
    i.add_argument('--archive', action='append', required=True)
    i.add_argument('--no-video', action='store_true')
    i.add_argument('--copy-missing', metavar='DEST', help='скопировать недостающие в эту папку')
    i.add_argument('--layout', choices=['keep', 'date'], default='keep', help='структура: как на карте или ГГГГ/ММ')
    i.add_argument('--show', type=int, default=50)
    i.set_defaults(func=cmd_import)

    m = sub.add_parser('similar', help='похожие снимки и одинаковые пиксели с разными метаданными')
    m.add_argument('--threshold', type=int)
    m.add_argument('--show', type=int, default=30)
    m.add_argument('--scan', type=int)
    m.set_defaults(func=cmd_similar)

    sub.add_parser('batches', help='пакеты операций').set_defaults(func=cmd_batches)
    u = sub.add_parser('undo', help='вернуть файлы пакета из карантина или из жёстких ссылок')
    u.add_argument('batch')
    u.set_defaults(func=cmd_undo)

    t = sub.add_parser('maintenance', help='удалить старые сканирования и сжать базу')
    t.add_argument('--keep', type=int, default=0, help='сколько последних сканирований оставить')
    t.set_defaults(func=cmd_maintenance)
    return ap


def main(argv=None):
    args = build_parser().parse_args(argv)
    db = args.db or default_db()
    try:
        args.func(args, db)
    except (ValueError, RuntimeError) as e:
        print(f'Ошибка: {e}', file=sys.stderr)
        return 2
    except (Cancelled, KeyboardInterrupt):
        print('\nОстановлено', file=sys.stderr)
        return 130
    return 0


if __name__ == '__main__':
    sys.exit(main())
