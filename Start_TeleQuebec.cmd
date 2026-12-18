@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Tele-Quebec Downloader - Launcher
set "LOG=%CD%\startup.log"
echo ==== Tele-Quebec Downloader startup ==== > "%LOG%"
echo Working directory: %CD% >> "%LOG%"

if not exist "TeleQuebec_GUI.py" (
    echo ERROR: TeleQuebec_GUI.py is missing. Please extract ALL files from the ZIP.
    echo ERROR: TeleQuebec_GUI.py missing >> "%LOG%"
    goto :fail
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating local Python environment...
    where py >nul 2>&1
    if not errorlevel 1 (
        py -3 -m venv ".venv" >> "%LOG%" 2>&1
    ) else (
        where python >nul 2>&1
        if errorlevel 1 (
            echo ERROR: Python not found. Install Python 3.10 or newer from python.org.
            echo ERROR: Python not found >> "%LOG%"
            goto :fail
        )
        python -m venv ".venv" >> "%LOG%" 2>&1
    )
    if errorlevel 1 (
        echo ERROR: Could not create the Python environment.
        goto :fail
    )
)

set "PATH=%CD%\.venv\Scripts;%CD%;%PATH%"
".venv\Scripts\python.exe" -c "import sys, tkinter; assert sys.version_info >= (3,10), 'Python 3.10+ required'; print('Python:', sys.version)" >> "%LOG%" 2>&1
if errorlevel 1 (
    echo ERROR: Python version too old or Tkinter unavailable.
    goto :fail
)

echo Launching GUI... (This console remains open while the GUI is running.)
".venv\Scripts\python.exe" -u "TeleQuebec_GUI.py" >> "%LOG%" 2>&1
if errorlevel 1 (
    echo ERROR: GUI exited with an error. See startup.log in this folder.
    goto :fail
)
exit /b 0

:fail
echo.
echo Startup failed. See "%LOG%" for details.
echo.
type "%LOG%"
echo.
pause
exit /b 1
