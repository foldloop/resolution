@echo off
chcp 65001 >nul
title Resolution - Uninstall
cd /d "%~dp0"

set "PY="
where py >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY goto nopython

echo.
echo  Resolution - Uninstall (Windows)
echo  ---------------------------------------------
echo   Removes ONLY the runtime data folder. Your code folder is NOT deleted.
echo   Agent config files (e.g. ~/.codex/hooks.json) are kept by default.
echo.
%PY% "packaging\resolution_env.py" uninstall %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto failed
echo.
pause
exit /b 0

:nopython
echo.
echo  [ERROR] Python 3.10+ was not found.
echo.
echo    1. Download from https://www.python.org/downloads/
echo    2. During install, CHECK the box "Add python.exe to PATH"
echo    3. Close this window, then double-click this file again
echo.
pause
exit /b 2

:failed
echo.
echo  [ERROR] Uninstall failed (exit code %RC%). Keep the messages above.
echo.
pause
exit /b %RC%
