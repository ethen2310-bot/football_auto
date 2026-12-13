#!/bin/bash
cd "$(dirname "$0")"
echo "============================================================"
echo "  足球量化研究全自动看板 V2.4 (集成 V4.1 一键采集引擎)"
echo "  1) 启动交互看板服务（浏览器点击「一键自动采集」即可采集）"
echo "  2) 立即运行一次采集+锁单+结算"
echo "  3) 开启后台全自动循环模式"
echo "  4) 检测 API 密钥与赔率公司覆盖"
echo "  5) 运行 V4.1 固定回归测试"
echo "============================================================"
read -p "请输入数字 (1/2/3/4/5, 默认1) 并回车: " choice
choice=${choice:-1}

case "$choice" in
  1)
    python3 dashboard_server.py
    ;;
  2)
    python3 auto_runner.py --all
    [ -f "reports/dashboard_report.html" ] && open "reports/dashboard_report.html"
    ;;
  3)
    python3 auto_runner.py --daemon
    ;;
  4)
    python3 auto_runner.py --check-api
    ;;
  5)
    python3 test_v41_regression.py
    ;;
  *)
    echo "无效输入。"
    ;;
esac
read -p "按回车键退出..."
