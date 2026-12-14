#!/usr/bin/env python3
"""V4.6 (Audit 45) 回归测试套件：双边未来时间戳拦截 + UTC对象比较 + G3/P2连续重启一致性 + 旧版A级降级同步 + 版本入库。"""
from __future__ import annotations

import json
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import backfill_odds_crawler as boc


def test_p0_1_future_leg_timestamp_and_utc_comparison() -> None:
    tdir = Path(tempfile.mkdtemp(prefix="v46_fut_"))
    try:
        dbp = tdir / "fut.sqlite"
        ledger = boc.PrematchSnapshotLedger(dbp)
        mk = "2026-12-14|Arsenal|Chelsea"
        ledger.ensure_registered(mk, "Arsenal vs Chelsea", "2026-12-14 04:00:00", checked_utc=datetime(2026, 12, 14, 3, 45, 0, tzinfo=boc.BJ_TZ).astimezone(timezone.utc))
        ko_bj = datetime(2026, 12, 14, 4, 0, 0)  # 04:00 BJ
        checked_utc = datetime(2026, 12, 14, 3, 45, 0, tzinfo=boc.BJ_TZ).astimezone(timezone.utc)  # 03:45 BJ
        dl_iso = checked_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        # 混合偏移格式：Over 为 03:43+08:00 (正常)，Under 为 04:00+08:00 (未来 +15m)
        odds_json_future = {
            "bookmakerOdds": {
                "pinnacle": {
                    "markets": {
                        "10100": {
                            "marketActive": True,
                            "outcomes": {
                                "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/over", "mainLine": True, "changedAt": "2026-12-14T03:43:00+08:00"}}},
                                "2": {"players": {"0": {"active": True, "price": 1.95, "bookmakerOutcomeId": "2.75/under", "mainLine": True, "changedAt": "2026-12-14T04:00:00+08:00"}}},
                            },
                        }
                    }
                }
            }
        }
        groups, _, _, _, g_ts, g_max_ts = boc._parse_oddspapi_odds_payload_v46(odds_json_future, {}, phase="T15")
        cands = [{
            "kind": "oddspapi_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
            "source_sha256": "sha_fut", "provider_quote_utc": g_ts["PIN_CLOSE_MAIN_OU"],
            "downloaded_utc": dl_iso, "groups": groups,
            "group_quote_utc": g_ts, "group_quote_max_utc": g_max_ts,
            "time_granularity": "BOOKMAKER_QUOTE", "meta": {"source_tag": "OddsPapi-T15"},
        }]
        ok, _, msg = boc.process_t15_incremental_markets(
            ledger=ledger, mkey=mk, kickoff_bj=ko_bj, now_utc=checked_utc,
            max_t15_quote_age_min=30.0, t15_source_cands=cands, checked_utc_iso=dl_iso,
        )
        assert not ok, f"含未来时间戳腿必须被拒绝，却通过: {msg}"
        ev = ledger.conn.execute(
            "SELECT verified, time_evidence_grade, reject_reason, script_version FROM t15_market_evidence WHERE match_key = ?", (mk,)
        ).fetchone()
        assert ev[0] == 0 and ev[1] == "D" and "未来" in ev[2], f"应记录为D级拒绝，实际: {ev}"
        assert ev[3] == boc.SCRIPT_VERSION

        # 双边均正常：Over 03:43+08:00, Under 03:44+08:00 -> 应锁定为 A 级
        odds_json_ok = {
            "bookmakerOdds": {
                "pinnacle": {
                    "markets": {
                        "10100": {
                            "marketActive": True,
                            "outcomes": {
                                "1": {"players": {"0": {"active": True, "price": 1.90, "bookmakerOutcomeId": "2.75/over", "mainLine": True, "changedAt": "2026-12-14T03:43:00+08:00"}}},
                                "2": {"players": {"0": {"active": True, "price": 1.95, "bookmakerOutcomeId": "2.75/under", "mainLine": True, "changedAt": "2026-12-14T03:44:00+08:00"}}},
                            },
                        }
                    }
                }
            }
        }
        groups2, _, _, _, g_ts2, g_max_ts2 = boc._parse_oddspapi_odds_payload_v46(odds_json_ok, {}, phase="T15")
        cands2 = [{
            "kind": "oddspapi_t15", "is_prematch": True, "cache_status": "FRESH_DOWNLOAD",
            "source_sha256": "sha_ok", "provider_quote_utc": g_ts2["PIN_CLOSE_MAIN_OU"],
            "downloaded_utc": dl_iso, "groups": groups2,
            "group_quote_utc": g_ts2, "group_quote_max_utc": g_max_ts2,
            "time_granularity": "BOOKMAKER_QUOTE", "meta": {"source_tag": "OddsPapi-T15"},
        }]
        ok2, _, msg2 = boc.process_t15_incremental_markets(
            ledger=ledger, mkey=mk, kickoff_bj=ko_bj, now_utc=checked_utc,
            max_t15_quote_age_min=30.0, t15_source_cands=cands2, checked_utc_iso=dl_iso,
        )
        assert ok2, f"合法双边T15应通过，却失败: {msg2}"
        ev2 = ledger.conn.execute(
            "SELECT verified, time_evidence_grade, script_version, db_schema_version FROM t15_market_evidence WHERE match_key = ?", (mk,)
        ).fetchone()
        assert ev2 == (1, "A", boc.SCRIPT_VERSION, boc.DB_SCHEMA_VERSION), f"应为A级且写入版本常量，实际: {ev2}"
        ledger.close()
    finally:
        shutil.rmtree(tdir, ignore_errors=True)


