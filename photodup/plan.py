"""Rule-based choice of the keeper in every group, and a reviewable batch plan."""
import os
import re
from dataclasses import dataclass, field

CRITERIA = {
    'not_copy_name': 'Имя без признаков копии: «копия», «copy», «(1)»',
    'oldest': 'Более ранняя дата изменения',
    'newest': 'Более поздняя дата изменения',
    'shallowest': 'Меньше вложенных папок',
    'shortest_path': 'Более короткий путь',
    'longest_path': 'Более длинный путь',
}

_COPY_NAME = re.compile(r'(\bcopy\b|\bkopie\b|копия|\(\d+\)\s*$|~\d+$|\s-\s?\d+$)', re.IGNORECASE)


def looks_like_copy(path):
    return bool(_COPY_NAME.search(os.path.splitext(os.path.basename(path))[0]))


def _norm(p):
    # realpath, not abspath: the user may give a folder as a Windows short name (C:\PROGRA~1),
    # through a symlink or junction, while scanned paths are always in their final long form.
    return os.path.normcase(os.path.realpath(p)).rstrip('\\/') + os.sep


def _folder_rank(path, folders):
    """Index of the first listed folder that contains path, or len(folders) when none does."""
    p = os.path.normcase(os.path.abspath(path))
    for i, f in enumerate(folders):
        if p.startswith(f):
            return i
    return len(folders)


@dataclass
class Rules:
    keep_folders: list = field(default_factory=list)
    remove_folders: list = field(default_factory=list)
    prefer: list = field(default_factory=lambda: ['not_copy_name', 'oldest', 'shallowest', 'shortest_path'])

    @classmethod
    def from_dict(cls, d):
        return cls(list(d.get('keep_folders', [])), list(d.get('remove_folders', [])),
                   [c for c in d.get('prefer', []) if c in CRITERIA])

    def to_dict(self):
        return {'keep_folders': self.keep_folders, 'remove_folders': self.remove_folders, 'prefer': self.prefer}

    def sort_key(self):
        keep = [_norm(f) for f in self.keep_folders]
        remove = [_norm(f) for f in self.remove_folders]

        def key(row):
            path = row['path']
            parts = [_folder_rank(path, keep), _folder_rank(path, remove) < len(remove)]
            for c in self.prefer:
                if c == 'not_copy_name':
                    parts.append(looks_like_copy(path))
                elif c == 'oldest':
                    parts.append(row['mtime_ns'])
                elif c == 'newest':
                    parts.append(-row['mtime_ns'])
                elif c == 'shallowest':
                    parts.append(path.count(os.sep))
                elif c == 'shortest_path':
                    parts.append(len(path))
                elif c == 'longest_path':
                    parts.append(-len(path))
            parts.append(path)  # always decisive
            return tuple(parts)
        return key

    def explain(self, keeper):
        p = keeper['path']
        keep = [_norm(f) for f in self.keep_folders]
        rank = _folder_rank(p, keep)
        if rank < len(keep):
            return f'в папке «{self.keep_folders[rank]}»'
        return 'по порядку правил'


@dataclass
class PlanItem:
    group_id: int
    keeper: dict
    targets: list
    reason: str

    @property
    def bytes(self):
        return sum(t['size'] for t in self.targets)


def build_plan(con, sid, rules, only_under=None):
    """One PlanItem per active group. only_under limits targets to copies inside these folders."""
    rows = con.execute('''SELECT f.*, m.group_id, m.is_reference FROM group_members m
        JOIN duplicate_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id
        WHERE g.scan_id=? AND f.status='duplicate' ORDER BY m.group_id, f.path''', (sid,)).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault(r['group_id'], []).append(dict(r))
    key = rules.sort_key()
    limit = [_norm(f) for f in only_under] if only_under else None
    plan = []
    for gid, members in groups.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=key)
        keeper, targets = ordered[0], ordered[1:]
        if limit:
            targets = [t for t in targets if _folder_rank(t['path'], limit) < len(limit)]
        if targets:
            plan.append(PlanItem(gid, keeper, targets, rules.explain(keeper)))
    plan.sort(key=lambda it: -it.bytes)
    return plan


def plan_items(plan):
    """The (group, keeper, copies) triples that actions.apply_plan expects."""
    return [(it.group_id, it.keeper['id'], [t['id'] for t in it.targets]) for it in plan]
