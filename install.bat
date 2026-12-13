@echo off
chcp 65001 >nul
title Resolution - Install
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
echo  Resolution - Install (Windows)
echo  ---------------------------------------------
echo   This will:
echo     - detect Python (no pip needed, no admin rights)
echo     - create a private runtime under your user folder
echo     - initialize the local database (idempotent)
echo     - list the AI Agents found on this machine
echo.
%PY% "packaging\resolution_env.py" setup %*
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
echo  [ERROR] Setup failed (exit code %RC%). Please keep the messages above.
echo.
pause
exit /b %RC%
