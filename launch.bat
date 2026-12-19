@echo off
setlocal
set "ROOT=%~dp0"
set "PYW=%ROOT%.venv\Scripts\pythonw.exe"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "SCRIPT=%ROOT%jarvis_live_hud.py"

if not exist "%PY%" (
    echo J.A.R.V.I.S. virtual environment not found.
    echo Run setup.ps1 first: powershell -ExecutionPolicy Bypass -File "%ROOT%setup.ps1"
    pause
    exit /b 1
)

for %%A in (%*) do (
    if /I "%%~A"=="--help" goto :cli
    if /I "%%~A"=="-h" goto :cli
)

start "" "%PYW%" "%SCRIPT%" %*
exit /b 0

:cli
"%PY%" "%SCRIPT%" %*
