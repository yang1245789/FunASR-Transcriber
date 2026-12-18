@echo off
cd /d "%~dp0"
title Zi Mu Gong Chang (Subtitle Factory)

echo ==========================================
echo   Subtitle Factory - auto detect + transcribe
echo ==========================================
echo.

:: ---- Reuse the venv created by the main launcher ----
if not exist "venv\Scripts\python.exe" (
    echo [Error] venv not found. Run the main launcher bat once to install.
    pause
    exit /b 1
)

:: ---- Same environment as the main app, no extra disk usage ----
set "MODELSCOPE_CACHE=%~dp0models"
set "VIRTUAL_ENV=%~dp0venv"
set "PATH=%~dp0;%~dp0venv\Scripts;%PATH%"

"venv\Scripts\python.exe" -c "import PyQt6" 2>nul
if errorlevel 1 (
    echo [Error] PyQt6 missing in venv. Run the main launcher bat to install deps.
    pause
    exit /b 1
)

echo Starting GUI...
echo.
"venv\Scripts\python.exe" "%~dp0subtitle_gui.py"
if errorlevel 1 (
    echo.
    echo ==========================================
    echo   Error: application exited with error
    echo ==========================================
    pause
    exit /b 1
)

echo.
echo [OK] Closed.
pause