def test_p0_2_g3_continuous_restart_consistency() -> None:
    tdir = Path(tempfile.mkdtemp(prefix="v46_rst_"))
    try:
        dbp = tdir / "rst.sqlite"
        mk = "2026-12-15|Bayern|Dortmund"
        l1 = boc.PrematchSnapshotLedger(dbp)
        # G3 合法样本：P=0.75, O=None (缺失 O 概率)
        l1.freeze_research_rule(
            match_key=mk, rule_code="G3", verdict="G3命中(P=75.0%, H=-1.00, T=2.75)",
            is_hit=True, is_usable=True, p_val=0.75, o_val=None, line_val=-1.0,
            odd_1=1.90, odd_2=1.95, source_sha256="sha_g3", ah_line=-1.0, ou_line=2.75,
            n_1x2_books=2, m0_bookmakers="Bet365,Pinnacle", prob_grade="B",
        )
        rr1 = l1.conn.execute("SELECT script_version, rule_engine_version FROM research_rule_snapshots WHERE match_key = ?", (mk,)).fetchone()
        assert rr1 == (boc.SCRIPT_VERSION, boc.RULE_ENGINE_VERSION)
        l1.close()

        # 连续两次关闭后重新打开数据库，G3 必须保持 1 条有效，0 条被误隔离
        for rnd in (2, 3):
            lx = boc.PrematchSnapshotLedger(dbp)
            cnt = lx.conn.execute("SELECT COUNT(*) FROM research_rule_snapshots WHERE match_key = ? AND is_hit = 1", (mk,)).fetchone()[0]
            q_cnt = lx.conn.execute("SELECT COUNT(*) FROM legacy_quarantined_research_rules WHERE match_key = ?", (mk,)).fetchone()[0]
            assert cnt == 1 and q_cnt == 0, f"第 {rnd} 次重启后 G3 样本丢失或被误隔离: cnt={cnt}, q={q_cnt}"
            lx.close()
    finally:
        shutil.rmtree(tdir, ignore_errors=True)


