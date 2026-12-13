@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   足球量化 V2.3 - 主动筛选最近24小时比赛并打印复现日志
echo ============================================================
python auto_runner.py --screen-now --hours-ahead 24
echo.
echo [完成] 完整日志已保存至 logs\ 目录及 reports\latest_screen_log.txt
echo [完成] 看板已更新：reports\dashboard_report.html
pause
