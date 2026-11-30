@echo off
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment...
    python -m venv .venv
    call .venv\Scripts\activate.bat
    echo [2/3] Installing dependencies...
    pip install -r requirements.txt
    echo [3/3] Installing Playwright Chromium...
    playwright install chromium
)

start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0web_app.py"
