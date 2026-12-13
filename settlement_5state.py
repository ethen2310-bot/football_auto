#!/usr/bin/env python3
"""
Deterministic 5-State Asian Handicap & Over/Under Settlement Engine (V1.1)
- 5 states: 全赢 (+1.0), 赢半 (+0.5), 走水 (0.0), 输半 (-0.5), 全输 (-1.0)
- Computes all 4 win-rate definitions (65% target locked to Pure Win Rate),
  Net PnL, Flat-Stake ROI, Wilson 95% CI, Brier Score, and Log Loss.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple

STATE_LABELS = {1.0: "全赢", 0.5: "赢半", 0.0: "走水", -0.5: "输半", -1.0: "全输"}


@dataclass(frozen=True)
class SettlementResult:
    state_label: str
    state_code: float
    stake: float
    hk_odds: float
    net_pnl: float
    net_units: float


def _single(diff: float) -> float:
    return 1.0 if diff > 1e-9 else (-1.0 if diff < -1e-9 else 0.0)


def _split_line(line: float) -> Tuple[float, float]:
    scaled = round(line * 4.0)
    if abs(line * 4.0 - scaled) > 1e-6:
        raise ValueError(f"非法亚盘/大小球步长: {line}")
    return (line - 0.25, line + 0.25) if (scaled % 2 != 0) else (line, line)


def _pnl(code: float, stake: float, hk_odds: float) -> float:
    if code == 1.0:
        return stake * hk_odds
    if code == 0.5:
        return 0.5 * stake * hk_odds
    if code == 0.0:
        return 0.0
    if code == -0.5:
        return -0.5 * stake
    return -stake


def settle_asian_handicap(
    home_goals: int, away_goals: int, bet_side: str, home_handicap_line: float, hk_odds: float, stake: float = 1000.0
) -> SettlementResult:
    if bet_side not in ("主队", "客队") or hk_odds <= 0:
        raise ValueError(f"非法参数: side={bet_side}, hk_odds={hk_odds}")
    l1, l2 = _split_line(float(home_handicap_line))
    if bet_side == "主队":
        code = round(0.5 * (_single((home_goals - away_goals) + l1) + _single((home_goals - away_goals) + l2)), 1)
    else:
        code = round(0.5 * (_single((away_goals - home_goals) - l1) + _single((away_goals - home_goals) - l2)), 1)
    p = _pnl(code, stake, hk_odds)
    return SettlementResult(STATE_LABELS[code], code, stake, hk_odds, round(p, 2), round(p / stake, 4))


def settle_over_under(
    home_goals: int, away_goals: int, bet_side: str, total_line: float, hk_odds: float, stake: float = 1000.0
) -> SettlementResult:
    if bet_side not in ("大球", "小球") or hk_odds <= 0:
        raise ValueError(f"非法参数: side={bet_side}, hk_odds={hk_odds}")
    tot = int(home_goals) + int(away_goals)
    l1, l2 = _split_line(float(total_line))
    if bet_side == "大球":
        code = round(0.5 * (_single(tot - l1) + _single(tot - l2)), 1)
    else:
        code = round(0.5 * (_single(l1 - tot) + _single(l2 - tot)), 1)
    p = _pnl(code, stake, hk_odds)
    return SettlementResult(STATE_LABELS[code], code, stake, hk_odds, round(p, 2), round(p / stake, 4))


def wilson_ci_95(wins: int, n: int, z: float = 1.959963984540054) -> Tuple[float, float]:
    if n <= 0:
        return (0.0, 0.0)
    p = wins / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def summarize_settlements(results: Iterable[SettlementResult]) -> Dict[str, object]:
    res = list(results)
    n = len(res)
    if n == 0:
        return {"有效场次": 0}
    fw = sum(1 for r in res if r.state_code == 1.0)
    hw = sum(1 for r in res if r.state_code == 0.5)
    pu = sum(1 for r in res if r.state_code == 0.0)
    hl = sum(1 for r in res if r.state_code == -0.5)
    fl = sum(1 for r in res if r.state_code == -1.0)
    wh = fw + hw
    decided = fw + hw + hl + fl
    tot_stake = sum(r.stake for r in res)
    net_pnl = sum(r.net_pnl for r in res)
    lo, hi = wilson_ci_95(wh, n)
    return {
        "有效场次": n,
        "全赢": fw, "赢半": hw, "走水": pu, "输半": hl, "全输": fl,
        "纯赢率_65%目标口径": round(wh / n, 4),
        "纯赢率_95%置信区间": [lo, hi],
        "剔除走水赢率": round(wh / decided, 4) if decided else 0.0,
        "折半计权胜率": round((fw + 0.5 * hw) / n, 4),
        "全赢率": round(fw / n, 4),
        "累计净收益_元": round(net_pnl, 2),
        "累计净单位": round(sum(r.net_units for r in res), 4),
        "平注ROI": round(net_pnl / tot_stake, 4) if tot_stake else 0.0,
    }


def brier_score_binary(probs: List[float], outcomes: List[int]) -> float:
    return round(sum((p - y) ** 2 for p, y in zip(probs, outcomes)) / len(probs), 6)


def log_loss_binary(probs: List[float], outcomes: List[int], eps: float = 1e-15) -> float:
    return round(
        sum(-(y * math.log(min(max(p, eps), 1 - eps)) + (1 - y) * math.log(min(max(1 - p, eps), 1 - eps)))
            for p, y in zip(probs, outcomes)) / len(probs),
        6,
    )
