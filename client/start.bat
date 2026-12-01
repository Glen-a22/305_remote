@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
echo ============================================================
echo  RD Operator Client  -  ZeroTier legacy 172.22.90.99
echo  Web UI   : http://127.0.0.1:7100/
echo  Preflight: preflight.bat
echo ============================================================
echo.

python -c "import aiohttp, pygame, yaml" >nul 2>&1
if errorlevel 1 (
  echo [ERROR] Python dependencies missing. Run:
  echo         python -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)

python -m rdhost --config config\host.yaml --open
set "RC=%errorlevel%"
echo.
echo [Operator client exited] code=%RC%
pause
endlocal