@echo off
setlocal

set "PY=python"
set "DIR=%~dp0"
set "PORT=8000"

title R20 Monitor Relay

echo ==========================================
echo    R20 Monitor Relay  (FastAPI + WS)
echo ==========================================
echo.

if not exist "%PY%" (
    echo [ERROR] Python not found: %PY%
    pause
    exit /b 1
)
if not exist "%DIR%\main.py" (
    echo [ERROR] main.py not found in %DIR%
    pause
    exit /b 1
)

cd /d "%DIR%"

rem ---- check port ----
netstat -ano | findstr ":%PORT% " | findstr LISTENING >nul
if not errorlevel 1 (
    echo [WARN] Port %PORT% already in use.
    echo        Close the old "R20 Relay" window first.
    echo.
    pause
    exit /b 1
)

echo [1/3] Starting server on port %PORT% ...
start "R20 Relay" "%PY%" -m uvicorn main:app --host 0.0.0.0 --port %PORT%

echo [2/3] Waiting for server ...
timeout /t 4 >nul

echo [3/3] Opening dashboard ...
start http://127.0.0.1:%PORT%/

echo.
echo ------------------------------------------
echo  Dashboard : http://127.0.0.1:%PORT%/
echo  LAN       : http://192.168.1.100:%PORT%/
echo  Stop      : close the "R20 Relay" window
echo ------------------------------------------
echo.
echo Check status: http://127.0.0.1:%PORT%/api/health
echo.
timeout /t 6
