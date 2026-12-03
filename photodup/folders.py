"""Folder-level view: which folder is (almost) entirely a copy of another."""
import os
from collections import Counter, defaultdict
from dataclasses import dataclass, field


@dataclass
class Overlap:
    folder: str        # A
    other: str         # B
    shared: int        # files in A that have an identical copy in B
    total: int         # photo files in A seen by the scan
    bytes: int         # size of those shared files in A
    examples: list = field(default_factory=list)   # a few of the copies, full paths of files in B

    @property
    def percent(self):
        return 100.0 * self.shared / self.total if self.total else 0.0


EXAMPLES = 5      # copies named in the tooltip of the second column


def folder_overlaps(con, sid, min_shared=2):
    """Pairs (A, B) sorted by how much of A is duplicated in B, then by size; each pair of folders once."""
    totals = Counter(os.path.dirname(p) for (p,) in con.execute(
        "SELECT path FROM files WHERE scan_id=? AND status NOT IN ('removed','linked')", (sid,)))
    groups = defaultdict(list)
    for gid, path, size in con.execute('''SELECT m.group_id, f.path, f.size FROM group_members m
            JOIN duplicate_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id
            WHERE g.scan_id=? AND f.status='duplicate' ''', (sid,)):
        groups[gid].append((os.path.dirname(path), size, path))
    shared, size_of, examples = Counter(), Counter(), defaultdict(list)
    for members in groups.values():
        if len(members) < 2:
            continue
        per_folder = Counter(f for f, _, _ in members)
        first = {}
        for f, _, path in members:
            first.setdefault(f, path)
        size = members[0][1]
        for a, count in per_folder.items():
            for b in per_folder:
                if a != b:
                    shared[(a, b)] += count
                    size_of[(a, b)] += count * size
                    if len(examples[(a, b)]) < EXAMPLES:
                        examples[(a, b)].append(first[b])
    result = [Overlap(a, b, n, totals[a], size_of[(a, b)], sorted(examples[(a, b)]))
              for (a, b), n in shared.items() if n >= min_shared]
    result.sort(key=lambda o: (-o.percent, -o.bytes, o.folder))
    # Each pair of folders once: (A, B) and (B, A) show the same copies. The direction kept is the
    # one where more of the first folder is duplicated; both buttons of the Folders page work on it.
    seen, unique = set(), []
    for o in result:
        pair = frozenset((o.folder, o.other))
        if pair not in seen:
            seen.add(pair)
            unique.append(o)
    return unique


def folder_removal(con, sid, pairs):
    """Plan for "remove folder A, its copies stay in B" for several (A, B) pairs at once.

    Only files of A that have a byte-identical copy in B are removed; files that exist only in A
    stay. A file is removed only if its copy in B is not itself being removed by another pair,
    so choosing both (A, B) and (B, A) can never remove every copy. Folders are compared exactly,
    without subfolders: each subfolder is a row of its own.

    Returns (items, left): items as actions.apply_plan takes them, (group_id, keeper_id, [ids]);
    left maps each folder A to the number of its files that will stay there.
    """
    remove_dirs = {a for a, _ in pairs}
    keep_for = defaultdict(set)                 # A -> folders whose copies allow removing from A
    for a, b in pairs:
        keep_for[a].add(b)
    groups = defaultdict(list)
    for gid, fid, path, is_ref in con.execute('''SELECT m.group_id, f.id, f.path, m.is_reference
            FROM group_members m JOIN duplicate_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id
            WHERE g.scan_id=? AND f.status='duplicate' ORDER BY f.path''', (sid,)):
        groups[gid].append((fid, path, os.path.dirname(path), is_ref))
    items = []
    removed = Counter()
    for gid, members in groups.items():
        survivors = [m for m in members if m[2] not in remove_dirs]
        surviving_dirs = {m[2] for m in survivors}
        targets = [m for m in members if m[2] in remove_dirs and keep_for[m[2]] & surviving_dirs]
        if not targets:
            continue
        allowed = set().union(*(keep_for[t[2]] for t in targets))
        keepers = [m for m in survivors if m[2] in allowed]
        keeper = next((m for m in keepers if m[3]), keepers[0])   # the current keeper when it fits
        items.append((gid, keeper[0], [t[0] for t in targets]))
        removed.update(t[2] for t in targets)
    left = {}
    for a in remove_dirs:
        here = sum(1 for (p,) in con.execute("""SELECT path FROM files WHERE scan_id=?
                   AND status NOT IN ('removed','linked') AND path LIKE ? ESCAPE '\\'""", (sid, _like_prefix(a)))
                   if os.path.dirname(p) == a)
        left[a] = here - removed[a]
    return items, left


def _like_prefix(folder):
    esc = os.path.join(folder, '').replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return esc + '%'


def remove_empty_folders(folders):
    """Delete folders left completely empty (os.rmdir refuses anything else). Returns those removed."""
    gone = []
    for folder in sorted(set(folders), key=len, reverse=True):
        try:
            if os.path.isdir(folder) and not os.listdir(folder):
                os.rmdir(folder)
                gone.append(folder)
        except OSError:
            pass
    return gone
