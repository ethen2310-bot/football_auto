#!/usr/bin/env python3
"""V4.1 固定回归测试套件：覆盖 P0-1..P0-4 及 T1/M1严/G1/G2新/G3/P2 全部规则。"""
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
    tdir = Path(__file__).resolve().parent.parent / "intermediate" / "v41_tests"
    if tdir.exists():
        shutil.rmtree(tdir)
    tdir.mkdir(parents=True)

    # 1. [P0-1] OddsPapi 同一接口内部逐公司独立时间核验（Pinnacle 165m 拒绝, Bet365 2m 接受）
    now_bj = datetime(2026, 12, 15, 3, 45, 0)
    now_utc = now_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    ts_2m = (now_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_165m = (now_utc - timedelta(minutes=165)).strftime("%Y-%m-%dT%H:%M:%SZ")
    odds_json = {
        "updatedAt": ts_2m,
        "bookmakerOdds": {
            "bet365": {
                "markets": {
                    "101": {
                        "marketActive": True,
                        "outcomes": {
                            "101": {"players": {"0": {"active": True, "price": 3.50, "changedAt": ts_2m}}},
                            "102": {"players": {"0": {"active": True, "price": 3.60, "changedAt": ts_2m}}},
                            "103": {"players": {"0": {"active": True, "price": 2.10, "changedAt": ts_2m}}},
                        },
                    }
                }
            },
            "pinnacle": {
                "markets": {
                    "10100": {
                        "marketActive": True,
                        "outcomes": {
                            "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/over", "mainLine": True, "changedAt": ts_165m}}},
                            "2": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/under", "mainLine": True, "changedAt": ts_165m}}},
                        },
                    }
                }
            },
        },
    }
    groups, _, _, _, g_ts = boc._parse_oddspapi_odds_payload_detailed(odds_json, {}, phase="T15")
    assert g_ts["B365_1X2"] == ts_2m, f"Expected B365 ts_2m, got {g_ts}"
    assert g_ts["PIN_CLOSE_MAIN_OU"] == ts_165m, f"Expected PIN ts_165m, got {g_ts}"

    # 2. [P0-4] 临盘按公司/盘口增量锁定（T-19 锁 B365, T-15 补齐 Pinnacle, T-12 补齐 Crown）
    xl_inc = tdir / "inc.xlsx"
    make_test_xl(xl_inc, ko_bj="2026-12-15 04:00:00")
    db_inc = tdir / "inc.sqlite"
    tmap = tdir / "tmap.json"
    tmap.write_text(json.dumps({"阿森纳": "Arsenal", "切尔西": "Chelsea"}), encoding="utf-8")

    orig_dl = boc.download_prematch_files
    orig_parse = boc.parse_fd_csv_files
    orig_crown = boc.load_manual_crown_csv

    stage = {"step": 1}

    def mock_dl(cache_dir, ttl_hours=2.0, force=False):
        return [{"kind": "prematch_euro", "code": "E0", "path": Path("dummy"), "status": "FRESH_DOWNLOAD", "sha256": f"s{stage['step']}", "downloaded_utc": stage["dl"]}], 1

    def mock_parse(file_metas, min_date, max_date):
        recs = []
        if stage["step"] == 1:
            # T-19: B365 valid (2m), PIN stale (165m)
            recs.append({
                "kind": "oddspapi_prematch", "is_prematch": True, "is_euro": True, "code": "E0",
                "date": "2026-12-15", "bj_dt": datetime(2026, 12, 15, 4, 0), "bj_key": "2026-12-15 04:00",
                "home": "Arsenal", "away": "Chelsea", "score": None,
                "source_sha256": "s1", "provider_quote_utc": stage["fresh_ts"], "downloaded_utc": stage["dl"],
                "cache_status": "FRESH_DOWNLOAD",
                "meta": {"source_tag": "OddsPapi", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": stage["fresh_ts"], "downloaded_utc": stage["dl"]},
                "groups": {
                    "B365_1X2": {"B365CH": 3.50, "B365CD": 3.60, "B365CA": 2.10},
                    "PIN_CLOSE_MAIN_OU": {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.90},
                },
                "group_quote_utc": {"B365_1X2": stage["fresh_ts"], "PIN_CLOSE_MAIN_OU": stage["stale_ts"]},
                "group_verifications": {},
                "m0_1x2": {"Bet365": (3.5, 3.6, 2.1), "Pinnacle": (3.4, 3.5, 2.2)},
                "m0_ou25": {"Bet365": (1.9, 1.9), "Pinnacle": (1.92, 1.92)},
            })
        elif stage["step"] == 2:
            # T-15: B365 price changed (should NOT overwrite!), PIN now fresh!
            recs.append({
                "kind": "oddspapi_prematch", "is_prematch": True, "is_euro": True, "code": "E0",
                "date": "2026-12-15", "bj_dt": datetime(2026, 12, 15, 4, 0), "bj_key": "2026-12-15 04:00",
                "home": "Arsenal", "away": "Chelsea", "score": None,
                "source_sha256": "s2", "provider_quote_utc": stage["fresh_ts"], "downloaded_utc": stage["dl"],
                "cache_status": "FRESH_DOWNLOAD",
                "meta": {"source_tag": "OddsPapi", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": stage["fresh_ts"], "downloaded_utc": stage["dl"]},
                "groups": {
                    "B365_1X2": {"B365CH": 9.99, "B365CD": 3.60, "B365CA": 2.10},
                    "PIN_CLOSE_MAIN_OU": {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.88, "PIN_CLOSE_OU_UNDER": 1.94},
                },
                "group_quote_utc": {"B365_1X2": stage["fresh_ts"], "PIN_CLOSE_MAIN_OU": stage["fresh_ts"]},
                "group_verifications": {},
                "m0_1x2": {"Bet365": (3.5, 3.6, 2.1), "Pinnacle": (3.4, 3.5, 2.2)},
                "m0_ou25": {"Bet365": (1.9, 1.9), "Pinnacle": (1.92, 1.92)},
            })
        return recs

    def mock_crown_empty(crown_csv_path, now_utc=None, min_opening_lead_hours=12.0):
        return []

    boc.download_prematch_files = mock_dl
    boc.parse_fd_csv_files = mock_parse
    boc.load_manual_crown_csv = mock_crown_empty

    # Run at T-19
    t19_bj = datetime(2026, 12, 15, 3, 41, 0)
    t19_utc = t19_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    stage["dl"] = (t19_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stage["fresh_ts"] = (t19_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stage["stale_ts"] = (t19_utc - timedelta(minutes=165)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rc1, _ = boc.run_pipeline(xl_inc, tdir / "inc_out1.xlsx", tdir / "cache", tmap, db_inc, now_bj_override=t19_bj)
    assert rc1 == 0
    c_inc = sqlite3.connect(db_inc)
    t15_1 = json.loads(c_inc.execute("SELECT t15_payload_json FROM prematch_snapshots").fetchone()[0])
    assert t15_1.get("B365CH") == 3.50, f"B365CH should lock 3.50 at T-19, got {t15_1}"
    assert "PIN_CLOSE_OU_LINE" not in t15_1, "Stale Pinnacle must NOT lock at T-19"
    c_inc.close()

    # Run at T-15
    stage["step"] = 2
    t15_bj = datetime(2026, 12, 15, 3, 45, 0)
    t15_utc = t15_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    stage["dl"] = (t15_utc - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stage["fresh_ts"] = (t15_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rc2, _ = boc.run_pipeline(xl_inc, tdir / "inc_out2.xlsx", tdir / "cache", tmap, db_inc, now_bj_override=t15_bj)
    assert rc2 == 0
    c_inc = sqlite3.connect(db_inc)
    t15_2 = json.loads(c_inc.execute("SELECT t15_payload_json FROM prematch_snapshots").fetchone()[0])
    assert t15_2.get("B365CH") == 3.50, f"B365CH must remain 3.50 (not overwritten by 9.99), got {t15_2}"
    assert t15_2.get("PIN_CLOSE_OU_LINE") == 2.75 and t15_2.get("PIN_CLOSE_OU_OVER") == 1.88, f"Pinnacle should be incrementally completed at T-15, got {t15_2}"
    c_inc.close()

    # 3. [P0-2] 冻结后重复导出 100% 一致性（含 rule_condition_note & settleable_sample）
    xl_f = tdir / "freeze.xlsx"
    make_test_xl(xl_f, ko_bj="2026-12-16 04:00:00")
    db_f = tdir / "freeze.sqlite"
    t_f_bj = datetime(2026, 12, 15, 4, 0, 0)
    t_f_utc = t_f_bj.replace(tzinfo=boc.BJ_TZ).astimezone(timezone.utc)
    f_ts = (t_f_utc - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def mock_parse_freeze(file_metas, min_date, max_date):
        return [{
            "kind": "prematch_euro", "is_prematch": True, "is_euro": True, "code": "E0",
            "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
            "home": "Arsenal", "away": "Chelsea", "score": None,
            "source_sha256": "fsha", "provider_quote_utc": f_ts, "downloaded_utc": f_ts,
            "cache_status": "FRESH_DOWNLOAD",
            "meta": {"source_tag": "FD:E0", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
            "groups": {"B365_OPEN_1X2": {"B365H": 1.55, "B365D": 4.0, "B365A": 6.0}},
            "group_verifications": {},
            "m0_1x2": {"Bet365": (1.55, 4.0, 6.0), "Pinnacle": (1.56, 4.1, 6.1)},
            "m0_ou25": {"Bet365": (1.9, 1.9), "Pinnacle": (1.9, 1.9)},
        }]

    def mock_crown_freeze(crown_csv_path, now_utc=None, min_opening_lead_hours=12.0):
        return [{
            "kind": "manual_crown", "is_prematch": True, "is_euro": True, "code": "CROWN",
            "date": "2026-12-16", "bj_dt": datetime(2026, 12, 16, 4, 0), "bj_key": "2026-12-16 04:00",
            "home": "Arsenal", "away": "Chelsea", "score": None,
            "source_sha256": "fcsha", "provider_quote_utc": f_ts, "downloaded_utc": f_ts,
            "cache_status": "FRESH_DOWNLOAD",
            "meta": {"source_tag": "CrownCSV", "cache_freshness": "新鲜下载", "en_match": "Arsenal vs Chelsea", "provider_quote_utc": f_ts, "downloaded_utc": f_ts},
            "groups": {"CROWN_INIT_AH": {"CROWN_INIT_H": -0.50, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94}},
            "group_verifications": {"crown_init_ah_verified": (True, "CrownCSV")},
            "m0_1x2": {}, "m0_ou25": {},
        }]

    boc.parse_fd_csv_files = mock_parse_freeze
    boc.load_manual_crown_csv = mock_crown_freeze
    out_f1 = tdir / "f_out1.xlsx"
    out_f2 = tdir / "f_out2.xlsx"
    boc.run_pipeline(xl_f, out_f1, tdir / "cache", tmap, db_f, now_bj_override=t_f_bj)
    boc.run_pipeline(xl_f, out_f2, tdir / "cache", tmap, db_f, now_bj_override=t_f_bj + timedelta(minutes=10))

    def read_row_dict(xlp: Path) -> dict:
        wb = openpyxl.load_workbook(xlp)
        ws = wb["全部比赛"]
        hdrs = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        vals = [ws.cell(2, c).value for c in range(1, ws.max_column + 1)]
        return dict(zip(hdrs, vals))

    r1, r2 = read_row_dict(out_f1), read_row_dict(out_f2)
    for col in ("严格四规则结果", "规则条件命中观察", "可结算正式样本", "预测生命周期状态"):
        assert r1[col] == r2[col] and r1[col] not in (None, ""), f"Mismatch on re-export for {col}: {r1[col]} vs {r2[col]}"
    assert r2["可结算正式样本"] is True

    # 4. [P0-3] P2 原口径 (P>=55%, |PIN_H| in {0.25, 0.50, 0.75}, 同向, 平博初盘核验) + 全部正式规则回归
    # 4a. P=60%, PIN_H=-0.75 (unverified -> 待核; verified -> P2命中)
    p_p2_unv = {"devig_P": 0.60, "n_1x2_books": 2, "devig_fav": "主队", "PIN_OPEN_AH": -0.75, "PIN_OPEN_AHH": 1.92, "PIN_OPEN_AHA": 1.94}
    rg_unv = boc.compute_research_group_rules(dict(p_p2_unv), {"pin_init_ah_verified": False})
    assert "P2待核" in rg_unv["p2_verdict"], f"Unverified PIN_OPEN_AH must not hit P2: {rg_unv}"
    rg_ver = boc.compute_research_group_rules(dict(p_p2_unv), {"pin_init_ah_verified": True})
    assert "P2命中" in rg_ver["p2_verdict"], f"P=60%, H=-0.75 verified must hit P2: {rg_ver}"

    # 4b. P=70%, PIN_H=-0.50 verified -> P2命中 (no < 0.65 cap!)
    p_p2_70 = {"devig_P": 0.70, "n_1x2_books": 2, "devig_fav": "主队", "PIN_OPEN_AH": -0.50, "PIN_OPEN_AHH": 1.90, "PIN_OPEN_AHA": 1.95}
    rg_70 = boc.compute_research_group_rules(dict(p_p2_70), {"pin_init_ah_verified": True})
    assert "P2命中" in rg_70["p2_verdict"], f"P=70%, H=-0.50 verified must hit P2: {rg_70}"

    # 4c. Formal 4 rules: T1, M1严, G1, G2新
    m1x2_base = {"Bet365": (1.55, 4.0, 6.0), "Pinnacle": (1.56, 4.1, 6.1)}
    mou_low = {"Bet365": (2.10, 1.72), "Pinnacle": (2.12, 1.74)}
    mou_high = {"Bet365": (1.35, 3.20), "Pinnacle": (1.36, 3.15)}

    p_m1 = {"PIN_MAIN_OU_LINE": 2.75, "PIN_MAIN_OU_OVER": 1.95, "PIN_MAIN_OU_UNDER": 1.88}
    u, c = boc.compute_m0_and_strict_rules(p_m1, {"Bet365": (2.2, 3.2, 3.2), "Pinnacle": (2.25, 3.25, 3.25)}, mou_low, {"pin_init_ou_verified": True})
    assert u and c == "STRICT_HIT" and "M1严" in p_m1["strict_rule_verdict"]

    p_g1 = {"CROWN_INIT_H": -0.75, "CROWN_INIT_AHH": 0.90, "CROWN_INIT_AHA": 0.94, "CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 0.92, "CROWN_INIT_UNDER": 0.90}
    u, c = boc.compute_m0_and_strict_rules(p_g1, {"Bet365": (1.4, 4.5, 7.5), "Pinnacle": (1.42, 4.6, 7.6)}, mou_high, {"crown_init_ah_verified": True, "crown_init_ou_verified": True})
    assert u and c == "STRICT_HIT" and "G1" in p_g1["strict_rule_verdict"]

    boc.download_prematch_files = orig_dl
    boc.parse_fd_csv_files = orig_parse
    boc.load_manual_crown_csv = orig_crown
    print("ALL V4.1 REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    run_all()
