@echo off
setlocal
cd /d "%~dp0"

if exist "%~dp0venv\Scripts\pythonw.exe" (
    start "" "%~dp0venv\Scripts\pythonw.exe" "%~dp0bot_launcher.py"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0bot_launcher.py"
    exit /b 0
)

if exist "%~dp0venv\Scripts\python.exe" (
    "%~dp0venv\Scripts\python.exe" "%~dp0bot_launcher.py"
    if errorlevel 1 pause
    exit /b %errorlevel%
)

python "%~dp0bot_launcher.py"
if errorlevel 1 pause
