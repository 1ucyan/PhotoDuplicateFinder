"""Drop the parts of Qt that PyInstaller collects but this program never loads.

The interface uses only QtCore, QtGui and QtWidgets. Thumbnails are decoded by Pillow and handed to
Qt as raw pixels, translations are not loaded, nothing is drawn with OpenGL or Direct3D, and folder
dialogs are the native Windows ones. Everything else is dead weight:

  opengl32sw.dll (software OpenGL, ~20 MB), d3dcompiler_47.dll, Qt translations for every language,
  image format / SVG / PDF plugins, the virtual keyboard, network and TLS plugins, and any Qt6*.dll
  other than Core, Gui and Widgets that those plugins pulled in.

The built exe runs its self-test (--smoke) in build.bat and on GitHub, so a missing piece shows up
as a failed build, not as a broken program.
"""
import re

QT_LIBS = {'qt6core', 'qt6gui', 'qt6widgets'}
QT_PLUGINS = {'platforms/qwindows', 'platforms/qoffscreen', 'platforms/qminimal', 'styles/'}
ALWAYS_DROP = {'opengl32sw.dll', 'd3dcompiler_47.dll'}

_QT_DLL = re.compile(r'(^|/)(qt6[a-z0-9]+)\.dll$')


def keep(dest):
    p = dest.replace('\\', '/').lower()
    name = p.rsplit('/', 1)[-1]
    if not p.startswith('pyside6/'):
        return True
    if name in ALWAYS_DROP or p.startswith('pyside6/translations/'):
        return False
    m = _QT_DLL.search(p)
    if m and p.count('/') == 1:            # PySide6/Qt6Something.dll
        return m.group(2) in QT_LIBS
    if p.startswith('pyside6/plugins/'):
        rest = p[len('pyside6/plugins/'):]
        return any(rest.startswith(k) for k in QT_PLUGINS)
    return True


def trim(toc):
    return [entry for entry in toc if keep(entry[0])]
