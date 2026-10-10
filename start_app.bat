@echo off
rem Start the EDGAR RAG web app and open it in the browser. Double-click this file, or run it from any cmd window.
rem Close this window (or press Ctrl+C) to stop the app.

title EDGAR RAG
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Python environment .venv not found in %CD%
    echo Create it first, e.g.:  uv venv  then  uv pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist "frontend\dist\index.html" (
    where npm >nul 2>nul
    if errorlevel 1 (
        echo The web frontend is not built and Node.js / npm was not found.
        echo Install Node.js, then run this file again.
        pause
        exit /b 1
    )
    echo Building the web frontend once - this takes a minute...
    pushd frontend
    call npm install --no-fund --no-audit
    call npm run build
    popd
)

".venv\Scripts\python.exe" serve.py %*
if errorlevel 1 pause
