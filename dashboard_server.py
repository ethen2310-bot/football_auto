#!/usr/bin/env python3
"""
足球量化全自动研究看板本地服务 (V2.5 + V4.3 采集引擎)
========================================================
启动后在浏览器打开 http://127.0.0.1:8765 ，点击看板右上角「⚡ 一键自动采集」
即可直接触发 run_v43_pipeline.py (V4.3) 自动采集、核验并刷新看板。
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
REPORTS_DIR = ROOT_DIR / "reports"
LOGS_DIR = ROOT_DIR / "logs"
BJ_TZ = timezone(timedelta(hours=8))

_LOCK = threading.Lock()
STATE: Dict[str, Any] = {
    "running": False,
    "last_status": "idle",  # idle | running | success | error
    "last_started": "",
    "last_finished": "",
    "message": "就绪：点击「一键自动采集」即可运行 V4.3 自动采集。",
    "log_tail": [],
    "excel_url": "/reports/Prematch_latest_v4_3.xlsx" if (REPORTS_DIR / "Prematch_latest_v4_3.xlsx").exists() else "",
    "summary": {},
}


def _now_bj_str() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _load_cfg() -> Dict[str, Any]:
    cfg_path = ROOT_DIR / "config.json"
    if cfg_path.exists():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _is_real_key(val: str) -> bool:
    v = (val or "").strip()
    if not v or "粘贴" in v or "YOUR_" in v.upper():
        return False
    return len(v) >= 12


def _append_log(line: str) -> None:
    line = line.rstrip("\r\n")
    if not line:
        return
    with _LOCK:
        STATE["log_tail"].append(line)
        if len(STATE["log_tail"]) > 120:
            STATE["log_tail"] = STATE["log_tail"][-300:]


def _regenerate_dashboard() -> None:
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    from auto_store import AutoStore
    from report_html import generate_reports

    cfg = _load_cfg()
    db_path = DATA_DIR / "football_auto.sqlite"
    AutoStore(str(db_path))
    hist_json = DATA_DIR / "historical_settled_hits.json"
    latest_log = LOGS_DIR / "latest_run.log"
    generate_reports(
        db_path=str(db_path),
        reports_dir=str(REPORTS_DIR),
        historical_json_path=str(hist_json) if hist_json.exists() else None,
        root_index_html=str(ROOT_DIR / "index.html"),
        latest_log_path=str(latest_log) if latest_log.exists() else None,
        github_repo=str(cfg.get("github_repo", "ethen2310-bot/football_auto")),
    )


def _run_collect_worker(req_body: Dict[str, Any]) -> None:
    try:
        cfg = _load_cfg()
        input_xlsx = Path(req_body.get("input_xlsx") or (DATA_DIR / "Prematch_34.xlsx"))
        if not input_xlsx.is_absolute():
            input_xlsx = ROOT_DIR / input_xlsx
        output_xlsx = REPORTS_DIR / "Prematch_latest_v4_3.xlsx"
        snap_db = DATA_DIR / "prematch_snapshots_v43.sqlite"
        cache_dir = DATA_DIR / "fd_odds_cache"
        team_map = ROOT_DIR / "team_name_map.json"

        apifb_key = str(req_body.get("api_football_key") or os.environ.get("API_FOOTBALL_KEY") or cfg.get("api_key") or "").strip()
        oddspapi_key = str(req_body.get("oddspapi_key") or os.environ.get("ODDSPAPI_KEY") or cfg.get("oddspapi_key") or "").strip()

        cmd: List[str] = [
            sys.executable, "-u",
            str(ROOT_DIR / "run_v43_pipeline.py"),
            "--mode", "full",
            "--input", str(input_xlsx),
        ]
        if req_body.get("verify"):
            cmd.append("--verify")
        if req_body.get("force_refresh"):
            cmd.append("--force-refresh")
        if _is_real_key(apifb_key):
            cmd.extend(["--api-football-key", apifb_key])
        if _is_real_key(oddspapi_key):
            cmd.extend(["--oddspapi-key", oddspapi_key])

        _append_log(f"[{_now_bj_str()}] 启动 V4.3 全流程调度：{input_xlsx.name}")
        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            print(raw_line, end="", flush=True)
            _append_log(raw_line)
        rc = proc.wait()

        summary: Dict[str, Any] = {}
        if snap_db.exists():
            import sqlite3
            c = sqlite3.connect(snap_db)
            rows = c.execute("SELECT lifecycle_state, COUNT(*) FROM prematch_snapshots GROUP BY lifecycle_state").fetchall()
            frozen_n = c.execute("SELECT COUNT(*) FROM frozen_initial_predictions").fetchone()[0]
            c.close()
            summary = {
                "total_registered": sum(r[1] for r in rows),
                "states": dict(rows),
                "frozen_count": frozen_n,
            }

        with _LOCK:
            STATE["running"] = False
            STATE["last_finished"] = _now_bj_str()
            if rc == 0:
                STATE["last_status"] = "success"
                STATE["message"] = f"采集完成（{STATE['last_finished']}），已更新看板与导出表。"
                STATE["excel_url"] = "/reports/Prematch_latest_v4_3.xlsx"
            else:
                STATE["last_status"] = "error"
                STATE["message"] = f"采集退出码 rc={rc}，请查看下方日志。"
            STATE["summary"] = summary
    except Exception as exc:
        _append_log(f"[ERROR] {exc}")
        with _LOCK:
            STATE["running"] = False
            STATE["last_finished"] = _now_bj_str()
            STATE["last_status"] = "error"
            STATE["message"] = f"采集异常：{exc}"


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, fpath: Path) -> None:
        if not fpath.exists() or not fpath.is_file():
            self.send_error(404, "File not found")
            return
        ctype, _ = mimetypes.guess_type(str(fpath))
        if fpath.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        elif fpath.suffix == ".xlsx":
            ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        data = fpath.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if fpath.suffix in (".xlsx", ".csv"):
            self.send_header("Content-Disposition", f'attachment; filename="{fpath.name}"')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            dash = REPORTS_DIR / "dashboard_report.html"
            if not dash.exists():
                _regenerate_dashboard()
            self._send_file(dash if dash.exists() else ROOT_DIR / "index.html")
            return
        if path == "/api/status":
            with _LOCK:
                snap = dict(STATE)
            self._send_json(200, snap)
            return
        if path.startswith("/reports/"):
            rel = urllib.parse.unquote(path[len("/reports/"):])
            target = (REPORTS_DIR / rel).resolve()
            if REPORTS_DIR.resolve() not in target.parents and target != REPORTS_DIR.resolve():
                self.send_error(403, "Forbidden")
                return
            self._send_file(target)
            return
        self.send_error(404, "Not found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/collect":
            self.send_error(404, "Not found")
            return
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}
        with _LOCK:
            if STATE["running"]:
                self._send_json(409, {"started": False, "message": "采集任务正在运行中，请稍候...", **STATE})
                return
            STATE["running"] = True
            STATE["last_status"] = "running"
            STATE["last_started"] = _now_bj_str()
            STATE["message"] = "正在执行 V4.3 自动采集与核验..."
            STATE["log_tail"] = []
        t = threading.Thread(target=_run_collect_worker, args=(body,), daemon=True)
        t.start()
        self._send_json(202, {"started": True, "message": "已启动自动采集任务"})


def main() -> None:
    ap = argparse.ArgumentParser(description="足球量化全自动研究看板本地服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    if not (REPORTS_DIR / "dashboard_report.html").exists():
        _regenerate_dashboard()

    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    url = f"http://{args.host}:{args.port}/"
    print(f"[Dashboard Server] 已启动: {url} （点击页面上的「⚡ 一键自动采集」即可自动运行 V4.1 采集）", flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[Dashboard Server] 已停止。")
        server.server_close()


if __name__ == "__main__":
    main()
