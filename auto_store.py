#!/usr/bin/env python3
"""
Automated SQLite Snapshot & State Store (V2.0 Auto)
Co-located with V1.1 immutable tables (`forward_predictions_v1_1`, `forward_settlements_v1_1`):
  - `fixtures_catalog`: tracks upcoming/finished fixtures from API-Football
  - `odds_snapshots_raw`: append-only pre-match quote snapshots (enables true
    earliest-captured opening line extraction + latest pre-match M0 quotes)
  - `lock_provenance_v2`: records exact Asian bookmaker provenance (`Crown`,
    `MANUAL_CROWN_CSV`, or `PROXY:<book>`), opening snapshot capture time,
    and execution HK odds for each locked fixture
  - `automation_runs`: audit log of every scheduled run & remaining API quota
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

AUTO_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS fixtures_catalog (
    fixture_id INTEGER PRIMARY KEY,
    league_id INTEGER NOT NULL,
    league_name TEXT NOT NULL,
    country TEXT,
    season INTEGER,
    home_team TEXT NOT NULL,
    away_team TEXT NOT NULL,
    match_name TEXT NOT NULL,
    kickoff_iso TEXT NOT NULL,
    kickoff_ts INTEGER NOT NULL,
    status_short TEXT NOT NULL,
    ft_home INTEGER,
    ft_away INTEGER,
    updated_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS odds_snapshots_raw (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id INTEGER NOT NULL,
    bookmaker TEXT NOT NULL,
    market TEXT NOT NULL,        -- '1X2' | 'OU' | 'AH'
    line TEXT NOT NULL,          -- '' for 1X2, '2.5'/'2.75' for OU, '-0.5'/'-0.75' for AH
    home_or_over TEXT NOT NULL,
    draw TEXT NOT NULL,
    away_or_under TEXT NOT NULL,
    is_main_line INTEGER NOT NULL DEFAULT 0,
    api_update_iso TEXT NOT NULL,
    captured_utc_iso TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snap_fixture_mkt
ON odds_snapshots_raw (fixture_id, market, bookmaker, captured_utc_iso);

CREATE TABLE IF NOT EXISTS lock_provenance_v2 (
    lock_id TEXT PRIMARY KEY,
    fixture_id INTEGER NOT NULL UNIQUE,
    league_name TEXT NOT NULL,
    asian_source_tag TEXT NOT NULL,    -- 'Crown' | 'MANUAL_CROWN_CSV' | 'PROXY:<book>' | 'NONE'
    is_strict_crown INTEGER NOT NULL,  -- 1 if true Crown, 0 otherwise
    pin_init_captured_iso TEXT,
    crown_init_captured_iso TEXT,
    exec_bet_line REAL,
    exec_hk_odds REAL,
    exec_odds_source TEXT,
    created_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS automation_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at_iso TEXT NOT NULL,
    mode TEXT NOT NULL,
    fixtures_fetched INTEGER DEFAULT 0,
    snapshots_saved INTEGER DEFAULT 0,
    matches_locked INTEGER DEFAULT 0,
    matches_settled INTEGER DEFAULT 0,
    api_requests_used INTEGER DEFAULT 0,
    api_daily_remaining INTEGER,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS radar_24h_snapshots (
    fixture_id INTEGER PRIMARY KEY,
    league_name TEXT NOT NULL,
    match_name TEXT NOT NULL,
    kickoff_iso TEXT NOT NULL,
    kickoff_ts INTEGER NOT NULL,
    status_short TEXT NOT NULL,
    m0_prop_P REAL,
    m0_fav_side TEXT,
    m0_prop_O25 REAL,
    books_1x2 TEXT,
    books_ou TEXT,
    crown_init_h TEXT,
    crown_init_t TEXT,
    pin_init_t TEXT,
    asian_source_tag TEXT,
    is_locked INTEGER NOT NULL DEFAULT 0,
    bet_signal TEXT NOT NULL,
    rule_code TEXT,
    bet_market TEXT,
    bet_side TEXT,
    exec_bet_line REAL,
    exec_hk_odds REAL,
    rule_reason TEXT,
    updated_utc_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_quotes_v23 (
    exec_quote_id INTEGER PRIMARY KEY AUTOINCREMENT,
    lock_id TEXT NOT NULL,
    fixture_id INTEGER NOT NULL,
    bookmaker TEXT NOT NULL,
    market TEXT NOT NULL,
    line REAL NOT NULL,
    hk_odds REAL NOT NULL,
    api_update_iso TEXT NOT NULL,
    captured_utc_iso TEXT NOT NULL,
    minutes_before_ko REAL NOT NULL,
    source_tag TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_lifecycle_v23 (
    lock_id TEXT PRIMARY KEY,
    fixture_id INTEGER NOT NULL UNIQUE,
    lifecycle_state TEXT NOT NULL,       -- PREDICTION_LOCKED | WAIT_EXECUTION | EXECUTION_LOCKED | WAIT_RESULT | SETTLED | MISSING_EXECUTION | QUARANTINED
    opening_evidence_grade TEXT NOT NULL,-- A | B | C | D | NONE
    pin_opening_grade TEXT NOT NULL,     -- A | B | C | D | NONE
    quality_tier_6books TEXT NOT NULL,   -- S(6) | A(5) | B(4) | C(2-3) | D(0-1)
    exec_frozen_at_iso TEXT,
    exec_minutes_before_ko REAL,
    quarantine_reason TEXT,
    updated_at_iso TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_coverage_audit (
    audit_date TEXT PRIMARY KEY,
    total_fixtures INTEGER NOT NULL DEFAULT 0,
    with_1x2 INTEGER NOT NULL DEFAULT 0,
    with_direct_o25 INTEGER NOT NULL DEFAULT 0,
    with_all6_books INTEGER NOT NULL DEFAULT 0,
    with_crown INTEGER NOT NULL DEFAULT 0,
    with_pinnacle INTEGER NOT NULL DEFAULT 0,
    pagination_complete INTEGER NOT NULL DEFAULT 1,
    truncated_pages INTEGER NOT NULL DEFAULT 0,
    quota_skipped INTEGER NOT NULL DEFAULT 0,
    updated_at_iso TEXT NOT NULL
);
"""


class AutoStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        with self._connect() as conn:
            conn.executescript(AUTO_SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def upsert_fixtures(self, fixtures: List[Dict[str, Any]]) -> int:
        if not fixtures:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for f in fixtures:
                conn.execute(
                    """
                    INSERT INTO fixtures_catalog (
                        fixture_id, league_id, league_name, country, season,
                        home_team, away_team, match_name, kickoff_iso, kickoff_ts,
                        status_short, ft_home, ft_away, updated_at_iso
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(fixture_id) DO UPDATE SET
                        status_short=excluded.status_short,
                        ft_home=COALESCE(excluded.ft_home, fixtures_catalog.ft_home),
                        ft_away=COALESCE(excluded.ft_away, fixtures_catalog.ft_away),
                        kickoff_iso=excluded.kickoff_iso,
                        kickoff_ts=excluded.kickoff_ts,
                        updated_at_iso=excluded.updated_at_iso
                    """,
                    (
                        f["fixture_id"], f["league_id"], f["league_name"], f.get("country", ""),
                        f.get("season", 0), f["home_team"], f["away_team"], f["match_name"],
                        f["kickoff_iso"], f["kickoff_ts"], f["status_short"],
                        f.get("ft_home"), f.get("ft_away"), now_iso,
                    ),
                )
        return len(fixtures)

    def append_snapshots(self, snapshots: List[Dict[str, Any]]) -> int:
        if not snapshots:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO odds_snapshots_raw (
                    fixture_id, bookmaker, market, line, home_or_over, draw, away_or_under,
                    is_main_line, api_update_iso, captured_utc_iso
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s["fixture_id"], s["bookmaker"], s["market"], s["line"],
                        s["home_or_over"], s["draw"], s["away_or_under"],
                        int(s.get("is_main_line", 0)), s["api_update_iso"], s["captured_utc_iso"],
                    )
                    for s in snapshots
                ],
            )
        return len(snapshots)

    def get_fixtures_ready_to_lock(
        self, now_ts: int, min_minutes_before_ko: int, max_minutes_before_ko: int
    ) -> List[Dict[str, Any]]:
        lo_ts = now_ts + int(min_minutes_before_ko) * 60
        hi_ts = now_ts + int(max_minutes_before_ko) * 60
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fc.*
                FROM fixtures_catalog fc
                LEFT JOIN lock_provenance_v2 lp ON lp.fixture_id = fc.fixture_id
                WHERE lp.fixture_id IS NULL
                  AND fc.status_short = 'NS'
                  AND fc.kickoff_ts BETWEEN ? AND ?
                  AND EXISTS (
                      SELECT 1 FROM odds_snapshots_raw os WHERE os.fixture_id = fc.fixture_id
                  )
                ORDER BY fc.kickoff_ts ASC
                """,
                (lo_ts, hi_ts),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_earliest_main_line(
        self, fixture_id: int, bookmaker: str, market: str
    ) -> Optional[Dict[str, Any]]:
        """Returns the earliest captured main-line snapshot (Opening Line Capture)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM odds_snapshots_raw
                WHERE fixture_id = ? AND bookmaker = ? AND market = ? AND is_main_line = 1
                ORDER BY captured_utc_iso ASC, snapshot_id ASC
                LIMIT 1
                """,
                (fixture_id, bookmaker, market),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_main_line(
        self, fixture_id: int, bookmaker: str, market: str
    ) -> Optional[Dict[str, Any]]:
        """Returns the latest pre-match main-line snapshot (for execution HK odds)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM odds_snapshots_raw
                WHERE fixture_id = ? AND bookmaker = ? AND market = ? AND is_main_line = 1
                ORDER BY captured_utc_iso DESC, snapshot_id DESC
                LIMIT 1
                """,
                (fixture_id, bookmaker, market),
            ).fetchone()
            return dict(row) if row else None

    def get_latest_m0_quotes(self, fixture_id: int) -> List[Dict[str, Any]]:
        """
        Returns the latest captured snapshot per (bookmaker, market, line) for M0/M1 calculation:
          - 1X2 for all bookmakers
          - OU (all lines: direct 2.5 for M0_Prop_O25 + main line for isolated M1_Poisson)
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.*
                FROM odds_snapshots_raw s
                INNER JOIN (
                    SELECT bookmaker, market, line, MAX(snapshot_id) AS max_id
                    FROM odds_snapshots_raw
                    WHERE fixture_id = ? AND market IN ('1X2', 'OU')
                    GROUP BY bookmaker, market, line
                ) latest ON s.snapshot_id = latest.max_id
                ORDER BY s.market ASC, s.bookmaker ASC, s.line ASC
                """,
                (fixture_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_lock_provenance(
        self,
        lock_id: str,
        fixture_id: int,
        league_name: str,
        asian_source_tag: str,
        is_strict_crown: bool,
        pin_init_captured_iso: Optional[str],
        crown_init_captured_iso: Optional[str],
        exec_bet_line: Optional[float],
        exec_hk_odds: Optional[float],
        exec_odds_source: Optional[str],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lock_provenance_v2 (
                    lock_id, fixture_id, league_name, asian_source_tag, is_strict_crown,
                    pin_init_captured_iso, crown_init_captured_iso,
                    exec_bet_line, exec_hk_odds, exec_odds_source, created_at_iso
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lock_id, fixture_id, league_name, asian_source_tag, 1 if is_strict_crown else 0,
                    pin_init_captured_iso, crown_init_captured_iso,
                    exec_bet_line, exec_hk_odds, exec_odds_source,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def get_unsettled_locked_fixtures(self, now_ts: int, settle_delay_minutes: int = 120) -> List[Dict[str, Any]]:
        cutoff_ts = now_ts - int(settle_delay_minutes) * 60
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fp.*, lp.fixture_id, lp.league_name, lp.asian_source_tag,
                       lp.is_strict_crown, lp.exec_bet_line, lp.exec_hk_odds, lp.exec_odds_source,
                       fc.kickoff_ts, fc.status_short, fc.ft_home, fc.ft_away
                FROM forward_predictions_v1_1 fp
                INNER JOIN lock_provenance_v2 lp ON lp.lock_id = fp.lock_id
                INNER JOIN fixtures_catalog fc ON fc.fixture_id = lp.fixture_id
                LEFT JOIN forward_settlements_v1_1 fs ON fs.lock_id = fp.lock_id
                WHERE fs.lock_id IS NULL
                  AND fc.kickoff_ts <= ?
                ORDER BY fc.kickoff_ts ASC
                """,
                (cutoff_ts,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_bookmaker_coverage_summary(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT bookmaker,
                       COUNT(DISTINCT fixture_id) AS fixtures_covered,
                       COUNT(*) AS total_snapshots,
                       MAX(captured_utc_iso) AS last_seen_utc
                FROM odds_snapshots_raw
                GROUP BY bookmaker
                ORDER BY fixtures_covered DESC, bookmaker ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def log_run(
        self,
        mode: str,
        fixtures_fetched: int,
        snapshots_saved: int,
        matches_locked: int,
        matches_settled: int,
        api_requests_used: int,
        api_daily_remaining: Optional[int],
        notes: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO automation_runs (
                    run_at_iso, mode, fixtures_fetched, snapshots_saved,
                    matches_locked, matches_settled, api_requests_used,
                    api_daily_remaining, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    mode, fixtures_fetched, snapshots_saved,
                    matches_locked, matches_settled, api_requests_used,
                    api_daily_remaining, notes,
                ),
            )

    def get_fixtures_in_window(
        self, now_ts: int, hours_back: int = 3, hours_ahead: int = 24
    ) -> List[Dict[str, Any]]:
        """Return fixtures kicking off within [now - hours_back, now + hours_ahead]."""
        lo = now_ts - hours_back * 3600
        hi = now_ts + hours_ahead * 3600
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM fixtures_catalog
                WHERE kickoff_ts BETWEEN ? AND ?
                  AND status_short NOT IN ('CANC', 'ABD', 'AWD', 'WO')
                ORDER BY kickoff_ts ASC, fixture_id ASC
                """,
                (lo, hi),
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_radar_24h(self, items: List[Dict[str, Any]]) -> int:
        """Replace live 24h radar cache (strictly separate from immutable lock tables)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM radar_24h_snapshots")
            for it in items:
                conn.execute(
                    """
                    INSERT INTO radar_24h_snapshots (
                        fixture_id, league_name, match_name, kickoff_iso, kickoff_ts,
                        status_short, m0_prop_P, m0_fav_side, m0_prop_O25,
                        books_1x2, books_ou, crown_init_h, crown_init_t, pin_init_t,
                        asian_source_tag, is_locked, bet_signal, rule_code,
                        bet_market, bet_side, exec_bet_line, exec_hk_odds,
                        rule_reason, updated_utc_iso
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        it["fixture_id"], it["league_name"], it["match_name"],
                        it["kickoff_iso"], it["kickoff_ts"], it["status_short"],
                        it.get("m0_prop_P"), it.get("m0_fav_side", ""), it.get("m0_prop_O25"),
                        it.get("books_1x2", ""), it.get("books_ou", ""),
                        it.get("crown_init_h", ""), it.get("crown_init_t", ""), it.get("pin_init_t", ""),
                        it.get("asian_source_tag", "NONE"), int(it.get("is_locked", 0)),
                        it["bet_signal"], it.get("rule_code", ""),
                        it.get("bet_market", ""), it.get("bet_side", ""),
                        it.get("exec_bet_line"), it.get("exec_hk_odds"),
                        it.get("rule_reason", ""), it["updated_utc_iso"],
                    ),
                )
        return len(items)

    def get_radar_24h(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM radar_24h_snapshots ORDER BY kickoff_ts ASC, fixture_id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def count_distinct_snapshot_batches(self, fixture_id: int, bookmaker: str, market: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(DISTINCT captured_utc_iso) AS cnt
                FROM odds_snapshots_raw
                WHERE fixture_id = ? AND bookmaker = ? AND market = ? AND is_main_line = 1
                """,
                (fixture_id, bookmaker, market),
            ).fetchone()
        return int(row["cnt"] or 0) if row else 0

    def upsert_lifecycle(
        self,
        lock_id: str,
        fixture_id: int,
        lifecycle_state: str,
        opening_evidence_grade: str,
        pin_opening_grade: str,
        quality_tier_6books: str,
        exec_frozen_at_iso: Optional[str] = None,
        exec_minutes_before_ko: Optional[float] = None,
        quarantine_reason: Optional[str] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO match_lifecycle_v23 (
                    lock_id, fixture_id, lifecycle_state, opening_evidence_grade,
                    pin_opening_grade, quality_tier_6books, exec_frozen_at_iso,
                    exec_minutes_before_ko, quarantine_reason, updated_at_iso
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(lock_id) DO UPDATE SET
                    lifecycle_state=excluded.lifecycle_state,
                    exec_frozen_at_iso=COALESCE(excluded.exec_frozen_at_iso, match_lifecycle_v23.exec_frozen_at_iso),
                    exec_minutes_before_ko=COALESCE(excluded.exec_minutes_before_ko, match_lifecycle_v23.exec_minutes_before_ko),
                    quarantine_reason=COALESCE(excluded.quarantine_reason, match_lifecycle_v23.quarantine_reason),
                    updated_at_iso=excluded.updated_at_iso
                """,
                (
                    lock_id, fixture_id, lifecycle_state, opening_evidence_grade,
                    pin_opening_grade, quality_tier_6books, exec_frozen_at_iso,
                    exec_minutes_before_ko, quarantine_reason, now_iso,
                ),
            )

    def append_execution_quote_and_update_provenance(
        self,
        lock_id: str,
        fixture_id: int,
        bookmaker: str,
        market: str,
        line: float,
        hk_odds: float,
        api_update_iso: str,
        captured_utc_iso: str,
        minutes_before_ko: float,
        source_tag: str,
    ) -> None:
        """Append pre-match closing quote audit row and update execution provenance (NEVER touches forward_predictions_v1_1)."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO execution_quotes_v23 (
                    lock_id, fixture_id, bookmaker, market, line, hk_odds,
                    api_update_iso, captured_utc_iso, minutes_before_ko, source_tag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lock_id, fixture_id, bookmaker, market, float(line), float(hk_odds),
                    api_update_iso, captured_utc_iso, float(minutes_before_ko), source_tag,
                ),
            )
            conn.execute(
                """
                UPDATE lock_provenance_v2
                SET exec_bet_line = ?, exec_hk_odds = ?, exec_odds_source = ?
                WHERE lock_id = ?
                """,
                (float(line), float(hk_odds), source_tag, lock_id),
            )

    def get_matches_needing_closing_refresh(self, now_ts: int, window_minutes: int = 60) -> List[Dict[str, Any]]:
        """Locked triggered matches before kickoff needing closing-line refresh (decoupled from prediction lock)."""
        hi = now_ts + window_minutes * 60
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT p.lock_id, v.fixture_id, p.rule_code, p.bet_market, p.bet_side,
                       v.asian_source_tag, f.kickoff_ts, f.kickoff_iso, f.match_name,
                       COALESCE(m.lifecycle_state, 'WAIT_EXECUTION') AS lifecycle_state
                FROM forward_predictions_v1_1 p
                JOIN lock_provenance_v2 v ON v.lock_id = p.lock_id
                JOIN fixtures_catalog f ON f.fixture_id = v.fixture_id
                LEFT JOIN match_lifecycle_v23 m ON m.lock_id = p.lock_id
                LEFT JOIN forward_settlements_v1_1 s ON s.lock_id = p.lock_id
                WHERE p.rule_status = '命中'
                  AND s.lock_id IS NULL
                  AND f.kickoff_ts > ?
                  AND f.kickoff_ts <= ?
                  AND COALESCE(m.lifecycle_state, 'WAIT_EXECUTION') NOT IN ('QUARANTINED', 'SETTLED')
                ORDER BY f.kickoff_ts ASC
                """,
                (now_ts, hi),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_daily_coverage(
        self,
        audit_date: str,
        pagination_complete: bool,
        truncated_pages: int,
        quota_skipped: int,
    ) -> Dict[str, Any]:
        """Compute & store daily API coverage metrics for `audit_date` (YYYY-MM-DD)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            fids = [
                r["fixture_id"]
                for r in conn.execute(
                    "SELECT fixture_id FROM fixtures_catalog WHERE substr(kickoff_iso, 1, 10) = ?",
                    (audit_date,),
                ).fetchall()
            ]
            total = len(fids)
            with_1x2 = with_o25 = with_all6 = with_crown = with_pin = 0
            if fids:
                placeholders = ",".join("?" for _ in fids)
                snaps = conn.execute(
                    f"""
                    SELECT fixture_id, bookmaker, market, line
                    FROM odds_snapshots_raw
                    WHERE fixture_id IN ({placeholders})
                    """,
                    fids,
                ).fetchall()
                by_f: Dict[int, Dict[str, set]] = {}
                for s in snaps:
                    fid = int(s["fixture_id"])
                    d = by_f.setdefault(fid, {"1x2": set(), "o25": set(), "all": set()})
                    bm = s["bookmaker"]
                    d["all"].add(bm)
                    if s["market"] == "1X2":
                        d["1x2"].add(bm)
                    elif s["market"] == "OU" and str(s["line"]) == "2.5":
                        d["o25"].add(bm)
                six = {"Bet365", "BetVictor", "Interwetten", "Ladbrokes", "Pinnacle", "William Hill"}
                for fid in fids:
                    d = by_f.get(fid)
                    if not d:
                        continue
                    if len(d["1x2"] & six) >= 2:
                        with_1x2 += 1
                    if len(d["o25"] & six) >= 2:
                        with_o25 += 1
                    if len(d["1x2"] & six) == 6 and len(d["o25"] & six) == 6:
                        with_all6 += 1
                    if "Crown" in d["all"]:
                        with_crown += 1
                    if "Pinnacle" in d["all"]:
                        with_pin += 1

            conn.execute(
                """
                INSERT INTO daily_coverage_audit (
                    audit_date, total_fixtures, with_1x2, with_direct_o25,
                    with_all6_books, with_crown, with_pinnacle,
                    pagination_complete, truncated_pages, quota_skipped, updated_at_iso
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(audit_date) DO UPDATE SET
                    total_fixtures=excluded.total_fixtures,
                    with_1x2=excluded.with_1x2,
                    with_direct_o25=excluded.with_direct_o25,
                    with_all6_books=excluded.with_all6_books,
                    with_crown=excluded.with_crown,
                    with_pinnacle=excluded.with_pinnacle,
                    pagination_complete=excluded.pagination_complete,
                    truncated_pages=excluded.truncated_pages,
                    quota_skipped=excluded.quota_skipped,
                    updated_at_iso=excluded.updated_at_iso
                """,
                (
                    audit_date, total, with_1x2, with_o25, with_all6, with_crown, with_pin,
                    1 if pagination_complete else 0, int(truncated_pages), int(quota_skipped), now_iso,
                ),
            )
        return {
            "audit_date": audit_date,
            "total_fixtures": total,
            "with_1x2": with_1x2,
            "with_direct_o25": with_o25,
            "with_all6_books": with_all6,
            "with_crown": with_crown,
            "with_pinnacle": with_pin,
            "pagination_complete": pagination_complete,
            "truncated_pages": truncated_pages,
            "quota_skipped": quota_skipped,
        }

    def get_daily_coverage_audits(self, limit: int = 14) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM daily_coverage_audit ORDER BY audit_date DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
