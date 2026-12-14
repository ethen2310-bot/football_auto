#!/usr/bin/env python3
"""
V4.3 统一全流程调度与逐步骤诊断日志引擎（本地看板 + GitHub Actions 共用）
==========================================================================
把每一步环境检查、回归自检、初临盘采集、SQLite 核查、T-15 证据/冲突明细、
auto_runner 联调与看板刷新日志全部实时打印到控制台并落盘到 logs/latest_run.log。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
REPORTS_DIR = ROOT_DIR / "reports"
LOGS_DIR = ROOT_DIR / "logs"
BJ_TZ = timezone(timedelta(hours=8))


def _now_bj() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _mask_key(val: str) -> str:
    v = (val or "").strip()
    if not v or "粘贴" in v or "YOUR_" in v.upper() or len(v) < 12:
        return "未配置(走免费公开源/离线回归)"
    return "已配置"


def _is_real_key(val: str) -> bool:
    v = (val or "").strip()
    return bool(v and "粘贴" not in v and "YOUR_" not in v.upper() and len(v) >= 12)


def _load_cfg() -> Dict[str, Any]:
    cfg_path = ROOT_DIR / "config.json"
    if cfg_path.exists():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


class StepLogger:
    def __init__(self, log_files: List[Path]) -> None:
        self.log_files = log_files
        for lf in self.log_files:
            lf.parent.mkdir(parents=True, exist_ok=True)
            lf.write_text("", encoding="utf-8")

    def log(self, msg: str) -> None:
        line = f"[{_now_bj()} BJ] {msg}"
        print(line, flush=True)
        for lf in self.log_files:
            with lf.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def log_raw(self, raw_line: str) -> None:
        txt = raw_line.rstrip("\r\n")
        if not txt:
            return
        line = f"    | {txt}"
        print(line, flush=True)
        for lf in self.log_files:
            with lf.open("a", encoding="utf-8") as f:
                f.write(line + "\n")


def _run_stream(cmd: List[str], logger: StepLogger, env: Optional[Dict[str, str]] = None) -> int:
    merged_env = os.environ.copy()
    merged_env["PYTHONUNBUFFERED"] = "1"
    if env:
        merged_env.update(env)
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=merged_env,
    )
    assert proc.stdout is not None
    for raw in proc.stdout:
        logger.log_raw(raw)
    return proc.wait()


def _print_sqlite_diagnostics(snap_db: Path, logger: StepLogger) -> Dict[str, Any]:
    if not snap_db.exists():
        logger.log(f"[DIAG] SQLite 快照库尚不存在: {snap_db.name}")
        return {}
    conn = sqlite3.connect(snap_db)
    try:
        states = dict(conn.execute("SELECT lifecycle_state, COUNT(*) FROM prematch_snapshots GROUP BY lifecycle_state").fetchall())
        total_reg = sum(states.values())
        frozen_4 = conn.execute("SELECT COUNT(*) FROM frozen_initial_predictions").fetchone()[0]

        rg_rows = []
        try:
            rg_rows = conn.execute(
                "SELECT rule_code, is_hit, COUNT(*) FROM research_rule_snapshots GROUP BY rule_code, is_hit"
            ).fetchall()
        except Exception:
            pass

        t15_rows = []
        try:
            t15_rows = conn.execute(
                "SELECT COALESCE(time_evidence_grade, ''), COALESCE(time_granularity, ''), COUNT(*) FROM t15_market_evidence GROUP BY COALESCE(time_evidence_grade, ''), COALESCE(time_granularity, '')"
            ).fetchall()
        except Exception:
            pass

        conflicts = []
        try:
            conflicts = conn.execute(
                "SELECT match_key, bookmaker, market, conflict_reason FROM t15_market_conflicts LIMIT 10"
            ).fetchall()
        except Exception:
            pass

        logger.log(f"[DIAG] SQLite 总登记={total_reg} | 状态分布={states} | 严格四规则冻结={frozen_4}")
        if rg_rows:
            rg_summary = [f"{rc}({'命中' if h else '未触发'}):{cnt}" for rc, h, cnt in rg_rows]
            logger.log(f"[DIAG] 独立研究组(G3/P2)冻结统计: {', '.join(rg_summary)}")
        else:
            logger.log("[DIAG] 独立研究组(G3/P2)冻结统计: 暂无冻结记录")

        if t15_rows:
            t15_str = [f"grade={v or '-'}/gran={g or 'UNKNOWN'}:{cnt}" for v, g, cnt in t15_rows]
            logger.log(f"[DIAG] T-15 临盘证据分布: {', '.join(t15_str)}")
        if conflicts:
            logger.log(f"[DIAG][WARN] 发现 {len(conflicts)} 条同轮报价冲突已隔离:")
            for mk, bm, mkt, reason in conflicts:
                logger.log_raw(f"CONFLICT {mk} | {bm}.{mkt} | {reason}")
        else:
            logger.log("[DIAG] T-15 同轮报价冲突记录: 0 条")

        return {
            "total_registered": total_reg,
            "states": states,
            "frozen_count": frozen_4,
            "research_rule_counts": rg_rows,
            "conflict_count": len(conflicts),
        }
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="V4.3 统一采集与诊断日志流水线")
    ap.add_argument("--mode", choices=["full", "t15"], default="full", help="full=初临盘全量采集; t15=仅T-15m轻量巡检")
    ap.add_argument("--verify", action="store_true", help="采集前先运行 V4.1/V4.2/V4.3 回归测试")
    ap.add_argument("--input", default="", help="输入赛程 Excel 路径（默认 data/Prematch_34.xlsx）")
    ap.add_argument("--force-refresh", action="store_true", help="强制刷新免费缓存")
    ap.add_argument("--api-football-key", default="", help="覆盖 API_FOOTBALL_KEY")
    ap.add_argument("--oddspapi-key", default="", help="覆盖 ODDSPAPI_KEY")
    ap.add_argument("--hours-ahead", default="24", help="auto_runner 扫描未来小时数")
    ap.add_argument("--no-harvester",action="store_true")
    ap.add_argument("--auto-mode", choices=["screen", "all", "closing", "skip"], default="screen", help="auto_runner 联动模式")
    args = ap.parse_args()

    t0 = time.time()
    ts_tag = datetime.now(BJ_TZ).strftime("%Y%m%d_%H%M%S")
    latest_log = LOGS_DIR / "latest_run.log"
    archive_log = LOGS_DIR / f"v43_run_{ts_tag}.log"
    logger = StepLogger([latest_log, archive_log])

    cfg = _load_cfg()
    input_xlsx = Path(args.input) if args.input else (DATA_DIR / "Prematch_34.xlsx")
    if not input_xlsx.is_absolute():
        input_xlsx = ROOT_DIR / input_xlsx
    output_xlsx = REPORTS_DIR / "Prematch_latest_v4_3.xlsx"
    snap_db = DATA_DIR / "prematch_snapshots_v43.sqlite"
    cache_dir = DATA_DIR / "fd_odds_cache"
    team_map = ROOT_DIR / "team_name_map.json"
    crown_csv = ROOT_DIR / str(cfg.get("manual_crown_csv") or "manual_crown_overrides.csv")

    apifb_key = (args.api_football_key or os.environ.get("API_FOOTBALL_KEY") or cfg.get("api_key") or "").strip()
    oddspapi_key = (args.oddspapi_key or os.environ.get("ODDSPAPI_KEY") or os.environ.get("ODDSPAPI_API_KEY") or cfg.get("oddspapi_key") or "").strip()

    logger.log("========================================================================")
    logger.log(f"🚀 启动足球量化 V4.3 流水线 | mode={args.mode} | verify={args.verify}")
    logger.log("========================================================================")

    # [STEP 1/5]
    logger.log("[STEP 1/5] 环境与配置自检...")
    logger.log(f"  Python={sys.version.split()[0]} | ROOT={ROOT_DIR.name}")
    logger.log(f"  输入赛程={input_xlsx.name} (exists={input_xlsx.exists()}) | 皇冠覆盖={crown_csv.name} (exists={crown_csv.exists()})")
    logger.log(f"  快照库={snap_db.name} | 导出表={output_xlsx.name}")
    logger.log(f"  API_FOOTBALL_KEY: {_mask_key(apifb_key)}")
    logger.log(f"  ODDSPAPI_KEY    : {_mask_key(oddspapi_key)}")

    # [STEP 2/5]
    if args.verify:
        logger.log("[STEP 2/5] 运行 V4.1 / V4.2 / V4.3 回归自检套件...")
        for tname in ("test_v41_regression.py", "test_v42_regression.py", "test_v43_regression.py", "test_v44_regression.py", "test_v45_regression.py", "test_v46_regression.py", "test_auto_v2.py", "test_crown_pending.py", "test_v47_regression.py", "test_harvest_live.py"):
            tpath = ROOT_DIR / tname
            if not tpath.exists():
                logger.log(f"  [SKIP] 未找到 {tname}")
                continue
            logger.log(f"  -> 执行 {tname} ...")
            rc_t = _run_stream([sys.executable, "-u", str(tpath)], logger)
            if rc_t != 0:
                logger.log(f"  [ERROR] {tname} 失败 (rc={rc_t})，中止后续流程！")
                return rc_t
        logger.log("[STEP 2/5] 全部回归自检通过 ✅")
    else:
        logger.log("[STEP 2/5] 跳过回归自检（如需开启请传 --verify）")

    if args.mode=="full" and not os.getenv("GITHUB_ACTIONS") and not args.no_harvester:
        rc_web=_run_stream([sys.executable,"-u",str(ROOT_DIR/"odds_harvester_fallback.py")],logger)
        logger.log(f"[V47] 补采退出码 {rc_web}，无新增证据时沿用常规采集")
    # [STEP 3/5]
    logger.log(f"[STEP 3/5] 执行 V4.3 赔率采集引擎 (backfill_odds_crawler.py, mode={args.mode})...")
    cmd: List[str] = [
        sys.executable, "-u", str(ROOT_DIR / "backfill_odds_crawler.py"),
        "--input", str(input_xlsx),
        "--output", str(output_xlsx),
        "--snapshot-db", str(snap_db),
        "--cache-dir", str(cache_dir),
        "--team-map", str(team_map),
    ]
    if crown_csv.exists():
        cmd.extend(["--crown-csv", str(crown_csv)])
    if args.mode == "t15":
        cmd.append("--t15-only")
    if args.force_refresh:
        cmd.append("--force-refresh")
    if _is_real_key(apifb_key):
        cmd.extend(["--api-football-key", apifb_key])
    if _is_real_key(oddspapi_key):
        cmd.extend(["--oddspapi-key", oddspapi_key])

    rc = _run_stream(cmd, logger)
    logger.log(f"[STEP 3/5] 采集进程结束，退出码 rc={rc}")
    _print_sqlite_diagnostics(snap_db, logger)
    if rc != 0:
        logger.log(f"[ERROR] V4.3 采集返回异常退出码 rc={rc}，请检查上方逐行日志！")
        return rc

    # [STEP 4/5]
    if args.auto_mode != "skip" and _is_real_key(apifb_key):
        logger.log(f"[STEP 4/5] 检测到有效 API-Football 密钥，联动执行 auto_runner.py ({args.auto_mode})...")
        ar_cmd = [sys.executable, "-u", str(ROOT_DIR / "auto_runner.py")]
        if args.auto_mode == "all":
            ar_cmd.append("--all")
        elif args.auto_mode == "closing":
            ar_cmd.append("--closing")
        else:
            ar_cmd.extend(["--screen-now", "--hours-ahead", str(args.hours_ahead)])
        rc_ar = _run_stream(ar_cmd, logger, env={"API_FOOTBALL_KEY": apifb_key})
        logger.log(f"[STEP 4/5] auto_runner.py 完成，退出码 rc={rc_ar}")
        if rc_ar:
            logger.log("[ERROR] 赛程筛选失败，停止发布")
            return rc_ar
    else:
        logger.log("[STEP 4/5] 未配置有效 API_FOOTBALL_KEY 或 auto_mode=skip，跳过 auto_runner 联动（仅使用 V4.3 采集结果）")

        if args.auto_mode != "skip":
            logger.log("[ERROR] API_FOOTBALL_KEY 未配置，保留上次看板")
            return 1
    # [STEP 5/5]
    logger.log("[STEP 5/5] 刷新研究看板 HTML (reports/dashboard_report.html & index.html)...")
    try:
        if str(ROOT_DIR) not in sys.path:
            sys.path.insert(0, str(ROOT_DIR))
        from auto_store import AutoStore
        from report_html import generate_reports

        db_auto = DATA_DIR / "football_auto.sqlite"
        AutoStore(str(db_auto))
        hist_json = DATA_DIR / "historical_settled_hits.json"
        generate_reports(
            db_path=str(db_auto),
            reports_dir=str(REPORTS_DIR),
            historical_json_path=str(hist_json) if hist_json.exists() else None,
            root_index_html=str(ROOT_DIR / "index.html"),
            latest_log_path=str(latest_log),
            github_repo=str(cfg.get("github_repo", "ethen2310-bot/football_auto")),
        )
        logger.log("[STEP 5/5] 看板 HTML 刷新成功 ✅")
    except Exception as exc:
        logger.log(f"[STEP 5/5][ERROR] 看板刷新失败: {exc}")
        return 1

    elapsed = round(time.time() - t0, 2)
    logger.log("========================================================================")
    logger.log(f"✅ V4.7 流水线全部完成 | 耗时 {elapsed}s | 日志已保存: logs/{archive_log.name}")
    logger.log("========================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
