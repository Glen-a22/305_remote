@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

echo === Preflight : WireGuard 10.66.0.2 ===
echo Make sure the WireGuard tunnel "pc" is active first.
echo Close the running operator client first (UDP 7001 can only be bound once).
echo.

ping -n 2 -w 1000 10.66.0.2 | findstr /i "TTL=" >nul
if errorlevel 1 (
  echo [FAIL] 10.66.0.2 unreachable - activate the WireGuard tunnel "pc", then retry.
  echo        Check: WireGuard tray icon -^> pc -^> Activate
  echo.
  pause
  exit /b 1
)

python tools\preflight.py --config config\wan.yaml
echo.
pause
endlocal
