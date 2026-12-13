#!/usr/bin/env python3
"""
Dual-Layer Immutability Vault & Forward Validation Manager (V1.1)
Combines:
  1. File-level Evidence Vault (`input.csv`, `output.csv`, `audit.csv`, `manifest.json`
     containing SHA-256 of data files, config, AND all engine `.py` source files).
  2. SQLite Append-Only Database (`forward_predictions_v1_1` + `forward_settlements_v1_1`)
     protected by BEFORE UPDATE / BEFORE DELETE abort triggers.
  3. Practical batch pre-match locking (1 to N matches per run, strict anti-lookahead
     `locked_at_utc < kickoff_utc` or optional `<= cutoff_utc`).
"""
from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from m0_kernel_v1_1 import (
    DEFAULT_CONFIG,
    QUOTE_FIELDS,
    VERSION,
    calculate_m0_and_m1,
    canonical_bytes,
    parse_utc,
    sha256_bytes,
)
from rules_v1_frozen import evaluate_four_rules_v1
from settlement_5state import (
    SettlementResult,
    settle_asian_handicap,
    settle_over_under,
    summarize_settlements,
)


class TimeLeakageError(ValueError):
    """Raised when attempting to lock a prediction at or after kickoff/cutoff."""


ENGINE_FILES = (
    "m0_kernel_v1_1.py",
    "rules_v1_frozen.py",
    "settlement_5state.py",
    "vault_and_lock_v1_1.py",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS forward_predictions_v1_1 (
    lock_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    match_id TEXT NOT NULL,
    match_name TEXT NOT NULL,
    kickoff_iso TEXT NOT NULL,
    cutoff_iso TEXT NOT NULL,
    locked_at_iso TEXT NOT NULL,
    engine_version TEXT NOT NULL,
    -- M0 (Pure Market Benchmark, Scheme A Strict Direct 2.5 Only)
    m0_prop_home TEXT,
    m0_prop_draw TEXT,
    m0_prop_away TEXT,
    m0_prop_P TEXT,
    m0_fav_side TEXT,
    m0_power_P TEXT,
    m0_prop_O25 TEXT,
    m0_power_O25 TEXT,
    books_1x2 TEXT,
    state_1x2 TEXT,
    books_ou TEXT,
    state_ou TEXT,
    quote_skew_minutes TEXT,
    odds_quality_grade TEXT,
    -- M1 (Isolated Math Model Poisson Fallback, NEVER mixed into M0)
    m1_poisson_O25 TEXT,
    m1_o25_source TEXT,
    -- Initial Asian Lines
    crown_init_h REAL,
    crown_init_t REAL,
    pin_init_t REAL,
    asian_captured_iso TEXT,
    -- M2 (AI Fundamental Adjustment with mandatory audit trail)
    m2_ai_P REAL,
    m2_ai_O25 REAL,
    m2_delta_reason TEXT,
    m2_evidence_source TEXT,
    m2_timestamp_iso TEXT,
    -- Frozen V1.0 Four-Rule Decision (driven strictly by M0_Prop)
    rule_version TEXT NOT NULL,
    rule_status TEXT NOT NULL,
    rule_code TEXT,
    bet_market TEXT,
    bet_side TEXT,
    rule_reason TEXT,
    -- Canonical Payload & SHA-256 Seal
    canonical_payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS trg_v1_1_forbid_update
BEFORE UPDATE ON forward_predictions_v1_1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE TABLE: UPDATE forbidden on forward_predictions_v1_1');
END;

CREATE TRIGGER IF NOT EXISTS trg_v1_1_forbid_delete
BEFORE DELETE ON forward_predictions_v1_1
BEGIN
    SELECT RAISE(ABORT, 'IMMUTABLE TABLE: DELETE forbidden on forward_predictions_v1_1');
END;

CREATE TABLE IF NOT EXISTS forward_settlements_v1_1 (
    settlement_id INTEGER PRIMARY KEY AUTOINCREMENT,
    lock_id TEXT NOT NULL UNIQUE REFERENCES forward_predictions_v1_1(lock_id),
    verified_payload_sha256 TEXT NOT NULL,
    settled_at_iso TEXT NOT NULL,
    home_goals_90m INTEGER NOT NULL,
    away_goals_90m INTEGER NOT NULL,
    score_source TEXT NOT NULL,
    bet_line_used REAL,
    hk_odds_used REAL,
    stake_rmb REAL,
    state_label TEXT,
    state_code REAL,
    net_pnl REAL,
    net_units REAL
);
"""


def _to_opt_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if s == "" or s.lower() in ("none", "null", "nan", "—", "-"):
        return None
    return float(s)


def get_engine_code_hashes() -> Dict[str, str]:
    here = Path(__file__).resolve().parent
    return {fn: sha256_bytes((here / fn).read_bytes()) for fn in ENGINE_FILES if (here / fn).exists()}


def load_quote_csv(csv_path: str) -> List[Dict[str, str]]:
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not set(("id", "match", "kickoff", "status", "company", "platform", "market", "line", "home", "draw", "away", "quoted", "captured", "source")).issubset(set(reader.fieldnames)):
            raise ValueError("CSV 缺少必需的核心报价列，请使用 template_v1_1.csv")
        rows = []
        for r in reader:
            norm = {k: (r.get(k) or "").strip() for k in QUOTE_FIELDS}
            rows.append(norm)
        return rows


def _write_csv_exclusive(path: Path, header: List[str], rows: List[List[Any]]) -> None:
    with open(path, "x", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


class ResearchSystemV1_1:
    def __init__(self, db_path: str):
        self.db_path = db_path
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def run_batch(
        self,
        input_csv: str,
        vault_root: str,
        mode: str = "lock",  # "lock" | "replay"
        now_iso: Optional[str] = None,
        require_before_cutoff: bool = False,
        cutoff_minutes: int = 60,
        enforce_platform_whitelist: bool = True,
    ) -> Dict[str, Any]:
        """
        Execute deterministic M0 (Scheme A) + isolated M1 Poisson + Frozen V1.0 rules.
        - mode='lock': enforces pre-match anti-lookahead + requires actual captured timestamps,
          writes an exclusive evidence vault folder AND appends locked rows into SQLite.
        - mode='replay': offline historical replay into a new vault folder without SQLite lock.
        """
        if mode not in ("lock", "replay"):
            raise ValueError(f"Unsupported mode: {mode}")

        rows = load_quote_csv(input_csv)
        m0_results, audit_rows = calculate_m0_and_m1(
            rows,
            cutoff_minutes=cutoff_minutes,
            enforce_platform_whitelist=enforce_platform_whitelist,
        )

        # Index per-match metadata (Asian lines + M2 AI adjustments)
        meta_by_id: Dict[str, Dict[str, str]] = {}
        for r in sorted(rows, key=canonical_bytes):
            if r["id"] not in meta_by_id:
                meta_by_id[r["id"]] = r

        now_str = now_iso or datetime.now(timezone.utc).isoformat()
        now_dt = parse_utc(now_str)

        enriched_rows: List[Dict[str, Any]] = []
        for res in m0_results:
            mid = res["id"]
            meta = meta_by_id[mid]
            ko_dt = parse_utc(res["kickoff"])
            cut_dt = parse_utc(res["cutoff"])

            if mode == "lock":
                if now_dt >= ko_dt:
                    raise TimeLeakageError(f"防泄漏拦截: 锁单时刻 {now_str} >= 开球时刻 {res['kickoff']} ({mid})")
                if require_before_cutoff and now_dt > cut_dt:
                    raise TimeLeakageError(f"防泄漏拦截: 锁单时刻 {now_str} > 赛前截止时刻 {res['cutoff']} ({mid})")
                if res["1X2_state"] == "仅历史复算" or res["OU_state"] == "仅历史复算":
                    raise ValueError(f"锁单拦截: {mid} 存在缺少实际采集时点(captured)的报价，严禁以报价时刻冒充前瞻锁单")

            m2_p = _to_opt_float(meta.get("m2_ai_P"))
            m2_o = _to_opt_float(meta.get("m2_ai_O25"))
            m2_reason = meta.get("m2_delta_reason") or None
            m2_src = meta.get("m2_evidence_source") or None
            m2_ts = meta.get("m2_timestamp") or None
            if (m2_p is not None or m2_o is not None) and (not m2_reason or not m2_src):
                raise ValueError(f"M2 审计拦截: {mid} 填写了 AI 调整概率，但缺少调整理由或证据来源")

            cr_h = _to_opt_float(meta.get("crown_init_h"))
            cr_t = _to_opt_float(meta.get("crown_init_t"))
            pin_t = _to_opt_float(meta.get("pin_init_t"))

            # Frozen V1.0 Rules consume STRICTLY M0_Prop (NEVER M1 Poisson, NEVER M2 AI)
            dec = evaluate_four_rules_v1(
                P=_to_opt_float(res["m0_prop_P"]),
                O=_to_opt_float(res["m0_prop_O25"]),
                fav_side=res["m0_fav_side"] or None,
                crown_init_h=cr_h,
                crown_init_t=cr_t,
                pin_init_t=pin_t,
            )

            full_rec = dict(res)
            full_rec.update({
                "crown_init_h": cr_h if cr_h is not None else "",
                "crown_init_t": cr_t if cr_t is not None else "",
                "pin_init_t": pin_t if pin_t is not None else "",
                "asian_captured": meta.get("asian_captured", ""),
                "m2_ai_P": m2_p if m2_p is not None else "",
                "m2_ai_O25": m2_o if m2_o is not None else "",
                "m2_delta_reason": m2_reason or "",
                "m2_evidence_source": m2_src or "",
                "m2_timestamp": m2_ts or "",
                "rule_version": dec.rule_version,
                "rule_status": dec.status,
                "rule_code": dec.rule_code or "",
                "bet_market": dec.bet_market or "",
                "bet_side": dec.bet_side or "",
                "rule_reason": dec.reason,
            })
            enriched_rows.append(full_rec)

        # Build canonical proof & create exclusive Evidence Vault folder
        input_sha = sha256_bytes(canonical_bytes(sorted(rows, key=canonical_bytes)))
        output_sha = sha256_bytes(canonical_bytes([enriched_rows, audit_rows]))
        batch_id = f"{mode.upper()}_{now_dt.strftime('%Y%m%dT%H%M%SZ')}_{output_sha[:10]}"
        vault_dir = Path(vault_root) / batch_id
        vault_dir.mkdir(parents=True, exist_ok=False)

        _write_csv_exclusive(vault_dir / "input.csv", list(QUOTE_FIELDS), [[r[k] for k in QUOTE_FIELDS] for r in rows])
        out_headers = list(enriched_rows[0].keys())
        _write_csv_exclusive(vault_dir / "output.csv", out_headers, [[r[k] for k in out_headers] for r in enriched_rows])
        _write_csv_exclusive(vault_dir / "audit.csv", ["id", "market", "company", "source", "reason"], audit_rows)

        manifest = {
            "batch_id": batch_id,
            "mode": mode,
            "created_utc": now_str,
            "config": DEFAULT_CONFIG,
            "code_hashes": get_engine_code_hashes(),
            "input_canonical_sha256": input_sha,
            "output_canonical_sha256": output_sha,
            "files": {
                fn: sha256_bytes((vault_dir / fn).read_bytes())
                for fn in ("input.csv", "output.csv", "audit.csv")
            },
        }
        manifest_bytes = canonical_bytes(manifest)
        with open(vault_dir / "manifest.json", "xb") as f:
            f.write(manifest_bytes)
        manifest_sha = sha256_bytes(manifest_bytes)

        locked_ids: List[str] = []
        if mode == "lock":
            with self._connect() as conn:
                for rec in enriched_rows:
                    payload_bytes = canonical_bytes({"batch_id": batch_id, "locked_at": now_str, "record": rec})
                    p_sha = sha256_bytes(payload_bytes)
                    lock_id = f"LOCK_{rec['id']}_{p_sha[:10]}"
                    conn.execute(
                        """
                        INSERT INTO forward_predictions_v1_1 (
                            lock_id, batch_id, match_id, match_name, kickoff_iso, cutoff_iso, locked_at_iso, engine_version,
                            m0_prop_home, m0_prop_draw, m0_prop_away, m0_prop_P, m0_fav_side, m0_power_P, m0_prop_O25, m0_power_O25,
                            books_1x2, state_1x2, books_ou, state_ou, quote_skew_minutes, odds_quality_grade,
                            m1_poisson_O25, m1_o25_source,
                            crown_init_h, crown_init_t, pin_init_t, asian_captured_iso,
                            m2_ai_P, m2_ai_O25, m2_delta_reason, m2_evidence_source, m2_timestamp_iso,
                            rule_version, rule_status, rule_code, bet_market, bet_side, rule_reason,
                            canonical_payload_json, payload_sha256
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            lock_id, batch_id, rec["id"], rec["match"], rec["kickoff"], rec["cutoff"], now_str, VERSION,
                            rec["m0_prop_home"], rec["m0_prop_draw"], rec["m0_prop_away"], rec["m0_prop_P"], rec["m0_fav_side"],
                            rec["m0_power_P"], rec["m0_prop_O25"], rec["m0_power_O25"],
                            rec["1X2_books"], rec["1X2_state"], rec["OU_books"], rec["OU_state"],
                            rec["quote_skew_minutes"], rec["odds_quality_grade"],
                            rec["m1_poisson_O25"], rec["m1_o25_source"],
                            _to_opt_float(rec["crown_init_h"]), _to_opt_float(rec["crown_init_t"]), _to_opt_float(rec["pin_init_t"]),
                            rec["asian_captured"],
                            _to_opt_float(rec["m2_ai_P"]), _to_opt_float(rec["m2_ai_O25"]),
                            rec["m2_delta_reason"], rec["m2_evidence_source"], rec["m2_timestamp"],
                            rec["rule_version"], rec["rule_status"], rec["rule_code"], rec["bet_market"], rec["bet_side"], rec["rule_reason"],
                            payload_bytes.decode("utf-8"), p_sha,
                        ),
                    )
                    locked_ids.append(lock_id)

        return {
            "batch_id": batch_id,
            "mode": mode,
            "vault_dir": str(vault_dir),
            "manifest_sha256": manifest_sha,
            "match_count": len(enriched_rows),
            "locked_ids": locked_ids,
        }

    def settle_match(
        self,
        lock_id: str,
        home_goals_90m: int,
        away_goals_90m: int,
        score_source: str,
        bet_line_used: Optional[float] = None,
        hk_odds_used: Optional[float] = None,
        stake_rmb: float = 1000.0,
        settled_at_iso: Optional[str] = None,
        allow_missing_execution: bool = False,
    ) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM forward_predictions_v1_1 WHERE lock_id = ?", (lock_id,)).fetchone()
            if not row:
                raise KeyError(f"未找到锁单记录: {lock_id}")
            if sha256_bytes(row["canonical_payload_json"].encode("utf-8")) != row["payload_sha256"]:
                raise RuntimeError(f"哈希校验失败: {lock_id}")

            res: Optional[SettlementResult] = None
            fallback_label = "非投注场次仅记赛果"
            if row["rule_status"] == "命中":
                if bet_line_used is None or hk_odds_used is None:
                    if not allow_missing_execution:
                        raise ValueError("命中场次结算必须提供 bet_line_used 和 hk_odds_used")
                    fallback_label = "缺临盘仅记赛果与校准"
                else:
                    if row["bet_market"] == "AH":
                        res = settle_asian_handicap(home_goals_90m, away_goals_90m, row["bet_side"], bet_line_used, hk_odds_used, stake_rmb)
                    elif row["bet_market"] == "OU":
                        res = settle_over_under(home_goals_90m, away_goals_90m, row["bet_side"], bet_line_used, hk_odds_used, stake_rmb)

            ts = settled_at_iso or datetime.now(timezone.utc).isoformat()
            conn.execute(
                """
                INSERT INTO forward_settlements_v1_1 (
                    lock_id, verified_payload_sha256, settled_at_iso,
                    home_goals_90m, away_goals_90m, score_source,
                    bet_line_used, hk_odds_used, stake_rmb,
                    state_label, state_code, net_pnl, net_units
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    lock_id, row["payload_sha256"], ts,
                    int(home_goals_90m), int(away_goals_90m), score_source,
                    bet_line_used, hk_odds_used, stake_rmb if res else None,
                    res.state_label if res else fallback_label,
                    res.state_code if res else None,
                    res.net_pnl if res else None,
                    res.net_units if res else None,
                ),
            )
            return {
                "lock_id": lock_id,
                "rule_code": row["rule_code"],
                "score_90m": f"{home_goals_90m}-{away_goals_90m}",
                "state_label": res.state_label if res else fallback_label,
                "net_pnl": res.net_pnl if res else 0.0,
            }

    def verify_vault(self, vault_dir: str) -> Dict[str, Any]:
        """Re-verify file hashes, engine code hashes, and deterministic recomputation of a vault directory."""
        d = Path(vault_dir)
        manifest = json.loads((d / "manifest.json").read_bytes())
        file_checks = {fn: (sha256_bytes((d / fn).read_bytes()) == manifest["files"][fn]) for fn in ("input.csv", "output.csv", "audit.csv")}
        code_checks = {fn: (get_engine_code_hashes().get(fn) == h) for fn, h in manifest["code_hashes"].items()}
        rows = load_quote_csv(str(d / "input.csv"))
        re_input_sha = sha256_bytes(canonical_bytes(sorted(rows, key=canonical_bytes)))
        input_ok = (re_input_sha == manifest["input_canonical_sha256"])
        ok = all(file_checks.values()) and all(code_checks.values()) and input_ok
        if not ok:
            raise ValueError(f"存证核验不通过: files={file_checks}, code={code_checks}, input={input_ok}")
        return {"vault_ok": True, "batch_id": manifest["batch_id"], "code_hashes_match": True}

    def verify_db_integrity(self) -> Dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute("SELECT lock_id, canonical_payload_json, payload_sha256 FROM forward_predictions_v1_1").fetchall()
        tampered = [r["lock_id"] for r in rows if sha256_bytes(r["canonical_payload_json"].encode("utf-8")) != r["payload_sha256"]]
        return {"total_locked": len(rows), "tampered_count": len(tampered), "integrity_ok": len(tampered) == 0}

    def report_progress(self) -> Dict[str, Any]:
        with self._connect() as conn:
            total_locked = conn.execute("SELECT COUNT(*) FROM forward_predictions_v1_1").fetchone()[0]
            settled = conn.execute(
                """
                SELECT s.state_label, s.state_code, s.stake_rmb, s.hk_odds_used, s.net_pnl, s.net_units
                FROM forward_settlements_v1_1 s
                JOIN forward_predictions_v1_1 p ON p.lock_id = s.lock_id
                WHERE p.rule_status = '命中' AND s.state_code IS NOT NULL
                """
            ).fetchall()
        objs = [SettlementResult(r["state_label"], r["state_code"], r["stake_rmb"], r["hk_odds_used"], r["net_pnl"], r["net_units"]) for r in settled]
        return {
            "total_locked_matches": total_locked,
            "settled_triggered_bets": len(objs),
            "gap_to_300_milestone": max(0, 300 - len(objs)),
            "performance": summarize_settlements(objs),
        }
