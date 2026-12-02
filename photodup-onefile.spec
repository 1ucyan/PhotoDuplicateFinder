# PyInstaller build: each program as a single self-contained exe.
#   dist/PhotoDuplicateFinder.exe  - the window
#   dist/photodup-cli.exe          - the command-line tool (small: no Qt inside)
# On every start the exe unpacks its libraries into a temporary folder (%TEMP%\_MEI...) and removes
# them on exit, so it starts a few seconds slower than the folder build (photodup.spec).

EXCLUDES = ['tkinter', 'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuickWidgets', 'PySide6.QtNetwork',
            'PySide6.QtPdf', 'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtDesigner', 'PySide6.QtUiTools',
            'PySide6.QtHelp', 'PySide6.QtMultimedia']
HIDDEN = ['pillow_heif', 'send2trash.win.modern', 'win32com.shell.shell']
ICON = 'build/icon.ico'

gui = Analysis(['app.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES)
cli = Analysis(['cli.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES + ['PySide6'])

EXE(PYZ(gui.pure), gui.scripts, gui.binaries, gui.datas, [], name='PhotoDuplicateFinder',
    console=False, icon=ICON, upx=False, strip=False)
EXE(PYZ(cli.pure), cli.scripts, cli.binaries, cli.datas, [], name='photodup-cli',
    console=True, icon=ICON, upx=False, strip=False)
