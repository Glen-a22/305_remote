@echo off
chcp 65001 >nul
setlocal
if "%~1"=="" (
  echo 用法: zerotier_join.bat ^<16位网络ID^>
  echo 车端取法: 在 Jetson 上执行 zerotier-cli listnetworks
  pause
  exit /b 1
)
net session >nul 2>&1
if errorlevel 1 (
  echo [需要管理员] 右键“以管理员身份运行”本脚本。
  pause
  exit /b 1
)
set CLI=C:\Program Files (x86)\ZeroTier\One\zerotier-cli.bat
echo 加入网络 %1 ...
call "%CLI%" join %1
echo.
echo 当前状态（online 应为 True，且能看到分配的 172.22.x.x 地址）：
call "%CLI%" info
call "%CLI%" listnetworks
echo.
echo 若 status 不是 OK，请到 https://my.zerotier.com 勾选该成员授权。
echo 若 online=False 或 4 个 PLANET 的 latency 都是 -1，说明本机到 ZeroTier 根节点
echo 的 UDP 9993 出口被封（公司网/校园网常见），改用同网段直连 config\lan.yaml。
pause
endlocal
