@echo off
setlocal EnableExtensions
title Project dBmLab

rem --- 0. Request Administrator privileges (UAC) if not elevated ---
net session >nul 2>&1
if not errorlevel 1 goto :elevated

echo [Project dBmLab] Requesting Administrator privileges...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -WorkingDirectory '%~dp0' -Verb RunAs"
exit /b 0

:elevated
cd /d "%~dp0"

set "APP_DIR=%~dp0app"
if not exist "%APP_DIR%\app.py" set "APP_DIR=%~dp0"

rem --- 1. Find Python executable ---
set "SYS_PY="
where python >nul 2>&1
if not errorlevel 1 set "SYS_PY=python"
if defined SYS_PY goto :setup_venv

where py >nul 2>&1
if not errorlevel 1 set "SYS_PY=py -3"
if defined SYS_PY goto :setup_venv

echo [ERROR] Python 3 was not found in PATH.
echo Please install Python 3 from https://www.python.org/downloads/
echo and check "Add Python to PATH" during installation.
goto :fail

rem --- 2. Create .venv only once if missing ---
:setup_venv
set "PY_EXE="
if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if defined PY_EXE goto :check_deps

echo [Project dBmLab] Creating virtual environment...
%SYS_PY% -m venv "%~dp0.venv"
if exist "%~dp0.venv\Scripts\python.exe" set "PY_EXE=%~dp0.venv\Scripts\python.exe"
if defined PY_EXE goto :check_deps

echo [WARN] Could not create .venv. Falling back to system Python.
set "PY_EXE=%SYS_PY%"
goto :launch

rem --- 3. Install requirements.txt only once (using .venv\.installed marker) ---
:check_deps
if exist "%~dp0.venv\.installed" goto :launch
if not exist "%~dp0requirements.txt" goto :launch

echo [Project dBmLab] Installing dependencies from requirements.txt...
"%PY_EXE%" -m pip install --upgrade pip >nul 2>&1
"%PY_EXE%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 goto :deps_failed
echo installed > "%~dp0.venv\.installed"
goto :launch

:deps_failed
echo [ERROR] Failed to install dependencies from requirements.txt.
goto :fail

rem --- 4. Launch dashboard ---
:launch
cd /d "%APP_DIR%"
if exist "desktop_app.py" goto :run_desktop
if exist "app.py" goto :run_web

echo [ERROR] Could not find desktop_app.py or app.py in "%APP_DIR%".
goto :fail

:run_desktop
echo [Project dBmLab] Launching desktop dashboard...
"%PY_EXE%" "desktop_app.py"
if errorlevel 1 goto :app_failed
goto :done

:run_web
echo [Project dBmLab] Launching web dashboard at http://127.0.0.1:5000
"%PY_EXE%" "app.py"
if errorlevel 1 goto :app_failed
goto :done

:app_failed
echo.
echo [ERROR] Project dBmLab exited with an error.
goto :fail

:fail
echo.
pause
exit /b 1

:done
endlocal
exit /b 0
