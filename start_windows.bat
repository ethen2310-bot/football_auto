@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   足球量化研究全自动程序 V2.0 (API-Football v3)
echo   按 1 运行一次采集+锁单+结算并打开看板
echo   按 2 开启后台全自动循环模式（无需人工点击）
echo   按 3 检测 API 密钥与赔率公司覆盖
echo   按 4 运行离线演示（无需密钥）
echo ============================================================
set /p choice=请输入数字 (1/2/3/4) 并回车: 

if "%choice%"=="1" (
    python auto_runner.py --all
    if exist "reports\dashboard_report.html" start "" "reports\dashboard_report.html"
    pause
    exit /b
)
if "%choice%"=="2" (
    python auto_runner.py --daemon
    pause
    exit /b
)
if "%choice%"=="3" (
    python auto_runner.py --check-api
    pause
    exit /b
)
if "%choice%"=="4" (
    python auto_runner.py --demo
    if exist "demo_output\reports\dashboard_report.html" start "" "demo_output\reports\dashboard_report.html"
    pause
    exit /b
)
echo 无效输入。
pause
