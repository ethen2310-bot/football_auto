#!/usr/bin/env python3
"""V4.3 回归测试套件：覆盖 Tasks 01-10（全场/半场隔离、白名单/ID、禁代下载时间、临盘完整性、KeyError修复、G3/P2>=2家门槛与跨轮、冲突隔离、时间粒度、H/T分列）。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import openpyxl

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backfill_odds_crawler as boc


def make_test_xl(path: Path, ko_bj: str = "2026-12-16 04:00:00", home: str = "阿森纳", away: str = "切尔西") -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "全部比赛"
    ws.append(["时间", "赛事", "对阵", "比分"])
    ws.append([ko_bj, "英超", f"{home} VS {away}", ""])
    wb.save(path)


def run_all() -> None:
    tdir = Path(__file__).resolve().parent.parent / "intermediate" / "v43_tests"
    if tdir.exists():
        shutil.rmtree(tdir)
    tdir.mkdir(parents=True)

    now_bj = datetime(2026, 12, 15, 3, 45, 0)
    now_utc = now_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    ko_bj = datetime(2026, 12, 15, 4, 0, 0)
    ts_2m = (now_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    dl_1m = (now_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    checked_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------
    # Tasks 01 & 02: 全场 vs 半场/单队/角球隔离 + 官方 ID/白名单
    # ------------------------------------------------------------------
    apifb_item = {
        "bookmakers": [
            {
                "name": "Pinnacle",
                "bets": [
                    {
                        "name": "Goals Over/Under First Half",
                        "values": [
                            {"value": "Over 2.5", "odd": "3.10"},
                            {"value": "Under 2.5", "odd": "1.35"},
                        ],
                    },
                    {
                        "name": "Total - Home Goals Over/Under",
                        "values": [
                            {"value": "Over 2.5", "odd": "2.80"},
                            {"value": "Under 2.5", "odd": "1.42"},
                        ],
                    },
                    {
                        "name": "Asian Handicap First Half",
                        "values": [
                            {"value": "Home -0.5", "odd": "2.05"},
                            {"value": "Away +0.5", "odd": "1.82"},
                        ],
                    },
                    {
                        "id": 99,
                        "name": "Goals Over/Under",  # ID mismatch must be rejected
                        "values": [
                            {"value": "Over 2.5", "odd": "9.99"},
                            {"value": "Under 2.5", "odd": "9.99"},
                        ],
                    },
                ],
            }
        ]
    }
    g_bad, m1x2_bad, mou_bad = boc._parse_apifb_bookmakers_atomic(apifb_item, phase="OPEN")
    assert not g_bad and not mou_bad, f"Task 01/02 failed: half-time/team/bad-id market leaked into FT: {g_bad}, {mou_bad}"

    # Valid official full-time markets (with IDs)
    apifb_good = {
        "bookmakers": [
            {
                "name": "Pinnacle",
                "bets": [
                    {
                        "id": 5,
                        "name": "Goals Over/Under",
                        "values": [
                            {"value": "Over 2.75", "odd": "1.92"},
                            {"value": "Under 2.75", "odd": "1.94"},
                        ],
                    },
                    {
                        "id": 4,
                        "name": "Asian Handicap",
                        "values": [
                            {"value": "Home -0.5", "odd": "1.90"},
                            {"value": "Away +0.5", "odd": "1.96"},
                        ],
                    },
                ],
            }
        ]
    }
    g_good, _, _ = boc._parse_apifb_bookmakers_atomic(apifb_good, phase="OPEN")
    assert g_good["PIN_OPEN_MAIN_OU"]["PIN_MAIN_OU_LINE"] == 2.75
    assert g_good["PIN_OPEN_AH"]["PIN_OPEN_AH"] == -0.5

    # ------------------------------------------------------------------
    # Tasks 03, 04, 05, 08, 09: T-15 校验
    # ------------------------------------------------------------------
    db_t15 = tdir / "t15_v43.sqlite"
    ledger = boc.PrematchSnapshotLedger(db_t15)
    mk1 = "2026-12-15 04:00|阿森纳|切尔西"
    ledger.ensure_registered(mk1, "Arsenal vs Chelsea", "2026-12-15 04:00", "COLLECTING", now_utc - timedelta(hours=12))

    # Task 03: Missing downloaded_utc must NOT fallback to checked_utc_iso
    ok_nodl, _, msg_nodl = boc.process_t15_incremental_markets(
        ledger=ledger, mkey=mk1, kickoff_bj=ko_bj, now_utc=now_utc, max_t15_quote_age_min=30.0,
        t15_source_cands=[{
            "kind": "oddspapi_t15", "downloaded_utc": "", "provider_quote_utc": ts_2m,
            "groups": {"B365_1X2": {"B365CH": 2.10, "B365CD": 3.20, "B365CA": 3.60}},
            "group_quote_utc": {"B365_1X2": ts_2m},
            "meta": {"source_tag": "OddsPapi-T15"},
        }],
        checked_utc_iso=checked_iso,
    )
    assert not ok_nodl and "缺少实际下载时间戳" in msg_nodl, f"Task 03 failed: {ok_nodl}, {msg_nodl}"

    # Task 04: Incomplete 1X2 (missing draw & away) must NOT lock
    ok_inc, _, msg_inc = boc.process_t15_incremental_markets(
        ledger=ledger, mkey=mk1, kickoff_bj=ko_bj, now_utc=now_utc, max_t15_quote_age_min=30.0,
        t15_source_cands=[{
            "kind": "oddspapi_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
            "groups": {"B365_1X2": {"B365CH": 2.00}},
            "group_quote_utc": {"B365_1X2": ts_2m},
            "meta": {"source_tag": "OddsPapi-T15"},
        }],
        checked_utc_iso=checked_iso,
    )
    assert not ok_inc and "盘口赔率不完整" in msg_inc, f"Task 04 failed: {ok_inc}, {msg_inc}"

    # Task 05 & 09: Partial g_ts_map missing B365_1X2 must NOT raise KeyError; PIN_CLOSE_MAIN_OU locks with PROVIDER_SNAPSHOT
    ok_part, _, msg_part = boc.process_t15_incremental_markets(
        ledger=ledger, mkey=mk1, kickoff_bj=ko_bj, now_utc=now_utc, max_t15_quote_age_min=30.0,
        t15_source_cands=[{
            "kind": "apifb_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
            "time_granularity": "PROVIDER_SNAPSHOT",
            "groups": {
                "B365_1X2": {"B365CH": 2.10, "B365CD": 3.20, "B365CA": 3.60},
                "PIN_CLOSE_MAIN_OU": {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.95},
            },
            "group_quote_utc": {"PIN_CLOSE_MAIN_OU": ts_2m},  # B365_1X2 intentionally omitted!
            "meta": {"source_tag": "API-FB-T15"},
        }],
        checked_utc_iso=checked_iso,
    )
    assert ok_part, f"Task 05 failed: {msg_part}"
    ev_rows = ledger.conn.execute(
        "SELECT bookmaker, market, verified, reject_reason, time_granularity FROM t15_market_evidence WHERE match_key = ?",
        (mk1,),
    ).fetchall()
    ev_d = {(b, m): (v, rr, tg) for b, m, v, rr, tg in ev_rows}
    assert ev_d[("Bet365", "1X2")][0] == 0 and "缺少供应商报价时间戳" in ev_d[("Bet365", "1X2")][1], f"Task 05 B365 reject mismatch: {ev_d}"
    assert ev_d[("Pinnacle", "CLOSE_OU")][0] == 1 and ev_d[("Pinnacle", "CLOSE_OU")][2] == "PROVIDER_SNAPSHOT", f"Task 09 granularity mismatch: {ev_d}"

    # Task 08: Conflicting quotes in the same tick for Bet365 1X2 must be quarantined in t15_market_conflicts
    ok_conf, _, msg_conf = boc.process_t15_incremental_markets(
        ledger=ledger, mkey=mk1, kickoff_bj=ko_bj, now_utc=now_utc, max_t15_quote_age_min=30.0,
        t15_source_cands=[
            {
                "kind": "oddspapi_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
                "groups": {"B365_1X2": {"B365CH": 2.00, "B365CD": 3.40, "B365CA": 3.80}},
                "group_quote_utc": {"B365_1X2": ts_2m},
                "meta": {"source_tag": "SourceA"},
            },
            {
                "kind": "apifb_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
                "groups": {"B365_1X2": {"B365CH": 3.00, "B365CD": 3.40, "B365CA": 3.80}},
                "group_quote_utc": {"B365_1X2": ts_2m},
                "meta": {"source_tag": "SourceB"},
            },
        ],
        checked_utc_iso=checked_iso,
    )
    assert not ok_conf and "冲突" in msg_conf, f"Task 08 failed: {ok_conf}, {msg_conf}"
    conf_row = ledger.conn.execute("SELECT conflict_reason, quotes_json FROM t15_market_conflicts WHERE match_key = ? AND bookmaker = 'Bet365' AND market = '1X2'", (mk1,)).fetchone()
    assert conf_row is not None and "冲突" in conf_row[0], f"Task 08 conflict table not recorded: {conf_row}"
    ledger.close()

    # ------------------------------------------------------------------
    # Tasks 06, 07, 10: G3/P2 >= 2家门槛 + 跨轮检查 + H/T 分别保存
    # ------------------------------------------------------------------
    # 1-bookie G3 must NOT hit or be usable
    p_1book = {
        "devig_P": 0.75, "devig_O25": 0.60, "devig_fav": "主队",
        "prob_basis": "M0(1X2:1/6, OU:1/6)",
        "CROWN_INIT_H": -1.00, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94,
        "CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90,
        "PIN_OPEN_AH": -0.50, "PIN_OPEN_AHH": 1.90, "PIN_OPEN_AHA": 1.95,
    }
    rg_1b = boc.compute_research_group_rules(dict(p_1book), {"crown_init_ah_verified": True, "crown_init_ou_verified": True, "pin_init_ah_verified": True})
    assert "未达M0≥2家" in rg_1b["g3_verdict"] and not rg_1b["g3_usable"], f"Task 06 G3 1-bookie failed: {rg_1b}"
    assert "未达M0≥2家" in rg_1b["p2_verdict"] and not rg_1b["p2_usable"], f"Task 06 P2 1-bookie failed: {rg_1b}"
    assert rg_1b["prob_grade"] == "D"

    # Cross-round block on G3
    p_2book = dict(p_1book, prob_basis="M0(1X2:2/6, OU:2/6)")
    rg_cr = boc.compute_research_group_rules(dict(p_2book), {"crown_init_ah_verified": True, "crown_init_ou_verified": True, "pin_init_ah_verified": True}, cross_round_blocks={"crown_init_ah": True})
    assert "跨轮次" in rg_cr["g3_verdict"] and not rg_cr["g3_usable"], f"Task 07 G3 cross-round failed: {rg_cr}"

    # Task 10: run_pipeline freezes G3 with ah_line=-1.00 and ou_line=2.75 separately
    xl_g3 = tdir / "g3_ht.xlsx"
    make_test_xl(xl_g3, ko_bj="2026-12-16 04:00:00")
    db_g3 = tdir / "g3_ht.sqlite"
    tmap = tdir / "tmap.json"
    tmap.write_text(json.dumps({"阿森纳": "Arsenal", "切尔西": "Chelsea"}), encoding="utf-8")

    f_bj = datetime(2026, 12, 15, 4, 0, 0)
    f_utc = f_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    f_ts = (f_utc - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    orig_dl, orig_parse, orig_crown = boc.download_prematch_files, boc.parse_fd_csv_files, boc.load_manual_crown_csv
    boc.download_prematch_files = lambda cd, ttl_hours=2.0, force=False: ([{"kind": "prematch_euro", "code": "E0", "path": Path("d"), "status": "FRESH_DOWNLOAD", "sha256": "g3s", "downloaded_utc": f_ts}], 1)
    boc.parse_fd_csv_files = lambda fm, min_date=None, max_date=None: [{
        "kind": "prematch_euro", "is_prematch": True, "is_euro": True, "code": "E0",
        "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
        "home": "Arsenal", "away": "Chelsea", "score": None,
        "source_sha256": "g3s", "provider_quote_utc": f_ts, "downloaded_utc": f_ts, "cache_status": "FRESH_DOWNLOAD",
        "meta": {"source_tag": "FD:E0", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
        "groups": {}, "group_verifications": {},
        "m0_1x2": {"Bet365": (1.28, 5.5, 9.5), "Pinnacle": (1.29, 5.6, 9.6)},
        "m0_ou25": {"Bet365": (1.90, 1.90), "Pinnacle": (1.92, 1.92)},
    }]
    boc.load_manual_crown_csv = lambda cp, now_utc=None, min_opening_lead_hours=12.0: [{
        "kind": "manual_crown", "is_prematch": True, "is_euro": True, "code": "CROWN",
        "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
        "home": "Arsenal", "away": "Chelsea", "score": None,
        "source_sha256": "cg3s", "provider_quote_utc": f_ts, "downloaded_utc": f_ts, "cache_status": "FRESH_DOWNLOAD",
        "meta": {"source_tag": "CrownCSV", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
        "groups": {
            "CROWN_INIT_AH": {"CROWN_INIT_H": -1.00, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94},
            "CROWN_INIT_OU": {"CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90},
        },
        "group_verifications": {"crown_init_ah_verified": (True, "CrownCSV"), "crown_init_ou_verified": (True, "CrownCSV")},
        "m0_1x2": {}, "m0_ou25": {},
    }]

    boc.run_pipeline(xl_g3, tdir / "g3_out.xlsx", tdir / "cache", tmap, db_g3, now_bj_override=f_bj)
    c3 = sqlite3.connect(db_g3)
    row_g3 = c3.execute("SELECT verdict, ah_line, ou_line, n_1x2_books, prob_grade FROM research_rule_snapshots WHERE rule_code = 'G3'").fetchone()
    c3.close()
    assert row_g3 is not None and "G3命中" in row_g3[0], f"Task 10 G3 not frozen: {row_g3}"
    assert abs(row_g3[1] - (-1.00)) < 1e-6 and abs(row_g3[2] - 2.75) < 1e-6, f"Task 10 ah_line/ou_line mismatch: {row_g3}"
    assert row_g3[3] == 2 and row_g3[4] == "C", f"Task 06/10 n_1x2_books/prob_grade mismatch: {row_g3}"

    boc.download_prematch_files, boc.parse_fd_csv_files, boc.load_manual_crown_csv = orig_dl, orig_parse, orig_crown
    print("ALL V4.3 REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    run_all()
