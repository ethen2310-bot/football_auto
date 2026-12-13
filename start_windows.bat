@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   足球量化研究全自动看板 V2.4 (集成 V4.1 一键采集引擎)
echo   1) 启动交互看板服务（浏览器点击「一键自动采集」即可采集）
echo   2) 立即运行一次采集+锁单+结算
echo   3) 开启后台全自动循环模式
echo   4) 检测 API 密钥与赔率公司覆盖
echo   5) 运行 V4.1 固定回归测试
echo ============================================================
set /p choice="请输入数字 (1/2/3/4/5, 默认1) 并回车: "
if "%choice%"=="" set choice=1

if "%choice%"=="1" (
  python dashboard_server.py
) else if "%choice%"=="2" (
  python auto_runner.py --all
  if exist "reports\dashboard_report.html" start "" "reports\dashboard_report.html"
) else if "%choice%"=="3" (
  python auto_runner.py --daemon
) else if "%choice%"=="4" (
  python auto_runner.py --check-api
) else if "%choice%"=="5" (
  python test_v41_regression.py
) else (
  echo 无效输入。
)
pause
