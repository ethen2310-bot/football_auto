#!/usr/bin/env python3
"""V4.7 回归测试套件：皇冠 + 平博全渠道初赔采集（API-FOOTBALL / OddsPapi历史首条 / Odds-API.io）。"""
from __future__ import annotations

import backfill_odds_crawler as boc


def test_apifb_crown_and_pinnacle_opening() -> None:
    item = {
        "bookmakers": [
            {
                "id": 4,
                "name": "Pinnacle",
                "bets": [
                    {"id": 1, "name": "Match Winner", "values": [
                        {"value": "Home", "odd": "1.80"},
                        {"value": "Draw", "odd": "3.60"},
                        {"value": "Away", "odd": "4.50"},
                    ]},
                    {"id": 5, "name": "Goals Over/Under", "values": [
                        {"value": "Over 2.5", "odd": "1.88"},
                        {"value": "Under 2.5", "odd": "1.98"},
                    ]},
                    {"id": 4, "name": "Asian Handicap", "values": [
                        {"value": "Home -0.75", "odd": "1.92"},
                        {"value": "Away +0.75", "odd": "1.94"},
                    ]},
                ],
            },
            {
                "id": 32,
                "name": "Crown",
                "bets": [
                    {"id": 5, "name": "Goals Over/Under", "values": [
                        {"value": "Over 2.75", "odd": "1.95"},
                        {"value": "Under 2.75", "odd": "1.90"},
                    ]},
                    {"id": 4, "name": "Asian Handicap", "values": [
                        {"value": "Home -1.0", "odd": "2.02"},
                        {"value": "Away +1.0", "odd": "1.84"},
                    ]},
                ],
            },
        ]
    }
    groups, m0_1x2, m0_ou25 = boc._parse_apifb_bookmakers_atomic(item, phase="OPEN")
    assert "Pinnacle" in m0_1x2 and "Pinnacle" in m0_ou25
    assert groups["PIN_OPEN_MAIN_OU"] == {"PIN_MAIN_OU_LINE": 2.5, "PIN_MAIN_OU_OVER": 1.88, "PIN_MAIN_OU_UNDER": 1.98}
    assert groups["PIN_OPEN_AH"] == {"PIN_OPEN_AH": -0.75, "PIN_OPEN_AHH": 1.92, "PIN_OPEN_AHA": 1.94}
    assert groups["CROWN_INIT_OU"] == {"CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 1.95, "CROWN_INIT_UNDER": 1.90}
    assert groups["CROWN_INIT_AH"] == {"CROWN_INIT_H": -1.0, "CROWN_INIT_AHH": 2.02, "CROWN_INIT_AHA": 1.84}


def test_oddspapi_historical_opening_earliest_selection() -> None:
    t_early = "2026-12-13T08:00:00Z"
    t_late = "2026-12-14T10:00:00Z"
    hist_json = {
        "bookmakers": {
            "pinnacle+1": {
                "markets": {
                    "101": {
                        "outcomes": {
                            "101": {"players": {"0": [{"createdAt": t_late, "price": 1.70}, {"createdAt": t_early, "price": 1.85}]}},
                            "102": {"players": {"0": [{"createdAt": t_early, "price": 3.50}]}},
                            "103": {"players": {"0": [{"createdAt": t_early, "price": 4.20}]}},
                        }
                    },
                    "10100": {
                        "outcomes": {
                            "1": {"players": {"0": [{"createdAt": t_late, "price": 1.80, "bookmakerOutcomeId": "2.5/over", "mainLine": True}, {"createdAt": t_early, "price": 1.92, "bookmakerOutcomeId": "2.5/over", "mainLine": True}]}},
                            "2": {"players": {"0": [{"createdAt": t_early, "price": 1.94, "bookmakerOutcomeId": "2.5/under", "mainLine": True}]}},
                        }
                    },
                }
            },
            "crown": {
                "markets": {
                    "2001": {
                        "outcomes": {
                            "1": {"players": {"0": [{"createdAt": t_late, "price": 1.85, "bookmakerOutcomeId": "-0.75/home", "mainLine": True}, {"createdAt": t_early, "price": 1.96, "bookmakerOutcomeId": "-0.75/home", "mainLine": True}]}},
                            "2": {"players": {"0": [{"createdAt": t_early, "price": 1.90, "bookmakerOutcomeId": "-0.75/away", "mainLine": True}]}},
                        }
                    }
                }
            },
        }
    }
    groups, m0_1x2, m0_ou25, ts_map = boc._oddspapi_parse_historical_opening(hist_json, {})
    assert m0_1x2["Pinnacle"] == (1.85, 3.50, 4.20), f"应选最早初盘 1.85，实际: {m0_1x2}"
    assert groups["PIN_OPEN_MAIN_OU"] == {"PIN_MAIN_OU_LINE": 2.5, "PIN_MAIN_OU_OVER": 1.92, "PIN_MAIN_OU_UNDER": 1.94}
    assert groups["CROWN_INIT_AH"] == {"CROWN_INIT_H": -0.75, "CROWN_INIT_AHH": 1.96, "CROWN_INIT_AHA": 1.90}
    assert ts_map["PIN_OPEN_MAIN_OU"] == t_early and ts_map["CROWN_INIT_AH"] == t_early


def test_oddsapi_io_crown_and_pinnacle_parser() -> None:
    ev_json = {
        "bookmakers": {
            "Crown": [
                {"name": "Spread", "updatedAt": "2026-12-13T10:00:00Z", "odds": [{"hdp": -0.5, "home": 1.91, "away": 1.95}]},
                {"name": "Totals", "updatedAt": "2026-12-13T10:00:00Z", "odds": [{"hdp": 2.75, "over": 1.93, "under": 1.93}]},
            ],
            "Pinnacle": [
                {"name": "ML", "updatedAt": "2026-12-13T10:00:00Z", "odds": [{"home": 1.90, "draw": 3.50, "away": 4.10}]},
                {"name": "Spread", "updatedAt": "2026-12-13T10:00:00Z", "odds": [{"hdp": -0.5, "home": 1.92, "away": 1.96}]},
                {"name": "Totals", "updatedAt": "2026-12-13T10:00:00Z", "odds": [{"hdp": 2.75, "over": 1.94, "under": 1.92}]},
            ],
        }
    }
    groups, m0_1x2, upd = boc._parse_oddsapi_io_event_odds(ev_json)
    assert groups["CROWN_INIT_AH"] == {"CROWN_INIT_H": -0.5, "CROWN_INIT_AHH": 1.91, "CROWN_INIT_AHA": 1.95}
    assert groups["CROWN_INIT_OU"] == {"CROWN_INIT_T": 2.75, "CROWN_INIT_OVER": 1.93, "CROWN_INIT_UNDER": 1.93}
    assert groups["PIN_OPEN_AH"] == {"PIN_OPEN_AH": -0.5, "PIN_OPEN_AHH": 1.92, "PIN_OPEN_AHA": 1.96}
    assert groups["PIN_OPEN_MAIN_OU"] == {"PIN_MAIN_OU_LINE": 2.75, "PIN_MAIN_OU_OVER": 1.94, "PIN_MAIN_OU_UNDER": 1.92}
    assert m0_1x2["Pinnacle"] == (1.90, 3.50, 4.10)
    assert upd == "2026-12-13T10:00:00Z"




def test_oddsportal_json_crown_and_pinnacle() -> None:
    import json, tempfile
    from pathlib import Path
    sample = [{
        "home_team": "Arsenal",
        "away_team": "Chelsea",
        "match_date": "2026-12-15 04:00:00 UTC",
        "league_name": "Premier League",
        "1x2_market": [
            {"bookmaker_name": "Pinnacle", "1": 1.85, "X": 3.55, "2": 4.30},
            {"bookmaker_name": "bet365", "1": 1.83, "X": 3.60, "2": 4.33},
        ],
        "over_under_2_5_market": [
            {"bookmaker_name": "Pinnacle", "odds_over": 1.82, "odds_under": 2.02, "odds_history_data": [{"opening_odds": 1.90}, {"opening_odds": 1.94}]},
            {"bookmaker_name": "Crown", "odds_over": 1.84, "odds_under": 1.99, "odds_history_data": [{"opening_odds": 1.92}, {"opening_odds": 1.92}]},
        ],
        "asian_handicap_-0_75_market": [
            {"bookmaker_name": "Pinnacle", "1": 1.88, "2": 1.98, "odds_history_data": [{"opening_odds": 1.95}, {"opening_odds": 1.91}]},
            {"bookmaker_name": "Crown", "1": 1.86, "2": 1.96, "odds_history_data": [{"opening_odds": 1.94}, {"opening_odds": 1.92}]},
        ],
    }]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(sample, tf)
        jp = Path(tf.name)
    try:
        recs = boc.load_oddsportal_json(jp)
        assert len(recs) == 1
        g = recs[0]["groups"]
        gv = recs[0]["group_verifications"]
        assert g["PIN_OPEN_MAIN_OU"] == {"PIN_MAIN_OU_LINE": 2.5, "PIN_MAIN_OU_OVER": 1.90, "PIN_MAIN_OU_UNDER": 1.94}
        assert g["PIN_OPEN_AH"] == {"PIN_OPEN_AH": -0.75, "PIN_OPEN_AHH": 1.95, "PIN_OPEN_AHA": 1.91}
        assert g["CROWN_INIT_OU"] == {"CROWN_INIT_T": 2.5, "CROWN_INIT_OVER": 1.92, "CROWN_INIT_UNDER": 1.92}
        assert g["CROWN_INIT_AH"] == {"CROWN_INIT_H": -0.75, "CROWN_INIT_AHH": 1.94, "CROWN_INIT_AHA": 1.92}
        assert gv["crown_init_ah_verified"][0] is True and gv["crown_init_ou_verified"][0] is True
    finally:
        jp.unlink(missing_ok=True)


def main() -> None:
    assert boc.SCRIPT_VERSION == "V4.7"
    test_apifb_crown_and_pinnacle_opening()
    print("[PASS] V4.7 API-FOOTBALL 皇冠+平博初盘解析")
    test_oddspapi_historical_opening_earliest_selection()
    print("[PASS] V4.7 OddsPapi /historical-odds 最早真实初盘提取")
    test_oddsapi_io_crown_and_pinnacle_parser()
    print("[PASS] V4.7 Odds-API.io 皇冠+平博直连解析")
    test_oddsportal_json_crown_and_pinnacle()
    print("[PASS] V4.7 OddsHarvester JSON 皇冠+平博历史初盘解析")
    print("ALL V4.7 REGRESSION CHECKS PASSED!")


if __name__ == "__main__":
    main()
