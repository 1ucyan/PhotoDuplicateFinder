"""User settings stored in the database (table `settings`, JSON values)."""
import copy
import json

DEFAULTS = {
    'roots': [],
    'include_video': False,
    'incremental': True,
    'prefilter': True,
    'threads': 0,              # 0 = choose automatically (1 for HDD, 4 for SSD)
    'keep_scans': 10,          # history depth; 0 = keep everything
    'action': 'trash',         # trash | quarantine | hardlink
    'quarantine_dir': '',      # empty = <drive>\PhotoDuplicateFinder.quarantine
    'companions': True,        # move AAE/XMP/Live Photo MOV together with the photo
    'no_confirm': False,       # remove photos and folders without the confirmation question
    'min_size': 100 * 1024,    # bytes; smaller files are not searched (icons, previews)
    'min_size_unit': 'KB',     # how the settings page shows it: KB | MB
    'font_scale': 100,         # percent of the normal text size
    'ui': {},                  # window geometry, splitter and column layouts
    'similar_threshold': 6,    # Hamming distance of 64-bit dHash
    'theme': 'system',         # system | light | dark
    'date_roots': [],          # «Смена даты»: folders; empty = the folders of «Поиск»
    'date_video': True,        # «Смена даты»: videos too
    'date_names': True,        # «Смена даты»: date from the file name when the file has none
    'rules': {
        'keep_folders': [],
        'remove_folders': [],
        'prefer': ['not_copy_name', 'oldest', 'shallowest', 'shortest_path'],
    },
}


def load(con):
    values = copy.deepcopy(DEFAULTS)
    for key, raw in con.execute('SELECT key, value FROM settings'):
        if key in values:
            try:
                values[key] = json.loads(raw)
            except ValueError:
                pass
    return values


def save(con, **changes):
    for key, value in changes.items():
        if key not in DEFAULTS:
            raise KeyError(key)
        con.execute('INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)', (key, json.dumps(value, ensure_ascii=False)))


def reset(con):
    """Forget every user setting: the next load() returns DEFAULTS. Scans, caches and the journal stay."""
    con.execute('DELETE FROM settings')
