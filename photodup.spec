# PyInstaller build: one folder, two programs sharing the same libraries.
#   PhotoDuplicateFinder.exe  - the window
#   photodup-cli.exe          - the command-line tool
# Run through build.bat, which also runs the tests and checks the result.

EXCLUDES = ['tkinter', 'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuickWidgets', 'PySide6.QtNetwork',
            'PySide6.QtPdf', 'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtDesigner', 'PySide6.QtUiTools',
            'PySide6.QtHelp', 'PySide6.QtMultimedia']
HIDDEN = ['pillow_heif', 'send2trash.win.modern', 'win32com.shell.shell']
ICON = 'build/icon.ico'
# Python modules the program never imports at run time.
EXCLUDES += ['unittest', 'doctest', 'pydoc', 'pdb', 'lib2to3', 'xmlrpc', 'test',
             # no network: OpenSSL (libssl/libcrypto, ~7 MB); hashlib falls back to built-in hashes
             'ssl', '_ssl', '_hashlib',
             # Pythonwin GUI parts of pywin32 (mfc140u.dll, ~5 MB); only the shell API is used
             'win32ui', 'win32uiole', 'dde', 'pywin',
             # Pillow's AVIF codec (~7.5 MB): AVIF files are still compared as duplicates,
             # they just get no thumbnail (photodup.imaging.decodable_ext)
             'PIL._avif']

import os, sys
sys.path.insert(0, os.path.join(SPECPATH, 'tools'))
from pyi_trim import trim  # drops unused Qt pieces, see tools/pyi_trim.py
from x265_stub import stub_x265  # HEIC encoder -> 1 KB stub, see tools/x265_stub.py
from version_info import version_info  # description, version, author: tools/version_info.py

gui = Analysis(['app.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES)
cli = Analysis(['cli.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES + ['PySide6'])
gui.binaries, gui.datas = trim(gui.binaries), trim(gui.datas)
STUB_DIR = os.path.join(SPECPATH, 'build', 'x265stub')
gui.binaries = stub_x265(gui.binaries, STUB_DIR)
cli.binaries = stub_x265(cli.binaries, STUB_DIR)

gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True, name='PhotoDuplicateFinder',
              version=version_info('PhotoDuplicateFinder'), console=False, icon=ICON, upx=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True, name='photodup-cli',
              version=version_info('photodup-cli'), console=True, icon=ICON, upx=False)

COLLECT(gui_exe, gui.binaries, gui.datas, cli_exe, cli.binaries, cli.datas,
        strip=False, upx=False, name='PhotoDuplicateFinder')