def test_p0_3_legacy_v14_a_grade_downgrade_and_sync() -> None:
    tdir = Path(tempfile.mkdtemp(prefix="v46_leg_"))
    try:
        dbp = tdir / "v14_legacy.sqlite"
        l1 = boc.PrematchSnapshotLedger(dbp)
        mk = "2026-12-15|Liverpool|Everton"
        t15_pl = {"PIN_CLOSE_OU_LINE": 2.75, "PIN_CLOSE_OU_OVER": 1.90, "PIN_CLOSE_OU_UNDER": 1.95, "B365CH": 1.50}
        l1.conn.execute(
            """INSERT INTO prematch_snapshots
               (match_key, en_match, source_tag, first_seen_utc, first_source_sha256, first_quote_sha256,
                first_payload_json, latest_seen_utc, latest_source_sha256, latest_quote_sha256,
                latest_payload_json, t15_payload_json, lifecycle_state)
               VALUES (?, 'Liverpool vs Everton', 'V14', '2026-12-14T00:00:00Z', 's', 'q', '{}',
                       '2026-12-14T01:00:00Z', 's', 'q', '{}', ?, 'COLLECTING')""",
            (mk, json.dumps(t15_pl)),
        )
        # 模拟第14版写入的 A 级时间污染记录（无 script_version）
        l1.conn.execute(
            """INSERT INTO t15_market_evidence
               (match_key, bookmaker, market, line_val, odds_home, odds_away, provider_quote_utc,
                downloaded_utc, source_sha256, quote_age_min, verified, time_granularity, time_evidence_grade, recorded_utc, script_version)
               VALUES (?, 'Pinnacle', 'CLOSE_OU', 2.75, 1.90, 1.95, '2026-12-14T03:43:00Z',
                       '2026-12-14T03:45:00Z', 'sha14', 2.0, 1, 'BOOKMAKER_QUOTE', 'A', '2026-12-14T03:45:01Z', '')""",
            (mk,),
        )
        l1.conn.commit()
        l1.close()

        # V4.6 重启迁移：旧版 A 级无独立证明必须降级为 D，且同步清理 t15_payload_json 中的 PIN_CLOSE_OU_*
        l2 = boc.PrematchSnapshotLedger(dbp)
        row = l2.conn.execute(
            "SELECT verified, time_evidence_grade FROM t15_market_evidence WHERE match_key = ? AND bookmaker = 'Pinnacle'", (mk,)
        ).fetchone()
        assert row == (0, "D"), f"旧版 V14 A级证据必须降级为 verified=0, D级，实际: {row}"
        q_cnt = l2.conn.execute("SELECT COUNT(*) FROM legacy_quarantined_t15_evidence WHERE match_key = ?", (mk,)).fetchone()[0]
        assert q_cnt == 1, f"旧版原始记录应保留在隔离表，实际: {q_cnt}"
        ps_pl = json.loads(l2.conn.execute("SELECT t15_payload_json FROM prematch_snapshots WHERE match_key = ?", (mk,)).fetchone()[0])
        assert "PIN_CLOSE_OU_LINE" not in ps_pl and "B365CH" in ps_pl, f"应同步清理污染盘口并保留其它字段: {ps_pl}"
        l2.close()
    finally:
        shutil.rmtree(tdir, ignore_errors=True)


def test_p1_version_constants() -> None:
    assert boc.SCRIPT_VERSION >= "V4.6"
    assert boc.DB_SCHEMA_VERSION >= "V4.6"
    assert boc.MODEL_VERSION == "V1.0_FROZEN"
    assert "v4.6" in (boc.__doc__ or "").lower()


def main() -> None:
    test_p0_1_future_leg_timestamp_and_utc_comparison()
    print("[PASS] V4.6 P0-1 双边未来时间戳拦截与UTC对象比较")
    test_p0_2_g3_continuous_restart_consistency()
    print("[PASS] V4.6 P0-2 G3/P2 缺O样本连续重启一致性")
    test_p0_3_legacy_v14_a_grade_downgrade_and_sync()
    print("[PASS] V4.6 P0-3 旧版V14 A级临盘降级与快照同步")
    test_p1_version_constants()
    print("[PASS] V4.6 P1 版本常量与入库校验")
    print("ALL V4.6 REGRESSION CHECKS PASSED!")


if __name__ == "__main__":
    main()
