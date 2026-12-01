@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo === Preflight : ZeroTier 10.239.243.8 ===
echo Close the running operator client first (UDP 7001 can only be bound once).
echo.
python tools\preflight.py --config config\zt.yaml
echo.
pause
endlocal