"""Photo Duplicate Finder: exact (byte-identical) duplicate search for photo archives.

Layout:
    db       SQLite schema, migrations, connections, cross-process lock
    fsutil   filesystem primitives: stable reads, hashing, byte comparison, walking, recycle bin
    scan     the scanning pipeline (index -> size filter -> hash -> byte verification)
    actions  operations that change state: choosing the keeper, moving copies to the recycle bin
    queries  read-only queries and CSV export used by the interface
    preview  thumbnails for the interface
    gui      Tkinter interface
"""
__version__ = '3.0'
