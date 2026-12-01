@echo off
chcp 65001 >nul
setlocal
net session >nul 2>&1
if errorlevel 1 (
  echo [需要管理员] 右键“以管理员身份运行”本脚本。
  pause
  exit /b 1
)
echo 放行入站 UDP 7001（车端遥测/探针应答回发到本机该端口）...
netsh advfirewall firewall delete rule name="RD-UDP-7001" >nul 2>&1
netsh advfirewall firewall add rule name="RD-UDP-7001" dir=in action=allow protocol=UDP localport=7001
if errorlevel 1 (
  echo [失败] 请手动执行：
  echo netsh advfirewall firewall add rule name="RD-UDP-7001" dir=in action=allow protocol=UDP localport=7001
) else (
  echo [完成] 已放行 UDP 7001。
)
pause
endlocal
