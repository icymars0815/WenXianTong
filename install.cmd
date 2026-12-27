@echo off
rem WenXianTong one-step install (Windows 10/11). Safe to run again: it only adds what is missing.
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto check
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto missing
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)"
if errorlevel 1 goto missing
echo [install] Creating .venv ...
%PY% -m venv .venv
if errorlevel 1 exit /b 1

:check
".venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)"
if errorlevel 1 (
  echo [install] The existing .venv requires attention. Keep a backup and create a Python 3.12+ environment.
  exit /b 1
)
echo [install] Installing exact core versions from requirements-lock.txt ...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements-lock.txt
if errorlevel 1 (
  echo [install] Locked installation failed. Check the preceding error before retrying.
  exit /b 1
)
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 exit /b 1

echo [install] Checking ...
echo [install] Optional: kytdl addons list, kytdl addons install codex
echo [install] OCR and ASReview are optional. Install only for research tasks.
".venv\Scripts\python.exe" -m ablesci doctor
exit /b %ERRORLEVEL%

:missing
echo [install] Python 3.12+ is required. Install from https://www.python.org/downloads/ then rerun install.cmd.
exit /b 1
