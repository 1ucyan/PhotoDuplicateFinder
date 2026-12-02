@echo off
setlocal EnableExtensions
cd /d "%~dp0"
rem Run from source without building an exe.   install.bat [python version, default 3.15]
set "PYVER=%~1"
if "%PYVER%"=="" set "PYVER=3.15"
set "BASEPY="
py -%PYVER% -c "import sys" <nul >nul 2>nul
if not errorlevel 1 set "BASEPY=py -%PYVER%"
if not defined BASEPY (
  python -c "import sys; sys.exit(sys.version_info[:2] != (%PYVER:.=,%))" <nul >nul 2>nul
  if not errorlevel 1 set "BASEPY=python"
)
if not defined BASEPY (
  echo Python %PYVER% not found. Install it from https://www.python.org/downloads/
  goto fail
)
if exist .venv rmdir /s /q .venv
%BASEPY% -m venv .venv
if errorlevel 1 goto fail
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install --only-binary=:all: -r requirements.txt
if errorlevel 1 goto fail
echo Installation complete. Run start.bat.
pause
exit /b 0
:fail
echo Installation failed. Check the messages above and internet access.
pause
exit /b 1
