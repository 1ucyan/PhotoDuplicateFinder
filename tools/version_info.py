"""Version information of the exe files (Properties > Details in Windows Explorer).

The specs pass version_info(...) to PyInstaller's EXE. The version comes from photodup.__version__.
Run on Windows as `python tools/version_info.py <exe>...` to print what a built exe carries and
check it against these values (used by the build workflow).
"""
import os
import sys

AUTHOR = 'Пантелеев Василий Николаевич'
PRODUCT = 'Photo Duplicate Finder'
DESCRIPTIONS = {
    'PhotoDuplicateFinder': 'Photo Duplicate Finder — поиск и удаление дубликатов фото и видео',
    'photodup-cli': 'Photo Duplicate Finder — командная строка',
}
LANG = '041904B0'          # Russian, Unicode
YEAR = '2026'


def version():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, '..', 'photodup', '__init__.py'), encoding='utf-8') as f:
        for line in f:
            if line.startswith('__version__'):
                return line.split('=', 1)[1].strip().strip('\'"')
    raise RuntimeError('__version__ not found in photodup/__init__.py')


def numbers(text):
    parts = [int(p) for p in text.split('.')][:4]
    return tuple(parts + [0] * (4 - len(parts)))


def strings(name):
    """The texts written into the exe called name (without .exe)."""
    v = '.'.join(map(str, numbers(version())))
    return {
        'CompanyName': AUTHOR,
        'FileDescription': DESCRIPTIONS[name],
        'FileVersion': v,
        'InternalName': name,
        'LegalCopyright': f'© {YEAR} {AUTHOR}',
        'OriginalFilename': f'{name}.exe',
        'ProductName': PRODUCT,
        'ProductVersion': v,
        'Comments': f'Автор: {AUTHOR}',
    }


def version_info(name):
    from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                     VarFileInfo, VarStruct, VSVersionInfo)
    n = numbers(version())
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=n, prodvers=n, mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1,
                          subtype=0x0, date=(0, 0)),
        kids=[StringFileInfo([StringTable(LANG, [StringStruct(k, v) for k, v in strings(name).items()])]),
              VarFileInfo([VarStruct('Translation', [0x0419, 1200])])])


def check(path):
    """Read the version texts back from a built exe (Windows only); return the differences."""
    import win32api
    name = os.path.splitext(os.path.basename(path))[0]
    wrong = []
    for key, want in strings(name).items():
        got = win32api.GetFileVersionInfo(path, f'\\StringFileInfo\\{LANG}\\{key}')
        print(f'  {key}: {got}')
        if got != want:
            wrong.append(f'{key}: {got!r}, expected {want!r}')
    return wrong


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    failed = []
    for exe in sys.argv[1:]:
        print(exe)
        failed += [f'{exe}: {w}' for w in check(exe)]
    for line in failed:
        print('WRONG', line)
    sys.exit(1 if failed else 0)
