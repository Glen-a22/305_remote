@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo [1/2] Start mock vehicle (MJPEG video, bench only)
start "RD Mock Vehicle" cmd /k python tools\mock_vehicle.py --video --auto-reset-fault-after 8
timeout /t 2 /nobreak >nul

echo [2/2] Start operator client (127.0.0.1)
python -m rdhost --config config\mock.yaml --open
set "RC=%errorlevel%"
echo.
echo [Operator client exited] code=%RC%
pause
endlocal