@echo off
setlocal EnableExtensions
cd /d "%~dp0"
rem Builds dist\PhotoDuplicateFinder\PhotoDuplicateFinder.exe and a zip of the program folder.
rem
rem   build.bat          build with Python 3.15
rem   build.bat 3.14     build with another installed Python version
rem
rem Needs 64-bit Python from python.org and internet access for the libraries.

set "PYVER=%~1"
if "%PYVER%"=="" set "PYVER=3.15"
set "VENV=.venv-%PYVER%"

echo === Looking for Python %PYVER% ===
set "BASEPY="
py -%PYVER% -c "import sys" <nul >nul 2>nul
if not errorlevel 1 set "BASEPY=py -%PYVER%"
if not defined BASEPY (
  python -c "import sys; sys.exit(sys.version_info[:2] != (%PYVER:.=,%))" <nul >nul 2>nul
  if not errorlevel 1 set "BASEPY=python"
)
if not defined BASEPY (
  echo Python %PYVER% not found: neither "py -%PYVER%" nor "python" on PATH.
  echo Install it from https://www.python.org/downloads/ or pass another version: build.bat 3.14
  goto fail
)
%BASEPY% -c "import struct, sys; sys.exit(struct.calcsize('P') != 8)" <nul
if errorlevel 1 (
  echo This is a 32-bit Python. The interface library needs 64-bit Python ^(Windows installer 64-bit^).
  goto fail
)
%BASEPY% --version

rem A virtual environment per Python version, recreated if it was made by another version.
if exist "%VENV%\Scripts\python.exe" (
  "%VENV%\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info[:2] != (%PYVER:.=,%))" <nul >nul 2>nul
  if errorlevel 1 rmdir /s /q "%VENV%"
)
if not exist "%VENV%\Scripts\python.exe" (
  echo === Creating virtual environment %VENV% ===
  %BASEPY% -m venv "%VENV%"
  if errorlevel 1 goto fail
)
set "PY=%VENV%\Scripts\python.exe"

echo === Installing libraries ===
"%PY%" -m pip install --upgrade pip
if errorlevel 1 goto fail
rem Ready-made builds only: compiling from source would need Rust/C++ compilers and fail obscurely.
"%PY%" -m pip install --only-binary=:all: -r requirements.txt -r requirements-build.txt
if errorlevel 1 (
  echo.
  echo Some library has no ready-made build for Python %PYVER% yet.
  echo Install Python 3.14 alongside ^(versions do not interfere^) and run: build.bat 3.14
  goto fail
)

echo === HEIC sample for the self-tests ===
"%PY%" tools\make_heic_sample.py heic-sample\sample.heic
if errorlevel 1 goto fail
set "PHOTODUP_SMOKE_HEIC=%CD%\heic-sample\sample.heic"

echo === Unit tests ===
"%PY%" -m unittest -q
if errorlevel 1 goto fail

echo === Interface self-test (no window) ===
set "QT_QPA_PLATFORM=offscreen"
"%PY%" app.py --smoke
if errorlevel 1 goto fail
set "QT_QPA_PLATFORM="

echo === Building the program ===
if not exist build mkdir build
"%PY%" tools\make_icon.py build\icon.ico
if errorlevel 1 goto fail
"%PY%" -m PyInstaller --noconfirm --clean photodup.spec
if errorlevel 1 goto fail

echo === Checking the built program (a window opens for a few seconds) ===
start "" /wait dist\PhotoDuplicateFinder\PhotoDuplicateFinder.exe --smoke
if errorlevel 1 goto smokefail
dist\PhotoDuplicateFinder\photodup-cli.exe --help >nul
if errorlevel 1 goto fail
"%PY%" tools\version_info.py dist\PhotoDuplicateFinder\PhotoDuplicateFinder.exe dist\PhotoDuplicateFinder\photodup-cli.exe
if errorlevel 1 goto fail

echo === Building the single-file exe ===
"%PY%" -m PyInstaller --noconfirm --clean --distpath dist-onefile photodup-onefile.spec
if errorlevel 1 goto fail
start "" /wait dist-onefile\PhotoDuplicateFinder.exe --smoke
if errorlevel 1 goto smokefail

echo === Packing ===
powershell -NoProfile -Command "Compress-Archive -Force -Path dist\PhotoDuplicateFinder -DestinationPath dist\PhotoDuplicateFinder-3.0-win64.zip"
if errorlevel 1 goto fail

echo.
echo Done, built with Python %PYVER%.
echo   Program: dist\PhotoDuplicateFinder\PhotoDuplicateFinder.exe
echo   Archive: dist\PhotoDuplicateFinder-3.0-win64.zip
echo   Single file: dist-onefile\PhotoDuplicateFinder.exe
pause
exit /b 0

:smokefail
echo The built program failed its self-test.
echo Details: "%LOCALAPPDATA%\PhotoDuplicateFinder\app.log"

:fail
echo.
echo Build failed. See the messages above.
pause
exit /b 1
