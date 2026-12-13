#!/bin/bash
cd "$(dirname "$0")"
echo "============================================================"
echo "  足球量化研究全自动程序 V2.0 (API-Football v3)"
echo "  1) 运行一次采集+锁单+结算并打开看板"
echo "  2) 开启后台全自动循环模式（无需人工点击）"
echo "  3) 检测 API 密钥与赔率公司覆盖"
echo "  4) 运行离线演示（无需密钥）"
echo "============================================================"
read -p "请输入数字 (1/2/3/4) 并回车: " choice

case "$choice" in
  1)
    python3 auto_runner.py --all
    [ -f "reports/dashboard_report.html" ] && open "reports/dashboard_report.html"
    ;;
  2)
    python3 auto_runner.py --daemon
    ;;
  3)
    python3 auto_runner.py --check-api
    ;;
  4)
    python3 auto_runner.py --demo
    [ -f "demo_output/reports/dashboard_report.html" ] && open "demo_output/reports/dashboard_report.html"
    ;;
  *)
    echo "无效输入。"
    ;;
esac
read -p "按回车键退出..."
