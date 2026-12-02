"""Folder-level view: which folder is (almost) entirely a copy of another."""
import os
from collections import Counter, defaultdict
from dataclasses import dataclass


@dataclass
class Overlap:
    folder: str        # A
    other: str         # B
    shared: int        # files in A that have an identical copy in B
    total: int         # photo files in A seen by the scan
    bytes: int         # size of those shared files in A

    @property
    def percent(self):
        return 100.0 * self.shared / self.total if self.total else 0.0


def folder_overlaps(con, sid, min_shared=2):
    """Pairs (A, B) sorted by how much of A is duplicated in B, then by size."""
    totals = Counter(os.path.dirname(p) for (p,) in con.execute(
        "SELECT path FROM files WHERE scan_id=? AND status NOT IN ('removed','linked')", (sid,)))
    groups = defaultdict(list)
    for gid, path, size in con.execute('''SELECT m.group_id, f.path, f.size FROM group_members m
            JOIN duplicate_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id
            WHERE g.scan_id=? AND f.status='duplicate' ''', (sid,)):
        groups[gid].append((os.path.dirname(path), size))
    shared, size_of = Counter(), Counter()
    for members in groups.values():
        if len(members) < 2:
            continue
        per_folder = Counter(f for f, _ in members)
        size = members[0][1]
        for a, count in per_folder.items():
            for b in per_folder:
                if a != b:
                    shared[(a, b)] += count
                    size_of[(a, b)] += count * size
    result = [Overlap(a, b, n, totals[a], size_of[(a, b)]) for (a, b), n in shared.items() if n >= min_shared]
    result.sort(key=lambda o: (-o.percent, -o.bytes, o.folder))
    return result
