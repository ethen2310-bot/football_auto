#!/usr/bin/env python3
"""V4.5 (Audit 14) 回归测试套件：逐市场时间隔离 + 严格全场白名单 + 旧库研究组/T15迁移审计 + 版本统一。"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import backfill_odds_crawler as boc


def test_p0_1_oddspapi_per_market_timestamp_isolation() -> None:
    now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    ts_2m = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_165m = (now - timedelta(minutes=165)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 同一家 Pinnacle：1X2 刚更新 (2m)，但 MAIN_OU 是 165 分钟前陈旧报价
    odds_json = {
        "updatedAt": ts_2m,
        "bookmakerOdds": {
            "pinnacle": {
                "changedAt": ts_2m,
                "markets": {
                    "101": {
                        "marketActive": True,
                        "outcomes": {
                            "101": {"players": {"0": {"active": True, "price": 2.10, "changedAt": ts_2m}}},
                            "102": {"players": {"0": {"active": True, "price": 3.40, "changedAt": ts_2m}}},
                            "103": {"players": {"0": {"active": True, "price": 3.50, "changedAt": ts_2m}}},
                        },
                    },
                    "10100": {
                        "marketActive": True,
                        "outcomes": {
                            "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/over", "mainLine": True, "changedAt": ts_165m}}},
                            "2": {"players": {"0": {"active": True, "price": 1.95, "bookmakerOutcomeId": "2.75/under", "mainLine": True, "changedAt": ts_165m}}},
                        },
                    },
                },
            },
            # Bet365：OU2.5 一边有 ts_2m，另一边缺时间戳 -> 必须判为空字符串 ""
            "bet365": {
                "changedAt": ts_2m,
                "markets": {
                    "101": {
                        "marketActive": True,
                        "outcomes": {
                            "101": {"players": {"0": {"active": True, "price": 2.05, "changedAt": ts_2m}}},
                            "102": {"players": {"0": {"active": True, "price": 3.40, "changedAt": ts_2m}}},
                            "103": {"players": {"0": {"active": True, "price": 3.60, "changedAt": ts_2m}}},
                        },
                    },
                    "1010": {
                        "marketActive": True,
                        "outcomes": {
                            "1010": {"players": {"0": {"active": True, "price": 1.85, "changedAt": ts_2m}}},
                            "1011": {"players": {"0": {"active": True, "price": 2.00}}},
                        },
                    },
                },
            },
        },
    }
    groups, _, _, _, g_ts = boc._parse_oddspapi_odds_payload_detailed(odds_json, {}, phase="T15")
    assert g_ts["PIN_CLOSE_MAIN_OU"] == ts_165m, f"MAIN_OU 被 1X2 时间戳污染: {g_ts}"
    assert g_ts["B365_1X2"] == ts_2m, f"B365_1X2 应为 ts_2m: {g_ts}"
    assert g_ts["B365_OU25"] == "", f"单边缺失时间戳的 OU25 不应借用 1X2 或 bookmaker 时间戳: {g_ts}"


def test_p0_2_oddspapi_strict_fulltime_whitelist() -> None:
    ts = "2026-12-14T11:58:00Z"
    markets_meta = {
        "201": {"marketName": "First Half Total Goals", "handicap": 1.5},
        "202": {"marketName": "Home Team Total Goals", "handicap": 1.5},
        "203": {"marketName": "Total Corners", "handicap": 9.5},
        "204": {"marketName": "1st Half Asian Handicap", "handicap": -0.25},
        "205": {"marketName": "Full Time Total Goals", "handicap": 2.5},
        "206": {"marketName": "Asian Handicap", "handicap": -0.5},
    }
    book_obj = {
        "markets": {
            "201": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "1.5/over", "mainLine": True, "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "1.5/under", "mainLine": True, "changedAt": ts}}},
                },
            },
            "202": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 1.85, "bookmakerOutcomeId": "1.5/over", "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.95, "bookmakerOutcomeId": "1.5/under", "changedAt": ts}}},
                },
            },
            "203": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 1.88, "bookmakerOutcomeId": "9.5/over", "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.92, "bookmakerOutcomeId": "9.5/under", "changedAt": ts}}},
                },
            },
            "204": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 1.91, "bookmakerOutcomeId": "-0.25/home", "mainLine": True, "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.91, "bookmakerOutcomeId": "-0.25/away", "mainLine": True, "changedAt": ts}}},
                },
            },
            "205": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 2.02, "bookmakerOutcomeId": "2.5/over", "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.82, "bookmakerOutcomeId": "2.5/under", "changedAt": ts}}},
                },
            },
            "206": {
                "marketActive": True,
                "outcomes": {
                    "1": {"players": {"0": {"active": True, "price": 1.94, "bookmakerOutcomeId": "-0.5/home", "changedAt": ts}}},
                    "2": {"players": {"0": {"active": True, "price": 1.94, "bookmakerOutcomeId": "-0.5/away", "changedAt": ts}}},
                },
            },
        }
    }
    _, _, main_ou, main_ah, _, ts_map, _ = boc._oddspapi_extract_ou_ah_from_book(book_obj, markets_meta)
    assert main_ou == (2.5, 2.02, 1.82), f"应仅采纳 Full Time Total Goals，却得到: {main_ou}"
    assert main_ah == (-0.5, 1.94, 1.94), f"应仅采纳全场 Asian Handicap，却得到: {main_ah}"
    assert ts_map["MAIN_OU"] == ts and ts_map["AH"] == ts


def test_p0_3_legacy_research_and_t15_migration() -> None:
    tdir = Path(tempfile.mkdtemp(prefix="v45_mig_"))
    try:
        dbp = tdir / "legacy.sqlite"
        ledger = boc.PrematchSnapshotLedger(dbp)
        conn = ledger.conn

        # 构造一条旧库误冻结 G3 (P_RAW=0.69996 舍入成 0.7000 命中)
        mk_bad_g3 = "2026-12-15|Arsenal|Chelsea"
        m0_bad = {
            "Bet365": [1.33, 5.20, 9.00],
            "BetVictor": [1.33, 5.20, 9.00],
            "Interwetten": [1.33, 5.20, 9.00],
            "Ladbrokes": [1.33, 5.20, 9.00],
            "Pinnacle": [1.33, 5.20, 9.00],
            "William Hill": [1.33, 5.20, 9.00],
        }
        # 计算实际 P_RAW
        s = (1/1.33) + (1/5.20) + (1/9.00)
        p_actual = (1/1.33) / s  # ~0.7129，改用精确 0.6999 边界赔率:
        m0_border = {
            "Bet365": [1.35, 5.00, 9.00],
            "Pinnacle": [1.35, 5.00, 9.00],
        }
        # 1/1.35 / (1/1.35 + 1/5 + 1/9) = 0.74074 / 1.05185 = 0.7042；用 [1.36, 5.0, 9.0] -> 0.73529 / 1.0464 = 0.70268
        # 用 [1.36, 4.9, 9.0] -> 0.735294 / (0.735294 + 0.204082 + 0.111111) = 0.735294 / 1.050487 = 0.699955 (<0.70!)
        m0_border = {"Bet365": [1.36, 4.90, 9.00], "Pinnacle": [1.36, 4.90, 9.00]}
        conn.execute(
            """INSERT INTO frozen_initial_predictions
               (match_key, captured_utc, model_version, p_init, o_init, n_1x2_init, n_ou25_init,
                m0_1x2_json, strict_rule_verdict, verdict_cat, usable_strict)
               VALUES (?, '2026-12-14T01:00:00Z', 'V4.3', 0.70, 0.55, 2, 2, ?, '未命中', 'STRICT_MISS', 1)""",
            (mk_bad_g3, json.dumps(m0_border)),
        )
        conn.execute(
            """INSERT INTO research_rule_snapshots
               (match_key, rule_code, frozen_utc, p_val, o_val, line_val, n_1x2_books, m0_bookmakers, prob_grade, verdict, is_hit, is_usable)
               VALUES (?, 'G3', '2026-12-14T01:00:00Z', 0.70, 0.55, -1.5, 2, 'Bet365,Pinnacle', 'B', 'G3命中', 1, 1)""",
            (mk_bad_g3,),
        )
        # 构造一条缺公司家数的 P2
        mk_bad_p2 = "2026-12-15|Milan|Roma"
        conn.execute(
            """INSERT INTO research_rule_snapshots
               (match_key, rule_code, frozen_utc, p_val, o_val, line_val, n_1x2_books, verdict, is_hit, is_usable)
               VALUES (?, 'P2', '2026-12-14T01:00:00Z', 0.60, 0.50, 2.75, 1, 'P2命中', 1, 1)""",
            (mk_bad_p2,),
        )
        # 构造一条合法 G3
        mk_ok_g3 = "2026-12-15|Bayern|Dortmund"
        conn.execute(
            """INSERT INTO research_rule_snapshots
               (match_key, rule_code, frozen_utc, p_val, o_val, line_val, n_1x2_books, m0_bookmakers, prob_grade, verdict, is_hit, is_usable)
               VALUES (?, 'G3', '2026-12-14T01:00:00Z', 0.74, 0.55, -1.5, 6, 'Bet365,Pinnacle', 'A', 'G3命中', 1, 1)""",
            (mk_ok_g3,),
        )
        # 构造一条缺 downloaded_utc 的虚假 T15 verified=1
        conn.execute(
            """INSERT INTO t15_market_evidence
               (match_key, bookmaker, market, line_val, odds_home, odds_away, provider_quote_utc, downloaded_utc, source_sha256, quote_age_min, verified, time_evidence_grade, recorded_utc)
               VALUES (?, 'Bet365', 'AH', -0.5, 1.90, 1.95, '2026-12-14T11:55:00Z', '', 'sha', 5.0, 1, 'A', '2026-12-14T11:55:05Z')""",
            (mk_bad_g3,),
        )
        conn.commit()
        ledger.close()

        # 重新打开触发迁移审计
        ledger2 = boc.PrematchSnapshotLedger(dbp)
        c2 = ledger2.conn
        rem_rr = [r[0] for r in c2.execute("SELECT match_key FROM research_rule_snapshots").fetchall()]
        assert rem_rr == [mk_ok_g3], f"仅合法 G3 应保留，实际: {rem_rr}"
        q_rr = c2.execute("SELECT COUNT(*) FROM legacy_quarantined_research_rules").fetchone()[0]
        assert q_rr == 2, f"应隔离 2 条坏研究组记录，实际: {q_rr}"

        t15_row = c2.execute(
            "SELECT verified, time_evidence_grade FROM t15_market_evidence WHERE match_key = ?", (mk_bad_g3,)
        ).fetchone()
        assert t15_row == (0, "D"), f"缺下载时间的 T15 应降级为 verified=0, Grade D，实际: {t15_row}"
        q_t15 = c2.execute("SELECT COUNT(*) FROM legacy_quarantined_t15_evidence").fetchone()[0]
        assert q_t15 == 1, f"应记录 1 条坏 T15 隔离，实际: {q_t15}"
        ledger2.close()
    finally:
        shutil.rmtree(tdir, ignore_errors=True)


def test_p1_version_unification() -> None:
    assert boc.SCRIPT_VERSION >= "V4.5"
    assert boc.MODEL_VERSION == "V1.0_FROZEN"
    assert boc.PROB_ENGINE_VERSION == "M0_V1.1"
    assert boc.RULE_ENGINE_VERSION >= "STRICT4_G3P2_V1.4"
    assert boc.DB_SCHEMA_VERSION >= "V4.5"
    assert ("v4.5" in (boc.__doc__ or "").lower() or "v4.6" in (boc.__doc__ or "").lower())


def main() -> None:
    test_p0_1_oddspapi_per_market_timestamp_isolation()
    print("[PASS] V4.5 P0-1 OddsPapi 逐市场时间隔离")
    test_p0_2_oddspapi_strict_fulltime_whitelist()
    print("[PASS] V4.5 P0-2 OddsPapi 严格全场白名单")
    test_p0_3_legacy_research_and_t15_migration()
    print("[PASS] V4.5 P0-3 旧库研究组与 T15 迁移审计隔离")
    test_p1_version_unification()
    print("[PASS] V4.5 P1 版本常量与文件头统一")
    print("ALL V4.5 REGRESSION CHECKS PASSED!")


if __name__ == "__main__":
    main()
