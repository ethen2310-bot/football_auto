#!/usr/bin/env python3
"""
Frozen Four-Rule Screening Engine (V1.0_FROZEN)
Strict Deduplication Priority: T1 -> M1严 -> G1 -> G2新
- Consumes ONLY M0_Prop_P and M0_Prop_O25 (Scheme A direct 2.5 market de-vig).
- NEVER consumes M1 Poisson fallback or M2 AI adjustment for V1.0 rule triggers.
- Anti-fallthrough pending ('待核') logic: if a higher-priority rule cannot be judged
  due to missing initial odds or missing M0 probability, immediately returns '待核'.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

RULE_VERSION = "V1.0_FROZEN"
PRIORITY_ORDER = ("T1", "M1严", "G1", "G2新")


@dataclass(frozen=True)
class RuleDecision:
    rule_version: str
    status: str  # "命中" | "待核" | "未触发"
    rule_code: Optional[str]
    bet_market: Optional[str]  # "AH" | "OU" | None
    bet_side: Optional[str]    # "主队" | "客队" | "大球" | "小球" | None
    reason: str


def evaluate_four_rules_v1(
    P: Optional[float],
    O: Optional[float],
    fav_side: Optional[str],
    crown_init_h: Optional[float],
    crown_init_t: Optional[float],
    pin_init_t: Optional[float],
) -> RuleDecision:
    # Priority 1: T1 (55% <= P < 65% AND |crown_init_h| == 0.5)
    if P is None:
        return RuleDecision(RULE_VERSION, "待核", None, None, None, "缺少 M0 强队胜率 P，无法判定 T1")
    if 0.55 <= P < 0.65:
        if crown_init_h is None:
            return RuleDecision(RULE_VERSION, "待核", None, None, None, "P∈[55%,65%) 但缺皇冠初让 H，T1 待核")
        if abs(abs(float(crown_init_h)) - 0.5) < 1e-9:
            side = fav_side if fav_side in ("主队", "客队") else "强队方向"
            return RuleDecision(RULE_VERSION, "命中", "T1", "AH", side, f"命中 T1: M0_P={P:.2%}, |皇冠初让|=0.5")

    # Priority 2: M1严 (O < 52% AND pin_init_t >= 2.75)
    if O is None:
        return RuleDecision(RULE_VERSION, "待核", None, None, None, "缺少 M0 直接2.5大球率 O，M1严/G1/G2新 待核")
    if O < 0.52:
        if pin_init_t is None:
            return RuleDecision(RULE_VERSION, "待核", None, None, None, "O<52% 但缺平博初大小 T，M1严 待核")
        if float(pin_init_t) >= 2.75 - 1e-9:
            return RuleDecision(RULE_VERSION, "命中", "M1严", "OU", "小球", f"命中 M1严: M0_O={O:.2%}, 平博初大小={pin_init_t}")

    # Priority 3: G1 (O >= 68% AND 2.5 <= crown_init_t <= 3.0 AND |crown_init_h| >= 0.75)
    if O >= 0.68 - 1e-9:
        if crown_init_t is None or crown_init_h is None:
            return RuleDecision(RULE_VERSION, "待核", None, None, None, "O≥68% 但缺皇冠初盘，G1 待核")
        if (2.5 - 1e-9 <= float(crown_init_t) <= 3.0 + 1e-9) and (abs(float(crown_init_h)) >= 0.75 - 1e-9):
            return RuleDecision(RULE_VERSION, "命中", "G1", "OU", "大球", f"命中 G1: M0_O={O:.2%}, 皇冠初大小={crown_init_t}")

    # Priority 4: G2新 (O >= 65% AND 2.5 <= crown_init_t <= 3.0 AND |crown_init_h| >= 1.0)
    if O >= 0.65 - 1e-9:
        if crown_init_t is None or crown_init_h is None:
            return RuleDecision(RULE_VERSION, "待核", None, None, None, "O≥65% 但缺皇冠初盘，G2新 待核")
        if (2.5 - 1e-9 <= float(crown_init_t) <= 3.0 + 1e-9) and (abs(float(crown_init_h)) >= 1.0 - 1e-9):
            return RuleDecision(RULE_VERSION, "命中", "G2新", "OU", "大球", f"命中 G2新: M0_O={O:.2%}, 皇冠初大小={crown_init_t}")

    return RuleDecision(RULE_VERSION, "未触发", None, None, None, "未满足 V1.0 四规则任一条件")
