#!/usr/bin/env python3
"""
Self-Contained Quant Terminal HTML Dashboard & CSV Ledger Generator (V2.3)
Zero external dependencies (pure Python stdlib + embedded CSS & vanilla JS).

Outputs:
  - reports/dashboard_report.html (and optional repo-root index.html copy)
  - reports/radar_24h.csv         (live next-24h matches & bet signal radar)
  - reports/locked_signals.csv    (immutable forward-locked predictions)
  - reports/settled_ledger.csv    (90-minute regular-time settled forward ledger)

Integrates:
  1. Live 24-hour match scan & bet signal radar (`radar_24h_snapshots`)
  2. Latest settled hit matches: forward live hits on top + 274 verified historical
     settled hits from `data/historical_settled_hits.json` (strictly segregated
     from the 300-match forward milestone KPI).
  3. Immutable SHA-256 forward lock ledger & M0 Brier calibration monitor.
"""
from __future__ import annotations

import csv
import html
import json
import sqlite3
from pending_status import describe
from display_hk import enrich, STATUS, direction, line_cn
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from settlement_5state import SettlementResult, summarize_settlements

BJ_TZ = timezone(timedelta(hours=8))


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _valid_probability(value):
    try:
        return 0 <= float(value) <= 1
    except (TypeError, ValueError, OverflowError):
        return False


def _fmt_pct(val: Any, digits: int = 2) -> str:
    if val is None or val == "":
        return "—"
    try:
        return f"{float(val) * 100:.{digits}f}%"
    except Exception:
        return str(val)


def _fmt_num(val: Any, digits: int = 2) -> str:
    if val is None or val == "":
        return "—"
    try:
        return f"{float(val):.{digits}f}"
    except Exception:
        return str(val)


def _fmt_pnl(val: Any) -> str:
    if val is None or val == "":
        return "—"
    try:
        v = float(val)
        if v > 0:
            return f"+{v:,.0f}"
        if v < 0:
            return f"{v:,.0f}"
        return "0"
    except Exception:
        return str(val)


def _to_bj_time(iso_str: Optional[str]) -> str:
    if not iso_str:
        return "—"
    s = str(iso_str).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(BJ_TZ).strftime("%m-%d %H:%M")
    except Exception:
        return s[:16]


def _load_historical_hits(historical_json_path: Optional[str]) -> Dict[str, Any]:
    if not historical_json_path:
        return {"total_matches": 0, "date_range": "", "rule_summary": [], "monthly": [], "matches": []}
    p = Path(historical_json_path)
    if not p.exists():
        return {"total_matches": 0, "date_range": "", "rule_summary": [], "monthly": [], "matches": []}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"total_matches": 0, "date_range": "", "rule_summary": [], "monthly": [], "matches": []}


def _write_csv(path: Path, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fieldnames})


