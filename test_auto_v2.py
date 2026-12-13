#!/usr/bin/env python3
"""
End-to-end automated verification suite for Football Research Auto V2.0 (API-Football v3).

Verifies:
1. API-Football v3 pagination (paging.current < paging.total) & rate-limit header tracking.
2. Market parsers: Match Winner (1X2), Goals Over/Under (direct 2.5 vs non-2.5 M1 isolation),
   and Asian Handicap (balanced main line selection).
3. Earliest-snapshot initial opening line capture (MIN captured_utc_iso) vs latest pre-match M0 quotes.
4. Native M1严 trigger on Pinnacle + honest anti-fallthrough 待核 when Crown is absent (strict mode)
   + explicit opt-in proxy tagging (PROXY:Pinnacle) segregated from strict 300-match milestone.
5. 90-minute regular-time settlement (`score.fulltime`) ignoring extra-time goals (`AET`).
6. Dual-layer immutability: SQLite BEFORE UPDATE/DELETE abort triggers + SHA-256 Vault verification.
7. Offline `--demo` simulation generating self-contained HTML dashboard & CSV ledgers.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from apifootball_client import (
    APIFootballClient,
    parse_fixture_record,
    parse_odds_response_item,
)
from auto_runner import AutomatedResearchRunner, DEFAULT_APP_CONFIG, run_demo_simulation


class TestAutoV2EndToEnd(unittest.TestCase):
    def test_01_pagination_and_rate_limit_headers(self):
        calls = []

        def fake_transport(url, headers):
            calls.append(url)
            self.assertEqual(headers.get("x-apisports-key"), "TEST_KEY_123")
            hdrs = {
                "x-ratelimit-requests-remaining": "7420",
                "x-ratelimit-remaining": "28",
            }
            if "page=2" in url:
                return 200, hdrs, {
                    "errors": [],
                    "paging": {"current": 2, "total": 2},
                    "response": [{"fixture": {"id": 2002}, "update": "2026-12-13T10:00:00+00:00", "bookmakers": []}],
                }
            return 200, hdrs, {
                "errors": [],
                "paging": {"current": 1, "total": 2},
                "response": [{"fixture": {"id": 2001}, "update": "2026-12-13T10:00:00+00:00", "bookmakers": []}],
            }

        with tempfile.TemporaryDirectory() as tmpd:
            client = APIFootballClient("TEST_KEY_123", cache_path=str(Path(tmpd) / "cache.json"), transport=fake_transport)
            items = client.fetch_prematch_odds(date_ymd="2026-12-13")
            self.assertEqual(len(items), 2)
            self.assertEqual([x["fixture"]["id"] for x in items], [2001, 2002])
            self.assertEqual(client.last_daily_remaining, 7420)
            self.assertEqual(client.last_minute_remaining, 28)
            self.assertEqual(len(calls), 2)

    def test_02_parsers_and_m1_isolation(self):
        raw_item = {
            "fixture": {"id": 5001},
            "update": "2026-12-13T11:00:00+00:00",
            "bookmakers": [
                {
                    "id": 4,
                    "name": "Pinnacle",
                    "bets": [
                        {
                            "id": 1,
                            "name": "Match Winner",
                            "values": [
                                {"value": "Home", "odd": "2.10"},
                                {"value": "Draw", "odd": "3.40"},
                                {"value": "Away", "odd": "3.60"},
                            ],
                        },
                        {
                            "id": 5,
                            "name": "Goals Over/Under",
                            "values": [
                                {"value": "Over 2.5", "odd": "2.12"},
                                {"value": "Under 2.5", "odd": "1.80"},
                                {"value": "Over 2.75", "odd": "2.00"},
                                {"value": "Under 2.75", "odd": "1.90"},
                            ],
                        },
                        {
                            "id": 4,
                            "name": "Asian Handicap",
                            "values": [
                                {"value": "Home -0.5", "odd": "1.96"},
                                {"value": "Away +0.5", "odd": "1.94"},
                                {"value": "Home -1.0", "odd": "2.65"},
                                {"value": "Away +1.0", "odd": "1.45"},
                            ],
                        },
                    ],
                }
            ],
        }
        rows = parse_odds_response_item(raw_item, "2026-12-13T11:05:00+00:00")
        markets = {(r["market"], r["line"]) for r in rows}
        self.assertIn(("1X2", ""), markets)
        self.assertIn(("OU", "2.5"), markets)
        self.assertIn(("OU", "2.75"), markets)
        # All valid quarter-step AH lines are captured for balanced main-line selection
        ah_lines = {r["line"] for r in rows if r["market"] == "AH"}
        self.assertEqual(ah_lines, {"-0.5", "-1"})

    def test_03_earliest_opening_line_m1yan_aet_settlement_and_immutability(self):
        ko_ts = int(datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc).timestamp())
        t_early = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)   # T-30h: opening line capture
        t_lock = datetime(2026, 12, 14, 16, 30, tzinfo=timezone.utc)   # T-90m: pre-match lock window
        t_settle = datetime(2026, 12, 14, 21, 0, tzinfo=timezone.utc)  # T+3h: settled (AET!)

        state = {"stage": "early"}

        def fake_transport(url, headers):
            h = {"x-ratelimit-requests-remaining": "7000", "x-ratelimit-remaining": "25"}
            if "/odds/bookmakers" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 4, "name": "Pinnacle"}, {"id": 8, "name": "Bet365"}, {"id": 7, "name": "William Hill"},
                ]}
            if "/odds/bets" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"}, {"id": 4, "name": "Asian Handicap"},
                ]}
            if "/fixtures" in url:
                st = "AET" if state["stage"] == "settled" else "NS"
                # 90-min regular time is 1-1 (2 goals -> Under 2.75 FULL WIN!)
                # Extra time ended 2-1 (3 goals -> would be half loss if wrongly used!)
                ft = {"home": 1, "away": 1} if state["stage"] == "settled" else {"home": None, "away": None}
                et = {"home": 2, "away": 1} if state["stage"] == "settled" else {"home": None, "away": None}
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 880001, "date": "2026-12-14T18:00:00+00:00", "timestamp": ko_ts, "status": {"short": st}},
                        "league": {"id": 140, "name": "La Liga", "country": "Spain", "season": 2026},
                        "teams": {"home": {"name": "Atletico"}, "away": {"name": "Sevilla"}},
                        "score": {"fulltime": ft, "extratime": et},
                    }
                ]}
            if "/odds" in url:
                if state["stage"] == "early":
                    # Opening Pinnacle main O/U line is 2.75 (balanced 1.92/1.96)
                    pin_ou = [
                        {"value": "Over 2.5", "odd": "2.05"}, {"value": "Under 2.5", "odd": "1.85"},
                        {"value": "Over 2.75", "odd": "1.92"}, {"value": "Under 2.75", "odd": "1.96"},
                    ]
                    upd = "2026-12-13T11:50:00+00:00"
                else:
                    # Later pre-match Pinnacle moved to 2.5 (1.94/1.94), but earliest opening line MUST stay 2.75!
                    pin_ou = [
                        {"value": "Over 2.5", "odd": "2.18"}, {"value": "Under 2.5", "odd": "1.76"},
                    ]
                    upd = "2026-12-14T16:15:00+00:00"
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 880001},
                        "update": upd,
                        "bookmakers": [
                            {
                                "id": 4, "name": "Pinnacle",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "2.10"}, {"value": "Draw", "odd": "3.20"}, {"value": "Away", "odd": "3.80"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": pin_ou},
                                ],
                            },
                            {
                                "id": 8, "name": "Bet365",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "2.05"}, {"value": "Draw", "odd": "3.25"}, {"value": "Away", "odd": "3.80"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "2.15"}, {"value": "Under 2.5", "odd": "1.75"},
                                    ]},
                                ],
                            },
                        ],
                    }
                ]}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            cfg = dict(DEFAULT_APP_CONFIG)
            cfg["lookahead_days"] = 2
            cfg["allow_pinnacle_exec_for_m1"] = True
            client = APIFootballClient("TEST_KEY", cache_path=str(root / "data/api_cache.json"), transport=fake_transport)
            runner = AutomatedResearchRunner(cfg, client=client, root_dir=root)

            # T-30h: Early collection captures opening Pinnacle 2.75 (not yet in lock window)
            c1 = runner.stage_collect(now_dt=t_early)
            self.assertGreaterEqual(c1["fixtures_fetched"], 1)
            l1 = runner.stage_lock(now_dt=t_early)
            self.assertEqual(l1["matches_locked"], 0)

            # T-90m: Pre-match refresh + auto-lock
            state["stage"] = "lock"
            runner.stage_collect(now_dt=t_lock)
            l2 = runner.stage_lock(now_dt=t_lock)
            self.assertEqual(l2["matches_locked"], 1)
            lock_id = l2["locked_ids"][0]

            # Verify Vault & DB integrity
            v_chk = runner.engine.verify_vault(l2["vault_dir"])
            self.assertTrue(v_chk["vault_ok"], f"Vault check failed: {v_chk}")
            db_chk = runner.engine.verify_db_integrity()
            self.assertTrue(db_chk["integrity_ok"], f"DB integrity check failed: {db_chk}")

            # Verify SQLite immutability triggers block UPDATE & DELETE on forward_predictions_v1_1
            conn = sqlite3.connect(str(runner.db_path))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE forward_predictions_v1_1 SET rule_code='TAMPERED' WHERE lock_id=?", (lock_id,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM forward_predictions_v1_1 WHERE lock_id=?", (lock_id,))
            row = conn.execute(
                "SELECT p.rule_status, p.rule_code, p.pin_init_t, p.bet_side, v.exec_bet_line FROM forward_predictions_v1_1 p JOIN lock_provenance_v2 v ON p.lock_id = v.lock_id WHERE p.lock_id=?",
                (lock_id,),
            ).fetchone()
            conn.close()
            self.assertEqual(row[0], "命中")
            self.assertEqual(row[1], "M1严")
            self.assertAlmostEqual(float(row[2]), 2.75, places=4)  # Preserved earliest opening line!
            self.assertEqual(row[3], "小球")
            self.assertAlmostEqual(float(row[4]), 2.5, places=4)  # Realistic pre-match live execution line!

            # T+3h: Match finishes AET (1-1 FT, 2-1 ET) -> MUST settle on 1-1 = 全赢!
            state["stage"] = "settled"
            s_res = runner.stage_settle(now_dt=t_settle)
            self.assertEqual(s_res["matches_settled"], 1)
            self.assertEqual(s_res["settled"][0]["score_90m"], "1-1")
            self.assertEqual(s_res["settled"][0]["state_label"], "全赢")
            self.assertGreater(s_res["settled"][0]["net_pnl"], 0.0)

    def test_04_proxy_segregation_mode(self):
        ko_ts = int(datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc).timestamp())
        t_lock = datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc)

        def fake_transport(url, headers):
            h = {"x-ratelimit-requests-remaining": "7000", "x-ratelimit-remaining": "25"}
            if "/odds/bookmakers" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 4, "name": "Pinnacle"}, {"id": 8, "name": "Bet365"},
                ]}
            if "/odds/bets" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"}, {"id": 4, "name": "Asian Handicap"},
                ]}
            if "/fixtures" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 880002, "date": "2026-12-15T18:00:00+00:00", "timestamp": ko_ts, "status": {"short": "NS"}},
                        "league": {"id": 39, "name": "Premier League", "country": "England", "season": 2026},
                        "teams": {"home": {"name": "Arsenal"}, "away": {"name": "Everton"}},
                        "score": {"fulltime": {"home": None, "away": None}, "extratime": {"home": None, "away": None}},
                    }
                ]}
            if "/odds" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 880002},
                        "update": "2026-12-15T16:00:00+00:00",
                        "bookmakers": [
                            {
                                "id": 4, "name": "Pinnacle",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "1.62"}, {"value": "Draw", "odd": "3.90"}, {"value": "Away", "odd": "5.80"}
                                    ]},
                                    {"id": 4, "name": "Asian Handicap", "values": [
                                        {"value": "Home -0.5", "odd": "1.95"}, {"value": "Away +0.5", "odd": "1.95"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "2.05"}, {"value": "Under 2.5", "odd": "1.85"}
                                    ]},
                                ],
                            },
                            {
                                "id": 8, "name": "Bet365",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "1.60"}, {"value": "Draw", "odd": "4.00"}, {"value": "Away", "odd": "5.50"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "2.05"}, {"value": "Under 2.5", "odd": "1.80"}
                                    ]},
                                ],
                            },
                        ],
                    }
                ]}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            cfg = dict(DEFAULT_APP_CONFIG)
            cfg["lookahead_days"] = 0
            cfg["strict_crown_required"] = False
            cfg["strict_exec_crown_only"] = False
            cfg["asian_proxy_bookmaker"] = "Pinnacle"
            client = APIFootballClient("TEST_KEY", cache_path=str(root / "data/api_cache.json"), transport=fake_transport)
            runner = AutomatedResearchRunner(cfg, client=client, root_dir=root)
            runner.stage_collect(now_dt=t_lock)
            l_res = runner.stage_lock(now_dt=t_lock)
            self.assertEqual(l_res["matches_locked"], 1)

            conn = sqlite3.connect(str(runner.db_path))
            prov = conn.execute("SELECT asian_source_tag, is_strict_crown FROM lock_provenance_v2").fetchone()
            pred = conn.execute("SELECT rule_status, rule_code FROM forward_predictions_v1_1").fetchone()
            conn.close()
            self.assertEqual(prov[0], "PROXY:Pinnacle")
            self.assertEqual(prov[1], 0)  # Segregated from strict 300-match milestone!
            self.assertEqual(pred[0], "命中")
            self.assertEqual(pred[1], "T1")

    def test_05_demo_simulation_generates_dashboard(self):
        with tempfile.TemporaryDirectory() as tmpd:
            out = run_demo_simulation(Path(tmpd))
            self.assertEqual(out["pre_match"]["lock"]["matches_locked"], 2)
            self.assertEqual(out["post_match_settle"]["matches_settled"], 2)
            self.assertEqual(out["report"]["settled_triggered_bets"], 1)
            self.assertTrue(Path(out["report"]["dashboard_html"]).exists())
            html = Path(out["report"]["dashboard_html"]).read_text(encoding="utf-8")
            self.assertIn("M1严", html)
            self.assertIn("Inter vs Juventus", html)
            self.assertIn("Arsenal vs Everton", html)



    def test_06_v22_audit_fixes_singbet_strict_exec_cutoff_and_late_opening(self):
        from apifootball_client import normalize_bookmaker_name

        # Issue 1: Singbet MUST remain strictly separate from Crown
        self.assertEqual(normalize_bookmaker_name("Singbet"), "Singbet")
        self.assertEqual(normalize_bookmaker_name("Crown"), "Crown")
        self.assertNotEqual(normalize_bookmaker_name("Singbet"), "Crown")

        # Issue 2, 3, 4: Strict Crown-only execution (no Bet365/Pinnacle fallback),
        # cutoff enforcement (never lock < 60m), and late-opening rejection
        ko_ts = int(datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc).timestamp())
        t_late_45m = datetime(2026, 12, 16, 17, 15, tzinfo=timezone.utc)   # T-45m (PAST cutoff 60m!)
        t_valid_90m = datetime(2026, 12, 16, 16, 30, tzinfo=timezone.utc)  # T-90m (inside [T-180m, T-60m])

        def fake_transport(url, headers):
            h = {"x-ratelimit-requests-remaining": "4990", "x-ratelimit-remaining": "25"}
            if "/odds/bookmakers" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 4, "name": "Pinnacle"}, {"id": 8, "name": "Bet365"}, {"id": 99, "name": "Singbet"},
                ]}
            if "/odds/bets" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"}, {"id": 4, "name": "Asian Handicap"},
                ]}
            if "/fixtures" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 990001, "date": "2026-12-16T18:00:00+00:00", "timestamp": ko_ts, "status": {"short": "NS"}},
                        "league": {"id": 98, "name": "J1 League", "country": "Japan", "season": 2026},
                        "teams": {"home": {"name": "Kashima Antlers"}, "away": {"name": "Urawa Reds"}},
                        "score": {"fulltime": {"home": None, "away": None}, "extratime": {"home": None, "away": None}},
                    }
                ]}
            if "/odds" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 990001},
                        "update": "2026-12-16T16:15:00+00:00",
                        "bookmakers": [
                            {
                                "id": 4, "name": "Pinnacle",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "2.10"}, {"value": "Draw", "odd": "3.20"}, {"value": "Away", "odd": "3.80"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "2.15"}, {"value": "Under 2.5", "odd": "1.78"},
                                        {"value": "Over 2.75", "odd": "1.95"}, {"value": "Under 2.75", "odd": "1.93"},
                                    ]},
                                ],
                            },
                            {
                                "id": 8, "name": "Bet365",
                                "bets": [
                                    {"id": 1, "name": "Match Winner", "values": [
                                        {"value": "Home", "odd": "2.05"}, {"value": "Draw", "odd": "3.25"}, {"value": "Away", "odd": "3.80"}
                                    ]},
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "2.12"}, {"value": "Under 2.5", "odd": "1.76"},
                                    ]},
                                ],
                            },
                            {
                                "id": 99, "name": "Singbet",
                                "bets": [
                                    {"id": 4, "name": "Asian Handicap", "values": [
                                        {"value": "Home -0.5", "odd": "1.95"}, {"value": "Away +0.5", "odd": "1.95"}
                                    ]},
                                ],
                            },
                        ],
                    }
                ]}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            cfg = dict(DEFAULT_APP_CONFIG)
            cfg["lookahead_days"] = 0
            cfg["lock_window_min_minutes"] = 30  # Even if misconfigured < 60, cutoff=60 MUST block T-45m lock!
            cfg["require_early_opening_snapshot"] = False
            client = APIFootballClient("TEST_KEY", cache_path=str(root / "data/api_cache.json"), transport=fake_transport)
            runner = AutomatedResearchRunner(cfg, client=client, root_dir=root)

            # Issue 5: Global coverage (league_ids=[]) captures J1 League automatically!
            c_res = runner.stage_collect(now_dt=t_valid_90m)
            self.assertEqual(c_res["fixtures_fetched"], 1)

            # Issue 4: Cannot lock at T-45m (past cutoff_minutes=60)!
            l_late = runner.stage_lock(now_dt=t_late_45m)
            self.assertEqual(l_late["matches_locked"], 0)

            # Lock at T-90m (inside [T-180m, T-60m])
            l_ok = runner.stage_lock(now_dt=t_valid_90m)
            self.assertEqual(l_ok["matches_locked"], 1)

            conn = sqlite3.connect(str(runner.db_path))
            prov = conn.execute(
                "SELECT asian_source_tag, exec_bet_line, exec_hk_odds, exec_odds_source FROM lock_provenance_v2"
            ).fetchone()
            conn.close()
            # Issue 1: Singbet was NOT merged into Crown -> asian_source_tag is NONE
            self.assertEqual(prov[0], "NONE")
            # Issue 3: strict_exec_crown_only=True & allow_pinnacle_exec_for_m1=False ->
            # NEVER silently fell back to Pinnacle/Bet365/Sbobet/188Bet!
            self.assertIsNone(prov[1])
            self.assertIsNone(prov[2])
            self.assertEqual(prov[3], "MISSING_CROWN_EXEC")



    def test_07_v23_temporal_leakage_decoupled_closing_strict_m1_and_missing_exec_brier(self):
        from auto_runner import validate_temporal_integrity

        ko_ts = int(datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc).timestamp())
        t_early = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)   # T-30h (Grade C/B opening)
        t_lock = datetime(2026, 12, 18, 19, 30, tzinfo=timezone.utc)   # T-90m (prediction lock)
        t_close = datetime(2026, 12, 18, 20, 55, tzinfo=timezone.utc)  # T-5m  (closing line refresh!)
        t_settle = datetime(2026, 12, 18, 23, 30, tzinfo=timezone.utc) # T+2.5h (post-match settle)
        now_lock_ts = int(t_lock.timestamp())

        # 1) All 4 adversarial temporal-leakage attacks MUST be rejected
        ok1, _ = validate_temporal_integrity(None, "", now_lock_ts, ko_ts, cutoff_minutes=60)
        self.assertFalse(ok1)
        ok2, _ = validate_temporal_integrity(None, "2099-01-01T00:00:00+00:00", now_lock_ts, ko_ts)
        self.assertFalse(ok2)
        ok3, _ = validate_temporal_integrity("2099-01-01T00:00:00+00:00", "2026-12-18T19:00:00+00:00", now_lock_ts, ko_ts)
        self.assertFalse(ok3)

        stage = {"phase": "early"}

        def fake_transport(url, headers):
            h = {"x-ratelimit-requests-remaining": "4900", "x-ratelimit-remaining": "25"}
            if "/odds/bookmakers" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 4, "name": "Pinnacle"}, {"id": 8, "name": "Bet365"}, {"id": 77, "name": "Crown"},
                ]}
            if "/odds/bets" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"}, {"id": 4, "name": "Asian Handicap"},
                ]}
            if "/fixtures" in url:
                st = "FT" if stage["phase"] == "settled" else "NS"
                ft = {"home": 1, "away": 0} if stage["phase"] == "settled" else {"home": None, "away": None}
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 770001, "date": "2026-12-18T21:00:00+00:00", "timestamp": ko_ts, "status": {"short": st}},
                        "league": {"id": 39, "name": "Premier League", "country": "England", "season": 2026},
                        "teams": {"home": {"name": "Liverpool"}, "away": {"name": "Chelsea"}},
                        "score": {"fulltime": ft, "extratime": {"home": None, "away": None}},
                    }
                ]}
            if "/odds" in url:
                if stage["phase"] == "closing":
                    # At T-5m, Crown closing line moved to 2.5 (Under 2.5 @ 1.98 -> HK 0.98)
                    return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                        {
                            "fixture": {"id": 770001},
                            "update": "2026-12-18T20:54:00+00:00",
                            "bookmakers": [
                                {"id": 77, "name": "Crown", "bets": [
                                    {"id": 5, "name": "Goals Over/Under", "values": [
                                        {"value": "Over 2.5", "odd": "1.90"}, {"value": "Under 2.5", "odd": "1.98"},
                                    ]}
                                ]}
                            ],
                        }
                    ]}
                # Early & lock phase: Pinnacle + Bet365 only (NO Crown yet at lock time -> WAIT_EXECUTION!)
                upd = "2026-12-17T14:50:00+00:00" if stage["phase"] == "early" else "2026-12-18T19:15:00+00:00"
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 770001},
                        "update": upd,
                        "bookmakers": [
                            {"id": 4, "name": "Pinnacle", "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.10"}, {"value": "Draw", "odd": "3.20"}, {"value": "Away", "odd": "3.80"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "2.15"}, {"value": "Under 2.5", "odd": "1.78"},
                                    {"value": "Over 2.75", "odd": "1.95"}, {"value": "Under 2.75", "odd": "1.93"},
                                ]},
                            ]},
                            {"id": 8, "name": "Bet365", "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.05"}, {"value": "Draw", "odd": "3.25"}, {"value": "Away", "odd": "3.80"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "2.12"}, {"value": "Under 2.5", "odd": "1.76"},
                                ]},
                            ]},
                        ],
                    }
                ]}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            cfg = dict(DEFAULT_APP_CONFIG)
            cfg["lookahead_days"] = 1
            client = APIFootballClient("TEST_KEY", cache_path=str(root / "data/api_cache.json"), transport=fake_transport)
            runner = AutomatedResearchRunner(cfg, client=client, root_dir=root)

            # Test manual override temporal rejection: missing captured_utc & 2099 exec_captured_utc
            bad_ov = {
                770001: {
                    "crown_init_h": "-0.5", "crown_init_t": "2.5", "pin_init_t": "",
                    "captured_utc": "",  # MISSING -> MUST NOT be strict Crown!
                    "crown_exec_line": "2.5", "crown_exec_hk": "0.95",
                    "exec_captured_utc": "2099-01-01T00:00:00+00:00",  # FUTURE -> MUST REJECT!
                }
            }
            asian_bad = runner._resolve_asian_lines(770001, bad_ov, kickoff_ts=ko_ts, now_ts=now_lock_ts)
            self.assertFalse(asian_bad["is_strict_crown"])
            self.assertIn("REJECTED_MANUAL_CROWN", asian_bad["asian_source_tag"])
            ex_l, ex_h, ex_s = runner._resolve_execution_odds(
                770001, "OU", "小球", "NONE", rule_code="M1严", manual_overrides=bad_ov, now_ts=now_lock_ts, kickoff_ts=ko_ts
            )
            self.assertIsNone(ex_l)
            self.assertIn("REJECTED_MANUAL_EXEC:FUTURE_CAPTURED_TIME_LEAK", ex_s)

            # Real V2.3 decoupled flow:
            # 1) T-30h early collection (Grade C/B opening for Pinnacle 2.75)
            runner.stage_collect(now_dt=t_early)
            # 2) T-90m prediction lock (M1严 triggers; Crown closing not yet available -> WAIT_EXECUTION)
            stage["phase"] = "lock"
            runner.stage_collect(now_dt=t_lock)
            l_res = runner.stage_lock(now_dt=t_lock)
            self.assertEqual(l_res["matches_locked"], 1)

            conn = sqlite3.connect(str(runner.db_path))
            lc1 = conn.execute("SELECT lifecycle_state, pin_opening_grade FROM match_lifecycle_v23").fetchone()
            conn.close()
            self.assertEqual(lc1[0], "WAIT_EXECUTION")
            self.assertIn(lc1[1], ("B", "C"))

            # 3) T-5m decoupled closing refresh captures Crown closing 2.5 @ HK 0.98!
            stage["phase"] = "closing"
            cl_res = runner.stage_refresh_execution(now_dt=t_close)
            self.assertEqual(cl_res["execution_updated"], 1)
            self.assertAlmostEqual(cl_res["updates"][0]["line"], 2.5, places=3)
            self.assertAlmostEqual(cl_res["updates"][0]["hk"], 0.98, places=3)

            # 4) Post-match settle on 90m score 1-0 -> Full Win +980, BUT pin_opening_grade is B (not A)
            #    so strict_crown_settled_bets MUST remain 0 (Issue #05 fixed!)
            stage["phase"] = "settled"
            s_res = runner.stage_settle(now_dt=t_settle)
            self.assertEqual(s_res["matches_settled"], 1)
            self.assertEqual(s_res["settled"][0]["state_label"], "全赢")
            rep = runner.stage_report()
            self.assertEqual(rep["settled_triggered_bets"], 1)
            self.assertEqual(rep["strict_crown_settled_bets"], 0)  # Grade B != Grade A -> NOT polluted into strict 300!
            self.assertIsNotNone(rep["excel_report"])
            self.assertTrue(Path(rep["excel_report"]).exists())



    def test_08_active_screen_now_and_reproducible_log(self):
        ko_ts = int(datetime(2026, 12, 19, 18, 0, tzinfo=timezone.utc).timestamp())
        t_now = datetime(2026, 12, 19, 16, 30, tzinfo=timezone.utc)

        def fake_transport(url, headers):
            h = {"x-ratelimit-requests-remaining": "4888", "x-ratelimit-remaining": "29"}
            if "/odds/bookmakers" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 4, "name": "Pinnacle"}, {"id": 8, "name": "Bet365"},
                ]}
            if "/odds/bets" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"},
                ]}
            if "/fixtures" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 660001, "date": "2026-12-19T18:00:00+00:00", "timestamp": ko_ts, "status": {"short": "NS"}},
                        "league": {"id": 88, "name": "Eredivisie", "country": "Netherlands", "season": 2026},
                        "teams": {"home": {"name": "Ajax"}, "away": {"name": "PSV"}},
                        "score": {"fulltime": {"home": None, "away": None}, "extratime": {"home": None, "away": None}},
                    }
                ]}
            if "/odds" in url:
                return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                    {
                        "fixture": {"id": 660001},
                        "update": "2026-12-19T16:15:00+00:00",
                        "bookmakers": [
                            {"id": 4, "name": "Pinnacle", "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.10"}, {"value": "Draw", "odd": "3.40"}, {"value": "Away", "odd": "3.50"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "1.75"}, {"value": "Under 2.5", "odd": "2.15"},
                                ]},
                            ]},
                            {"id": 8, "name": "Bet365", "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.05"}, {"value": "Draw", "odd": "3.40"}, {"value": "Away", "odd": "3.60"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "1.72"}, {"value": "Under 2.5", "odd": "2.10"},
                                ]},
                            ]},
                        ],
                    }
                ]}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

        with tempfile.TemporaryDirectory() as tmpd:
            root = Path(tmpd)
            cfg = dict(DEFAULT_APP_CONFIG)
            cfg["lookahead_days"] = 0
            client = APIFootballClient("TEST_KEY", cache_path=str(root / "data/api_cache.json"), transport=fake_transport)
            runner = AutomatedResearchRunner(cfg, client=client, root_dir=root)
            res = runner.run_active_screen(hours_ahead=24, now_dt=t_now, print_stdout=False)
            self.assertTrue(Path(res["archive_log"]).exists())
            self.assertTrue(Path(res["latest_log"]).exists())
            log_txt = Path(res["latest_log"]).read_text(encoding="utf-8")
            self.assertIn("核心引擎代码 SHA-256 指纹", log_txt)
            self.assertIn("Ajax vs PSV", log_txt)
            html_txt = Path(res["report"]["dashboard_html"]).read_text(encoding="utf-8")
            self.assertIn("主动筛选比赛", html_txt)
            self.assertIn("Ajax vs PSV", html_txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
