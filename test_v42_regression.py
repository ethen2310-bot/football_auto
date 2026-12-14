#!/usr/bin/env python3
"""V4.2 回归测试套件：覆盖 Tasks 01-09（OddsPapi 6-tuple、API-FB 分公司归档、增量 T-15 补齐、G3/P2 独立冻结、无逐公司时间戳拒绝）。"""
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


def make_test_xl(path: Path, ko_bj: str = "2026-12-15 04:00:00", home: str = "阿森纳", away: str = "切尔西") -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "全部比赛"
    ws.append(["时间", "赛事", "对阵", "比分"])
    ws.append([ko_bj, "英超", f"{home} VS {away}", ""])
    wb.save(path)


def run_all() -> None:
    tdir = Path(__file__).resolve().parent.parent / "intermediate" / "v42_tests"
    if tdir.exists():
        shutil.rmtree(tdir)
    tdir.mkdir(parents=True)

    now_bj = datetime(2026, 12, 15, 3, 45, 0)
    now_utc = now_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    ts_2m = (now_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    dl_1m = (now_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # ------------------------------------------------------------------
    # (c) Task 09: OddsPapi 缺失逐公司时间戳时，严禁借用顶层 updatedAt
    # ------------------------------------------------------------------
    odds_no_ts = {
        "updatedAt": ts_2m,
        "bookmakerOdds": {
            "pinnacle": {
                "markets": {
                    "10100": {
                        "marketActive": True,
                        "outcomes": {
                            "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/over", "mainLine": True}}},
                            "2": {"players": {"0": {"active": True, "price": 1.95, "bookmakerOutcomeId": "2.75/under", "mainLine": True}}},
                        },
                    }
                }
            },
        },
    }
    _, _, _, _, g_ts_nt = boc._parse_oddspapi_odds_payload_detailed(odds_no_ts, {}, phase="T15")
    assert g_ts_nt.get("PIN_CLOSE_MAIN_OU", "") == "", f"Task 09 failed: borrowed top-level updatedAt -> {g_ts_nt}"

    # ------------------------------------------------------------------
    # (a) Task 01 & (b) Tasks 02-06:
    #   Round 1: API-Football T-15 返回 Pinnacle O/U 2.75 (1.90/1.95)
    #            -> 严格归档为 ("Pinnacle", "CLOSE_OU")，绝不误归为 ("Bet365", "1X2")
    #   Round 2: run_t15_closing_only_tick() 返回 OddsPapi 6-tuple + API-FB Bet365 1X2 (2.10/3.20/3.60)
    #            -> 无 ValueError，且增量补齐 ("Bet365", "1X2") 并保留 ("Pinnacle", "CLOSE_OU")
    # ------------------------------------------------------------------
    db_t15 = tdir / "t15_inc.sqlite"
    tmap = tdir / "tmap.json"
    tmap.write_text(json.dumps({"阿森纳": "Arsenal", "切尔西": "Chelsea"}), encoding="utf-8")

    # Seed initial snapshot with apifb_fixture_id & oddspapi_fixture_id
    ledger = boc.PrematchSnapshotLedger(db_t15)
    mkey = "2026-12-15 04:00|阿森纳|切尔西"
    ledger.ensure_registered(
        match_key=mkey,
        en_match="Arsenal vs Chelsea",
        kickoff_bj="2026-12-15 04:00",
        initial_state="COLLECTING",
        checked_utc=now_utc - timedelta(hours=24),
    )
    ledger.conn.execute(
        "UPDATE prematch_snapshots SET apifb_fixture_id = ?, oddspapi_fixture_id = ? WHERE match_key = ?",
        ("99901", "op-99901", mkey),
    )
    ledger.conn.commit()
    ledger.close()

    orig_op_t15 = boc.fetch_oddspapi_single_fixture_t15
    orig_af_t15 = boc.fetch_apifootball_single_fixture_t15

    tick_stage = {"round": 1}

    def mock_op_t15(api_key, fixture_id, cache_dir):
        if tick_stage["round"] == 1:
            return None
        # Round 2: return 6-tuple with Bet365 OU 2.5
        return (
            {"B365C>2.5": 1.85, "B365C<2.5": 1.95},
            "op_sha_r2",
            ts_2m,
            dl_1m,
            {"B365_CLOSE_OU25": {"B365C>2.5": 1.85, "B365C<2.5": 1.95}},
            {"B365_CLOSE_OU25": ts_2m},
        )

    def mock_af_t15(api_key, fixture_id, quota):
        if tick_stage["round"] == 1:
            # Round 1: Only Pinnacle O/U 2.75
            return (
                {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.95},
                "af_sha_r1",
                ts_2m,
                dl_1m,
                {"PIN_CLOSE_MAIN_OU": {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.95}},
                {"PIN_CLOSE_MAIN_OU": ts_2m},
            )
        # Round 2: Bet365 1X2
        return (
            {"B365CH": 2.10, "B365CD": 3.20, "B365CA": 3.60},
            "af_sha_r2",
            ts_2m,
            dl_1m,
            {"B365_1X2": {"B365CH": 2.10, "B365CD": 3.20, "B365CA": 3.60}},
            {"B365_1X2": ts_2m},
        )

    boc.fetch_oddspapi_single_fixture_t15 = mock_op_t15
    boc.fetch_apifootball_single_fixture_t15 = mock_af_t15

    # Round 1 tick
    trig1 = boc.run_t15_closing_only_tick(
        snapshot_db_path=db_t15,
        api_football_key="dummy_af_key",
        oddspapi_key="dummy_op_key",
        cache_dir=tdir / "cache",
        now_utc_override=now_utc,
    )
    assert trig1 == 1, f"Round 1 tick should lock 1 match, got {trig1}"

    conn = sqlite3.connect(db_t15)
    ev1 = conn.execute(
        "SELECT bookmaker, market, line_val, odds_home, odds_away, odds_draw, verified FROM t15_market_evidence WHERE match_key = ?",
        (mkey,),
    ).fetchall()
    ev1_map = {(b, m): (lv, oh, oa, od, v) for b, m, lv, oh, oa, od, v in ev1}
    assert ("Pinnacle", "CLOSE_OU") in ev1_map and ev1_map[("Pinnacle", "CLOSE_OU")][4] == 1, f"Expected Pinnacle CLOSE_OU locked, got {ev1_map}"
    assert ("Bet365", "1X2") not in ev1_map, f"Pinnacle OU MUST NOT be misfiled as Bet365 1X2! got {ev1_map}"
    conn.close()

    # Round 2 tick (tests 6-tuple unpack on OddsPapi AND incremental completion of Bet365 1X2)
    tick_stage["round"] = 2
    trig2 = boc.run_t15_closing_only_tick(
        snapshot_db_path=db_t15,
        api_football_key="dummy_af_key",
        oddspapi_key="dummy_op_key",
        cache_dir=tdir / "cache",
        now_utc_override=now_utc + timedelta(minutes=1),
    )
    assert trig2 == 1, f"Round 2 tick should incrementally complete match, got {trig2}"

    conn = sqlite3.connect(db_t15)
    ev2 = conn.execute(
        "SELECT bookmaker, market, line_val, odds_home, odds_away, odds_draw, verified FROM t15_market_evidence WHERE match_key = ?",
        (mkey,),
    ).fetchall()
    ev2_map = {(b, m): (lv, oh, oa, od, v) for b, m, lv, oh, oa, od, v in ev2}
    assert ev2_map[("Pinnacle", "CLOSE_OU")][1] == 1.90, "Pinnacle CLOSE_OU must be preserved"
    assert ev2_map[("Bet365", "1X2")][1] == 2.10, f"Bet365 1X2 should complete on Round 2: {ev2_map}"
    assert ev2_map[("Bet365", "OU25")][1] == 1.85, f"OddsPapi 6-tuple B365 CLOSE_OU25 should complete: {ev2_map}"
    t15_pl = json.loads(conn.execute("SELECT t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (mkey,)).fetchone()[0])
    assert t15_pl.get("PIN_CLOSE_OU_LINE") == 2.75 and t15_pl.get("B365CH") == 2.10 and t15_pl.get("B365C>2.5") == 1.85, f"t15_payload_json mismatch: {t15_pl}"
    conn.close()

    boc.fetch_oddspapi_single_fixture_t15 = orig_op_t15
    boc.fetch_apifootball_single_fixture_t15 = orig_af_t15

    # ------------------------------------------------------------------
    # (d) Task 08: G3 与 P2 独立冻结（含未命中冻结，且二次不覆盖）
    # ------------------------------------------------------------------
    xl_rg = tdir / "rg.xlsx"
    make_test_xl(xl_rg, ko_bj="2026-12-16 04:00:00")
    db_rg = tdir / "rg.sqlite"

    orig_dl = boc.download_prematch_files
    orig_parse = boc.parse_fd_csv_files
    orig_crown = boc.load_manual_crown_csv

    rg_stage = {"step": 1}
    f_bj = datetime(2026, 12, 15, 4, 0, 0)
    f_utc = f_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    f_ts = (f_utc - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def mock_dl_rg(cache_dir, ttl_hours=2.0, force=False):
        return [{"kind": "prematch_euro", "code": "E0", "path": Path("dummy"), "status": "FRESH_DOWNLOAD", "sha256": f"rg{rg_stage['step']}", "downloaded_utc": f_ts}], 1

    def mock_parse_rg(file_metas, min_date, max_date):
        # Round 1: P=60% (<70%, so G3 is a usable MISS), PIN_OPEN_AH=-0.50 verified (P2 HIT)
        # Round 2: Attempt to change odds to P=75% and PIN_OPEN_AH=-1.00 (must NOT overwrite frozen G3 or P2!)
        if rg_stage["step"] == 1:
            m1x2 = {"Bet365": (1.65, 3.8, 5.2), "Pinnacle": (1.66, 3.85, 5.3)}
            pin_ah, pin_h, pin_a = -0.50, 1.90, 1.95
        else:
            m1x2 = {"Bet365": (1.28, 5.5, 9.5), "Pinnacle": (1.29, 5.6, 9.6)}
            pin_ah, pin_h, pin_a = -1.00, 1.85, 2.00
        return [{
            "kind": "oddspapi_prematch", "is_prematch": True, "is_euro": True, "code": "E0",
            "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
            "home": "Arsenal", "away": "Chelsea", "score": None,
            "source_sha256": f"rg{rg_stage['step']}", "provider_quote_utc": f_ts, "downloaded_utc": f_ts,
            "cache_status": "FRESH_DOWNLOAD",
            "meta": {"source_tag": "OddsPapi", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
            "groups": {"PIN_OPEN_AH": {"PIN_OPEN_AH": pin_ah, "PIN_OPEN_AHH": pin_h, "PIN_OPEN_AHA": pin_a}},
            "group_verifications": {"pin_init_ah_verified": (True, "OddsPapi")},
            "m0_1x2": m1x2,
            "m0_ou25": {"Bet365": (1.90, 1.90), "Pinnacle": (1.92, 1.92)},
        }]

    def mock_crown_rg(crown_csv_path, now_utc=None, min_opening_lead_hours=12.0):
        return [{
            "kind": "manual_crown", "is_prematch": True, "is_euro": True, "code": "CROWN",
            "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
            "home": "Arsenal", "away": "Chelsea", "score": None,
            "source_sha256": f"crg{rg_stage['step']}", "provider_quote_utc": f_ts, "downloaded_utc": f_ts,
            "cache_status": "FRESH_DOWNLOAD",
            "meta": {"source_tag": "CrownCSV", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
            "groups": {
                "CROWN_INIT_AH": {"CROWN_INIT_H": -0.75, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94},
                "CROWN_INIT_OU": {"CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90},
            },
            "group_verifications": {"crown_init_ah_verified": (True, "CrownCSV"), "crown_init_ou_verified": (True, "CrownCSV")},
            "m0_1x2": {}, "m0_ou25": {},
        }]

    boc.download_prematch_files = mock_dl_rg
    boc.parse_fd_csv_files = mock_parse_rg
    boc.load_manual_crown_csv = mock_crown_rg

    boc.run_pipeline(xl_rg, tdir / "rg_out1.xlsx", tdir / "cache", tmap, db_rg, now_bj_override=f_bj)
    conn_rg = sqlite3.connect(db_rg)
    snap1 = dict(conn_rg.execute("SELECT rule_code, verdict FROM research_rule_snapshots").fetchall())
    assert "G3" in snap1 and "G3未触发" in snap1["G3"], f"G3 miss should freeze independently: {snap1}"
    assert "P2" in snap1 and "P2命中" in snap1["P2"], f"P2 hit should freeze independently: {snap1}"
    conn_rg.close()

    rg_stage["step"] = 2
    boc.run_pipeline(xl_rg, tdir / "rg_out2.xlsx", tdir / "cache", tmap, db_rg, now_bj_override=f_bj + timedelta(minutes=10))
    conn_rg = sqlite3.connect(db_rg)
    snap2 = dict(conn_rg.execute("SELECT rule_code, verdict FROM research_rule_snapshots").fetchall())
    assert snap2["G3"] == snap1["G3"], f"Frozen G3 miss must NOT overwrite on Round 2: {snap1} vs {snap2}"
    assert snap2["P2"] == snap1["P2"], f"Frozen P2 hit must NOT overwrite on Round 2: {snap1} vs {snap2}"
    conn_rg.close()

    boc.download_prematch_files = orig_dl
    boc.parse_fd_csv_files = orig_parse
    boc.load_manual_crown_csv = orig_crown

    print("ALL V4.2 REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    run_all()
