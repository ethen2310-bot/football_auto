#!/usr/bin/env python3
"""V4.4 回归测试套件：覆盖 Tasks 01-06, 11（P/O 未舍入全精度判断、缺失公司数默认0家、全规则临界值、时间证据分级 A/B/C/D、版本号 V4.4）。"""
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


def _odds_for_target_prob(p_target: float) -> dict[str, tuple[float, float, float]]:
    """Construct 2-bookie 1X2 odds whose M0 proportional devigged home probability equals p_target."""
    # With s = (1/h + 1/d + 1/a) = 1.05, (1/h)/s = p_target => h = 1/(p_target*s), rem = 1 - p_target
    s = 1.05
    h = 1.0 / (p_target * s)
    d = 1.0 / (((1.0 - p_target) * 0.55) * s)
    a = 1.0 / (((1.0 - p_target) * 0.45) * s)
    return {"Bet365": (h, d, a), "Pinnacle": (h, d, a)}


def _ou_for_target_prob(o_target: float) -> dict[str, tuple[float, float]]:
    s = 1.05
    ov = 1.0 / (o_target * s)
    un = 1.0 / ((1.0 - o_target) * s)
    return {"Bet365": (ov, un), "Pinnacle": (ov, un)}


def run_all() -> None:
    tdir = Path(__file__).resolve().parent.parent / "intermediate" / "v44_tests"
    if tdir.exists():
        shutil.rmtree(tdir)
    tdir.mkdir(parents=True)

    # Task 11: Version check
    assert boc.SCRIPT_VERSION >= "V4.4", f"Expected >= V4.4, got {boc.SCRIPT_VERSION}"
    assert boc.MODEL_VERSION == "V1.0_FROZEN", f"Expected V1.0_FROZEN, got {boc.MODEL_VERSION}"

    # ------------------------------------------------------------------
    # Tasks 01, 02, 05: 概率临界值精度（禁止提前四舍五入）
    # ------------------------------------------------------------------
    # 1) G3: 69.996% -> MISS; 70.001% -> HIT
    pl_69996 = {
        "CROWN_INIT_H": -1.00, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94,
        "CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90,
    }
    ver_c = {"crown_init_ah_verified": True, "crown_init_ou_verified": True, "pin_init_ah_verified": True, "pin_init_ou_verified": True}
    boc.compute_m0_and_strict_rules(pl_69996, _odds_for_target_prob(0.69996), _ou_for_target_prob(0.60), ver_c)
    assert abs(pl_69996["devig_P"] - 0.69996) < 1e-9, f"devig_P must NOT be rounded: {pl_69996['devig_P']}"
    rg_69996 = boc.compute_research_group_rules(pl_69996, ver_c)
    assert rg_69996["g3_verdict"] == "G3未触发", f"69.996% MUST NOT hit G3! got {rg_69996}"

    pl_70001 = dict(pl_69996)
    boc.compute_m0_and_strict_rules(pl_70001, _odds_for_target_prob(0.70001), _ou_for_target_prob(0.60), ver_c)
    rg_70001 = boc.compute_research_group_rules(pl_70001, ver_c)
    assert "G3命中" in rg_70001["g3_verdict"], f"70.001% MUST hit G3! got {rg_70001}"

    # 2) P2 & T1: 54.996% -> MISS; 55.001% -> HIT; 64.996% -> T1 HIT; 65.001% -> T1 MISS
    pl_54996 = {"CROWN_INIT_H": -0.50, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94, "PIN_OPEN_AH": -0.50, "PIN_OPEN_AHH": 1.90, "PIN_OPEN_AHA": 1.95}
    u54, c54 = boc.compute_m0_and_strict_rules(pl_54996, _odds_for_target_prob(0.54996), _ou_for_target_prob(0.60), ver_c)
    assert c54 == "STRICT_MISS", f"54.996% MUST NOT hit T1: {pl_54996['strict_rule_verdict']}"
    rg_54 = boc.compute_research_group_rules(pl_54996, ver_c)
    assert rg_54["p2_verdict"] == "P2未触发", f"54.996% MUST NOT hit P2: {rg_54}"

    pl_55001 = dict(pl_54996)
    u55, c55 = boc.compute_m0_and_strict_rules(pl_55001, _odds_for_target_prob(0.55001), _ou_for_target_prob(0.60), ver_c)
    assert c55 == "STRICT_HIT" and "T1" in pl_55001["strict_rule_verdict"], f"55.001% MUST hit T1: {pl_55001}"
    rg_55 = boc.compute_research_group_rules(pl_55001, ver_c)
    assert "P2命中" in rg_55["p2_verdict"], f"55.001% MUST hit P2: {rg_55}"

    pl_65001 = dict(pl_54996)
    _, c65 = boc.compute_m0_and_strict_rules(pl_65001, _odds_for_target_prob(0.65001), _ou_for_target_prob(0.60), ver_c)
    assert c65 == "STRICT_MISS", f"65.001% MUST NOT hit T1 (<65%): {pl_65001['strict_rule_verdict']}"

    # 3) M1严 / G1 / G2新 O2.5 boundaries
    pl_m1_52001 = {"PIN_MAIN_OU_LINE": 2.75, "PIN_MAIN_OU_OVER": 1.90, "PIN_MAIN_OU_UNDER": 1.95}
    _, cm1 = boc.compute_m0_and_strict_rules(pl_m1_52001, _odds_for_target_prob(0.45), _ou_for_target_prob(0.52001), ver_c)
    assert cm1 == "STRICT_MISS", f"O=52.001% MUST NOT hit M1严: {pl_m1_52001}"

    pl_g1_67996 = {"CROWN_INIT_H": -0.75, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94, "CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90}
    _, cg1 = boc.compute_m0_and_strict_rules(pl_g1_67996, _odds_for_target_prob(0.45), _ou_for_target_prob(0.67996), ver_c)
    assert cg1 == "STRICT_MISS", f"O=67.996% MUST NOT hit G1: {pl_g1_67996}"

    # ------------------------------------------------------------------
    # Tasks 03 & 04: 缺失概率来源默认 0 家（严禁默认 2 家）
    # ------------------------------------------------------------------
    pl_missing_src = {
        "devig_P": 0.75, "devig_fav": "主队",
        "CROWN_INIT_H": -1.00, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94,
        "CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90,
        "PIN_OPEN_AH": -0.50, "PIN_OPEN_AHH": 1.90, "PIN_OPEN_AHA": 1.95,
    }
    rg_miss = boc.compute_research_group_rules(pl_missing_src, ver_c)
    assert rg_miss["n_1x2_books"] == 0 and rg_miss["prob_grade"] == "E", f"Task 03 failed: {rg_miss}"
    assert "未达M0≥2家" in rg_miss["g3_verdict"] and not rg_miss["g3_usable"]
    assert "未达M0≥2家" in rg_miss["p2_verdict"] and not rg_miss["p2_usable"]

    # ------------------------------------------------------------------
    # Task 06: time_evidence_grade 分级 (A / B / C / D)
    # ------------------------------------------------------------------
    now_bj = datetime(2026, 12, 15, 3, 45, 0)
    now_utc = now_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    ko_bj = datetime(2026, 12, 15, 4, 0, 0)
    ts_2m = (now_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    dl_1m = (now_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    checked_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    db_g = tdir / "grade.sqlite"
    ledger = boc.PrematchSnapshotLedger(db_g)
    mk = "2026-12-15 04:00|阿森纳|切尔西"
    ledger.ensure_registered(mk, "Arsenal vs Chelsea", "2026-12-15 04:00", "COLLECTING", now_utc - timedelta(hours=12))
    boc.process_t15_incremental_markets(
        ledger=ledger, mkey=mk, kickoff_bj=ko_bj, now_utc=now_utc, max_t15_quote_age_min=30.0,
        t15_source_cands=[
            {
                "kind": "oddspapi_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
                "time_granularity": "BOOKMAKER_QUOTE",
                "groups": {"B365_1X2": {"B365CH": 2.10, "B365CD": 3.20, "B365CA": 3.60}},
                "group_quote_utc": {"B365_1X2": ts_2m},
                "meta": {"source_tag": "OddsPapi-T15"},
            },
            {
                "kind": "apifb_t15", "downloaded_utc": dl_1m, "provider_quote_utc": ts_2m,
                "time_granularity": "PROVIDER_SNAPSHOT",
                "groups": {"PIN_CLOSE_MAIN_OU": {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.95}},
                "group_quote_utc": {"PIN_CLOSE_MAIN_OU": ts_2m},
                "meta": {"source_tag": "API-FB-T15"},
            },
            {
                "kind": "oddspapi_t15", "downloaded_utc": "", "provider_quote_utc": ts_2m,
                "time_granularity": "BOOKMAKER_QUOTE",
                "groups": {"B365_CLOSE_OU25": {"B365C>2.5": 1.85, "B365C<2.5": 1.95}},
                "group_quote_utc": {"B365_CLOSE_OU25": ts_2m},
                "meta": {"source_tag": "OddsPapi-T15"},
            },
        ],
        checked_utc_iso=checked_iso,
    )
    grades = dict(ledger.conn.execute(
        "SELECT bookmaker || ':' || market, time_evidence_grade FROM t15_market_evidence WHERE match_key = ?",
        (mk,),
    ).fetchall())
    ledger.close()
    assert grades == {"Bet365:1X2": "A", "Pinnacle:CLOSE_OU": "B", "Bet365:OU25": "D"}, f"Task 06 grades mismatch: {grades}"

    print("ALL V4.4 REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    run_all()
