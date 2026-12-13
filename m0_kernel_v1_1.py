#!/usr/bin/env python3
"""
Unified Football Probability Kernel V1.1.0 (Offline · Zero External Dependencies)
Fuses ProbabilityEngine_v5's 36-digit Decimal precision, 6-book/4-platform whitelists,
dual-timestamp (quoted <= captured <= cutoff) & per-row audit discipline with:
  - M0_Prop (Scheme A STRICT): Direct 2.5 O/U only, blank if <2 valid books (100% pure market).
  - M0_Power: Deterministic power-method de-vig diagnostic for favourite-longshot bias.
  - M1_Poisson_O25: Isolated mathematical conversion from non-2.5 lines (NEVER mixed into M0).
  - Cross-market quote skew check (European M0 vs Asian initial lines) + A-E quality grading.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Optional, Tuple

VERSION = "1.1.0"
BOOKS = ("Bet365", "BetVictor", "Interwetten", "Ladbrokes", "Pinnacle", "William Hill")
PLATFORMS = (
    "static-data-expansion.7mdt.com",
    "live4.nowgoal25.com",
    "m.dongqiudi.com",
    "www.oddsmath.com",
    "v3.football.api-sports.io",
)
QUOTE_FIELDS = (
    "id", "match", "kickoff", "status", "company", "platform", "market", "line",
    "home", "draw", "away", "quoted", "captured", "source",
    "crown_init_h", "crown_init_t", "pin_init_t", "asian_captured", "has_verified_initial_asian",
    "m2_ai_P", "m2_ai_O25", "m2_delta_reason", "m2_evidence_source", "m2_timestamp",
)

DEFAULT_CONFIG = {
    "version": VERSION,
    "books": list(BOOKS),
    "platforms": list(PLATFORMS),
    "min_books": 2,
    "cutoff_minutes": 60,
    "max_asian_skew_minutes": 15,
    "precision": 36,
    "m0_o25_policy": "SCHEME_A_DIRECT_2_5_ONLY",
    "m1_o25_policy": "POISSON_ISOLATED_NON_2_5",
}


def canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def parse_utc(ts: str) -> datetime:
    d = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    if d.utcoffset() is None:
        raise ValueError(f"缺少时区偏移: {ts!r}")
    return d.astimezone(timezone.utc)


def _norm_decimal(vals: List[str]) -> Tuple[D, ...]:
    odds = [D(v.strip()) for v in vals]
    if not all(x.is_finite() and D("1") < x <= D("100000") for x in odds):
        raise ValueError("赔率超出有效区间 (1, 100000]")
    invs = [D("1") / x for x in odds]
    s = sum(invs)
    return tuple(x / s for x in invs)


def _avg_decimal(tuples: List[Tuple[D, ...]]) -> Tuple[D, ...]:
    n = D(len(tuples))
    return tuple(sum(col) / n for col in zip(*tuples))


def _fmt12(x: D) -> str:
    return str(x.quantize(D("0.000000000001"), rounding=ROUND_HALF_EVEN))


def _power_devig_float(odds: List[float], tol: float = 1e-12) -> Tuple[float, ...]:
    invs = [1.0 / o for o in odds]
    if sum(invs) <= 1.0:
        s = sum(invs)
        return tuple(x / s for x in invs)
    lo, hi = 1.0, 10.0
    while sum(x ** hi for x in invs) > 1.0:
        hi *= 2.0
    for _ in range(120):
        mid = 0.5 * (lo + hi)
        val = sum(x ** mid for x in invs)
        if abs(val - 1.0) <= tol:
            lo = hi = mid
            break
        if val > 1.0:
            lo = mid
        else:
            hi = mid
    k = 0.5 * (lo + hi)
    raw = [x ** k for x in invs]
    s = sum(raw)
    return tuple(x / s for x in raw)


def _poisson_pmf(k: int, lam: float) -> float:
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _poisson_over_prob_single_line(line: float, lam: float) -> float:
    """Conditional Over win probability for a non-quarter line L under Poisson(lam)."""
    # Half line e.g. 2.5 -> P(G >= 3)
    if abs(line * 2 - round(line * 2)) < 1e-9 and int(round(line * 2)) % 2 == 1:
        k = int(math.floor(line))
        return 1.0 - sum(_poisson_pmf(i, lam) for i in range(k + 1))
    # Integer line e.g. 2.0, 3.0 -> conditional on non-push: P(G > k) / (1 - P(G = k))
    k = int(round(line))
    p_eq = _poisson_pmf(k, lam)
    p_gt = 1.0 - sum(_poisson_pmf(i, lam) for i in range(k + 1))
    denom = max(1.0 - p_eq, 1e-12)
    return p_gt / denom


def poisson_convert_line_to_o25(line: float, over_prob: float) -> float:
    """
    Deterministic M1 math model converter: solve Poisson(lambda) from a non-2.5 O/U line
    and return P(Goals >= 3). Strictly isolated from M0.
    """
    if not (0.001 < over_prob < 0.999):
        raise ValueError(f"Invalid over_prob for Poisson conversion: {over_prob}")
    scaled = round(line * 4.0)
    if abs(line * 4.0 - scaled) > 1e-6 or line < 0.5 or line > 6.5:
        raise ValueError(f"Unsupported O/U line for Poisson conversion: {line}")

    def expected_over(lam: float) -> float:
        if scaled % 2 != 0:
            return 0.5 * (
                _poisson_over_prob_single_line(line - 0.25, lam)
                + _poisson_over_prob_single_line(line + 0.25, lam)
            )
        return _poisson_over_prob_single_line(line, lam)

    lo, hi = 0.05, 12.0
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if expected_over(mid) < over_prob:
            lo = mid
        else:
            hi = mid
    lam = 0.5 * (lo + hi)
    return 1.0 - math.exp(-lam) * (1.0 + lam + 0.5 * lam * lam)


def calculate_m0_and_m1(
    rows: List[Dict[str, str]],
    cutoff_minutes: int = 60,
    max_asian_skew_minutes: float = 15.0,
    min_books: int = 2,
    enforce_platform_whitelist: bool = True,
) -> Tuple[List[Dict[str, Any]], List[List[str]]]:
    """
    Compute deterministic M0 (36-digit Decimal, Scheme A direct 2.5 only) + M0_Power diagnostic
    + isolated M1 Poisson O2.5 fallback + per-row audit log.
    Order-independent: sorting rows by canonical JSON guarantees 100x shuffle hash identity.
    """
    if not rows:
        raise ValueError("无输入报价行")

    with localcontext() as ctx:
        ctx.prec = 36
        ctx.rounding = ROUND_HALF_EVEN
        return _calc_impl(rows, cutoff_minutes, max_asian_skew_minutes, min_books, enforce_platform_whitelist)


def _calc_impl(
    rows: List[Dict[str, str]],
    cutoff_minutes: int,
    max_asian_skew_minutes: float,
    min_books: int,
    enforce_platform_whitelist: bool,
) -> Tuple[List[Dict[str, Any]], List[List[str]]]:
    groups: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for r in rows:
        mid = (r.get("id") or "").strip()
        if not mid:
            raise ValueError("存在空赛事 id")
        groups[mid].append(r)

    results: List[Dict[str, Any]] = []
    audit_rows: List[List[str]] = []

    for mid, rr in sorted(groups.items()):
        info = {(r["match"].strip(), r["kickoff"].strip(), r["status"].strip()) for r in rr}
        if len(info) != 1:
            raise ValueError(f"同 ID 存在赛程信息冲突: {mid}")
        match_name, kickoff_str, status_str = info.pop()
        if not match_name:
            raise ValueError(f"缺少对阵名称: {mid}")

        cut_dt = parse_utc(kickoff_str) - timedelta(minutes=cutoff_minutes)
        pool_m0 = defaultdict(list)       # (market, book) -> list of (t, dec_q, float_odds, audit_line, has_cap, cap_dt)
        pool_m1_ou = defaultdict(list)    # book -> list of (t, line_f, prop_over_f, audit_line, has_cap)

        # Pull optional Asian/M2 metadata from first canonical row
        sorted_rr = sorted(rr, key=canonical_bytes)
        meta_row = sorted_rr[0]

        for r in sorted_rr:
            mkt = (r.get("market") or "").strip()
            book = (r.get("company") or "").strip()
            plat = (r.get("platform") or "").strip()
            src = (r.get("source") or "").strip()
            line_s = (r.get("line") or "").strip()
            h_s, d_s, a_s = (r.get("home") or "").strip(), (r.get("draw") or "").strip(), (r.get("away") or "").strip()
            quoted_s, cap_s = (r.get("quoted") or "").strip(), (r.get("captured") or "").strip()

            why = ""
            is_non25_ou = False
            dec_q = None
            flt_odds = None
            line_f = None

            if status_str != "scheduled":
                why = "赛程未确认"
            elif book not in BOOKS or not src or (enforce_platform_whitelist and plat not in PLATFORMS):
                why = "来源不合格"
            elif mkt not in ("1X2", "OU"):
                why = "市场不识别"
            elif mkt == "1X2" and line_s:
                why = "字段错位"
            elif mkt == "OU" and d_s:
                why = "字段错位"
            else:
                if mkt == "OU":
                    try:
                        line_f = float(line_s)
                    except ValueError:
                        why = "盘口无效"
                    if not why and abs(line_f - 2.5) > 1e-9:
                        is_non25_ou = True
                if not why:
                    try:
                        raw_list = [h_s, d_s, a_s] if mkt == "1X2" else [h_s, a_s]
                        dec_q = _norm_decimal(raw_list)
                        flt_odds = [float(x) for x in raw_list]
                    except Exception:
                        why = "报价无效"

            q_dt = None
            c_dt = None
            if not why:
                try:
                    q_dt = parse_utc(quoted_s)
                    if q_dt > cut_dt:
                        why = "晚于截止"
                    elif cap_s:
                        c_dt = parse_utc(cap_s)
                        if not (q_dt <= c_dt <= cut_dt):
                            why = "采集时点异常"
                except ValueError:
                    why = "缺有效时点"

            a_line = [mid, mkt, book, src, why]
            audit_rows.append(a_line)
            if not why:
                if is_non25_ou:
                    a_line[-1] = "非2.5_仅入M1泊松"
                    pool_m1_ou[book].append((q_dt, line_f, float(dec_q[0]), a_line, bool(cap_s)))
                else:
                    pool_m0[(mkt, book)].append((q_dt, dec_q, flt_odds, a_line, bool(cap_s), c_dt or q_dt))

        out: Dict[str, Any] = {
            "id": mid,
            "match": match_name,
            "kickoff": kickoff_str,
            "cutoff": cut_dt.isoformat(),
            "version": VERSION,
            "m0_prop_home": "",
            "m0_prop_draw": "",
            "m0_prop_away": "",
            "m0_prop_P": "",
            "m0_fav_side": "",
            "m0_power_P": "",
            "m0_prop_O25": "",
            "m0_power_O25": "",
            "m1_poisson_O25": "",
            "m1_o25_source": "",
            "1X2_books": "",
            "1X2_state": "",
            "OU_books": "",
            "OU_state": "",
            "quote_skew_minutes": "",
            "odds_quality_grade": "",
        }

        used_times: List[datetime] = []

        for mkt in ("1X2", "OU"):
            dec_vals: List[Tuple[D, ...]] = []
            pow_vals: List[Tuple[float, ...]] = []
            picked: List[str] = []
            all_captured = True

            for book in BOOKS:
                xs = pool_m0.get((mkt, book), [])
                if not xs:
                    continue
                latest_ts = max(x[0] for x in xs)
                latest = [x for x in xs if x[0] == latest_ts]
                conflict = len({x[1] for x in latest}) > 1
                for t, q, flt, a_line, has_cap, _ in xs:
                    a_line[-1] = "旧快照" if t < latest_ts else ("同刻冲突" if conflict else "重复")
                if conflict:
                    continue
                _, q, flt, a_line, has_cap, eff_dt = max(latest, key=lambda x: x[4])
                a_line[-1] = "选入"
                dec_vals.append(q)
                pow_vals.append(_power_devig_float(flt))
                picked.append(book)
                all_captured = all_captured and has_cap
                used_times.append(eff_dt)

            out[f"{mkt}_books"] = "|".join(picked)
            out[f"{mkt}_state"] = "不足两家" if len(dec_vals) < min_books else ("有采集时点" if all_captured else "仅历史复算")
            if len(dec_vals) < min_books:
                continue

            avg_d = _avg_decimal(dec_vals)
            if mkt == "OU":
                out["m0_prop_O25"] = _fmt12(avg_d[0])
                out["m0_power_O25"] = f"{sum(x[0] for x in pow_vals) / len(pow_vals):.12f}"
            else:
                out["m0_prop_home"], out["m0_prop_draw"], out["m0_prop_away"] = map(_fmt12, avg_d)
                out["m0_prop_P"] = _fmt12(max(avg_d[0], avg_d[2]))
                out["m0_fav_side"] = "并列" if out["m0_prop_home"] == out["m0_prop_away"] else ("主队" if avg_d[0] > avg_d[2] else "客队")
                avg_pw_h = sum(x[0] for x in pow_vals) / len(pow_vals)
                avg_pw_a = sum(x[2] for x in pow_vals) / len(pow_vals)
                out["m0_power_P"] = f"{max(avg_pw_h, avg_pw_a):.12f}"

        # Isolated M1 Poisson O2.5 conversion (ONLY from non-2.5 lines, NEVER overwrites M0)
        m1_vals: List[float] = []
        for book in BOOKS:
            xs = pool_m1_ou.get(book, [])
            if not xs:
                continue
            latest_ts = max(x[0] for x in xs)
            latest = [x for x in xs if x[0] == latest_ts]
            if len({(x[1], round(x[2], 8)) for x in latest}) > 1:
                continue
            _, line_f, over_p, _, _ = max(latest, key=lambda x: x[4])
            try:
                m1_vals.append(poisson_convert_line_to_o25(line_f, over_p))
            except ValueError:
                continue
        if len(m1_vals) >= min_books:
            out["m1_poisson_O25"] = f"{sum(m1_vals) / len(m1_vals):.12f}"
            out["m1_o25_source"] = "POISSON_FROM_NON25_LINE"

        # Cross-market timestamp skew & A-E Data Quality Grading
        asian_cap_s = (meta_row.get("asian_captured") or "").strip()
        has_init_asian = (meta_row.get("has_verified_initial_asian") or "").strip().lower() in ("1", "true", "yes", "y", "是")
        skew_min: Optional[float] = None
        if used_times and asian_cap_s:
            try:
                asian_dt = parse_utc(asian_cap_s)
                all_dts = used_times + [asian_dt]
                skew_min = round((max(all_dts) - min(all_dts)).total_seconds() / 60.0, 2)
                out["quote_skew_minutes"] = str(skew_min)
            except ValueError:
                pass

        if has_init_asian and out["m0_prop_P"] and out["m0_prop_O25"]:
            if skew_min is not None and skew_min <= max_asian_skew_minutes and out["1X2_state"] == "有采集时点" and out["OU_state"] == "有采集时点":
                out["odds_quality_grade"] = "A"
            else:
                out["odds_quality_grade"] = "B"
        elif out["m0_prop_P"] or out["m0_prop_O25"]:
            out["odds_quality_grade"] = "D"
        else:
            out["odds_quality_grade"] = "E"

        results.append(out)

    return results, audit_rows
