#!/usr/bin/env python3
"""
Zero-Click Automated Football Quantitative Research Runner (V2.0 Auto · API-Football v3)
Runs 4 automated stages with zero manual typing or clicking:
  1. COLLECT : Fetches upcoming fixtures & pre-match odds from API-Football v3,
               appending raw snapshots so true earliest opening lines are preserved.
  2. LOCK    : Automatically locks matches entering the pre-match lock window via
               our verified 36-digit Decimal M0 (Scheme A) + isolated M1 Poisson +
               Frozen V1.0 Four Rules into BOTH SQLite (immutable triggers) & SHA-256 Vault.
  3. SETTLE  : Queries `/fixtures?ids=...` (20 per batch) for finished locked matches
               and settles STRICTLY on `score.fulltime` (official 90-min score).
  4. REPORT  : Refreshes `reports/dashboard_report.html` + CSV ledgers automatically.

Usage:
  python3 auto_runner.py --all        # Run all 4 stages once (for GitHub Actions / cron / double-click)
  python3 auto_runner.py --daemon     # Run continuously in the background
  python3 auto_runner.py --check-api  # Test API key, quota & bookmaker availability (2 calls)
  python3 auto_runner.py --demo       # Run full offline simulation without an API key
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from apifootball_client import (
    APIFootballClient,
    APIFootballError,
    M0_SIX_BOOKS,
    PLATFORM_ID,
    parse_fixture_record,
    parse_odds_response_item,
)
from auto_store import AutoStore
from m0_kernel_v1_1 import QUOTE_FIELDS, calculate_m0_and_m1
from rules_v1_frozen import evaluate_four_rules_v1
from pending_status import pending
import crown_feed
import odds_harvester_fallback as harvester
from report_html import generate_reports
from vault_and_lock_v1_1 import ResearchSystemV1_1

BASE_DIR = Path(__file__).resolve().parent

DEFAULT_APP_CONFIG: Dict[str, Any] = {
    "api_key": "",
    "league_ids": [],  # Empty = global coverage (EPL/LaLiga/J1/K1/A-League/Championship/Eredivisie/Brasileirao/etc.)
    "lookahead_days": 1,
    "lock_window_min_minutes": 60,   # Strictly >= cutoff_minutes (never lock after probability cutoff!)
    "lock_window_max_minutes": 180,  # 120-min lock window > 60-min poll interval -> zero missed matches
    "cutoff_minutes": 60,
    "max_exec_quote_age_minutes": 90,
    "min_opening_lead_hours": 12.0,
    "closing_refresh_window_minutes": 60,
    "require_early_opening_snapshot": True,
    "settle_delay_minutes": 120,
    "stake_rmb": 1000.0,
    "max_daily_requests": 5000,
    "odds_max_pages_per_date": 30,
    "poll_interval_minutes": 60,
    # Radical empirical honesty (V2.2):
    # - strict_crown_required=True: never silently substitute another bookmaker for Crown opening lines.
    # - strict_exec_crown_only=True: NEVER silently fall back to Pinnacle/Bet365/Sbobet/188Bet for execution/settlement!
    # - allow_pinnacle_exec_for_m1=False: set True only if you explicitly opt in to settle M1严 on Pinnacle (tagged).
    "strict_crown_required": True,
    "strict_exec_crown_only": True,
    "allow_pinnacle_exec_for_m1": False,
    "asian_proxy_bookmaker": None,
    "data_dir": "data",
    "vault_dir": "vault",
    "reports_dir": "reports",
    "logs_dir": "logs",
    "github_repo": "ethen2310-bot/football_auto",
    "manual_crown_csv": "manual_crown_overrides.csv",
}


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_APP_CONFIG)
    p = Path(config_path) if config_path else (BASE_DIR / "config.json")
    if p.exists():
        user_cfg = json.loads(p.read_text(encoding="utf-8"))
        cfg.update(user_cfg)
    env_key = os.environ.get("API_FOOTBALL_KEY", "").strip()
    if env_key:
        cfg["api_key"] = env_key
    return cfg


def load_manual_crown_overrides(csv_path: Path) -> Dict[int, Dict[str, Any]]:
    """Optional override file where user can supply verified Crown initial lines by fixture_id."""
    if not csv_path.exists():
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            fid_s = (row.get("fixture_id") or "").strip()
            if not fid_s.isdigit():
                continue
            out[int(fid_s)] = {
                "crown_init_h": (row.get("crown_init_h") or "").strip(),
                "crown_init_t": (row.get("crown_init_t") or "").strip(),
                "pin_init_t": (row.get("pin_init_t") or "").strip(),
                "crown_exec_line": (row.get("crown_exec_line") or "").strip(),
                "crown_exec_hk": (row.get("crown_exec_hk") or "").strip(),
                "captured_utc": (row.get("captured_utc") or "").strip(),
                "exec_captured_utc": (row.get("exec_captured_utc") or "").strip(),
                "opening_evidence_grade": (row.get("opening_evidence_grade") or "A").strip().upper(),
            }
    return out



def _parse_iso_ts(ts_str: Optional[str]) -> Optional[float]:
    if not ts_str or not str(ts_str).strip():
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def validate_temporal_integrity(
    quoted_iso: Optional[str],
    captured_iso: Optional[str],
    now_ts: int,
    kickoff_ts: Optional[int],
    cutoff_minutes: Optional[int] = None,
    clock_skew_sec: int = 60,
) -> Tuple[bool, str]:
    """
    Enforces strict anti-leakage inequality:
        quoted <= captured <= now < kickoff
    and when cutoff_minutes is given:
        captured <= kickoff - cutoff_minutes * 60
    Rejects missing, invalid, future (e.g. 2099), inverted, or post-kickoff timestamps.
    """
    c_ts = _parse_iso_ts(captured_iso)
    if c_ts is None:
        return False, "MISSING_OR_INVALID_CAPTURED_TIME"
    if c_ts > now_ts + clock_skew_sec:
        return False, "FUTURE_CAPTURED_TIME_LEAK"
    q_ts = _parse_iso_ts(quoted_iso) if quoted_iso else c_ts
    if q_ts is None:
        return False, "INVALID_QUOTED_TIME"
    if q_ts > now_ts + clock_skew_sec:
        return False, "FUTURE_QUOTED_TIME_LEAK"
    if q_ts > c_ts + clock_skew_sec:
        return False, "QUOTED_AFTER_CAPTURED"
    if kickoff_ts is not None:
        if c_ts >= kickoff_ts or q_ts >= kickoff_ts:
            return False, "POST_KICKOFF_LEAK"
        if cutoff_minutes is not None and c_ts > (kickoff_ts - cutoff_minutes * 60):
            return False, "PAST_PREDICTION_CUTOFF"
    return True, "OK"


def classify_six_book_tier(books_1x2: str, books_ou: str) -> str:
    """6-book data quality tier: S(6), A(5), B(4), C(2-3), D(0-1)."""
    n1 = len([x for x in (books_1x2 or "").split("|") if x.strip()])
    n2 = len([x for x in (books_ou or "").split("|") if x.strip()])
    n = min(n1, n2)
    if n >= 6:
        return "S"
    if n == 5:
        return "A"
    if n == 4:
        return "B"
    if n >= 2:
        return "C"
    return "D"


class AutomatedResearchRunner:
    def __init__(
        self,
        cfg: Dict[str, Any],
        client: Optional[APIFootballClient] = None,
        root_dir: Optional[Path] = None,
    ):
        self.cfg = cfg
        self.root = Path(root_dir) if root_dir else BASE_DIR
        self.data_dir = self.root / cfg["data_dir"]
        self.vault_dir = self.root / cfg["vault_dir"]
        self.reports_dir = self.root / cfg["reports_dir"]
        self.logs_dir = self.root / cfg.get("logs_dir", "logs")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

        self.harvest=harvester.index(self.data_dir)
        self.db_path = str(self.data_dir / "football_auto.sqlite")
        self.engine = ResearchSystemV1_1(self.db_path)
        self.store = AutoStore(self.db_path)
        self.client = client or APIFootballClient(
            api_key=cfg.get("api_key", ""),
            cache_path=str(self.data_dir / "api_cache.json"),
            max_daily_requests=int(cfg.get("max_daily_requests", 85)),
        )

    # ------------------------------------------------------------------
    # Stage 1: Collect Fixtures & Pre-Match Odds Snapshots
    # ------------------------------------------------------------------
    def stage_collect(self, now_dt: Optional[datetime] = None) -> Dict[str, int]:
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        captured_iso = now.isoformat()
        league_filter = {int(x) for x in (self.cfg.get("league_ids") or [])}
        lookahead = max(0, int(self.cfg.get("lookahead_days", 2)))

        # Refresh bookmaker/bet reference cache (max 1x per 24h)
        self.client.load_or_fetch_references()

        total_fixtures = 0
        total_snapshots = 0
        tracked_fixture_ids = set()

        offsets=list(range(lookahead+1))
        if now_dt is None and getattr(self.client,'_transport',None) is None:
            extra=2+now.hour%6
            if extra not in offsets and (self.client.last_daily_remaining or 0)>1000:
                offsets.append(extra)
        for offset in offsets:
            ymd = (now + timedelta(days=offset)).strftime("%Y-%m-%d")
            raw_fixtures = self.client.fetch_fixtures_by_date(ymd)
            parsed_fixtures = [parse_fixture_record(item) for item in raw_fixtures]
            if league_filter:
                parsed_fixtures = [f for f in parsed_fixtures if f["league_id"] in league_filter]
            total_fixtures += self.store.upsert_fixtures(parsed_fixtures)
            for f in parsed_fixtures:
                tracked_fixture_ids.add(f["fixture_id"])

            if not parsed_fixtures:
                continue

            # Fetch pre-match odds for the date (paginated) and keep only tracked fixtures
            raw_odds = self.client.fetch_prematch_odds(
                date_ymd=ymd,
                max_pages=int(self.cfg.get("odds_max_pages_per_date", 15)),
            )
            if now_dt is None:
                captured_iso=datetime.now(timezone.utc).isoformat()
            batch_snaps: List[Dict[str, Any]] = []
            for item in raw_odds:
                fid = int((item.get("fixture") or {}).get("id") or 0)
                if league_filter and fid not in tracked_fixture_ids:
                    continue
                batch_snaps.extend(parse_odds_response_item(item, captured_iso))
            if offset>lookahead:
                batch_snaps=[x for x in batch_snaps if x['bookmaker'] in ('Pinnacle','Crown') and x['is_main_line'] and x['market'] in ('AH','OU')]
            total_snapshots += self.store.append_snapshots(batch_snaps)
            pmeta = getattr(self.client, "last_pagination_meta", {}) or {}
            self.store.record_daily_coverage(
                audit_date=ymd,
                pagination_complete=bool(pmeta.get("complete", True)),
                truncated_pages=int(pmeta.get("truncated_pages", 0)),
                quota_skipped=1 if pmeta.get("quota_stopped") else 0,
            )

        return {"fixtures_fetched": total_fixtures, "snapshots_saved": total_snapshots}

    # ------------------------------------------------------------------
    # Stage 2: Pre-Match Auto-Lock (M0 Scheme A + Isolated M1 + V1.0 Rules)
    # ------------------------------------------------------------------
    @staticmethod
    def _hours_before_kickoff(captured_iso: str, kickoff_ts: Optional[int]) -> Optional[float]:
        if not captured_iso or not kickoff_ts:
            return None
        try:
            dt = datetime.fromisoformat(captured_iso.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return round((kickoff_ts - dt.timestamp()) / 3600.0, 2)
        except Exception:
            return None

    def _grade_api_opening(
        self, fixture_id: int, bookmaker: str, market: str, snap: Dict[str, Any], kickoff_ts: Optional[int], min_lead_h: float
    ) -> str:
        lead_h = self._hours_before_kickoff(snap.get("captured_utc_iso", ""), kickoff_ts)
        if lead_h is None or lead_h < min_lead_h:
            return "D"
        batches = self.store.count_distinct_snapshot_batches(fixture_id, bookmaker, market)
        if lead_h >= 24.0 and batches >= 2:
            return "B"
        return "C"

    def _resolve_asian_lines(
        self,
        fixture_id: int,
        manual_overrides: Dict[int, Dict[str, Any]],
        kickoff_ts: Optional[int] = None,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        cur_ts = now_ts if now_ts is not None else int(datetime.now(timezone.utc).timestamp())
        cutoff_min = int(self.cfg.get("cutoff_minutes", 60))
        min_lead_h = float(self.cfg.get("min_opening_lead_hours", 12.0))
        req_early = bool(self.cfg.get("require_early_opening_snapshot", True))
        ov = manual_overrides.get(fixture_id) or {}
        temporal_rejections: List[str] = []

        # 1) Pinnacle opening total (4-tier grading A/B/C/D + strict temporal validation)
        pin_init_t = ""
        pin_cap = ""
        pin_provenance = "NONE"
        pin_grade = "NONE"
        if ov.get("pin_init_t"):
            ok_t, why_t = validate_temporal_integrity(
                None, ov.get("captured_utc"), cur_ts, kickoff_ts, cutoff_minutes=cutoff_min
            )
            if ok_t:
                pin_init_t = ov["pin_init_t"]
                pin_cap = ov["captured_utc"]
                pin_grade = ov.get("opening_evidence_grade") if ov.get("opening_evidence_grade") in ("A", "B", "C") else "A"
                pin_provenance = f"MANUAL_PIN_OPENING(Grade_{pin_grade})"
            else:
                pin_provenance = f"REJECTED_MANUAL_PIN:{why_t}"
                temporal_rejections.append(f"PIN_MANUAL:{why_t}")
        else:
            pin_ou_init = self.store.get_earliest_main_line(fixture_id, "Pinnacle", "OU")
            if pin_ou_init:
                ok_t, why_t = validate_temporal_integrity(
                    pin_ou_init.get("api_update_iso"),
                    pin_ou_init.get("captured_utc_iso"),
                    cur_ts,
                    kickoff_ts,
                    cutoff_minutes=cutoff_min,
                )
                if not ok_t:
                    pin_provenance = f"REJECTED_API_PIN:{why_t}"
                    temporal_rejections.append(f"PIN_API:{why_t}")
                else:
                    pin_grade = self._grade_api_opening(fixture_id, "Pinnacle", "OU", pin_ou_init, kickoff_ts, min_lead_h)
                    if pin_grade != "D" or not req_early:
                        pin_init_t = pin_ou_init["line"]
                        pin_cap = pin_ou_init["captured_utc_iso"]
                        pin_provenance = f"API_PIN_GRADE_{pin_grade}"
                    else:
                        pin_provenance = f"REJECTED_GRADE_D_LATE_PIN(<{min_lead_h:.0f}h)"

        # 2) Crown opening handicap & total (strictly separate from Singbet + strict temporal guard!)
        crown_h = ""
        crown_t = ""
        crown_cap = ""
        asian_source_tag = "NONE"
        crown_grade = "NONE"
        is_strict_crown = False

        feed = crown_feed.read(self.store,fixture_id,kickoff_ts,cur_ts,cutoff_min)
        if feed and not (ov.get("crown_init_h") or ov.get("crown_init_t")):
            crown_h = str(feed["h"]) if feed["h"] is not None else ""
            crown_t = str(feed["t"]) if feed["t"] is not None else ""
            crown_cap = datetime.fromtimestamp(feed["downloaded"],timezone.utc).isoformat()
            asian_source_tag = "ISPORTS_CROWN_INITIAL:"+feed["provider_id"]
            crown_grade = "A"
            is_strict_crown = True
        elif ov.get("crown_init_h") or ov.get("crown_init_t"):
            ok_t, why_t = validate_temporal_integrity(
                None, ov.get("captured_utc"), cur_ts, kickoff_ts, cutoff_minutes=cutoff_min
            )
            if ok_t:
                crown_h = ov.get("crown_init_h", "")
                crown_t = ov.get("crown_init_t", "")
                crown_cap = ov["captured_utc"]
                crown_grade = ov.get("opening_evidence_grade") if ov.get("opening_evidence_grade") in ("A", "B", "C") else "A"
                asian_source_tag = "MANUAL_CROWN_CSV"
                is_strict_crown = (crown_grade == "A")
            else:
                asian_source_tag = f"REJECTED_MANUAL_CROWN:{why_t}"
                temporal_rejections.append(f"CROWN_MANUAL:{why_t}")
        else:
            cr_ah_init = self.store.get_earliest_main_line(fixture_id, "Crown", "AH")
            cr_ou_init = self.store.get_earliest_main_line(fixture_id, "Crown", "OU")
            if cr_ah_init or cr_ou_init:
                ref_snap = cr_ah_init or cr_ou_init
                ok_t, why_t = validate_temporal_integrity(
                    ref_snap.get("api_update_iso"),
                    ref_snap.get("captured_utc_iso"),
                    cur_ts,
                    kickoff_ts,
                    cutoff_minutes=cutoff_min,
                )
                if not ok_t:
                    asian_source_tag = f"REJECTED_API_CROWN:{why_t}"
                    temporal_rejections.append(f"CROWN_API:{why_t}")
                else:
                    mkt_ref = "AH" if cr_ah_init else "OU"
                    crown_grade = self._grade_api_opening(fixture_id, "Crown", mkt_ref, ref_snap, kickoff_ts, min_lead_h)
                    if crown_grade != "D" or not req_early:
                        crown_h = cr_ah_init["line"] if cr_ah_init else ""
                        crown_t = cr_ou_init["line"] if cr_ou_init else ""
                        crown_cap = ref_snap["captured_utc_iso"]
                        asian_source_tag = f"Crown_GRADE_{crown_grade}"
                        is_strict_crown = (crown_grade == "A")
                    else:
                        asian_source_tag = f"REJECTED_GRADE_D_CROWN(<{min_lead_h:.0f}h)"
            elif not self.cfg.get("strict_crown_required", True) and self.cfg.get("asian_proxy_bookmaker"):
                proxy_bm = str(self.cfg["asian_proxy_bookmaker"]).strip()
                pr_ah = self.store.get_earliest_main_line(fixture_id, proxy_bm, "AH")
                pr_ou = self.store.get_earliest_main_line(fixture_id, proxy_bm, "OU")
                if pr_ah or pr_ou:
                    ref_snap = pr_ah or pr_ou
                    ok_t, why_t = validate_temporal_integrity(
                        ref_snap.get("api_update_iso"),
                        ref_snap.get("captured_utc_iso"),
                        cur_ts,
                        kickoff_ts,
                        cutoff_minutes=cutoff_min,
                    )
                    if ok_t:
                        crown_h = pr_ah["line"] if pr_ah else ""
                        crown_t = pr_ou["line"] if pr_ou else ""
                        crown_cap = ref_snap["captured_utc_iso"]
                        asian_source_tag = f"PROXY:{proxy_bm}"
                        crown_grade = "D"
                        is_strict_crown = False
                    else:
                        temporal_rejections.append(f"PROXY:{why_t}")

        # Explicit, dual-sided opening history only. Never change a frozen decision.
        web=harvester.opening(self.harvest.get((fixture_id,kickoff_ts),()),cur_ts,kickoff_ts,cutoff_min,min_lead_h if req_early else 0)
        if not pin_init_t and not ov.get("pin_init_t") and "pin_t" in web:
            pin_init_t,pin_cap,_=web["pin_t"]
            pin_provenance="ODDSPORTAL_PIN_OPEN"
            pin_grade="B"
        if asian_source_tag=="NONE" and ("crown_h" in web or "crown_t" in web):
            crown_h=web.get("crown_h",("",))[0]
            crown_t=web.get("crown_t",("",))[0]
            crown_cap=max(web[k][1] for k in ("crown_h","crown_t") if k in web)
            asian_source_tag="ODDSPORTAL_CROWN_OPEN"
            crown_grade="B"
            is_strict_crown=False
        return {
            "pin_init_t": pin_init_t,
            "pin_cap": pin_cap,
            "pin_provenance": pin_provenance,
            "pin_grade": pin_grade,
            "crown_init_h": crown_h,
            "crown_init_t": crown_t,
            "crown_cap": crown_cap,
            "crown_grade": crown_grade,
            "asian_source_tag": asian_source_tag,
            "is_strict_crown": is_strict_crown,
            "temporal_rejections": temporal_rejections,
        }

    def _resolve_execution_odds(
        self,
        fixture_id: int,
        bet_market: str,
        bet_side: str,
        asian_source_tag: str,
        rule_code: str = "",
        manual_overrides: Optional[Dict[int, Dict[str, Any]]] = None,
        now_ts: Optional[int] = None,
        kickoff_ts: Optional[int] = None,
    ) -> Tuple[Optional[float], Optional[float], Optional[str]]:
        """
        Strict execution/closing odds resolver (V2.3):
        - Enforces `quoted <= captured <= now < kickoff` (rejects missing & future 2099 timestamps).
        - ZERO silent fallback to Pinnacle / Bet365 / Sbobet / 188Bet.
        - Rejects stale execution snapshots older than `max_exec_quote_age_minutes`.
        """
        if not bet_market or not bet_side:
            return None, None, None
        cur_ts = now_ts if now_ts is not None else int(datetime.now(timezone.utc).timestamp())

        ov = (manual_overrides or {}).get(fixture_id) or {}
        if ov.get("crown_exec_line") and ov.get("crown_exec_hk"):
            exec_ts_str = ov.get("exec_captured_utc") or ""
            ok_t, why_t = validate_temporal_integrity(None, exec_ts_str, cur_ts, kickoff_ts, cutoff_minutes=None)
            if not ok_t:
                return None, None, f"REJECTED_MANUAL_EXEC:{why_t}"
            try:
                return float(ov["crown_exec_line"]), round(float(ov["crown_exec_hk"]), 4), "MANUAL_CROWN_EXEC"
            except ValueError:
                return None, None, "REJECTED_MANUAL_EXEC:INVALID_NUMBER"

        strict_exec = bool(self.cfg.get("strict_exec_crown_only", True))
        allow_pin_m1 = bool(self.cfg.get("allow_pinnacle_exec_for_m1", False))
        allowed_books: List[Tuple[str, str]] = []

        if strict_exec:
            allowed_books.append(("Crown", "Crown"))
            if rule_code == "M1严" and allow_pin_m1:
                allowed_books.append(("Pinnacle", "EXEC_PINNACLE_M1_OPTIN"))
        else:
            if asian_source_tag.startswith("PROXY:"):
                pb = asian_source_tag.split(":", 1)[1]
                allowed_books.append((pb, f"EXEC_PROXY:{pb}"))
            else:
                allowed_books.append(("Crown", "Crown"))
                if rule_code == "M1严" and allow_pin_m1:
                    allowed_books.append(("Pinnacle", "EXEC_PINNACLE_M1_OPTIN"))

        max_age_sec = int(self.cfg.get("max_exec_quote_age_minutes", 90)) * 60
        saw_stale = False
        saw_temporal_err = None
        for bm, tag in allowed_books:
            snap = self.store.get_latest_main_line(fixture_id, bm, bet_market)
            if not snap:
                continue
            ok_t, why_t = validate_temporal_integrity(
                snap.get("api_update_iso"),
                snap.get("captured_utc_iso"),
                cur_ts,
                kickoff_ts,
                cutoff_minutes=None,
            )
            if not ok_t:
                saw_temporal_err = f"REJECTED_API_EXEC:{why_t}"
                continue
            cap_ts = _parse_iso_ts(snap.get("captured_utc_iso"))
            if cap_ts is not None and (cur_ts - cap_ts) > max_age_sec:
                saw_stale = True
                continue
            line_val = float(snap["line"])
            if bet_market == "AH":
                dec_odd = float(snap["home_or_over"] if bet_side == "主队" else snap["away_or_under"])
            else:
                dec_odd = float(snap["home_or_over"] if bet_side == "大球" else snap["away_or_under"])
            hk_odd = round(dec_odd - 1.0, 4)
            if hk_odd > 0:
                return line_val, hk_odd, f"{tag}:{bet_market}"

        if saw_temporal_err:
            return None, None, saw_temporal_err
        if saw_stale:
            return None, None, "STALE_EXEC_SNAPSHOT"
        return None, None, "MISSING_CROWN_EXEC"

    def stage_lock(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_ts = int(now.timestamp())
        now_iso = now.isoformat()

        cutoff_min = int(self.cfg.get("cutoff_minutes", 60))
        min_lock_min = max(int(self.cfg.get("lock_window_min_minutes", 60)), cutoff_min)
        ready = self.store.get_fixtures_ready_to_lock(
            now_ts=now_ts,
            min_minutes_before_ko=min_lock_min,
            max_minutes_before_ko=int(self.cfg.get("lock_window_max_minutes", 180)),
        )
        if not ready:
            return {"matches_locked": 0, "locked_ids": []}

        manual_overrides = load_manual_crown_overrides(self.root / self.cfg.get("manual_crown_csv", "manual_crown_overrides.csv"))
        csv_rows: List[Dict[str, str]] = []
        fixture_meta_by_mid: Dict[str, Dict[str, Any]] = {}

        for f in ready:
            fid = int(f["fixture_id"])
            mid = f"APIFB_{fid}"
            quotes = self.store.get_latest_m0_quotes(fid)
            m0_quotes = [q for q in quotes if q["bookmaker"] in M0_SIX_BOOKS]
            if not m0_quotes:
                continue

            asian = self._resolve_asian_lines(fid, manual_overrides, kickoff_ts=int(f["kickoff_ts"]), now_ts=now_ts)
            fixture_meta_by_mid[mid] = {"fixture": f, "asian": asian}

            for q in m0_quotes:
                # Ensure quoted <= captured <= cutoff discipline
                q_ts = q["api_update_iso"]
                c_ts = q["captured_utc_iso"]
                if q_ts > c_ts:
                    q_ts = c_ts
                csv_rows.append({
                    "id": mid,
                    "match": f["match_name"],
                    "kickoff": f["kickoff_iso"],
                    "status": "scheduled" if f["status_short"] == "NS" else f["status_short"],
                    "company": q["bookmaker"],
                    "platform": PLATFORM_ID,
                    "market": q["market"],
                    "line": q["line"],
                    "home": q["home_or_over"],
                    "draw": q["draw"],
                    "away": q["away_or_under"],
                    "quoted": q_ts,
                    "captured": c_ts,
                    "source": f"api-football:fixture={fid}",
                    "crown_init_h": asian["crown_init_h"],
                    "crown_init_t": asian["crown_init_t"],
                    "pin_init_t": asian["pin_init_t"],
                    "asian_captured": asian["crown_cap"] or asian["pin_cap"],
                    "has_verified_initial_asian": "1" if (asian["is_strict_crown"] or asian["pin_init_t"]) else "0",
                    "m2_ai_P": "",
                    "m2_ai_O25": "",
                    "m2_delta_reason": "",
                    "m2_evidence_source": "",
                    "m2_timestamp": "",
                })

        if not csv_rows:
            return {"matches_locked": 0, "locked_ids": []}

        # Write temporary input CSV and lock through verified V1.1 dual-layer engine
        with tempfile.TemporaryDirectory() as tmpd:
            tmp_csv = Path(tmpd) / "auto_batch_input.csv"
            with open(tmp_csv, "w", encoding="utf-8-sig", newline="") as fp:
                w = csv.DictWriter(fp, fieldnames=list(QUOTE_FIELDS))
                w.writeheader()
                w.writerows(csv_rows)

            res = self.engine.run_batch(
                input_csv=str(tmp_csv),
                vault_root=str(self.vault_dir),
                mode="lock",
                now_iso=now_iso,
                require_before_cutoff=False,
                cutoff_minutes=int(self.cfg.get("cutoff_minutes", 60)),
                enforce_platform_whitelist=True,
            )

        # Record provenance & pre-match execution odds for each locked row
        with self.engine._connect() as conn:
            for lock_id in res["locked_ids"]:
                row = conn.execute(
                    "SELECT match_id, rule_status, rule_code, bet_market, bet_side FROM forward_predictions_v1_1 WHERE lock_id = ?",
                    (lock_id,),
                ).fetchone()
                meta = fixture_meta_by_mid[row["match_id"]]
                f = meta["fixture"]
                asian = meta["asian"]
                ex_line, ex_hk, ex_src = (None, None, None)
                if row["rule_status"] == "命中":
                    ex_line, ex_hk, ex_src = self._resolve_execution_odds(
                        int(f["fixture_id"]),
                        row["bet_market"],
                        row["bet_side"],
                        asian["asian_source_tag"],
                        rule_code=row["rule_code"] or "",
                        manual_overrides=manual_overrides,
                        now_ts=now_ts,
                        kickoff_ts=int(f["kickoff_ts"]),
                    )
                self.store.record_lock_provenance(
                    lock_id=lock_id,
                    fixture_id=int(f["fixture_id"]),
                    league_name=f["league_name"],
                    asian_source_tag=asian["asian_source_tag"],
                    is_strict_crown=asian["is_strict_crown"],
                    pin_init_captured_iso=asian["pin_cap"] or None,
                    crown_init_captured_iso=asian["crown_cap"] or None,
                    exec_bet_line=ex_line,
                    exec_hk_odds=ex_hk,
                    exec_odds_source=ex_src,
                )
                pred_books = conn.execute(
                    "SELECT books_1x2, books_ou FROM forward_predictions_v1_1 WHERE lock_id = ?",
                    (lock_id,),
                ).fetchone()
                q_tier = classify_six_book_tier(pred_books["books_1x2"], pred_books["books_ou"]) if pred_books else "D"
                if asian.get("temporal_rejections"):
                    lc_state = "QUARANTINED"
                    q_reason = ";".join(asian["temporal_rejections"])
                elif row["rule_status"] == "命中":
                    lc_state = "EXECUTION_LOCKED" if (ex_line is not None and ex_hk is not None) else "WAIT_EXECUTION"
                    q_reason = None
                else:
                    lc_state = "PREDICTION_LOCKED"
                    q_reason = None
                self.store.upsert_lifecycle(
                    lock_id=lock_id,
                    fixture_id=int(f["fixture_id"]),
                    lifecycle_state=lc_state,
                    opening_evidence_grade=asian.get("crown_grade", "NONE"),
                    pin_opening_grade=asian.get("pin_grade", "NONE"),
                    quality_tier_6books=q_tier,
                    exec_frozen_at_iso=now_iso if lc_state == "EXECUTION_LOCKED" else None,
                    exec_minutes_before_ko=round((int(f["kickoff_ts"]) - now_ts) / 60.0, 1) if lc_state == "EXECUTION_LOCKED" else None,
                    quarantine_reason=q_reason,
                )

        return {
            "matches_locked": len(res["locked_ids"]),
            "locked_ids": res["locked_ids"],
            "vault_dir": res["vault_dir"],
            "manifest_sha256": res["manifest_sha256"],
        }

    # ------------------------------------------------------------------
    # Stage 3: Auto-Settle Strictly on 90-Min Official Score (`score.fulltime`)
    # ------------------------------------------------------------------
    def stage_settle(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_ts = int(now.timestamp())
        pending = self.store.get_unsettled_locked_fixtures(
            now_ts=now_ts,
            settle_delay_minutes=int(self.cfg.get("settle_delay_minutes", 120)),
        )
        if not pending:
            return {"matches_settled": 0, "settled": []}

        # Refresh finished scores from API-Football (20 IDs per batch)
        fids = [int(r["fixture_id"]) for r in pending]
        raw_updates = self.client.fetch_fixtures_by_ids(fids)
        parsed_updates = [parse_fixture_record(x) for x in raw_updates]
        self.store.upsert_fixtures(parsed_updates)
        by_fid = {f["fixture_id"]: f for f in parsed_updates}

        settled_out = []
        stake = float(self.cfg.get("stake_rmb", 1000.0))

        for r in pending:
            fid = int(r["fixture_id"])
            upd = by_fid.get(fid)
            if not upd:
                continue
            st = upd["status_short"]
            # Only settle official completed 90-minute matches (FT / AET / PEN)
            if st not in ("FT", "AET", "PEN"):
                continue
            if upd["ft_home"] is None or upd["ft_away"] is None:
                continue

            bet_line = r.get("exec_bet_line")
            hk_odds = r.get("exec_hk_odds")
            missing_exec = (r["rule_status"] == "命中" and (bet_line is None or hk_odds is None))
            sres = self.engine.settle_match(
                lock_id=r["lock_id"],
                home_goals_90m=int(upd["ft_home"]),
                away_goals_90m=int(upd["ft_away"]),
                score_source=f"api-football:status={st}:score.fulltime",
                bet_line_used=float(bet_line) if not missing_exec and bet_line is not None else None,
                hk_odds_used=float(hk_odds) if not missing_exec and hk_odds is not None else None,
                stake_rmb=stake,
                settled_at_iso=now.isoformat(),
                allow_missing_execution=True,
            )
            self.store.upsert_lifecycle(
                lock_id=r["lock_id"],
                fixture_id=fid,
                lifecycle_state="MISSING_EXECUTION" if missing_exec else "SETTLED",
                opening_evidence_grade="NONE",
                pin_opening_grade="NONE",
                quality_tier_6books="D",
            )
            settled_out.append(sres)

        return {"matches_settled": len(settled_out), "settled": settled_out}


    # ------------------------------------------------------------------
    # Stage 2.5: Live 24-Hour Match Scanner & Bet Radar (Read-Only Preview)
    # ------------------------------------------------------------------
    def stage_scan_24h(self, now_dt: Optional[datetime] = None, hours_ahead: int = 24) -> Dict[str, Any]:
        """Scan all matches in [now-3h, now+24h] and evaluate live bet signals."""
        now = now_dt or datetime.now(timezone.utc)
        now_ts = int(now.timestamp())
        now_iso = now.isoformat()
        window_fixtures = self.store.get_fixtures_in_window(now_ts=now_ts, hours_back=3, hours_ahead=int(hours_ahead))
        if not window_fixtures:
            if self.store.get_radar_24h():
                raise RuntimeError("扫描为空，保留上次赛程快照，请核对 API 配额及时间窗口")
            return {"scanned_24h": 0, "actionable_bets": 0, "pending_check": 0}

        # Load already locked records by fixture_id
        locked_by_fid: Dict[int, Dict[str, Any]] = {}
        with self.store._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT v.fixture_id, v.asian_source_tag, v.exec_bet_line, v.exec_hk_odds,
                           p.m0_prop_P, p.m0_fav_side, p.m0_prop_O25, p.books_1x2, p.books_ou,
                           p.crown_init_h, p.crown_init_t, p.pin_init_t,
                           p.rule_status, p.rule_code, p.bet_market, p.bet_side, p.rule_reason
                    FROM lock_provenance_v2 v
                    JOIN forward_predictions_v1_1 p ON p.lock_id = v.lock_id
                    """
                ).fetchall()
                for r in rows:
                    locked_by_fid[int(r["fixture_id"])] = dict(r)
            except Exception:
                pass

        manual_overrides = load_manual_crown_overrides(self.root / self.cfg.get("manual_crown_csv", "manual_crown_overrides.csv"))
        radar_rows: List[Dict[str, Any]] = []
        actionable = 0
        pending_check = 0

        for f in window_fixtures:
            fid = int(f["fixture_id"])
            if fid in locked_by_fid:
                lk = locked_by_fid[fid]
                st = lk["rule_status"] or ""
                if st == "命中":
                    sig = "已锁单可下注"
                    actionable += 1
                elif st == "待核":
                    sig = pending(lk.get("rule_reason"),lk.get("crown_init_h"),lk.get("crown_init_t"))
                    pending_check += 1
                else:
                    sig = "观望·未触发"
                radar_rows.append({
                    "fixture_id": fid,
                    "league_name": f["league_name"],
                    "match_name": f["match_name"],
                    "kickoff_iso": f["kickoff_iso"],
                    "kickoff_ts": f["kickoff_ts"],
                    "status_short": f["status_short"],
                    "m0_prop_P": lk.get("m0_prop_P"),
                    "m0_fav_side": lk.get("m0_fav_side") or "",
                    "m0_prop_O25": lk.get("m0_prop_O25"),
                    "books_1x2": lk.get("books_1x2") or "",
                    "books_ou": lk.get("books_ou") or "",
                    "crown_init_h": "" if lk.get("crown_init_h") is None else str(lk.get("crown_init_h")),
                    "crown_init_t": "" if lk.get("crown_init_t") is None else str(lk.get("crown_init_t")),
                    "pin_init_t": "" if lk.get("pin_init_t") is None else str(lk.get("pin_init_t")),
                    "asian_source_tag": lk.get("asian_source_tag") or "NONE",
                    "is_locked": 1,
                    "bet_signal": sig,
                    "rule_code": lk.get("rule_code") or "",
                    "bet_market": lk.get("bet_market") or "",
                    "bet_side": lk.get("bet_side") or "",
                    "exec_bet_line": lk.get("exec_bet_line"),
                    "exec_hk_odds": lk.get("exec_hk_odds"),
                    "rule_reason": lk.get("rule_reason") or "",
                    "updated_utc_iso": now_iso,
                })
                continue

            # Unlocked 24h match: live read-only preview evaluation
            quotes = self.store.get_latest_m0_quotes(fid)
            m0_quotes = [q for q in quotes if q["bookmaker"] in M0_SIX_BOOKS]
            asian = self._resolve_asian_lines(fid, manual_overrides, kickoff_ts=int(f["kickoff_ts"]), now_ts=now_ts)
            if not m0_quotes:
                radar_rows.append({
                    "fixture_id": fid,
                    "league_name": f["league_name"],
                    "match_name": f["match_name"],
                    "kickoff_iso": f["kickoff_iso"],
                    "kickoff_ts": f["kickoff_ts"],
                    "status_short": f["status_short"],
                    "crown_init_h": asian["crown_init_h"],
                    "crown_init_t": asian["crown_init_t"],
                    "pin_init_t": asian["pin_init_t"],
                    "asian_source_tag": asian["asian_source_tag"] + ("|ODDSPORTAL_PIN_OPEN" if asian.get("pin_provenance")=="ODDSPORTAL_PIN_OPEN" else ""),
                    "is_locked": 0,
                    "bet_signal": "待出赔率",
                    "rule_reason": "赛程已入库，等待六家欧赔报价更新",
                    "updated_utc_iso": now_iso,
                })
                continue

            mid = f"APIFB_{fid}"
            preview_rows = []
            for q in m0_quotes:
                q_ts = q["api_update_iso"]
                c_ts = q["captured_utc_iso"]
                if q_ts > c_ts:
                    q_ts = c_ts
                preview_rows.append({
                    "id": mid,
                    "match": f["match_name"],
                    "kickoff": f["kickoff_iso"],
                    "status": "scheduled" if f["status_short"] == "NS" else f["status_short"],
                    "company": q["bookmaker"],
                    "platform": PLATFORM_ID,
                    "market": q["market"],
                    "line": q["line"],
                    "home": q["home_or_over"],
                    "draw": q["draw"],
                    "away": q["away_or_under"],
                    "quoted": q_ts,
                    "captured": c_ts,
                    "source": f"api-football:fixture={fid}",
                    "crown_init_h": asian["crown_init_h"],
                    "crown_init_t": asian["crown_init_t"],
                    "pin_init_t": asian["pin_init_t"],
                    "asian_captured": asian["crown_cap"] or asian["pin_cap"],
                    "has_verified_initial_asian": "1" if (asian["is_strict_crown"] or asian["pin_init_t"]) else "0",
                    "m2_ai_P": "", "m2_ai_O25": "", "m2_delta_reason": "", "m2_evidence_source": "", "m2_timestamp": "",
                })
            # Evaluate in-memory with zero cutoff rejection for early 24h preview
            out_m0, _ = calculate_m0_and_m1(preview_rows, cutoff_minutes=0, enforce_platform_whitelist=True)
            m0 = out_m0[0] if out_m0 else {}
            p_val = float(m0["m0_prop_P"]) if m0.get("m0_prop_P") else None
            o_val = float(m0["m0_prop_O25"]) if m0.get("m0_prop_O25") else None
            ch = float(asian["crown_init_h"]) if asian["crown_init_h"] else None
            ct = float(asian["crown_init_t"]) if asian["crown_init_t"] else None
            pt = float(asian["pin_init_t"]) if asian["pin_init_t"] else None
            rule = evaluate_four_rules_v1(
                P=p_val,
                O=o_val,
                fav_side=m0.get("m0_fav_side") or None,
                crown_init_h=ch,
                crown_init_t=ct,
                pin_init_t=pt,
            )
            exec_line, exec_hk = None, None
            if rule.status == "命中":
                sig = "24h预命中·待赛前锁单"
                actionable += 1
                exec_line, exec_hk, _ = self._resolve_execution_odds(
                    fid,
                    rule.bet_market or "",
                    rule.bet_side or "",
                    asian["asian_source_tag"],
                    rule_code=rule.rule_code or "",
                    manual_overrides=manual_overrides,
                    now_ts=now_ts,
                )
            elif rule.status == "待核":
                sig = pending(rule.reason,ch,ct)
                pending_check += 1
            else:
                sig = "观望·未触发"

            radar_rows.append({
                "fixture_id": fid,
                "league_name": f["league_name"],
                "match_name": f["match_name"],
                "kickoff_iso": f["kickoff_iso"],
                "kickoff_ts": f["kickoff_ts"],
                "status_short": f["status_short"],
                "m0_prop_P": p_val,
                "m0_fav_side": m0.get("m0_fav_side") or "",
                "m0_prop_O25": o_val,
                "books_1x2": m0.get("books_1x2") or "",
                "books_ou": m0.get("books_ou") or "",
                "crown_init_h": asian["crown_init_h"],
                "crown_init_t": asian["crown_init_t"],
                "pin_init_t": asian["pin_init_t"],
                "asian_source_tag": asian["asian_source_tag"] + ("|ODDSPORTAL_PIN_OPEN" if asian.get("pin_provenance")=="ODDSPORTAL_PIN_OPEN" else ""),
                "is_locked": 0,
                "bet_signal": sig,
                "rule_code": rule.rule_code or "",
                "bet_market": rule.bet_market or "",
                "bet_side": rule.bet_side or "",
                "exec_bet_line": exec_line,
                "exec_hk_odds": exec_hk,
                "rule_reason": rule.reason or "",
                "updated_utc_iso": now_iso,
            })

        self.store.replace_radar_24h(radar_rows)
        return {
            "scanned_24h": len(radar_rows),
            "actionable_bets": actionable,
            "pending_check": pending_check,
        }


    # ------------------------------------------------------------------
    # Stage 2.8: Decoupled Pre-Match Closing Line Refresh (V2.3)
    # ------------------------------------------------------------------
    def stage_refresh_execution(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        """
        Independently refreshes pre-match closing execution quotes for already-locked
        triggered matches in `[now, now + closing_refresh_window_minutes]` WITHOUT
        modifying immutable `forward_predictions_v1_1`.
        """
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_ts = int(now.timestamp())
        now_iso = now.isoformat()
        win_min = int(self.cfg.get("closing_refresh_window_minutes", 60))
        targets = self.store.get_matches_needing_closing_refresh(now_ts=now_ts, window_minutes=win_min)
        manual_overrides = load_manual_crown_overrides(self.root / self.cfg.get("manual_crown_csv", "manual_crown_overrides.csv"))
        updated = []

        for t in targets:
            fid = int(t["fixture_id"])
            ko_ts = int(t["kickoff_ts"])
            try:
                raw_odds = self.client.fetch_prematch_odds(fixture_id=fid, max_pages=3)
                snaps = []
                for item in raw_odds:
                    snaps.extend(parse_odds_response_item(item, now_iso))
                if snaps:
                    self.store.append_snapshots(snaps)
            except Exception:
                pass

            ex_line, ex_hk, ex_src = self._resolve_execution_odds(
                fid,
                t["bet_market"],
                t["bet_side"],
                t["asian_source_tag"],
                rule_code=t["rule_code"] or "",
                manual_overrides=manual_overrides,
                now_ts=now_ts,
                kickoff_ts=ko_ts,
            )
            if ex_line is not None and ex_hk is not None and ex_src:
                mins_before = round((ko_ts - now_ts) / 60.0, 2)
                bm_name = ex_src.split(":", 1)[0]
                self.store.append_execution_quote_and_update_provenance(
                    lock_id=t["lock_id"],
                    fixture_id=fid,
                    bookmaker=bm_name,
                    market=t["bet_market"],
                    line=ex_line,
                    hk_odds=ex_hk,
                    api_update_iso=now_iso,
                    captured_utc_iso=now_iso,
                    minutes_before_ko=mins_before,
                    source_tag=ex_src,
                )
                self.store.upsert_lifecycle(
                    lock_id=t["lock_id"],
                    fixture_id=fid,
                    lifecycle_state="EXECUTION_LOCKED",
                    opening_evidence_grade="NONE",
                    pin_opening_grade="NONE",
                    quality_tier_6books="D",
                    exec_frozen_at_iso=now_iso,
                    exec_minutes_before_ko=mins_before,
                )
                updated.append({"lock_id": t["lock_id"], "line": ex_line, "hk": ex_hk, "source": ex_src, "mins_before_ko": mins_before})

        return {"checked": len(targets), "execution_updated": len(updated), "updates": updated}

    # ------------------------------------------------------------------
    # Stage 4: Refresh HTML Dashboard & CSV Ledgers
    # ------------------------------------------------------------------
    def stage_report(self) -> Dict[str, Any]:
        hist_json = self.data_dir / "historical_settled_hits.json"
        latest_log = self.reports_dir / "latest_screen_log.txt"
        return generate_reports(
            self.db_path,
            str(self.reports_dir),
            historical_json_path=str(hist_json) if hist_json.exists() else None,
            root_index_html=str(self.root / "index.html"),
            latest_log_path=str(latest_log) if latest_log.exists() else None,
            github_repo=str(self.cfg.get("github_repo") or "ethen2310-bot/football_auto"),
        )

    def audit_pending(self):
        archive=self.reports_dir/'audit_20261215.json'
        initial=not archive.exists()
        ids=[1622876,1622877,1629514,1654612,1650661,1634482,1634483,1554241,1622878,1654611,1604095,1634485,1634486,1654610,1643148,1643149,1643150,1643151,1650663,1632578,1635361,1635363,1637016,1655357,1655360,1655361,1655362,1624440,1622675,1645907,1628633,1628639,1631027,1560104,1565553,1600849,1637925,1657013,1548579,1584498,1555571,1612300,1648693,1560297,1551904,1551905,1621104,1621107,1621111,1621112,1621113,1621114,1621115,1621116,1621117,1596067,1656694,1647147,1655319,1598774,1603110,1598777,1602587,1600395,1603107,1618496,1557822,1588447,1596007,1596058,1596540,1596545,1596566,1596956,1596980,1597007,1597011,1638207,1647903,1654365,1640241,1640242,1648232,1634490,1634491,1634492,1621417,1629172,1648224,1634493,1642092,1642095,1604094,1604096,1634496,1619209,1619210,1619211,1619212,1619213,1635364,1635365,1655364,1655365,1655366,1655369,1655370,1619214,1627802,1628393,1635366,1638251,1655323,1656695,1621704,1621706,1621419,1621705,1628909,1649110,1557317,1611482,1627146,1648106,1652988,1654364,1656654] if initial else []
        prior={int(r['fixture_id']):r for r in self.store.get_radar_24h() if '待核' in r['bet_signal']}
        ids=list(dict.fromkeys(ids+list(prior)))
        try:
            fresh={int(m['fixture']['id']):parse_fixture_record(m) for m in self.client.fetch_fixtures_by_ids(ids)}
        except APIFootballError:
            fresh={}
        audit=[]
        for fid in ids:
            f=fresh.get(fid,{})
            d=dict(fid=fid,status=f.get('status_short','?'),ko=f.get('kickoff_iso'),match=f.get('match_name'))
            audit.append(d)
            if len(audit)>180 or (self.client.last_daily_remaining is not None and self.client.last_daily_remaining<600):
                d['error']='reserve'
                continue
            try:
                raw=self.client.fetch_prematch_odds(fixture_id=fid,max_pages=1)
                at=datetime.now(timezone.utc)
                q=[x for item in raw for x in parse_odds_response_item(item,at.isoformat()) if x['fixture_id']==fid]
                d.update(at=at.isoformat(),crown=sum(x['bookmaker']=='Crown' for x in q),pin=[x['line'] for x in q if x['bookmaker']=='Pinnacle' and x['market']=='OU' and x['is_main_line']],euro=[[x['bookmaker'],x['market'],x['home_or_over'],x['draw'],x['away_or_under'],x['api_update_iso']] for x in q if x['bookmaker'] in M0_SIX_BOOKS and (x['market']=='1X2' or (x['market']=='OU' and float(x['line'])==2.5))])
                r=prior.get(fid)
                if r and not r['is_locked'] and f.get('status_short')=='NS' and f['kickoff_ts']==r['kickoff_ts'] and f['match_name']==r['match_name'] and at.timestamp()<r['kickoff_ts']-60*int(self.cfg.get('cutoff_minutes',5)):
                    self.store.append_snapshots(q)
            except Exception as exc:
                d['error']=type(exc).__name__
        body=json.dumps(audit,ensure_ascii=False)
        (self.reports_dir/'pending_audit.json').write_text(body,encoding='utf8')
        if initial and all('error' not in d for d in audit):
            archive.write_text(body,encoding='utf8')
        print('PENDING_AUDIT',len(audit),sum('error' in d for d in audit))

    def run_all(self, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        t0_reqs = self.client.requests_made_this_run
        c_res = self.stage_collect(now_dt=now_dt)
        if now_dt is None:
            crown_feed.sync(self.store,int(self.cfg.get("cutoff_minutes",60)))
        l_res = self.stage_lock(now_dt=now_dt)
        ex_res = self.stage_refresh_execution(now_dt=now_dt)
        r24_res = self.stage_scan_24h(now_dt=now_dt)
        s_res = self.stage_settle(now_dt=now_dt)
        if now_dt is None and getattr(self.client,'_transport',None) is None:
            self.audit_pending()
            r24_res=self.stage_scan_24h()
        reqs_used = self.client.requests_made_this_run - t0_reqs
        self.store.log_run(
            mode="all",
            fixtures_fetched=c_res["fixtures_fetched"],
            snapshots_saved=c_res["snapshots_saved"],
            matches_locked=l_res["matches_locked"],
            matches_settled=s_res["matches_settled"],
            api_requests_used=reqs_used,
            api_daily_remaining=self.client.last_daily_remaining,
            notes="OK",
        )
        r_res = self.stage_report()
        return {
            "collect": c_res,
            "lock": l_res,
            "closing_refresh": ex_res,
            "radar_24h": r24_res,
            "settle": s_res,
            "report": r_res,
            "api_requests_used": reqs_used,
            "api_daily_remaining": self.client.last_daily_remaining,
        }



    def run_active_screen(
        self, hours_ahead: int = 24, now_dt: Optional[datetime] = None, print_stdout: bool = True
    ) -> Dict[str, Any]:
        """Active on-demand screening + full reproducible audit log (console + logs/ + dashboard)."""
        from vault_and_lock_v1_1 import get_engine_code_hashes
        bj_tz = timezone(timedelta(hours=8))
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_bj = now.astimezone(bj_tz).strftime("%Y-%m-%d %H:%M:%S UTC+8")
        ts_tag = now.strftime("%Y%m%d_%H%M%SZ")

        t0_reqs = self.client.requests_made_this_run
        c_res = self.stage_collect(now_dt=now)
        if now_dt is None:
            crown_feed.sync(self.store,int(self.cfg.get("cutoff_minutes",60)))
            now=datetime.now(timezone.utc)
        l_res = self.stage_lock(now_dt=now)
        ex_res = self.stage_refresh_execution(now_dt=now)
        r24_res = self.stage_scan_24h(now_dt=now, hours_ahead=hours_ahead)
        s_res = self.stage_settle(now_dt=now)
        reqs_used = self.client.requests_made_this_run - t0_reqs

        self.store.log_run(
            mode=f"manual_screen_{hours_ahead}h",
            fixtures_fetched=c_res["fixtures_fetched"],
            snapshots_saved=c_res["snapshots_saved"],
            matches_locked=l_res["matches_locked"],
            matches_settled=s_res["matches_settled"],
            api_requests_used=reqs_used,
            api_daily_remaining=self.client.last_daily_remaining,
            notes="MANUAL_ACTIVE_SCREEN",
        )

        # Build complete reproducible plain-text log
        safe_cfg = {k: v for k, v in self.cfg.items() if k != "api_key"}
        code_hashes = get_engine_code_hashes()
        radar_items = self.store.get_radar_24h()
        pmeta = getattr(self.client, "last_pagination_meta", {}) or {}

        lines = [
            "========================================================================",
            f"  足球量化 V2.3 主动筛选与可复现审计日志 | {ts_tag}",
            "========================================================================",
            f"运行时间 (北京时间): {now_bj}",
            f"运行时间 (UTC)     : {now.isoformat()}",
            f"扫描窗口           : 过去 3 小时 ~ 未来 {hours_ahead} 小时",
            f"API 请求消耗       : 本轮 {reqs_used} 次 | 今日剩余 {self.client.last_daily_remaining}",
            f"分页完整性         : {'完整' if pmeta.get('complete', True) else '截断 ' + str(pmeta.get('truncated_pages', 0)) + ' 页'} (fetched={pmeta.get('fetched_pages', 0)}/{pmeta.get('total_pages', 0)})",
            "",
            "[1] 核心引擎代码 SHA-256 指纹（用于严格复现核验）",
        ]
        for fn, h in sorted(code_hashes.items()):
            lines.append(f"  - {fn}: {h}")
        lines += [
            "",
            "[2] 本轮运行参数快照（已脱敏）",
            "  " + json.dumps(safe_cfg, ensure_ascii=False),
            "",
            "[3] 阶段执行结果汇总",
            f"  - 赛程拉取: {c_res['fixtures_fetched']} 场 | 赔率快照入库: {c_res['snapshots_saved']} 条",
            f"  - 赛前锁单: {l_res['matches_locked']} 场 | 锁单ID: {l_res.get('locked_ids', [])}",
            f"  - 存证目录: {l_res.get('vault_dir') or '本轮无新锁单'} | Manifest SHA256: {l_res.get('manifest_sha256') or '—'}",
            f"  - 临盘刷新: 检查 {ex_res['checked']} 场 | 更新 {ex_res['execution_updated']} 场",
            f"  - 赛果结算: {s_res['matches_settled']} 场",
            f"  - {hours_ahead}h 雷达扫描: 共 {r24_res['scanned_24h']} 场 | 可下注命中 {r24_res['actionable_bets']} 场 | 待核 {r24_res['pending_check']} 场",
            "",
            f"[4] 逐场筛选明细（共 {len(radar_items)} 场）",
        ]
        if not radar_items:
            lines.append("  （当前窗口内无比赛记录）")
        for idx, it in enumerate(radar_items, 1):
            p_s = f"{float(it['m0_prop_P'])*100:.2f}%" if it.get("m0_prop_P") not in (None, "") else "—"
            o_s = f"{float(it['m0_prop_O25'])*100:.2f}%" if it.get("m0_prop_O25") not in (None, "") else "—"
            bet_desc = f"{it.get('rule_code')} {it.get('bet_side')} {it.get('exec_bet_line') or ''}".strip() if it.get("rule_code") else "—"
            lines.append(
                f"  #{idx:02d} [{it['kickoff_iso'][:16]} UTC] fid={it['fixture_id']} | {it['league_name']} | {it['match_name']} "
                f"| P={p_s}({it.get('m0_fav_side') or '-'}) O2.5={o_s} | 1X2=[{it.get('books_1x2') or '-'}] OU=[{it.get('books_ou') or '-'}] "
                f"| 皇冠={it.get('crown_init_h') or '-'}/{it.get('crown_init_t') or '-'} 平博={it.get('pin_init_t') or '-'} "
                f"| 状态={it['bet_signal']} | 推荐={bet_desc} | 说明={it.get('rule_reason') or '-'}"
            )
        lines.append("========================================================================")
        log_text = "\n".join(lines) + "\n"

        # Save archived timestamped log + latest_screen_log.txt
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        archive_log = self.logs_dir / f"screen_{ts_tag}.log"
        latest_log = self.reports_dir / "latest_screen_log.txt"
        archive_log.write_text(log_text, encoding="utf-8")
        latest_log.write_text(log_text, encoding="utf-8")

        if print_stdout:
            print(log_text, flush=True)

        r_res = self.stage_report()
        return {
            "collect": c_res,
            "lock": l_res,
            "closing_refresh": ex_res,
            "radar_24h": r24_res,
            "settle": s_res,
            "report": r_res,
            "archive_log": str(archive_log),
            "latest_log": str(latest_log),
            "api_requests_used": reqs_used,
            "api_daily_remaining": self.client.last_daily_remaining,
        }


def run_demo_simulation(root_dir: Path) -> Dict[str, Any]:
    """Offline end-to-end demo using realistic API-Football v3 JSON responses (zero API calls)."""
    demo_dir = root_dir / "demo_output"
    demo_dir.mkdir(parents=True, exist_ok=True)
    ko_ts = int(datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc).timestamp())
    t_collect = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
    t_settle = datetime(2026, 12, 13, 17, 30, tzinfo=timezone.utc)
    phase = {"settled": False}

    def fake_transport(url: str, headers: Dict[str, str]):
        h = {"x-ratelimit-requests-remaining": "96", "x-ratelimit-remaining": "9"}
        if "/odds/bookmakers" in url:
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                {"id": 8, "name": "Bet365"}, {"id": 4, "name": "Pinnacle"},
                {"id": 7, "name": "William Hill"}, {"id": 11, "name": "1xBet"},
                {"id": 6, "name": "BetVictor"}, {"id": 3, "name": "Interwetten"},
            ]}
        if "/odds/bets" in url:
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                {"id": 1, "name": "Match Winner"}, {"id": 5, "name": "Goals Over/Under"},
                {"id": 4, "name": "Asian Handicap"},
            ]}
        if "/fixtures" in url:
            st = "FT" if phase["settled"] else "NS"
            ft = {"home": 1, "away": 0} if phase["settled"] else {"home": None, "away": None}
            st2 = "AET" if phase["settled"] else "NS"
            ft2 = {"home": 1, "away": 1} if phase["settled"] else {"home": None, "away": None}
            et2 = {"home": 2, "away": 1} if phase["settled"] else {"home": None, "away": None}
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                {
                    "fixture": {"id": 900001, "date": "2026-12-13T15:00:00+00:00", "timestamp": ko_ts, "status": {"short": st}},
                    "league": {"id": 39, "name": "Premier League", "country": "England", "season": 2026},
                    "teams": {"home": {"name": "Arsenal"}, "away": {"name": "Everton"}},
                    "score": {"fulltime": ft, "extratime": {"home": None, "away": None}},
                },
                {
                    "fixture": {"id": 900002, "date": "2026-12-13T15:00:00+00:00", "timestamp": ko_ts, "status": {"short": st2}},
                    "league": {"id": 135, "name": "Serie A", "country": "Italy", "season": 2026},
                    "teams": {"home": {"name": "Inter"}, "away": {"name": "Juventus"}},
                    "score": {"fulltime": ft2, "extratime": et2},
                },
            ]}
        if "/odds" in url:
            return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": [
                {
                    "fixture": {"id": 900001},
                    "update": "2026-12-13T12:45:00+00:00",
                    "bookmakers": [
                        {
                            "id": 4, "name": "Pinnacle",
                            "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "1.62"}, {"value": "Draw", "odd": "3.90"}, {"value": "Away", "odd": "5.80"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "2.08"}, {"value": "Under 2.5", "odd": "1.82"},
                                    {"value": "Over 2.75", "odd": "1.95"}, {"value": "Under 2.75", "odd": "1.93"},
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
                                    {"value": "Over 2.5", "odd": "2.10"}, {"value": "Under 2.5", "odd": "1.75"},
                                ]},
                            ],
                        },
                    ],
                },
                {
                    "fixture": {"id": 900002},
                    "update": "2026-12-13T12:45:00+00:00",
                    "bookmakers": [
                        {
                            "id": 4, "name": "Pinnacle",
                            "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.05"}, {"value": "Draw", "odd": "3.25"}, {"value": "Away", "odd": "3.85"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "2.15"}, {"value": "Under 2.5", "odd": "1.78"},
                                    {"value": "Over 2.75", "odd": "2.02"}, {"value": "Under 2.75", "odd": "1.88"},
                                ]},
                            ],
                        },
                        {
                            "id": 8, "name": "Bet365",
                            "bets": [
                                {"id": 1, "name": "Match Winner", "values": [
                                    {"value": "Home", "odd": "2.00"}, {"value": "Draw", "odd": "3.30"}, {"value": "Away", "odd": "3.90"}
                                ]},
                                {"id": 5, "name": "Goals Over/Under", "values": [
                                    {"value": "Over 2.5", "odd": "2.12"}, {"value": "Under 2.5", "odd": "1.76"},
                                ]},
                            ],
                        },
                    ],
                },
            ]}
        return 200, h, {"errors": [], "paging": {"current": 1, "total": 1}, "response": []}

    cfg = dict(DEFAULT_APP_CONFIG)
    cfg["lookahead_days"] = 0
    cfg["allow_pinnacle_exec_for_m1"] = True  # Demo opt-in to showcase M1严 5-state settlement
    cfg["require_early_opening_snapshot"] = False  # Demo single-step simulation
    client = APIFootballClient("DEMO_KEY", cache_path=str(demo_dir / "data/api_cache.json"), transport=fake_transport)
    runner = AutomatedResearchRunner(cfg, client=client, root_dir=demo_dir)
    # Step 1: Collect & Auto-Lock before kickoff
    r1 = runner.run_all(now_dt=t_collect)
    # Step 2: Match finishes -> Auto-Settle on 90-min score -> Refresh Dashboard
    phase["settled"] = True
    s_res = runner.stage_settle(now_dt=t_settle)
    rep = runner.stage_report()
    return {"pre_match": r1, "post_match_settle": s_res, "report": rep}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="API-Football v3 全自动足球量化研究程序 (V2.0 Auto)")
    ap.add_argument("--config", default=None, help="配置文件路径 (默认同目录 config.json)")
    ap.add_argument("--all", action="store_true", help="执行完整一轮：采集 -> 赛前锁单 -> 90分钟结算 -> 刷新看板")
    ap.add_argument("--screen-now", action="store_true", help="主动立即筛选最近N小时比赛并打印完整可复现审计日志")
    ap.add_argument("--hours-ahead", type=int, default=24, help="主动筛选向后扫描的小时数（默认24）")
    ap.add_argument("--closing", action="store_true", help="独立临盘刷新模式：仅为赛前60分钟内的已锁单命中场次更新最新临盘")
    ap.add_argument("--daemon", action="store_true", help="后台常驻模式，按配置间隔自动循环运行")
    ap.add_argument("--check-api", action="store_true", help="检测 API-Football 密钥、剩余配额及六家欧赔/平博/皇冠覆盖情况")
    ap.add_argument("--demo", action="store_true", help="离线演练模式（无需密钥，生成演示看板）")
    args = ap.parse_args(argv)

    if args.demo:
        out = run_demo_simulation(BASE_DIR)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    cfg = load_config(args.config)
    runner = AutomatedResearchRunner(cfg)

    if args.check_api:
        ref = runner.client.load_or_fetch_references(force_refresh=True)
        summary = {
            "api_ok": True,
            "daily_requests_remaining": runner.client.last_daily_remaining,
            "minute_requests_remaining": runner.client.last_minute_remaining,
            "total_bookmakers": ref["bookmakers_total"],
            "m0_six_present": ref["m0_six_present"],
            "m0_six_missing": ref["m0_six_missing"],
            "pinnacle_present": ref["pinnacle_present"],
            "crown_present": ref["crown_present"],
            "prematch_bet_ids": ref["prematch_bet_ids"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.screen_now:
        runner.run_active_screen(hours_ahead=args.hours_ahead, print_stdout=True)
        return 0

    if args.closing:
        c_res = runner.stage_refresh_execution()
        rep = runner.stage_report()
        print(json.dumps({"closing_refresh": c_res, "report": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.daemon:
        interval = max(15, int(cfg.get("poll_interval_minutes", 180))) * 60
        print(f"[V2.0 Auto] 后台自动模式已启动，每 {interval // 60} 分钟执行一次。按 Ctrl+C 停止。")
        while True:
            try:
                out = runner.run_all()
                print(f"[{datetime.now(timezone.utc).isoformat()}] 完成一轮运行: {json.dumps(out, ensure_ascii=False)}")
            except APIFootballError as e:
                print(f"[API 提醒] {e}", file=sys.stderr)
            except Exception as e:
                print(f"[运行异常] {e}", file=sys.stderr)
            time.sleep(interval)

    # Default: --all
    out = runner.run_all()
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