def generate_reports(
    db_path: str,
    reports_dir: str,
    historical_json_path: Optional[str] = None,
    root_index_html: Optional[str] = None,
    latest_log_path: Optional[str] = None,
    github_repo: str = "ethen2310-bot/football_auto",
) -> Dict[str, Any]:
    rep_dir = Path(reports_dir)
    rep_dir.mkdir(parents=True, exist_ok=True)

    locked_rows: List[Dict[str, Any]] = []
    radar_rows: List[Dict[str, Any]] = []
    latest_run: Dict[str, Any] = {}
    coverage_rows: List[Dict[str, Any]] = []

    if db_path and Path(db_path).exists():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            locked_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT p.lock_id, COALESCE(v.fixture_id, '') AS fixture_id,
                           COALESCE(v.league_name, '') AS league_name,
                           p.match_name, p.kickoff_iso, p.locked_at_iso,
                           p.m0_prop_P, p.m0_fav_side, p.m0_power_P,
                           p.m0_prop_O25, p.m0_power_O25, p.m1_poisson_O25, p.m1_o25_source,
                           p.books_1x2, p.books_ou, p.odds_quality_grade,
                           p.crown_init_h, p.crown_init_t, p.pin_init_t,
                           COALESCE(v.asian_source_tag, 'NONE') AS asian_source_tag,
                           COALESCE(v.is_strict_crown, 0) AS is_strict_crown,
                           v.exec_odds_source,
                           COALESCE(m.lifecycle_state, 'PREDICTION_LOCKED') AS lifecycle_state,
                           COALESCE(m.opening_evidence_grade, 'NONE') AS opening_evidence_grade,
                           COALESCE(m.pin_opening_grade, 'NONE') AS pin_opening_grade,
                           COALESCE(m.quality_tier_6books, 'D') AS quality_tier_6books,
                           m.exec_minutes_before_ko,
                           p.rule_status, p.rule_code, p.bet_market, p.bet_side,
                           v.exec_bet_line, v.exec_hk_odds, p.rule_reason,
                           s.home_goals_90m, s.away_goals_90m, s.state_label,
                           s.state_code, s.stake_rmb, s.hk_odds_used, s.net_pnl, s.net_units,
                           s.settled_at_iso, p.payload_sha256
                    FROM forward_predictions_v1_1 p
                    LEFT JOIN lock_provenance_v2 v ON v.lock_id = p.lock_id
                    LEFT JOIN match_lifecycle_v23 m ON m.lock_id = p.lock_id
                    LEFT JOIN forward_settlements_v1_1 s ON s.lock_id = p.lock_id
                    ORDER BY p.kickoff_iso DESC, p.locked_at_iso DESC
                    """
                ).fetchall()
            ]
        except Exception:
            locked_rows = []

        try:
            radar_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM radar_24h_snapshots ORDER BY kickoff_ts ASC, fixture_id ASC"
                ).fetchall()
            ]
        except sqlite3.Error as exc:
            raise RuntimeError("赛程快照读取失败") from exc

        try:
            run_row = conn.execute(
                "SELECT * FROM automation_runs ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            if run_row:
                latest_run = dict(run_row)
        except Exception:
            latest_run = {}
        try:
            coverage_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM daily_coverage_audit ORDER BY audit_date DESC LIMIT 14"
                ).fetchall()
            ]
        except Exception:
            coverage_rows = []
        enrich(conn, radar_rows, locked_rows)
        config_file=Path(db_path).resolve().parent.parent/'config.json'
        cfg=json.loads(config_file.read_text('utf8')) if config_file.exists() else {}
        describe(radar_rows,conn,float(cfg.get('min_opening_lead_hours',12)) if cfg.get('require_early_opening_snapshot',True) else 0)
        conn.close()

    # Export CSVs
    radar_csv_fields = [
        "fixture_id", "league_name", "match_name", "kickoff_iso", "status_short",
        "m0_prop_P", "m0_fav_side", "m0_prop_O25", "books_1x2", "books_ou",
        "crown_init_h", "crown_init_t", "pin_init_t", "asian_source_tag",
        "is_locked", "bet_signal", "rule_code", "bet_market", "bet_side",
        "exec_bet_line", "exec_hk_odds", "rule_reason", "updated_utc_iso",
    ]
    locked_csv_fields = [
        "lock_id", "fixture_id", "league_name", "match_name", "kickoff_iso", "locked_at_iso",
        "m0_prop_P", "m0_fav_side", "m0_power_P", "m0_prop_O25", "m0_power_O25",
        "m1_poisson_O25", "m1_o25_source", "books_1x2", "books_ou", "odds_quality_grade",
        "crown_init_h", "crown_init_t", "pin_init_t", "asian_source_tag", "is_strict_crown",
        "rule_status", "rule_code", "bet_market", "bet_side", "exec_bet_line", "exec_hk_odds",
        "rule_reason", "home_goals_90m", "away_goals_90m", "state_label", "net_pnl", "payload_sha256",
    ]
    radar_csv = rep_dir / "radar_24h.csv"
    locked_csv = rep_dir / "locked_signals.csv"
    settled_csv = rep_dir / "settled_ledger.csv"
    _write_csv(radar_csv, radar_csv_fields, radar_rows)
    _write_csv(locked_csv, locked_csv_fields, locked_rows)
    settled_rows = [r for r in locked_rows if r.get("home_goals_90m") is not None]
    _write_csv(settled_csv, locked_csv_fields, settled_rows)

    # Forward metrics
    fwd_triggered_settled = [
        r for r in settled_rows if r.get("rule_status") == "命中" and r.get("state_code") is not None
    ]
    def _is_strict_300_eligible(r: Dict[str, Any]) -> bool:
        if r.get("lifecycle_state") == "QUARANTINED":
            return False
        if (r.get("exec_odds_source") or "") not in ("Crown:AH", "Crown:OU", "MANUAL_CROWN_EXEC"):
            return False
        if r.get("rule_code") == "M1严":
            return r.get("pin_opening_grade") == "A"
        return r.get("opening_evidence_grade") == "A" and int(r.get("is_strict_crown") or 0) == 1

    strict_settled = [r for r in fwd_triggered_settled if _is_strict_300_eligible(r)]
    fwd_perf = summarize_settlements([
        SettlementResult(
            r["state_label"], r["state_code"], float(r["stake_rmb"] or 1000.0),
            float(r["hk_odds_used"] or 0.0), float(r["net_pnl"] or 0.0), float(r["net_units"] or 0.0)
        )
        for r in fwd_triggered_settled
    ])
    strict_perf = summarize_settlements([
        SettlementResult(
            r["state_label"], r["state_code"], float(r["stake_rmb"] or 1000.0),
            float(r["hk_odds_used"] or 0.0), float(r["net_pnl"] or 0.0), float(r["net_units"] or 0.0)
        )
        for r in strict_settled
    ])

    # Brier calibration on all settled forward matches with M0
    brier_p_vals, brier_o_vals = [], []
    for r in settled_rows:
        hg, ag = r.get("home_goals_90m"), r.get("away_goals_90m")
        if hg is None or ag is None:
            continue
        if _valid_probability(r.get("m0_prop_P")) and r.get("m0_fav_side") in ("主队", "客队"):
            y_p = 1.0 if ((r["m0_fav_side"] == "主队" and hg > ag) or (r["m0_fav_side"] == "客队" and ag > hg)) else 0.0
            brier_p_vals.append((float(r["m0_prop_P"]) - y_p) ** 2)
        if _valid_probability(r.get("m0_prop_O25")):
            y_o = 1.0 if (hg + ag) >= 3 else 0.0
            brier_o_vals.append((float(r["m0_prop_O25"]) - y_o) ** 2)
    brier_p = round(sum(brier_p_vals) / len(brier_p_vals), 6) if brier_p_vals else None
    brier_o = round(sum(brier_o_vals) / len(brier_o_vals), 6) if brier_o_vals else None

    # Per quality tier (S/A/B/C/D) and per rule calibration
    def _calc_group_brier(rows_sub: List[Dict[str, Any]]) -> Dict[str, Any]:
        bp, bo = [], []
        for r in rows_sub:
            hg, ag = r.get("home_goals_90m"), r.get("away_goals_90m")
            if hg is None or ag is None:
                continue
            if _valid_probability(r.get("m0_prop_P")) and r.get("m0_fav_side") in ("主队", "客队"):
                yp = 1.0 if ((r["m0_fav_side"] == "主队" and hg > ag) or (r["m0_fav_side"] == "客队" and ag > hg)) else 0.0
                bp.append((float(r["m0_prop_P"]) - yp) ** 2)
            if _valid_probability(r.get("m0_prop_O25")):
                yo = 1.0 if (hg + ag) >= 3 else 0.0
                bo.append((float(r["m0_prop_O25"]) - yo) ** 2)
        return {
            "n": len(rows_sub),
            "brier_p": round(sum(bp) / len(bp), 4) if bp else None,
            "brier_o": round(sum(bo) / len(bo), 4) if bo else None,
        }

    tier_cal = [
        {"tier": t, **_calc_group_brier([r for r in settled_rows if (r.get("quality_tier_6books") or "D") == t])}
        for t in ("S", "A", "B", "C", "D")
    ]
    rule_cal = [
        {"rule": rc, **_calc_group_brier([r for r in settled_rows if (r.get("rule_code") or "未触发") == rc])}
        for rc in ("T1", "M1严", "G1", "G2新", "未触发")
    ]

    # Historical archive + merge newly settled forward hits on top
    hist = _load_historical_hits(historical_json_path)
    hist_matches: List[Dict[str, Any]] = list(hist.get("matches") or [])
    merged_hits: List[Dict[str, Any]] = []
    for r in fwd_triggered_settled:
        merged_hits.append({
            "beijing_time": _to_bj_time(r.get("kickoff_iso")),
            "league": r.get("league_name") or "前瞻实盘",
            "match_name": r.get("match_name") or "",
            "rule": r.get("rule_code") or "",
            "p": r.get("m0_prop_P"),
            "o": r.get("m0_prop_O25"),
            "direction": r.get("bet_side") or "",
            "line": r.get("exec_bet_line"),
            "hk_odds": r.get("hk_odds_used") or r.get("exec_hk_odds"),
            "score": f"{r['home_goals_90m']}-{r['away_goals_90m']}",
            "result": r.get("state_label") or "",
            "net_pnl": float(r.get("net_pnl") or 0.0),
            "source_tag": "前瞻实盘",
            "is_forward": True,
        })
    for m in hist_matches:
        merged_hits.append({
            "beijing_time": m.get("beijing_time") or "",
            "league": "历史归档",
            "match_name": m.get("match_name") or "",
            "rule": m.get("rule") or "",
            "p": m.get("p"),
            "o": m.get("o"),
            "direction": m.get("direction") or "",
            "line": m.get("line"),
            "hk_odds": m.get("hk_odds"),
            "score": m.get("score") or "",
            "result": m.get("result") or "",
            "net_pnl": float(m.get("net_pnl") or 0.0),
            "source_tag": m.get("source_tag") or "历史归档·原表临盘",
            "is_forward": False,
        })

    hist_summary_list = hist.get("rule_summary") or []
    hist_total = next((x for x in hist_summary_list if x.get("rule") == "合计"), None)
    hist_rules = [x for x in hist_summary_list if x.get("rule") != "合计"]

    # 24h Radar summary counts
    causes=[("CROWN","皇冠初盘"),("PIN","平博初盘"),("P","强队胜率 P"),("O","大球概率 O"),("OTHER","其他")]
    cause_buttons=""
    for code,label in causes:
        count=sum(r.get("blocker")==code for r in radar_rows)
        if count:
            cause_buttons+=f"""<button class="f-btn" onclick="setRadarFilter('{code}', this)">{label} ({count})</button>"""
    web_badge='网页补采暂无近期记录'
    try:
        status=json.loads((Path(db_path).parent/'harvest_status.json').read_text('utf8'))
        if 0<=datetime.now(BJ_TZ).timestamp()-status['ts']<7200:
            web_badge=f"网页补采 · 目标 {int(status['targets'])} · 链接 {int(status['matched'])} · 新证据 {int(status['records'])}"
    except (TypeError,ValueError,OSError,KeyError):
        pass
    radar_total = len(radar_rows)
    radar_ns = sum(r.get("status_short") == "NS" for r in radar_rows)
    radar_bets = sum(1 for r in radar_rows if "可下注" in (r.get("bet_signal") or "") or "预命中" in (r.get("bet_signal") or ""))
    radar_pending = sum(1 for r in radar_rows if "待核" in (r.get("bet_signal") or ""))
    radar_waiting = sum(1 for r in radar_rows if "待出赔率" in (r.get("bet_signal") or ""))

    now_bj = datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M 北京时间")
    last_sync_bj = _to_bj_time(latest_run.get("run_at_iso")) if latest_run.get("run_at_iso") else now_bj
    scan_time = max((r.get("updated_utc_iso") or "" for r in radar_rows), default="")
    last_sync_bj = _to_bj_time(scan_time) if scan_time else "暂无赛程快照"
    api_rem = latest_run.get("api_daily_remaining")
    api_rem_str = f"{api_rem} 次" if api_rem is not None else "待同步"

    # Build JSON payloads safely embedded for client-side interactive filtering
    radar_json = json.dumps([
        {
            "bj_time": _to_bj_time(r.get("kickoff_iso")),
            "league": r.get("league_name") or "",
            "match": r.get("match_name") or "",
            "cn": r["cn_match"], "lg": r["cn_league"],
            "status": r.get("status_short") or "",
            "cn_status": STATUS.get(r.get("status_short"),r.get("status_short") or ""),
            "ah": line_cn(r.get("crown_init_h")), "ct": line_cn(r.get("crown_init_t"),True),
            "pt": line_cn(r.get("pin_init_t"),True),
            "ah_w": r["crown_init_h_hk"], "ct_w": r["crown_init_t_hk"], "pt_w": r["pin_init_t_hk"],
            "selection": direction(r.get("bet_side"), r.get("exec_bet_line")),
            "p": _fmt_pct(r.get("m0_prop_P")),
            "fav": r.get("m0_fav_side") or "",
            "o": _fmt_pct(r.get("m0_prop_O25")),
            "crown_h": r.get("crown_init_h") or "—",
            "crown_t": r.get("crown_init_t") or "—",
            "pin_t": r.get("pin_init_t") or "—",
            "asian_tag": r.get("asian_source_tag") or "NONE",
            "is_locked": int(r.get("is_locked") or 0),
            "signal": r.get("bet_signal") or "",
            "fid": r.get("fixture_id"), "blocker": r.get("blocker",""), "detail":r.get("detail",""),
            "rule": r.get("rule_code") or "",
            "side": r.get("bet_side") or "",
            "line": "" if r.get("exec_bet_line") is None else str(r.get("exec_bet_line")),
            "hk": _fmt_num(r.get("exec_hk_odds"), 2) if r.get("exec_hk_odds") is not None else "",
            "reason": r.get("rule_reason") or "",
        }
        for r in radar_rows
    ], ensure_ascii=False).replace("</", "<\\/")

    hits_json = json.dumps([
        {
            "bj_time": m["beijing_time"],
            "match": m["match_name"],
            "rule": m["rule"],
            "p": _fmt_pct(m["p"], 1),
            "o": _fmt_pct(m["o"], 1),
            "dir": direction(m["direction"],m["line"]),
            "line": "—" if m["line"] is None else str(m["line"]),
            "hk": _fmt_num(m["hk_odds"], 2),
            "score": m["score"],
            "res": m["result"],
            "pnl": m["net_pnl"],
            "pnl_str": _fmt_pnl(m["net_pnl"]),
            "src": m["source_tag"],
            "is_fwd": m["is_forward"],
        }
        for m in merged_hits
    ], ensure_ascii=False).replace("</", "<\\/")

    locked_json = json.dumps([
        {
            "lock_id": r.get("lock_id") or "",
            "bj_time": _to_bj_time(r.get("kickoff_iso")),
            "league": r.get("league_name") or "",
            "match": r.get("match_name") or "",
            "cn": r["cn_match"], "lg": r["cn_league"],
            "p": _fmt_pct(r.get("m0_prop_P")),
            "fav": r.get("m0_fav_side") or "",
            "o": _fmt_pct(r.get("m0_prop_O25")),
            "books": f"{r.get('books_1x2') or '—'}",
            "asian_tag": r.get("asian_source_tag") or "NONE",
            "status": r.get("rule_status") or "",
            "rule": r.get("rule_code") or "—",
            "bet": direction(r.get("bet_side"),r.get("exec_bet_line")),
            "score": f"{r['home_goals_90m']}-{r['away_goals_90m']}" if r.get("home_goals_90m") is not None else "待赛果",
            "state": r.get("state_label") or "待结算",
            "pnl_str": _fmt_pnl(r.get("net_pnl")) if r.get("net_pnl") is not None else "—",
            "sha": (r.get("payload_sha256") or "")[:12],
        }
        for r in locked_rows
    ], ensure_ascii=False).replace("</", "<\\/")

    # Build per-rule cards HTML for Tab 2
    rule_cards_html = ""
    for rs in hist_rules:
        pnl_cls = "pos" if rs["net_pnl"] >= 0 else "neg"
        rule_cards_html += f"""
        <div class="mini-card">
          <div class="mini-head"><span class="pill pill-rule">{_esc(rs['rule'])}</span><span class="muted">{rs['count']} 场</span></div>
          <div class="mini-val">{rs['pure_wr']*100:.2f}% <span class="mini-sub">纯赢率</span></div>
          <div class="mini-meta">净收益 <b class="{pnl_cls}">{_fmt_pnl(rs['net_pnl'])}</b> · ROI <b>{rs['roi']*100:.1f}%</b> · 最大回撤 {rs['max_dd']:,.0f}</div>
        </div>"""

    strict_n = int(strict_perf.get("有效场次", 0))
    strict_pct = min(100.0, strict_n / 300.0 * 100.0)
    hist_wr_str = f"{hist_total['pure_wr']*100:.2f}%" if hist_total else "—"
    hist_exp_str = f"{hist_total['ex_push_wr']*100:.2f}%" if hist_total else "—"
    hist_pnl_str = _fmt_pnl(hist_total["net_pnl"]) if hist_total else "—"
    hist_roi_str = f"+{hist_total['roi']*100:.2f}%" if hist_total else "—"
    hist_cnt = hist_total["count"] if hist_total else len(hist_matches)

    radar_card_cls = "kpi-card kpi-highlight" if radar_bets > 0 else "kpi-card"
    radar_sub_msg = (
        f"🔥 当前有 <b>{radar_bets}</b> 场规则候选！"
        if radar_bets > 0
        else (f"已扫描 {radar_total} 场 · {radar_pending} 场待核 · 暂无命中" if radar_total > 0 else "等待云端拉取赛程")
    )



    latest_log_text = "尚无主动筛选日志。点击右上角「🎯 主动筛选比赛」或在本地运行 python3 auto_runner.py --screen-now 后，这里将显示包含代码 SHA-256 指纹、参数快照、API 配额与逐场筛选明细的日志摘要。"
    if latest_log_path and Path(latest_log_path).exists():
        try:
            latest_log_text = Path(latest_log_path).read_text(encoding="utf-8")[-16000:]
        except Exception:
            pass
    manual_action_url = f"https://github.com/{github_repo}/actions/workflows/manual_screen.yml"

    cov_parts = []
    for c in coverage_rows:
        pg_badge = (
            '<span class="pill pill-bet">完整</span>'
            if c["pagination_complete"]
            else f'<span class="pill pill-loss">分页截断 {c["truncated_pages"]} 页</span>'
        )
        qt_badge = (
            '<span class="pill pill-loss">配额受限</span>'
            if c["quota_skipped"]
            else '<span class="pill pill-muted">正常</span>'
        )
        cov_parts.append(
            f"<tr><td class='mono'>{_esc(c['audit_date'])}</td><td>{c['total_fixtures']}</td>"
            f"<td>{c['with_1x2']}</td><td>{c['with_direct_o25']}</td><td>{c['with_all6_books']}</td>"
            f"<td>{c['with_crown']}</td><td>{c['with_pinnacle']}</td><td>{pg_badge}</td><td>{qt_badge}</td></tr>"
        )
    cov_html_rows = "".join(cov_parts) or "<tr><td colspan='9' class='empty-box'>暂无每日 API 覆盖率审计记录（运行一次自动采集后自动生成）</td></tr>"

    tier_html_rows = "".join(
        f"<tr><td><span class='pill pill-rule'>{t['tier']}级</span></td><td>{t['n']}</td>"
        f"<td class='mono'>{_fmt_num(t['brier_p'], 4)}</td><td class='mono'>{_fmt_num(t['brier_o'], 4)}</td></tr>"
        for t in tier_cal
    )
    rule_cal_rows = "".join(
        f"<tr><td><span class='pill pill-rule'>{rc['rule']}</span></td><td>{rc['n']}</td>"
        f"<td class='mono'>{_fmt_num(rc['brier_p'], 4)}</td><td class='mono'>{_fmt_num(rc['brier_o'], 4)}</td></tr>"
        for rc in rule_cal
    )

    # 读取 V4.3 采集台账摘要（如已运行过一键采集）
    v43_db_path = Path(rep_dir).parent / "data" / "prematch_snapshots_v43.sqlite"
    if not v43_db_path.exists():
        v43_db_path = Path(rep_dir).parent / "data" / "prematch_snapshots_v41.sqlite"
    v43_xlsx_name = "Prematch_latest_v4_3.xlsx" if (Path(rep_dir) / "Prematch_latest_v4_3.xlsx").exists() else "Prematch_latest_v4_1.xlsx"
    v41_xlsx_exists = (Path(rep_dir) / v43_xlsx_name).exists()
    v41_total = 0
    v41_collecting = 0
    v41_frozen = 0
    if v43_db_path.exists():
        try:
            import sqlite3 as _sq
            _vc = _sq.connect(v43_db_path)
            for _st, _cnt in _vc.execute("SELECT lifecycle_state, COUNT(*) FROM prematch_snapshots GROUP BY lifecycle_state").fetchall():
                v41_total += int(_cnt)
                if _st == "COLLECTING":
                    v41_collecting += int(_cnt)
                elif _st == "FROZEN":
                    v41_frozen += int(_cnt)
            _vc.close()
        except Exception:
            pass
    v41_badge_txt = f"V4.3 已登记 {v41_total} 场 · 采集中 {v41_collecting} · 冻结 {v41_frozen}" if v41_total else "V4.3 采集器就绪"

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>足球量化全自动研究看板 V4.7</title>
<style>
  :root {{
    --bg: #0b1120;
    --panel: #111827;
    --panel2: #162033;
    --border: #1f2937;
    --border2: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --green: #10b981;
    --green-bg: rgba(16, 185, 129, 0.14);
    --teal: #14b8a6;
    --amber: #f59e0b;
    --amber-bg: rgba(245, 158, 11, 0.14);
    --red: #f43f5e;
    --red-bg: rgba(244, 63, 94, 0.14);
    --blue: #38bdf8;
    --blue-bg: rgba(56, 189, 248, 0.14);
    --purple: #a78bfa;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }}
  .wrap {{ max-width: 1360px; margin: 0 auto; padding: 18px 16px 48px; }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 18px;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .brand h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: 0.2px; }}
  .ver {{ font-size: 11px; padding: 2px 8px; border-radius: 999px; background: var(--blue-bg); color: var(--blue); font-weight: 600; }}
  .status-bar {{ display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--muted); }}
  .status-pill {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 999px;
    padding: 4px 10px; display: inline-flex; align-items: center; gap: 6px;
  }}
  .dot {{ width: 7px; height: 7px; border-radius: 50%; background: var(--green); display: inline-block; }}
  .kpi-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
    gap: 12px; margin-bottom: 20px;
  }}
  .kpi-card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; transition: border-color 0.2s;
  }}
  .kpi-highlight {{ border-color: var(--green); box-shadow: 0 0 0 1px rgba(16,185,129,0.25); }}
  .kpi-label {{ font-size: 12px; color: var(--muted); margin-bottom: 6px; display: flex; justify-content: space-between; }}
  .kpi-value {{ font-size: 24px; font-weight: 700; font-variant-numeric: tabular-nums; margin-bottom: 4px; }}
  .kpi-sub {{ font-size: 12px; color: var(--muted); }}
  .pos {{ color: var(--green); }}
  .neg {{ color: var(--red); }}
  .warn {{ color: var(--amber); }}
  .prog-track {{ height: 6px; background: #1e293b; border-radius: 999px; overflow: hidden; margin: 8px 0 6px; }}
  .prog-fill {{ height: 100%; background: linear-gradient(90deg, var(--blue), var(--green)); border-radius: 999px; }}

  .tabs {{
    display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px;
    border-bottom: 1px solid var(--border); padding-bottom: 10px;
  }}
  .tab-btn {{
    background: var(--panel); color: var(--muted); border: 1px solid var(--border);
    border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600;
    cursor: pointer; transition: all 0.15s; display: inline-flex; align-items: center; gap: 6px;
  }}
  .tab-btn:hover {{ color: var(--text); border-color: var(--border2); }}
  .tab-btn.active {{ background: var(--blue-bg); color: var(--blue); border-color: rgba(56,189,248,0.45); }}
  .tab-count {{
    font-size: 11px; padding: 1px 7px; border-radius: 999px;
    background: rgba(255,255,255,0.08); color: inherit; font-variant-numeric: tabular-nums;
  }}
  .tab-panel {{ display: none; }}
  .tab-panel.active {{ display: block; }}

  .toolbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 12px;
  }}
  .filter-group {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .f-btn {{
    background: var(--panel); color: var(--muted); border: 1px solid var(--border);
    border-radius: 999px; padding: 5px 12px; font-size: 12px; cursor: pointer;
  }}
  .f-btn.active {{ background: var(--panel2); color: var(--text); border-color: var(--blue); }}
  .search-box {{
    background: var(--panel); color: var(--text); border: 1px solid var(--border2);
    border-radius: 8px; padding: 6px 12px; font-size: 13px; min-width: 210px; outline: none;
  }}
  .search-box:focus {{ border-color: var(--blue); }}

  .mini-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 10px; margin-bottom: 14px;
  }}
  .mini-card {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px;
  }}
  .mini-head {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
  .mini-val {{ font-size: 20px; font-weight: 700; font-variant-numeric: tabular-nums; }}
  .mini-sub {{ font-size: 11px; color: var(--muted); font-weight: 400; }}
  .mini-meta {{ font-size: 12px; color: var(--muted); margin-top: 4px; font-variant-numeric: tabular-nums; }}

  .table-wrap {{
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    overflow-x: auto;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; min-width: 780px; }}
  th {{
    text-align: left; padding: 10px 12px; font-size: 12px; color: var(--muted);
    background: var(--panel2); border-bottom: 1px solid var(--border); white-space: nowrap;
  }}
  td {{
    padding: 10px 12px; border-bottom: 1px solid var(--border);
    font-variant-numeric: tabular-nums; vertical-align: middle;
  }}
  tr:last-child td {{ border-bottom: none; }}
  tr:hover td {{ background: rgba(255,255,255,0.02); }}
  .muted {{ color: var(--muted); }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }}

  .pill {{
    display: inline-block; padding: 2px 8px; border-radius: 999px;
    font-size: 11px; font-weight: 600; white-space: nowrap;
  }}
  .pill-bet {{ background: var(--green-bg); color: var(--green); border: 1px solid rgba(16,185,129,0.35); }}
  .pill-warn {{ background: var(--amber-bg); color: var(--amber); border: 1px solid rgba(245,158,11,0.35); }}
  .pill-loss {{ background: var(--red-bg); color: var(--red); border: 1px solid rgba(244,63,94,0.35); }}
  .pill-muted {{ background: rgba(148,163,184,0.12); color: var(--muted); }}
  .pill-rule {{ background: var(--blue-bg); color: var(--blue); }}
  .pill-fwd {{ background: rgba(167,139,250,0.16); color: var(--purple); border: 1px solid rgba(167,139,250,0.35); }}

  .empty-box {{ padding: 32px 16px; text-align: center; color: var(--muted); }}
  .more-bar {{ text-align: center; padding: 12px; border-top: 1px solid var(--border); }}
  .more-btn {{
    background: var(--panel2); color: var(--blue); border: 1px solid var(--border2);
    border-radius: 8px; padding: 6px 16px; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .action-btn {{
    background: linear-gradient(135deg, #10b981, #059669);
    color: #fff; text-decoration: none; border: none; border-radius: 999px;
    padding: 6px 14px; font-size: 12px; font-weight: 700; cursor: pointer;
    display: inline-flex; align-items: center; gap: 6px;
    box-shadow: 0 2px 10px rgba(16,185,129,0.28);
  }}
  .action-btn:hover {{ filter: brightness(1.08); }}
  .log-box {{
    background: #070b14; color: #cbd5e1; border: 1px solid var(--border2);
    border-radius: 10px; padding: 14px 16px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 12px; line-height: 1.6; overflow-x: auto; white-space: pre; max-height: 560px; overflow-y: auto;
  }}
  .action-btn:disabled {{ opacity: 0.6; cursor: wait; }}
  .collect-banner {{
    display: none; background: var(--panel); border: 1px solid rgba(56,189,248,0.45);
    border-radius: 12px; padding: 12px 16px; margin-bottom: 16px; font-size: 13px;
  }}
  .collect-banner.show {{ display: block; }}
  .collect-banner-head {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; }}
  .collect-log-pre {{
    margin-top: 8px; background: #070b14; color: #cbd5e1; border-radius: 8px; padding: 8px 10px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; max-height: 140px; overflow-y: auto; white-space: pre-wrap;
  }}
  footer {{ margin-top: 24px; font-size: 12px; color: var(--muted); text-align: center; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <h1>⚽ 足球量化全自动研究看板</h1>
      <span class="ver">V4.7 · API-Football + OddsHarvester</span>
    </div>
    <div class="status-bar">
      <span class="status-pill">{_esc(web_badge)}</span>
      <span class="status-pill"><span class="dot"></span>赛程快照：{_esc(last_sync_bj)}</span>
      <span class="status-pill">API 今日剩余：<b>{_esc(api_rem_str)}</b></span>
      <span class="status-pill">{_esc(v41_badge_txt)}</span>
      {(f'<a class="status-pill" href="reports/{v43_xlsx_name}" style="color:var(--green);border-color:rgba(16,185,129,0.45)">📥 下载 V4.3 采集表</a>' if v41_xlsx_exists else '')}
      <button id="collect-btn" class="action-btn" onclick="triggerCollect()">⚡ 一键自动采集</button>
      <a class="action-btn" style="background:linear-gradient(135deg,#334155,#1e293b);color:#e2e8f0" href="{_esc(manual_action_url)}" target="_blank" rel="noopener">☁️ GitHub 主动筛选比赛</a>
    </div>
  </header>
  <div id="collect-banner" class="collect-banner">
    <div class="collect-banner-head">
      <strong id="collect-msg">就绪</strong>
      <span id="collect-meta" style="color:var(--muted);font-size:12px"></span>
    </div>
    <pre id="collect-log" class="collect-log-pre" style="display:none"></pre>
  </div>

  <section class="kpi-grid">
    <div class="{radar_card_cls}">
      <div class="kpi-label"><span>🔥 规则候选（含预命中）</span><span>{radar_total} 场已扫描</span></div>
      <div class="kpi-value {'pos' if radar_bets > 0 else ''}">{radar_bets} <span style="font-size:14px;font-weight:500;color:var(--muted)">场命中</span></div>
      <div class="kpi-sub">{radar_sub_msg}</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-label"><span>🎯 前瞻实盘 300 场验证进度</span><span>严格口径</span></div>
      <div class="kpi-value">{strict_n} <span style="font-size:14px;color:var(--muted)">/ 300</span></div>
      <div class="prog-track"><div class="prog-fill" style="width:{strict_pct:.1f}%"></div></div>
      <div class="kpi-sub">前瞻已结算 {int(fwd_perf.get('有效场次', 0))} 场 · 纯赢率 {_fmt_pct(fwd_perf.get('纯赢率_65%目标口径')) if int(fwd_perf.get('有效场次', 0)) else '—'} · 净收益 {_fmt_pnl(fwd_perf.get('累计净收益_元', 0.0)) if int(fwd_perf.get('有效场次', 0)) else '0'} 元</div>
    </div>

    <div class="kpi-card">
      <div class="kpi-label"><span>🏆 历史已结算命中（原表临盘）</span><span>{hist_cnt} 场</span></div>
      <div class="kpi-value pos">{hist_wr_str} <span style="font-size:13px;color:var(--muted);font-weight:500">纯赢率</span></div>
      <div class="kpi-sub">去走赢率 <b>{hist_exp_str}</b> · 净收益 <b class="pos">{hist_pnl_str}</b> 元 · ROI <b>{hist_roi_str}</b></div>
    </div>

    <div class="kpi-card">
      <div class="kpi-label"><span>⚖️ 前瞻 M0 概率校准 (Brier)</span><span>90分钟赛果</span></div>
      <div class="kpi-value" style="font-size:20px">P: {_fmt_num(brier_p, 4)} &nbsp; O: {_fmt_num(brier_o, 4)}</div>
      <div class="kpi-sub">数值越低校准越准 · 前瞻已封存 {len(locked_rows)} 场 · SHA-256 防篡改</div>
    </div>
  </section>

  <nav class="tabs">
    <button class="tab-btn active" onclick="switchTab('radar', this)">🔥 赛程与规则筛选 <span class="tab-count">{radar_total}</span></button>
    <button class="tab-btn" onclick="switchTab('hits', this)">🏆 历史结算（待复核） <span class="tab-count">{len(merged_hits)}</span></button>
    <button class="tab-btn" onclick="switchTab('locked', this)">🔒 前瞻封存存证账本 <span class="tab-count">{len(locked_rows)}</span></button>
    <button class="tab-btn" onclick="switchTab('audit', this)">📡 覆盖率审计与分级校准 <span class="tab-count">{len(coverage_rows)}</span></button>
    <button class="tab-btn" onclick="switchTab('logs', this)">📜 复现运行日志</button>
  </nav>

  <!-- TAB 1: 24H RADAR -->
  <section id="tab-radar" class="tab-panel active">
    <div class="toolbar"><span id="page-info"></span><div>
      <button class="f-btn" id="prev" onclick="renderRadar(page-1)">上一页</button>
      <button class="f-btn" id="next" onclick="renderRadar(page+1)">下一页</button>
    </div></div>
    <div class="toolbar">
      <div class="filter-group" id="radar-filters" style="flex-wrap:wrap">
        <button class="f-btn active" onclick="setRadarFilter('ALL', this)">全部 ({radar_total})</button>
        <button class="f-btn" onclick="setRadarFilter('NS', this)">快照未开赛 ({radar_ns})</button>
        <button class="f-btn" onclick="setRadarFilter('BET', this)">🔥 规则候选 ({radar_bets})</button>
        <button class="f-btn" onclick="setRadarFilter('PENDING', this)">🟡 待核 ({radar_pending})</button>
        <button class="f-btn" onclick="setRadarFilter('WAIT', this)">⏳ 待出赔率 ({radar_waiting})</button>
        {cause_buttons}
      </div>
      <input class="search-box" id="radar-search" placeholder="球队、联赛或比赛 ID" oninput="clearTimeout(searchTimer);searchTimer=setTimeout(renderRadar,150)" />
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>开赛时间(北京)</th>
            <th>联赛</th>
            <th>对阵</th>
            <th>强队胜率 P</th>
            <th>大2.5球概率 O</th>
            <th>中文盘口 · 港赔</th>
            <th>筛选状态</th>
            <th>候选方向与盘口</th>
            <th>判定说明</th>
          </tr>
        </thead>
        <tbody id="radar-tbody"></tbody>
      </table>
    </div>
  </section>

  <!-- TAB 2: LATEST SETTLED HITS -->
  <section id="tab-hits" class="tab-panel">
    <div class="mini-grid">{rule_cards_html}</div>
    <div class="toolbar">
      <div class="filter-group">
        <button class="f-btn active" onclick="setHitRule('ALL', this)">全部规则</button>
        <button class="f-btn" onclick="setHitRule('T1', this)">T1</button>
        <button class="f-btn" onclick="setHitRule('M1严', this)">M1严</button>
        <button class="f-btn" onclick="setHitRule('G1', this)">G1</button>
        <button class="f-btn" onclick="setHitRule('G2新', this)">G2新</button>
        <span style="width:8px"></span>
        <button class="f-btn active" onclick="setHitRes('ALL', this)">全部赛果</button>
        <button class="f-btn" onclick="setHitRes('WIN', this)">赢单</button>
        <button class="f-btn" onclick="setHitRes('LOSS', this)">输单</button>
      </div>
      <input class="search-box" id="hits-search" placeholder="搜索球队或日期..." oninput="renderHits()" />
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>时间(北京)</th>
            <th>来源</th>
            <th>对阵</th>
            <th>命中规则</th>
            <th>P / O</th>
            <th>下注方向与盘口</th>
            <th>港赔水位</th>
            <th>90分比分</th>
            <th>结算状态</th>
            <th>单注净收益(元)</th>
          </tr>
        </thead>
        <tbody id="hits-tbody"></tbody>
      </table>
      <div class="more-bar" id="hits-more-bar" style="display:none">
        <button class="more-btn" onclick="showAllHits()">展开全部历史命中记录</button>
      </div>
    </div>
  </section>

  <!-- TAB 3: FORWARD LOCKS -->
  <section id="tab-locked" class="tab-panel">
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>开赛时间(北京)</th>
            <th>联赛</th>
            <th>对阵</th>
            <th>M0 P / O</th>
            <th>亚盘来源</th>
            <th>规则判定</th>
            <th>封存方向与盘口</th>
            <th>90分赛果</th>
            <th>结算</th>
            <th>净收益</th>
            <th>SHA-256</th>
          </tr>
        </thead>
        <tbody id="locked-tbody"></tbody>
      </table>
    </div>
  </section>


  <!-- TAB 4: COVERAGE AUDIT & TIER/RULE CALIBRATION -->
  <section id="tab-audit" class="tab-panel">
    <div class="table-wrap" style="margin-bottom:16px">
      <table>
        <thead>
          <tr>
            <th>审计日期(UTC)</th><th>全部赛程</th><th>有效胜平负</th><th>直接大2.5</th>
            <th>六家全覆盖(S级)</th><th>皇冠覆盖</th><th>平博覆盖</th><th>分页完整性</th><th>配额状态</th>
          </tr>
        </thead>
        <tbody>{cov_html_rows}</tbody>
      </table>
    </div>
    <div class="mini-grid">
      <div class="table-wrap">
        <table style="min-width:320px">
          <thead><tr><th>六家覆盖等级</th><th>已结算样本</th><th>P Brier</th><th>O Brier</th></tr></thead>
          <tbody>{tier_html_rows}</tbody>
        </table>
      </div>
      <div class="table-wrap">
        <table style="min-width:320px">
          <thead><tr><th>规则分项校准</th><th>已结算样本</th><th>P Brier</th><th>O Brier</th></tr></thead>
          <tbody>{rule_cal_rows}</tbody>
        </table>
      </div>
    </div>
  </section>


  <!-- TAB 5: REPRODUCIBLE SCREENING LOG -->
  <section id="tab-logs" class="tab-panel">
    <div class="toolbar">
      <div class="filter-group">
        <a class="action-btn" href="{_esc(manual_action_url)}" target="_blank" rel="noopener">🎯 去 GitHub 立即主动筛选一次</a>
        <button class="f-btn active" onclick="copyLog()">📋 一键复制日志</button>
        <button class="f-btn" onclick="downloadLog()">📥 下载 .log 文件</button>
      </div>
      <span class="muted" style="font-size:12px">本地也可双击 screen_now_windows.bat / screen_now_mac.command 或执行 python3 auto_runner.py --screen-now</span>
    </div>
    <pre class="log-box" id="repro-log-pre">{_esc(latest_log_text)}</pre>
  </section>

  <footer>
    自动生成时间：{_esc(now_bj)} · 历史归档与前瞻实盘严格分栏隔离 · 赛果均按 90 分钟常规时间结算（不含加时与点球）
  </footer>
</div>

<script>
const RADAR_DATA = {radar_json};
const HITS_DATA = {hits_json};
const LOCKED_DATA = {locked_json};

let radarFilter = 'ALL';
let hitRule = 'ALL';
let hitRes = 'ALL';
let hitsLimit = 50;

function esc(s) {{
  return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
}}

function switchTab(id, btn) {{
  document.querySelectorAll('.tab-panel').forEach(el => el.classList.remove('active'));
  document.querySelectorAll('.tab-btn').forEach(el => el.classList.remove('active'));
  document.getElementById('tab-' + id).classList.add('active');
  btn.classList.add('active');
  if(id==='hits') renderHits();
  if(id==='locked') renderLocked();
}}

function setRadarFilter(f, btn) {{
  radarFilter = f;
  btn.parentElement.querySelectorAll('.f-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  renderRadar();
}}

function copyLog() {{
  const text = document.getElementById('repro-log-pre').textContent || '';
  if (navigator.clipboard) {{
    navigator.clipboard.writeText(text).then(() => alert('已复制页面日志摘要'));
  }}
}}
let _collectPollTimer = null;
async function triggerCollect() {{
  const btn = document.getElementById('collect-btn');
  const banner = document.getElementById('collect-banner');
  const msgEl = document.getElementById('collect-msg');
  const logEl = document.getElementById('collect-log');
  if (window.location.protocol === 'file:') {{
    banner.classList.add('show');
    msgEl.textContent = '当前为本地静态文件预览模式：请双击 start_mac.command / start_windows.bat（或运行 python3 dashboard_server.py）启动本地看板服务后点击采集。';
    return;
  }}
  if (window.location.hostname.endsWith('github.io')) {{
    banner.classList.add('show');
    msgEl.textContent = '当前为 GitHub Pages 静态托管页面：请点击右侧「☁️ GitHub 主动筛选比赛」触发云端运行，或在本地运行 python3 dashboard_server.py 启动服务后点击采集。';
    return;
  }}
  btn.disabled = true;
  btn.textContent = '⏳ 正在自动采集...';
  banner.classList.add('show');
  msgEl.textContent = '正在启动 V4.3 自动采集任务...';
  logEl.style.display = 'block';
  try {{
    const resp = await fetch('/api/collect', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{}})
    }});
    if (!resp.ok && resp.status !== 409) {{
      throw new Error('HTTP ' + resp.status);
    }}
    if (_collectPollTimer) clearInterval(_collectPollTimer);
    _collectPollTimer = setInterval(pollCollectStatus, 1200);
    await pollCollectStatus();
  }} catch (err) {{
    btn.disabled = false;
    btn.textContent = '⚡ 一键自动采集';
    msgEl.textContent = '未检测到本地采集服务：请运行 python3 dashboard_server.py 启动服务后重试 (' + err.message + ')';
  }}
}}

async function pollCollectStatus() {{
  const btn = document.getElementById('collect-btn');
  const banner = document.getElementById('collect-banner');
  const msgEl = document.getElementById('collect-msg');
  const metaEl = document.getElementById('collect-meta');
  const logEl = document.getElementById('collect-log');
  try {{
    const r = await fetch('/api/status');
    const st = await r.json();
    banner.classList.add('show');
    msgEl.textContent = st.message || '';
    metaEl.textContent = st.last_started ? ('开始: ' + st.last_started + (st.last_finished ? ' · 完成: ' + st.last_finished : '')) : '';
    if (st.log_tail && st.log_tail.length) {{
      logEl.style.display = 'block';
      logEl.textContent = st.log_tail.join('\\n');
      logEl.scrollTop = logEl.scrollHeight;
    }}
    if (!st.running) {{
      if (_collectPollTimer) {{ clearInterval(_collectPollTimer); _collectPollTimer = null; }}
      btn.disabled = false;
      btn.textContent = '⚡ 一键自动采集';
      if (st.last_status === 'success') {{
        msgEl.textContent = '✅ ' + (st.message || '采集完成！') + ' 即将自动刷新看板...';
        setTimeout(() => window.location.reload(), 1200);
      }}
    }}
  }} catch (e) {{
    if (_collectPollTimer) {{ clearInterval(_collectPollTimer); _collectPollTimer = null; }}
    btn.disabled = false;
    btn.textContent = '⚡ 一键自动采集';
  }}
}}

function downloadLog() {{
  const text = document.getElementById('repro-log-pre').textContent || '';
  const blob = new Blob([text], {{ type: 'text/plain;charset=utf-8' }});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'football_screen_repro.log';
  a.click();
}}

function setHitRule(r, btn) {{
  hitRule = r;
  hitsLimit = 50;
  const grp = btn.parentElement.querySelectorAll('.f-btn');
  for (let i = 0; i < 5; i++) grp[i].classList.remove('active');
  btn.classList.add('active');
  renderHits();
}}

function setHitRes(r, btn) {{
  hitRes = r;
  hitsLimit = 50;
  const grp = btn.parentElement.querySelectorAll('.f-btn');
  for (let i = 5; i < grp.length; i++) grp[i].classList.remove('active');
  btn.classList.add('active');
  renderHits();
}}

function showAllHits() {{
  hitsLimit = 99999;
  renderHits();
}}

function signalPill(sig) {{
  if (sig.includes('可下注') || sig.includes('预命中')) return `<span class="pill pill-bet">${{esc(sig)}}</span>`;
  if (sig.includes('待核')) return `<span class="pill pill-warn">${{esc(sig)}}</span>`;
  return `<span class="pill pill-muted">${{esc(sig)}}</span>`;
}}

function resultPill(res) {{
  if (res === '全赢' || res === '赢半') return `<span class="pill pill-bet">${{esc(res)}}</span>`;
  if (res === '全输' || res === '输半') return `<span class="pill pill-loss">${{esc(res)}}</span>`;
  if (res === '走' || res === '走水') return `<span class="pill pill-warn">${{esc(res)}}</span>`;
  return `<span class="pill pill-muted">${{esc(res)}}</span>`;
}}

let page=0, searchTimer;
function renderRadar(target=0) {{
  const q = (document.getElementById('radar-search').value || '').trim().toLowerCase();
  const list = RADAR_DATA.filter(r => {{
    if (['CROWN','PIN','P','O','OTHER'].includes(radarFilter) && r.blocker!==radarFilter) return false;
    if (radarFilter === 'NS' && r.status !== 'NS') return false;
    if (radarFilter === 'BET' && !(r.signal.includes('可下注') || r.signal.includes('预命中'))) return false;
    if (radarFilter === 'PENDING' && !r.signal.includes('待核')) return false;
    if (radarFilter === 'WAIT' && !r.signal.includes('待出赔率')) return false;
    if (q && !(String(r.fid).includes(q) || r.cn.toLowerCase().includes(q) || r.lg.toLowerCase().includes(q) || r.match.toLowerCase().includes(q) || r.league.toLowerCase().includes(q))) return false;
    return true;
  }});
  const tb = document.getElementById('radar-tbody');
  const pages=Math.ceil(list.length/40);
  page=Math.max(0, Math.min(target,pages-1));
  document.getElementById('page-info').textContent = '共 '+list.length+' 场 · '+(pages?page+1:0)+' / '+pages+' 页 · 北京时间 · 港赔水位 · 待核按首个缺项分类，未计入候选 · 首采不代表初盘';
  document.getElementById('prev').disabled=page===0;
  document.getElementById('next').disabled=page+1>=pages;
  if (!list.length) {{
    tb.innerHTML = `<tr><td colspan="9" class="empty-box">${{RADAR_DATA.length?'没有符合条件的比赛，请切换到全部或清空搜索':'暂无赛程快照，请检查 GitHub Actions 采集日志和 API 配额'}}</td></tr>`;
    return;
  }}
  tb.innerHTML = list.slice(page*40,page*40+40).map(r => {{
    const betStr = r.rule ? `<span class="pill pill-rule">${{esc(r.rule)}}</span> <b>${{esc(r.selection)}}</b> ${{r.hk ? '@' + esc(r.hk) : ''}}` : '<span class="muted">—</span>';
    const market=(label,line,water)=>line==='—'?'':`<div style="white-space:nowrap"><b>${{label}} ${{esc(line)}}</b><br><span style="color:var(--green)">${{esc(water)}}</span></div>`;
    const asianStr = [market('皇冠',r.ah,r.ah_w),market('皇冠大小',r.ct,r.ct_w),market('平博大小',r.pt,r.pt_w)].join('') || '—';
    return `<tr>
      <td class="mono">${{esc(r.bj_time)}}</td>
      <td title="${{esc(r.league)}}">${{esc(r.lg)}}</td>
      <td><b title="${{esc(r.match)}}">${{esc(r.cn)}}</b> <span class="muted" style="font-size:11px">${{esc(r.cn_status)}} · #${{esc(r.fid)}}</span></td>
      <td>${{esc(r.p)}} <span class="muted">${{esc(r.fav)}}</span></td>
      <td>${{esc(r.o)}}</td>
      <td class="muted" style="font-size:12px">${{asianStr}}</td>
      <td>${{signalPill(r.signal)}}<div class="muted" style="font-size:11px">${{esc(r.detail)}}</div></td>
      <td>${{betStr}}</td>
      <td class="muted" style="font-size:12px">${{esc(r.reason)}}</td>
    </tr>`;
  }}).join('');
}}

function renderHits() {{
  const q = (document.getElementById('hits-search').value || '').trim().toLowerCase();
  const filtered = HITS_DATA.filter(m => {{
    if (hitRule !== 'ALL' && m.rule !== hitRule) return false;
    if (hitRes === 'WIN' && !(m.res === '全赢' || m.res === '赢半')) return false;
    if (hitRes === 'LOSS' && !(m.res === '全输' || m.res === '输半')) return false;
    if (q && !(m.match.toLowerCase().includes(q) || m.bj_time.toLowerCase().includes(q) || m.rule.toLowerCase().includes(q))) return false;
    return true;
  }});
  const shown = filtered.slice(0, hitsLimit);
  const tb = document.getElementById('hits-tbody');
  if (!shown.length) {{
    tb.innerHTML = `<tr><td colspan="10" class="empty-box">暂无匹配的结算命中记录</td></tr>`;
  }} else {{
    tb.innerHTML = shown.map(m => {{
      const srcPill = m.is_fwd ? `<span class="pill pill-fwd">前瞻实盘</span>` : `<span class="pill pill-muted">历史归档</span>`;
      const pnlCls = m.pnl > 0 ? 'pos' : (m.pnl < 0 ? 'neg' : 'muted');
      return `<tr>
        <td class="mono">${{esc(m.bj_time)}}</td>
        <td>${{srcPill}}</td>
        <td><b>${{esc(m.match)}}</b></td>
        <td><span class="pill pill-rule">${{esc(m.rule)}}</span></td>
        <td class="muted">${{esc(m.p)}} / ${{esc(m.o)}}</td>
        <td><b>${{esc(m.dir)}}</b></td>
        <td class="mono">${{esc(m.hk)}}</td>
        <td class="mono"><b>${{esc(m.score)}}</b></td>
        <td>${{resultPill(m.res)}}</td>
        <td class="mono ${{pnlCls}}"><b>${{esc(m.pnl_str)}}</b></td>
      </tr>`;
    }}).join('');
  }}
  const moreBar = document.getElementById('hits-more-bar');
  moreBar.style.display = filtered.length > shown.length ? 'block' : 'none';
  if (filtered.length > shown.length) {{
    moreBar.querySelector('button').textContent = `展开全部 ${{filtered.length}} 场历史命中记录（当前显示最新 ${{shown.length}} 场）`;
  }}
}}

function renderLocked() {{
  const tb = document.getElementById('locked-tbody');
  if (!LOCKED_DATA.length) {{
    tb.innerHTML = `<tr><td colspan="11" class="empty-box">尚无前瞻赛前封存记录，系统将在比赛开赛前 30–180 分钟自动执行不可篡改锁单</td></tr>`;
    return;
  }}
  tb.innerHTML = LOCKED_DATA.map(r => `<tr>
    <td class="mono">${{esc(r.bj_time)}}</td>
    <td title="${{esc(r.league)}}">${{esc(r.lg)}}</td>
    <td><b title="${{esc(r.match)}}">${{esc(r.cn)}}</b></td>
    <td class="muted">${{esc(r.p)}} / ${{esc(r.o)}}</td>
    <td><span class="pill pill-muted">${{esc(r.asian_tag)}}</span></td>
    <td>${{r.status === '命中' ? `<span class="pill pill-bet">${{esc(r.rule)}}</span>` : `<span class="pill pill-muted">${{esc(r.status)}}</span>`}}</td>
    <td><b>${{esc(r.bet)}}</b></td>
    <td class="mono">${{esc(r.score)}}</td>
    <td>${{resultPill(r.state)}}</td>
    <td class="mono">${{esc(r.pnl_str)}}</td>
    <td class="mono muted">${{esc(r.sha)}}</td>
  </tr>`).join('');
}}

renderRadar();
if(location.hostname.endsWith('github.io')) document.getElementById('collect-btn').hidden=true;
</script>
</body>
</html>
"""

    dash_path = rep_dir / "dashboard_report.html"
    def publish(path):
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
            tmp.write(html_doc)
        Path(tmp.name).chmod(0o644)
        Path(tmp.name).replace(path)
    publish(dash_path)
    if root_index_html:
        publish(Path(root_index_html))


    excel_path = rep_dir / "daily_research_report.xlsx"
    excel_written = None
    try:
        import openpyxl
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "赛程雷达"
        ws1.append(["开赛时间(北京)", "联赛", "对阵", "状态", "M0胜率P", "M0大2.5", "皇冠初让", "皇冠初大小", "平博初大小", "下注信号", "规则", "方向", "盘口", "水位", "说明"])
        for r in radar_rows:
            ws1.append([
                _to_bj_time(r.get("kickoff_iso")), r.get("league_name"), r.get("match_name"), r.get("status_short"),
                r.get("m0_prop_P"), r.get("m0_prop_O25"), r.get("crown_init_h"), r.get("crown_init_t"), r.get("pin_init_t"),
                r.get("bet_signal"), r.get("rule_code"), r.get("bet_side"), r.get("exec_bet_line"), r.get("exec_hk_odds"), r.get("rule_reason"),
            ])

        ws2 = wb.create_sheet("前瞻封存与临盘账本")
        ws2.append(["锁单ID", "开赛时间(北京)", "联赛", "对阵", "生命周期状态", "初盘等级(皇冠/平博)", "六家等级", "规则状态", "命中规则", "方向", "执行盘口", "执行水位", "执行来源", "90分比分", "结算状态", "净收益(元)"])
        for r in locked_rows:
            ws2.append([
                r.get("lock_id"), _to_bj_time(r.get("kickoff_iso")), r.get("league_name"), r.get("match_name"),
                r.get("lifecycle_state"), f"{r.get('opening_evidence_grade')}/{r.get('pin_opening_grade')}",
                r.get("quality_tier_6books"), r.get("rule_status"), r.get("rule_code"), r.get("bet_side"),
                r.get("exec_bet_line"), r.get("exec_hk_odds"), r.get("exec_odds_source"),
                f"{r['home_goals_90m']}-{r['away_goals_90m']}" if r.get("home_goals_90m") is not None else "",
                r.get("state_label"), r.get("net_pnl"),
            ])

        ws3 = wb.create_sheet("每日API覆盖率审计")
        ws3.append(["审计日期", "全部赛程", "胜平负有效", "直接大2.5", "六家全覆盖", "皇冠覆盖", "平博覆盖", "分页完整", "截断页数", "配额受限"])
        for c in coverage_rows:
            ws3.append([c["audit_date"], c["total_fixtures"], c["with_1x2"], c["with_direct_o25"], c["with_all6_books"], c["with_crown"], c["with_pinnacle"], "是" if c["pagination_complete"] else "否", c["truncated_pages"], c["quota_skipped"]])

        ws4 = wb.create_sheet("分级与分规则校准")
        ws4.append(["维度", "分组", "已结算样本", "P Brier", "O Brier"])
        for t in tier_cal:
            ws4.append(["六家覆盖等级", t["tier"], t["n"], t["brier_p"], t["brier_o"]])
        for rc in rule_cal:
            ws4.append(["规则分项", rc["rule"], rc["n"], rc["brier_p"], rc["brier_o"]])

        ws5 = wb.create_sheet("历史274场归档")
        ws5.append(["北京时间", "对阵", "规则", "P", "O", "方向", "盘口", "水位", "比分", "结果", "净收益"])
        for m in hist_matches:
            ws5.append([m.get("beijing_time"), m.get("match_name"), m.get("rule"), m.get("p"), m.get("o"), m.get("direction"), m.get("line"), m.get("hk_odds"), m.get("score"), m.get("result"), m.get("net_pnl")])

        wb.save(excel_path)
        excel_written = str(excel_path)
    except Exception:
        excel_written = None

    return {
        "dashboard_html": str(dash_path),
        "excel_report": excel_written,
        "root_index_html": str(root_index_html) if root_index_html else None,
        "radar_csv": str(radar_csv),
        "locked_csv": str(locked_csv),
        "settled_csv": str(settled_csv),
        "radar_24h_total": radar_total,
        "radar_24h_bets": radar_bets,
        "historical_hits_count": len(hist_matches),
        "total_locked": len(locked_rows),
        "total_settled_matches": len(settled_rows),
        "settled_triggered_bets": int(fwd_perf.get("有效场次", 0)),
        "strict_crown_settled_bets": int(strict_perf.get("有效场次", 0)),
        "brier_p": brier_p,
        "brier_o": brier_o,
    }
