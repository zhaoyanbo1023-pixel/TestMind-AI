@echo off
title TestMind AI - Local Server
cd /d "%~dp0"
set PYTHONUTF8=1
if not defined TESTMIND_OPEN_BROWSER set TESTMIND_OPEN_BROWSER=1
if not defined TESTMIND_OPEN_PATH set TESTMIND_OPEN_PATH=/

echo ========================================================
echo   TestMind AI Server Starting...
echo   System: http://127.0.0.1:5000/
echo   Slides: http://127.0.0.1:5000/slides
echo   IMPORTANT: Keep this black window open during presentation!
echo ========================================================
echo.

python --version >nul 2>nul
if errorlevel 1 (
    py -3 --version >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Python not found in PATH.
        pause
        exit /b 1
    )
    set "PY_CMD=py -3"
) else (
    set "PY_CMD=python"
)

%PY_CMD% -c "import flask, flask_cors, requests, openpyxl, jwt, cryptography, yaml" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Missing required Python packages.
    echo Please run: pip install -r requirements.txt
    pause
    exit /b 1
)

%PY_CMD% "%~dp0app.py"
if errorlevel 1 (
    echo.
    echo [ERROR] Server exited with an error.
    pause
)
