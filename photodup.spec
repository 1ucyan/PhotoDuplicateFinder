# PyInstaller build: one folder, two programs sharing the same libraries.
#   PhotoDuplicateFinder.exe  - the window
#   photodup-cli.exe          - the command-line tool
# Run through build.bat, which also runs the tests and checks the result.

EXCLUDES = ['tkinter', 'PySide6.QtQml', 'PySide6.QtQuick', 'PySide6.QtQuickWidgets', 'PySide6.QtNetwork',
            'PySide6.QtPdf', 'PySide6.QtSql', 'PySide6.QtTest', 'PySide6.QtDesigner', 'PySide6.QtUiTools',
            'PySide6.QtHelp', 'PySide6.QtMultimedia']
HIDDEN = ['pillow_heif', 'send2trash.win.modern', 'win32com.shell.shell']
ICON = 'build/icon.ico'

gui = Analysis(['app.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES)
cli = Analysis(['cli.py'], pathex=['.'], hiddenimports=HIDDEN, excludes=EXCLUDES + ['PySide6'])

gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True, name='PhotoDuplicateFinder',
              console=False, icon=ICON, upx=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True, name='photodup-cli',
              console=True, icon=ICON, upx=False)

COLLECT(gui_exe, gui.binaries, gui.datas, cli_exe, cli.binaries, cli.datas,
        strip=False, upx=False, name='PhotoDuplicateFinder')
